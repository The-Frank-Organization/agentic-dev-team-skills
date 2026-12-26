"""Opt-in creation receipts for the ordinary batch and restart test fixtures.

A rename can race each check and its next call, including fchmod and rmdir.
An empty replacement can be removed. Later failure leaves added write bits.
"""

from __future__ import annotations

import atexit
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import tempfile
import time
import types
from typing import ContextManager
import unittest
from unittest.mock import patch
import weakref

__all__ = ["ReceiptError", "selector", "temp_root", "temp_context",
           "PinnedTemporaryDirectory", "s2_patches"]

_TMP_LINK: tuple[str, str] = ("/tmp", "private/tmp")
_TRUSTED_PARENTS: dict[str, tuple[str, ...]] = {"/tmp": ("private", "tmp")}
_CHANNEL_PARENT: str = "/tmp"
_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_SECOND = 1_000_000_000
_cap = 10 * _SECOND
_sequence = 0
_held = set()
_residue = []
_active = {}
_current = None
_session = None
_caller_deadline = None
Selector = str
Pin = dict


class ReceiptError(Exception):
    """The test cannot establish the identity or cleanup of its fixture."""


def selector() -> Selector | None:
    value = os.environ.get("ADT_FIXTURE_RECEIPT")
    if value is not None and not re.fullmatch(
            r"[0-9a-f]{16}\.[1-9][0-9]{0,9}\.[1-9][0-9]{0,19}", value):
        raise ReceiptError("invalid selector")
    return value


def _require(condition, reason):
    if not condition:
        raise ReceiptError(reason)


@contextmanager
def _proof():
    try:
        yield
    except (OSError, ValueError, OverflowError, RecursionError, struct.error) as error:
        raise ReceiptError(str(error)) from error


def _identity(pid):
    # Darwin PROC_PIDTBSDINFO. Check the size and PID before using the fields.
    proc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pidinfo
    proc.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int)
    proc.restype = ctypes.c_int
    buf = ctypes.create_string_buffer(136)
    _require(proc(pid, 3, 0, buf, len(buf)) == len(buf), "process unavailable")
    found, parent = struct.unpack_from("=II", buf, 12)
    seconds, micros = struct.unpack_from("=QQ", buf, 120)
    _require(found == pid and seconds > 0 and micros < 1_000_000, "process identity")
    return parent, seconds * 1_000_000 + micros


def _server(sock, pid, start):
    peer, = struct.unpack("=i", sock.getsockopt(0, 0x002, 4))
    cred = sock.getsockopt(0, socket.LOCAL_PEERCRED, 76)
    _require(len(cred) == 76, "credential size")
    version, uid, _ = struct.unpack_from("=IIh", cred)
    _require(version == 0 and uid == os.geteuid() and peer == pid, "server identity")
    seen = {os.getpid()}
    ancestor = os.getppid()
    while ancestor > 0 and ancestor not in seen:
        seen.add(ancestor)
        parent, birth = _identity(ancestor)
        if ancestor == peer:
            _require(birth == start, "server start")
            return
        ancestor = parent
    raise ReceiptError("server ancestry")


def _pin(st):
    return dict(dev=st.st_dev, ino=st.st_ino, uid=st.st_uid, mode=st.st_mode,
                birth=st.st_birthtime.hex())


def _stat(fd, name):
    return os.stat(name, dir_fd=fd, follow_symlinks=False)


@contextmanager
def _directory(fd, name):
    child = os.open(name, _FLAGS, dir_fd=fd)
    try:
        yield child
    finally:
        os.close(child)


def _parent(path):
    """Return the open physical parent. Only the known system alias is valid."""
    components = _TRUSTED_PARENTS.get(str(path))
    if components is not None:
        alias, target = _TMP_LINK
        link = os.lstat(alias)
        _require(stat.S_ISLNK(link.st_mode) and link.st_uid == 0
                 and os.readlink(alias) == target, "temporary alias")
    else:
        _require(path.is_absolute() and path.name == "remote-work", "unexpected parent")
        components = path.parts[1:]
    fd = os.open("/", _FLAGS)
    try:
        for part in components:
            _require(part not in ("", ".", "..") and "/" not in part, "parent component")
            child = os.open(part, _FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        st = os.fstat(fd)
        if str(path) == "/tmp":
            _require(st.st_uid == 0 and stat.S_IMODE(st.st_mode) == 0o1777, "temporary parent")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _channel(key):
    uid = os.geteuid()
    first = f"adtfr-{uid}"
    path = Path(_CHANNEL_PARENT)
    fd = _parent(path)
    try:
        with _directory(fd, first) as outer, _directory(outer, key) as inner:
            for folder in (outer, inner):
                st = os.fstat(folder)
                _require(st.st_uid == uid and stat.S_IMODE(st.st_mode) == 0o700, "channel folder")
            sock = _stat(inner, "s")
            _require(stat.S_ISSOCK(sock.st_mode) and sock.st_uid == uid, "channel socket")
    finally:
        os.close(fd)
    address = str(path / first / key / "s")
    _require(len(os.fsencode(address)) < 104, "socket path")
    return address


def _pairs(items):
    result = {}
    for key, value in items:
        _require(key not in result, "duplicate-key")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ReceiptError("invalid JSON constant")


def _peek(sock, *, final=False):
    prior = sock.gettimeout()
    try:
        sock.settimeout(0)
        try:
            byte = sock.recv(1, socket.MSG_PEEK)
        except BlockingIOError:
            return
        _require(not byte, "early-data")
        _require(final, "peer EOF")
    finally:
        sock.settimeout(prior)


def _timeout(sock, deadline):
    left = deadline - time.monotonic_ns()
    _require(left > 0, "receipt timeout")
    sock.settimeout(left / _SECOND)


def _read(sock, deadline):
    raw = bytearray()
    while b"\n" not in raw:
        _timeout(sock, deadline)
        part = sock.recv(4097 - len(raw))
        _require(part, "peer EOF")
        raw.extend(part)
        _require(len(raw.partition(b"\n")[0]) < 4096, "line too long")
    _require(raw.index(b"\n") == len(raw) - 1, "early-data")
    message = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,
                         parse_constant=_invalid_constant)
    _require(type(message) is dict, "expected object")
    return message


def _reply(message, expected, seq, sample):
    kind = message.get("kind")
    _require(kind == expected or kind == "reject"
             or (expected == "released" and kind == "refused"), "unexpected reply")
    fields = {"hello": {"challenge"}, "ack": {"seq", "hold"}, "reject": {"reason"},
              "released": {"seq", "sample"}, "refused": {"seq", "sample"}, "end-ok": {"last"}}
    _require(set(message) == fields[kind] | {"kind", "balance_ms"}, "reply keys")
    balance = message["balance_ms"]
    _require(type(balance) is int and 0 <= balance <= 10000, "balance")
    if kind == "reject":
        reason = message["reason"]
        _require(type(reason) is str and len(reason.encode()) <= 200, "rejection reason")
        raise ReceiptError(reason)
    _require(balance > 0, "empty balance")
    if kind == "hello":
        value = message["challenge"]
        _require(type(value) is str and re.fullmatch("[0-9a-f]{32}", value), "challenge")
    else:
        number = message["last" if kind == "end-ok" else "seq"]
        _require(type(number) is int and number == seq, "sequence")
        if kind == "ack":
            hold = message["hold"]
            _require(hold is None or (type(hold) is str and re.fullmatch("[a-z0-9-]{1,64}", hold)),
                     "hold")
        if kind in ("released", "refused"):
            _require(message["sample"] == sample and kind == "released", "release refused")
    return balance * 1_000_000


def _send(sock, deadline, message):
    data = (json.dumps(message, separators=(",", ":"), allow_nan=False) + "\n").encode()
    _require(len(data) <= 4096, "line too long")
    _peek(sock)
    _timeout(sock, deadline)
    sock.sendall(data)


def _exchange(kind: str, body: dict) -> dict:
    global _cap
    with _proof(), socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        _require(_session is not None and selector() == _session, "selector changed")
        key, server, birth = _session.split(".")
        address = _channel(key)
        pid = os.getpid()
        _, start = _identity(pid)
        seq = body["seq"]
        t0 = time.monotonic_ns()
        deadline = t0 + min(2 * _SECOND, _cap)
        if _caller_deadline is not None:
            deadline = min(deadline, _caller_deadline)
        balance = _cap
        try:
            _timeout(sock, deadline)
            sock.connect(address)
            _server(sock, int(server), int(birth))
            hello = _read(sock, deadline)
            balance = _reply(hello, "hello", seq, None)
            deadline = min(deadline, t0 + balance)
            common = dict(selector=_session, seq=seq, pid=pid, start=start,
                          challenge=hello["challenge"], t0=t0)
            _send(sock, deadline, {**common, "kind": kind, **body})
            reply = _read(sock, deadline)
            arrival = time.monotonic_ns()
            expected = {"create": "ack", "release": "released", "end": "end-ok"}[kind]
            balance = _reply(reply, expected, seq, body.get("sample"))
            deadline = min(deadline, arrival + balance)
            if kind == "create":
                root = _creating[seq]
                root.check()
                _require(root.site != "S2" or reply["hold"] is None, "S2 hold")
                if reply["hold"] is not None:
                    root.sample = reply["hold"]
                    _held.add(seq)
                _send(sock, deadline, {**common, "kind": "done"})
            # Require observer close before the next exchange can take its t0.
            _timeout(sock, deadline)
            _require(sock.recv(1) == b"", "early-data")
            _peek(sock, final=True)
            _require(time.monotonic_ns() < deadline, "receipt timeout")
            return reply
        finally:
            _cap = min(_cap - (time.monotonic_ns() - t0), balance)


def _end():
    _exchange("end", dict(seq=_sequence, held=sorted(_held), residue=_residue))


def _begin():
    global _session
    value = selector()
    _require(value is not None, "missing selector")
    if _session is None:
        _session = value
        atexit.register(_end)
    _require(value == _session, "selector changed")


_creating = {}


_S3_MARKERS: dict[str, tuple[str, ...]] = {
    "fixture": ("o", "fixture", "r10fixture", ".engine"),
    "real-root": ("o", "real-root", "legacy", ".engine"),
}


def _remove_contents(leaf_fd: int, protected: frozenset[str], *,
                     unlock: tuple[Pin, tuple[str, ...]] | None = None) -> bool:
    """Remove siblings of protected paths. Never enter a protected directory."""
    for name in os.listdir(leaf_fd):
        if name in protected:
            continue
        below = frozenset(path[len(name) + 1:] for path in protected if path.startswith(name + "/"))
        st = _stat(leaf_fd, name)
        if stat.S_ISDIR(st.st_mode):
            with _directory(leaf_fd, name) as child:
                pin = _pin(st)
                _require(_pin(os.fstat(child)) == pin, "changed descendant")
                # Pass the capability only along the matching S3 path. An empty
                # suffix means this directory is in the synthetic marker tree.
                branch = None
                if unlock is not None:
                    root, remaining = unlock
                    if not remaining or remaining[0] == name:
                        branch = root, remaining[1:]
                if branch is None:
                    removable = _remove_contents(child, below)
                else:
                    root, remaining = branch
                    _require(pin["dev"] == root["dev"] and pin["uid"] == root["uid"] == os.geteuid(),
                             "unexpected marker owner or device")
                    if not remaining and not below and stat.S_IMODE(st.st_mode) == 0o500:
                        _require(_final_check(leaf_fd, name, pin), "changed descendant")
                        os.fchmod(child, stat.S_IMODE(st.st_mode) | stat.S_IWUSR)
                        pin = {**pin, "mode": pin["mode"] | stat.S_IWUSR}
                        _require(_pin(os.fstat(child)) == pin, "changed descendant")
                    _require(_final_check(leaf_fd, name, pin), "changed descendant")
                    removable = _remove_contents(child, below, unlock=branch)
                if removable:
                    _require(_final_check(leaf_fd, name, pin), "changed descendant")
                    os.rmdir(name, dir_fd=leaf_fd)
        elif not below:
            os.unlink(name, dir_fd=leaf_fd)
    return not protected


def _final_check(parent_fd: int, leaf: str, pin: Pin) -> bool:
    return _pin(_stat(parent_fd, leaf)) == pin


@dataclass
class _Root:
    path: Path
    parent: int
    site: str
    test: str
    owner: _Root | None
    wall: int
    mono: int
    fd: int | None = None
    pin: Pin | None = None
    seq: int = 0
    sample: str | None = None
    protected: set[str] = field(default_factory=set)
    finished: bool = False
    marker: tuple[str, ...] | None = None

    def check(self):
        _require(_final_check(self.parent, self.path.name, self.pin), "pin-mismatch")

    def create(self, case=None):
        global _sequence
        self.check()
        _sequence += 1
        self.seq = _sequence
        _creating[self.seq] = self
        try:
            _exchange("create", dict(seq=self.seq, site=self.site, test=self.test, case=case,
                                     wall_ns=self.wall, mono_ns=self.mono, parent=str(self.path.parent),
                                     leaf=self.path.name, pin=self.pin))
        finally:
            del _creating[self.seq]

    def retain(self, reason):
        base = self.owner or self
        rel = self.path.relative_to(base.path)
        if self.owner is not None:
            base.protected.add(str(rel))
        _residue.append(dict(parent=str(base.path), rel=str(rel), reason=reason, pin=self.pin))
        if self.owner is not None:
            for ancestor in rel.parents:
                if ancestor != Path("."):
                    _residue.append(dict(parent=str(base.path), rel=str(ancestor),
                                         reason="ancestor", pin=None))

    def remove(self):
        name = self.path.name
        try:
            self.check()
            with _directory(self.parent, name) as leaf:
                _require(_pin(os.fstat(leaf)) == self.pin, "pin-mismatch")
                protected = frozenset(self.protected)
                if self.site == "S3" and self.marker is not None:
                    removed = _remove_contents(leaf, protected, unlock=(self.pin, self.marker))
                else:
                    removed = _remove_contents(leaf, protected)
                _require(removed, "protected")
            # The final check cannot exclude an empty replacement before rmdir.
            self.check()
            os.rmdir(name, dir_fd=self.parent)
        except (ReceiptError, OSError):
            reason = "protected" if self.protected else "pin-mismatch"
            try:
                if stat.S_ISLNK(_stat(self.parent, name).st_mode):
                    reason = "link"
            except FileNotFoundError:
                reason = "absent"
            except OSError:
                pass
            self.retain(reason)
            raise

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
        os.close(self.parent)

    def cleanup(self):
        if self.finished:
            return
        self.finished = True
        if self.site == "S1":
            _active.pop(self.test, None)
        with _proof():
            try:
                if self.sample is not None:
                    self.check()
                    _exchange("release", dict(seq=self.seq, sample=self.sample, pin=self.pin))
                    _held.remove(self.seq)
            finally:
                try:
                    self.remove()
                finally:
                    self.close()


def _deep_parent(owner, path):
    owner.check()
    fd = os.dup(owner.fd)
    try:
        for part in path.relative_to(owner.path).parts:
            _require(part not in (".", ".."), "deep component")
            child = os.open(part, _FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _make(site, test, parent, prefix, owner=None):
    _begin()
    with _proof():
        _require(prefix == {"S1": "obh-", "S2": "adb-", "S3": "r"}[site], "prefix")
        if site != "S3" and owner is None:
            _require(str(parent) in _TRUSTED_PARENTS, "unexpected scratch parent")
        fd = _parent(parent) if owner is None else _deep_parent(owner, parent)
    try:
        # Preserve the original creation OSError for ordinary_scratch's fallback.
        name = tempfile.mkdtemp(prefix=prefix, dir=parent)
    except BaseException:
        os.close(fd)
        raise
    root = _Root(Path(name), fd, site, test, owner, time.time_ns(), time.monotonic_ns())
    with _proof():
        try:
            _require(root.path.parent == parent and re.fullmatch(
                re.escape(prefix) + "[a-z0-9_]{8}", root.path.name), "fixture name")
            root.fd = os.open(root.path.name, _FLAGS, dir_fd=fd)
            root.pin = _pin(os.fstat(root.fd))
            _require(root.pin["uid"] == os.geteuid() and stat.S_IMODE(root.pin["mode"]) == 0o700,
                     "fixture owner or mode")
        except BaseException:
            root.retain("unpinned")
            root.close()
            raise
    return root


def temp_root(case: unittest.TestCase, *, prefix: str, dir: Path) -> Path:
    if selector() is None:
        area = tempfile.TemporaryDirectory(prefix=prefix, dir=dir)
        case.addCleanup(area.cleanup)
        return Path(area.name)
    test = case.id()
    _require(test not in _active, "duplicate active test")
    root = _make("S1", test, dir, prefix)
    case.addCleanup(root.cleanup)
    _active[test] = root
    with _proof():
        root.create()
    return root.path


@contextmanager
def _observed_context(parent, prefix, test, case):
    root = _make("S3", test, parent, prefix)
    try:
        with _proof():
            root.create(case)
            root.marker = _S3_MARKERS.get(case)
        yield str(root.path)
    finally:
        root.cleanup()


def temp_context(*, dir: Path, prefix: str, test: str, case: str | None) -> ContextManager[str]:
    if selector() is None:
        return tempfile.TemporaryDirectory(dir=dir, prefix=prefix)
    return _observed_context(dir, prefix, test, case)


class PinnedTemporaryDirectory(tempfile.TemporaryDirectory):
    """S2 only. Do not arm TemporaryDirectory's name-based finalizer."""

    def __init__(self, suffix=None, prefix=None, dir=None, ignore_cleanup_errors=False, *, delete=True):
        _require(_current is not None and dir is not None and not suffix and delete and not ignore_cleanup_errors,
                 "unexpected S2 creation")
        parent = Path(dir)
        owner = _current if parent != _current.path.parent else None
        root = _make("S2", _current.test, parent, prefix, owner)
        self.name = str(root.path)
        self._finalizer = weakref.finalize(self, root.cleanup)
        _s2[root.path] = root

    def __enter__(self):
        return self.name

    def __exit__(self, exc_type, exc, tb):
        self.cleanup()

    def cleanup(self):
        self._finalizer()


_s2 = {}


@contextmanager
def s2_patches(case: unittest.TestCase, module: types.ModuleType) -> ContextManager[None]:
    global _current
    if selector() is None:
        yield
        return
    _require(_current is None and case.id() in _active, "no unique S1")
    probe = module._socket_probe

    def checked(path):
        root = _s2.pop(path, None)
        _require(root is not None and not root.finished, "unknown scratch")
        with _proof():
            if root.owner is None:
                root.create()
            else:
                root.check()
        return probe(path)

    _current = _active[case.id()]
    try:
        with patch.object(module.tempfile, "TemporaryDirectory", PinnedTemporaryDirectory), \
                patch.object(module, "_socket_probe", checked):
            yield
    finally:
        _current = None
        _s2.clear()
