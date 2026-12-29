#!/usr/bin/env python3
"""relay-monitor: kit-side relay auto-delivery adapter (DD-v295-b2 r7).

Modes: follow, drain, session-start, session-end, status, operator.
The follower and the Stop drain use the engine API, and only operator mode reads the local INDEX.md for operator notices.
"""

from __future__ import annotations

import os as _os
import signal as _signal
import sys as _sys
import time as _time

if __name__ == "__main__" and _sys.version_info < (3, 11):
    _version = "{}.{}".format(*_sys.version_info[:2])
    _sys.stderr.write(
        f"relay-monitor: unavailable: python-too-old ({_version}) (adt.python-too-old)\n"
        "next: put Python 3.11 or newer first on PATH and run adt engine install again\n"
    )
    raise SystemExit(0 if _sys.argv[1:2] in (["session-start"], ["session-end"], ["drain"]) else 1)


# A doorbell's stop handlers go in before anything else loads (fold 2 G4): a stop while the imports run is
# remembered here and acted on by `follow`, so it still ends with one `stopped:` line and exit 0.
_EARLY_STOP: list[int] = []
if __name__ == "__main__" and _sys.argv[1:2] == ["follow"]:
    for _signum in (_signal.SIGTERM, _signal.SIGHUP, _signal.SIGINT):
        _signal.signal(_signum, lambda signum, _frame: _EARLY_STOP.append(signum))
    if _os.environ.get("ADT_TEST_HANDLERS_READY"):
        # Test-only: publish readiness after all early stop handlers are installed.
        _ready_fd = _os.open(
            _os.environ["ADT_TEST_HANDLERS_READY"], _os.O_CREAT | _os.O_EXCL | _os.O_WRONLY, 0o600
        )
        _os.close(_ready_fd)

if __name__ == "__main__" and _os.environ.get("ADT_TEST_IMPORT_DELAY"):
    _time.sleep(float(_os.environ["ADT_TEST_IMPORT_DELAY"]))  # test-only: stands in for slow imports (G4)

import argparse
import contextlib
import contextvars
import errno
import fcntl
import json
import os
import re
import select
import shlex
import signal
import subprocess
import stat
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator

_RUNNING_CODE = sys._getframe().f_code
_ADAPTERS_DIR = str(Path(__file__).resolve().parent)
_TOOLS_DIR = str(Path(_ADAPTERS_DIR).parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)
if _ADAPTERS_DIR not in sys.path:
    sys.path.insert(0, _ADAPTERS_DIR)
from relay_engine import account_layout  # noqa: E402
import doorbell_note  # noqa: E402
import window  # noqa: E402  (tools/adapters/window.py, shipped beside this file)

ROOT_BUDGET = 1.0
# fold 2 G2: measured under 12 busy-loop processes, a healthy engine's cold identity check took at most
# 0.214 s, and the worst combined case (wedged engine, hung `ps`, busy note) must stay at or under 1.6 s
IDENTITY_BUDGET = 1.0  # both engine identity calls together; status/SessionStart fit 2 s (DD A6)
STATUS_BUDGET = 1.3  # every read status and SessionStart make, engine calls included (fold F3)
SESSION_END_BUDGET = 0.8  # leave hook process startup and exit time under Codex's one-second default
SESSION_CLOSE_RESERVE = 0.15  # pending-end outcome write and hook output after the last service call
PS_BUDGET = 0.25  # one process start-time read on the status path, used only where the kernel will not say (F3, G3)
WRITE_BUDGET = 0.1  # a note write on the status path; a busy note is skipped, never waited on (G2)
IDENTITY_TTL = 60.0
INDEX_MAX_BYTES = 16 * 1024 * 1024
FOLLOWER_EXIT = doorbell_note.LOCAL_EXITS | {"version-mismatch"}
MISMATCH_LINE = ("relay: kit and engine do not match. Ask the operator to finish the upgrade "
                 "or rollback and then restart this session.")
MATCH_AGAIN_LINE = ("relay: this session's monitor stopped. Kit and engine match again. "
                    "Ask the operator to restart this session.")
INDEX_UNAVAILABLE = frozenset({"index-missing", "index-malformed", "index-unreadable", "root-stalled"})
SIGNATURE_STALLED = object()
NOTE_VERSION = 1
RING_SIZE = 64
FOLLOW_OUTPUT_DEADLINE = 2.0
DRAIN_DEADLINE = 5.0  # The hook has 8 s from process launch, not from drain().
DRAIN_EXIT_RESERVE = 1.0
POLL_INDEX = 1.0
POLL_NOTE = 2.0
BACKOFF = 5.0
LOCK_STEP = 0.01
TEST_SINK_ACCEPT = int(os.environ.get("ADT_TEST_SINK_ACCEPT") or 0)
TEST_STARTUP_DELAY = float(os.environ.get("ADT_TEST_STARTUP_DELAY") or 0)  # test-only: widen the startup gap (G1)
CLAUDE_PAYLOAD_FIELDS = (
    "prompt_id",
    "effort",
    "scratchpad_dir",
    "agent_id",
    "agent_type",
)
INDEX_HEADERS = (
    "time",
    "phase",
    "role",
    "dispatch",
    "parent",
    "from",
    "to",
    "cc",
    "status",
    "file",
)
SENTINEL = {"file": None, "position": 0}


class LockTimeout(Exception):
    pass


class TransportFailed(Exception):
    pass


valid_session_id = doorbell_note.valid_session_id


def note_dir(*, read_only=False) -> Path:
    d = doorbell_note.note_folder()
    if not read_only:
        d.mkdir(mode=0o700, exist_ok=True)
        os.chmod(d, 0o700)
    return d


def default_note() -> dict:
    return {
        "version": NOTE_VERSION,
        "host": None,
        "session": None,
        "seat": None,
        "root": None,
        "anchor": None,
        "binding_source": None,
        "binding_gen": 0,
        "leader": None,
        "window": None,
        "phase": "not-started",
        "reason": None,
        "reason_detail": None,
        "exit": None,
        "progress": {},
        "printed": {},
        "frame": None,
        "stop_rearm": None,
        "client_identity": None,
        "daemon_identity": None,
        "updated": None,
    }


def now_stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.localtime())


def bound_refusal(entry) -> bool:
    return (doorbell_note.bound(entry)
            and any(reason == entry.get("reason") for reason, _ in _DELIVERY_EXITS.values()))


def bound_mismatch(entry) -> bool:
    return doorbell_note.bound(entry) and entry.get("reason") == "version-mismatch"


def set_reason(note: dict, reason: str | None, detail: str | None = None) -> None:
    previous = note.get("exit")
    current = note.get("reason")
    if (previous and not bound_refusal(previous) and not bound_mismatch(previous)
            and current in FOLLOWER_EXIT and current != previous.get("reason")):
        note["exit"] = dict(reason=current, detail=None, at=None, instance=None, inferred=True)
    note["reason"] = reason
    note["reason_detail"] = detail


def connection_identity(record, instance):
    return dict(instance=instance, window_key=record.window_key,
                session_id=record.session_id, generation=record.generation)



def clear_exit(note: dict) -> None:
    # Only the follower that has armed clears its prior exit.
    previous = note.get("exit")
    note["exit"] = None
    if (note.get("reason") in FOLLOWER_EXIT | INDEX_UNAVAILABLE
            or (bound_refusal(previous) and note.get("reason") == previous["reason"])):
        note["reason"] = None
        note["reason_detail"] = None


def shown_exit_reason(note: dict) -> str | None:
    previous = note.get("exit")
    if not previous:
        return None
    current = note.get("reason")
    if current in FOLLOWER_EXIT and current != previous.get("reason"):
        return current
    return previous.get("reason")


class NoteStore:
    def __init__(self, session: str, *, read_only=False):
        if not valid_session_id(session):
            raise ValueError("invalid-session-id")
        self.session = session
        self.read_only = read_only
        folder = note_dir(read_only=read_only)
        self.path = folder / f"{session}.json"
        self._state_path = folder / f"{session}.state"
        self.observer = None

    @contextlib.contextmanager
    def state_lock(self, timeout: float | None = None):
        if self.observer is not None:
            self.observer("lock-attempt")
        fd = os.open(self._state_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if timeout is None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            else:
                end = time.monotonic() + timeout
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= end:
                            raise LockTimeout()
                        time.sleep(LOCK_STEP)
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def load(self) -> dict:
        return self._read()[1]

    def checked(self):
        """An unreadable note cannot authorize a hint or a replacement write."""
        try:
            return self._read()
        except OSError:
            return "unreadable", default_note()

    def _read(self):
        note = default_note()
        optional = {"identity_cache", "delivery_retry", "codex_fork_override", "u3", "last_wait", "mismatch_warned"}
        state = "absent"
        stored = doorbell_note.read_note(self.path)
        if isinstance(stored, doorbell_note.Unreadable):
            raise stored.error  # Never overwrite evidence on a failed read.
        if isinstance(stored, doorbell_note.Malformed):
            state = "unreadable"
            # An unrelated locked update may precede the first attachment.
            note["u3"] = {"state": "suppressed"}
        elif isinstance(stored, dict):
            state = "ok"
            note.update((key, value) for key, value in stored.items() if key in note or key in optional)
        note["session"] = self.session
        return state, note

    def save(self, note: dict) -> None:
        note["updated"] = now_stamp()
        self._write(note)

    def _write(self, note: dict) -> None:
        """Persist under the caller's state lock without changing note fields."""
        fd, tmp = tempfile.mkstemp(
            dir=self.path.parent, prefix=f".{self.session}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(note, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise

    def update(self, fn, timeout: float | None = None) -> dict:
        with self.state_lock(timeout):
            note = self.load()
            fn(note)
            self.save(note)
        return note

    def update_owner(self, instance, fn, *, timeout=WRITE_BUDGET):
        """Return None for a stale owner without replacing the successor's file."""
        with self.state_lock(timeout):
            note = self.load()
            if (note.get("leader") or {}).get("instance") != instance:
                return None
            fn(note)
            self.save(note)
            return note

    def mtime(self):
        try:
            return self.path.stat().st_mtime_ns
        except FileNotFoundError:
            return None


def process_start_time(pid: int, timeout: float = 5.0) -> str | None:
    """The process's start time from the kernel, `ps` only where the kernel will not say (fold 2 G3)."""
    return window.process_start(pid, timeout)


def own_identity(plugin_root: str | None, *, evidence: bool = False) -> dict:
    """This file's own code: the kit version of the tree it ships in and the first 8 hex of its sha256.

    The kit comes from the plugin manifest under `plugin_root`, else from the tree this file sits in
    (manifest, then `tools/relay_engine/version.py`), so an empty plugin root still names a kit (V-c).
    """
    import hashlib

    here = Path(__file__).resolve()
    result = {"sha": "unknown"}
    if evidence:
        # Evidence is optional. A persistent client load failure must reach
        # the normal follower-error writer after publication, even if unbound.
        try:
            schema = _session_api()._registry_and_digest()[1]
        except Exception:
            schema = None
        result.update(loaded="unverified", sha256=None, schema_digest=schema)
    # A replacement can precede publication. Only attest bytes that compile
    # to this module's running code, independently of the short display hash.
    with contextlib.suppress(OSError, SyntaxError, ValueError, OverflowError, RecursionError):
        raw = here.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        result["sha"] = digest[:8]
        if evidence and compile(raw, _RUNNING_CODE.co_filename, "exec", dont_inherit=True) == _RUNNING_CODE:
            result.update(loaded="verified", sha256=digest)
    kit = None
    for base in ([Path(plugin_root)] if plugin_root else []) + [here.parents[2]]:
        for manifest in (base / ".claude-plugin" / "plugin.json", base / ".codex-plugin" / "plugin.json"):
            with contextlib.suppress(OSError, ValueError, AttributeError):
                kit = json.loads(manifest.read_text(encoding="utf-8")).get("version") or None
            if kit:
                return {"kit": kit, **result}
        with contextlib.suppress(OSError):
            found = re.search(r'^KIT_VERSION = "([^"]+)"', (base / "tools" / "relay_engine" / "version.py").read_text(encoding="utf-8"), re.M)
            if found:
                return {"kit": found.group(1), **result}
    return {"kit": kit, **result}


def leader_record(
    plugin_root: str | None = None, start_time: str | None = None, *, start_id: str | None = None
) -> dict:
    version, rc = run_relay(None, "version", timeout=IDENTITY_BUDGET)  # a wedged engine never stalls startup (F7)
    identity = None
    if rc == 0 and isinstance(version, dict) and version.get("kit") and version.get("fingerprint"):
        identity = {"kit": version["kit"], "fp": version["fingerprint"]}
    pid = os.getpid()
    if start_id is None:
        start_id = window.process_start_id(pid)
    return {
        "pid": pid,
        "start_time": start_time or process_start_time(pid),
        **({"start_id": start_id} if start_id is not None else {}),
        "instance": str(uuid.uuid4()),
        "identity": identity,
        "plugin_root": str(Path(plugin_root).resolve() if plugin_root else Path(__file__).resolve().parents[2]),
        "doorbell": own_identity(plugin_root, evidence=True),
    }


PROC_ALIVE = doorbell_note.PROC_ALIVE
PROC_DEAD = doorbell_note.PROC_DEAD
PROC_UNKNOWN = doorbell_note.PROC_UNKNOWN


def process_probe(pid: int) -> str:
    return doorbell_note.process_probe(pid)


def process_liveness(record: dict | None, timeout: float = 5.0) -> str:
    return doorbell_note.process_liveness(record, timeout, window=window, probe_pid=process_probe,
                                          start_time=process_start_time)



WINDOW_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,200}")


def valid_window_key(key) -> bool:
    return isinstance(key, str) and WINDOW_KEY.fullmatch(key) is not None and ".." not in key


class SessionLock:
    """Lifetime exclusion interoperable with the installed 2.9.7 leader lock."""

    def __init__(self, session: str):
        self._path = note_dir() / f"{session}.leader"
        self._fd = None

    def acquire(self) -> bool:
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        return True

    def release(self):
        fd, self._fd = self._fd, None
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


class WindowLock:
    """The window's lifetime lock: the doorbell that holds it is the window's only doorbell (DD § 4.2).

    Acquisition is non-blocking only; a copy that cannot take it exits, so no second doorbell waits.
    """

    def __init__(self, window_key: str, *, home: Path | None = None, read_only=False):
        if not valid_window_key(window_key):
            raise ValueError("invalid-window-key")
        home = Path.home() if home is None else home
        folder = account_layout.windows(home)
        self._path = folder / f"{window_key}.lock"
        self._fd = None
        if read_only:
            return
        account_layout.ensure_account_folder(home)
        folder.mkdir(mode=0o700, exist_ok=True)
        directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if os.fstat(directory).st_uid != os.getuid():
                raise PermissionError("window lock directory owner")
            os.fchmod(directory, 0o700)
        finally:
            os.close(directory)

    def acquire(self) -> bool:
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    def stamp(
        self, instance: str | None, pid: int | None = None, start_time: str | None = None,
        *, start_id: str | None = None,
    ) -> bool:
        """Write the holder's stamp; False, writing nothing, once the lock is released (a stop handler can
        release it at any bytecode, so the descriptor is taken once and a closed one is not an error; G1)."""
        fd = self._fd
        if fd is None:
            return False
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            record = {"instance": instance, "pid": pid, "start_time": start_time}
            if start_id is not None:
                record["start_id"] = start_id
            os.write(fd, json.dumps(record).encode("utf-8"))
            os.fsync(fd)
        except OSError:
            return False
        return self._fd is not None

    def holder(self) -> dict | None:
        """The stamp the holder wrote, read without taking the lock (fold F2); a released lock reads None."""
        return doorbell_note.read_holder(self._path)

    def holder_instance(self) -> str | None:
        stamp = self.holder()
        return stamp["instance"] if stamp else None

    def release(self) -> None:
        """Idempotent; also called from the stop-signal handler, so the descriptor is taken first."""
        fd, self._fd = self._fd, None
        if fd is not None:
            with contextlib.suppress(OSError):
                os.ftruncate(fd, 0)
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)


_STOP_SIGNAL: list[int] = []
_STOP_RELEASE: list["WindowLock"] = []
_STOP_SESSION_LOCK: SessionLock | None = None
_STOP_WAKE: tuple[int, int] | None = None
STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)  # SIGINT stops as SIGTERM does (fold F7)


def _request_stop(signum, _frame) -> None:
    """Free the window and session locks so a successor can start during shutdown.

    The doorbell checks for a stop before claiming a new row and while writing its output.
    """
    _STOP_SIGNAL.append(signum)
    for lock in _STOP_RELEASE:
        lock.release()
    if _STOP_SESSION_LOCK is not None:
        _STOP_SESSION_LOCK.release()
    if _STOP_WAKE is not None:
        with contextlib.suppress(OSError):
            os.write(_STOP_WAKE[1], b"!")


def _test_stop_delay() -> None:
    # Test-only: keep a stopped doorbell in shutdown after its signal handler returns.
    delay = os.environ.get("ADT_TEST_STOP_DELAY")
    if delay:
        print("relay-monitor: ADT_TEST_STOP_DELAY", file=sys.stderr, flush=True)
        time.sleep(float(delay))


def _follow_wait(delay: float):
    if _STOP_SIGNAL:
        return
    if _STOP_WAKE is None:
        time.sleep(delay)
    else:
        select.select([_STOP_WAKE[0]], [], [], delay)


def record_own_exit(store, *, reason, instance, served=None, refused=None, detail=None, quiet: bool = False):
    """Keep a delivery refusal unless this owner then confirmed a version mismatch."""
    def finish(note):
        previous = note.get("exit")
        same_owner = bound_refusal(previous) and previous["instance"] == instance
        if reason == "version-mismatch":
            monitor = note["leader"].get("doorbell") or {}
            entry = dict(reason=reason, detail=detail, at=now_stamp(),
                         monitor_sha256=monitor.get("sha256"), monitor_loaded=monitor.get("loaded", "absent"),
                         **connection_identity(refused, instance))
            if same_owner:
                entry["refusal"] = previous
            note["exit"] = entry
        elif not same_owner:
            identity = served if served and reason in FOLLOWER_EXIT else {}
            note["exit"] = dict(reason=reason, detail=detail, at=now_stamp(), **identity)
        note.pop("delivery_retry", None)
        note.update(phase="unavailable", reason=note["exit"]["reason"], reason_detail=None, leader=None)

    try:
        if store.update_owner(instance, finish, timeout=2.0) is not None:
            return
    except LockTimeout:
        if not quiet:
            print(f"relay-monitor: exit not recorded: {reason} (note lock timed out)", file=sys.stderr)
        if reason == "follower-error":
            # The last-resort handler reports both errors and re-raises the original.
            raise
        return
    if not quiet:
        print(f"relay-monitor: exit not recorded: {reason} (this instance is no longer the leader)",
              file=sys.stderr)


def stop_line(fd: int, reason: str, *, end_partial: bool = False) -> None:
    """The doorbell's one exit line on its stdout (the host shows it in the conversation)."""
    prefix = "\n" if end_partial else ""
    with contextlib.suppress(OSError):
        os.write(fd, f"{prefix}relay-monitor: stopped: {reason}\n".encode("ascii"))


def session_window_key(session: str) -> str:
    """The key used when a window cannot be determined: one doorbell per session, as on 2.9.7."""
    return "sess-" + session


def follow_window(host: str, session: str, environ=None) -> window.Window | window.Unresolved | None:
    """The window of this monitor, derived from its own ancestry on Claude Code."""
    if host == "codex":
        env = os.environ if environ is None else environ
        thread = env.get("CODEX_THREAD_ID") or session
        return window.Window("codex", "cx-" + thread, None, None, thread, "thread")
    try:
        return window.window_identity({"ADT_HOST": "claude-code"}, os.getpid(), home=Path.home())
    except (OSError, ValueError):
        return window.Unresolved("identity-unreadable")


class FdSink:
    accepted_total = 0  # process-wide, for TEST_SINK_ACCEPT only

    def __init__(self, fd: int):
        self.fd = fd
        with contextlib.suppress(OSError):
            os.set_blocking(fd, False)

    def write(self, data: bytes) -> int:
        if TEST_SINK_ACCEPT:
            room = TEST_SINK_ACCEPT - FdSink.accepted_total
            if room <= 0:
                return 0
            data = data[:room]
        try:
            n = os.write(self.fd, data)
            FdSink.accepted_total += n
            return n
        except BlockingIOError:
            return 0
        except InterruptedError:
            return 0

    def wait_writable(self, timeout: float) -> bool:
        _, w, _ = select.select([], [self.fd], [], max(0.0, timeout))
        return bool(w)

    def flush(self) -> None:
        return None


class ByteSink:
    def __init__(self):
        self.buf = bytearray()

    def write(self, data: bytes) -> int:
        self.buf += data
        return len(data)

    def wait_writable(self, timeout: float) -> bool:
        return True

    def flush(self) -> None:
        return None


def resolve_session(args, payload=None) -> str | None:
    if payload is not None and "session_id" in payload:
        return payload["session_id"]
    session = getattr(args, "session", None)
    if session is not None:
        return session
    for name in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
        if name in os.environ:
            return os.environ[name]
    return None


def decide_host(args, payload, environ) -> str:
    flag = getattr(args, "host", None)
    if flag and flag != "auto":
        return flag
    if environ.get("ADT_HOST") in ("codex", "claude-code"):
        return environ["ADT_HOST"]
    payload = payload or {}
    has_claude = any(k in payload for k in CLAUDE_PAYLOAD_FIELDS)
    if "turn_id" in payload and has_claude:
        return "host-ambiguous"
    env_codex = bool(
        environ.get("PLUGIN_ROOT")
        # Codex-native: the pinned plugin route exports PLUGIN_ROOT beside the CLAUDE_*
        # aliases (discovery.rs:265-270); Claude sets no PLUGIN_ROOT (measured)
    )
    env_claude = (
        bool(environ.get("CLAUDE_PLUGIN_ROOT")) and not environ.get("PLUGIN_ROOT")
        # Claude Code exports CLAUDE_PLUGIN_ROOT to plugin hooks (measured 2026-09-14,
        # v2.0.26 SessionStart); CLAUDE_PROJECT_DIR was absent there and is not
        # consulted
    )
    pay_codex = "turn_id" in payload
    pay_claude = has_claude and "turn_id" not in payload
    votes = set()
    if env_codex or pay_codex:
        votes.add("codex")
    if env_claude or pay_claude:
        votes.add("claude-code")
    if len(votes) == 2:
        return "host-ambiguous"
    return votes.pop() if votes else "host-unknown"


MODES: dict = {}


def unescape_cell(text: str) -> str | None:
    text = text.strip()
    if text == "—":
        return None
    out, i = [], 0
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text) and text[i + 1] in ("|", "\\"):
            out.append(text[i + 1])
            i += 2
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def split_cells(line: str) -> list[str] | None:
    body = line.rstrip("\n")
    if not body.startswith("|") or not body.endswith("|"):
        return None
    body = body[1:-1]
    cells, cur, i = [], [], 0
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            cur.append(ch)
            cur.append(body[i + 1])
            i += 2
            continue
        if ch == "|":
            cells.append("".join(cur))
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    cells.append("".join(cur))
    return cells


@dataclass
class Row:
    position: int
    cells: dict
    raw: str


@dataclass
class IndexSnapshot:
    rows: list = field(default_factory=list)
    error: str | None = None
    partial_tail: bool = False
    detail: str | None = None


@dataclass(frozen=True)
class RootResult:
    kind: str
    value: object = None
    detail: str | None = None
    exc: BaseException | None = None


class RootBudget:
    def __init__(self, seconds: float = ROOT_BUDGET, cap: float | None = None):
        self._remaining = max(0.0, seconds)
        self.cap = cap

    def remaining(self) -> float:
        return self._remaining

    def spend(self, waited: float) -> None:
        self._remaining = max(0.0, self._remaining - max(0.0, waited))


_root_budget: contextvars.ContextVar[RootBudget | None] = contextvars.ContextVar(
    "relay_root_budget", default=None
)
_root_gate = threading.Lock()
_root_pending: tuple[threading.Event, list[RootResult]] | None = None


def current_budget() -> RootBudget | None:
    return _root_budget.get()


@contextlib.contextmanager
def use_budget(budget: RootBudget) -> Iterator[RootBudget]:
    token = _root_budget.set(budget)
    try:
        yield budget
    finally:
        _root_budget.reset(token)


@contextlib.contextmanager
def root_budget(seconds: float = ROOT_BUDGET, cap: float | None = None) -> Iterator[RootBudget]:
    budget = current_budget()
    if budget is None:
        with use_budget(RootBudget(seconds, cap)) as fresh:
            yield fresh
        return
    previous_cap = budget.cap
    if cap is not None:
        budget.cap = cap if previous_cap is None else min(previous_cap, cap)
    try:
        yield budget
    finally:
        budget.cap = previous_cap


def bounded_root_call(fn: Callable[[], object]) -> RootResult:
    """Wait for raw root work without retaining a note or a state lock.

    A completed event frees the single process-wide slot, even when its caller
    has already timed out. Only the caller reads a worker's immutable result.
    """
    global _root_pending
    budget = current_budget() or RootBudget()
    now = time.monotonic()
    deadline = now + budget.remaining()
    if budget.cap is not None:
        deadline = min(deadline, budget.cap)
    if deadline <= now:
        return RootResult("stalled")
    with _root_gate:
        if _root_pending is not None and not _root_pending[0].is_set():
            return RootResult("stalled")
        done = threading.Event()
        result: list[RootResult] = []

        def work():
            try:
                result.append(RootResult("ok", fn()))
            except OSError as exc:
                result.append(RootResult("failed", detail=errno.errorcode.get(exc.errno, type(exc).__name__), exc=exc))
            except BaseException as exc:
                result.append(RootResult("failed", detail=type(exc).__name__, exc=exc))
            finally:
                done.set()

        threading.Thread(target=work, daemon=True, name="relay-root-read").start()
        _root_pending = (done, result)
    started_wait = time.monotonic()
    finished = done.wait(max(0.0, deadline - started_wait))
    budget.spend(time.monotonic() - started_wait)
    if not finished:
        return RootResult("stalled")
    return result[0]


def read_index(path: Path) -> IndexSnapshot:
    def read_raw():
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return IndexSnapshot(error="index-unreadable", detail="not-regular-file")
            if info.st_size > INDEX_MAX_BYTES:
                return IndexSnapshot(error="index-unreadable", detail="too-large")
            chunks, size = [], 0
            while size <= INDEX_MAX_BYTES:
                chunk = os.read(fd, INDEX_MAX_BYTES + 1 - size)
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
            if size > INDEX_MAX_BYTES:
                return IndexSnapshot(error="index-unreadable", detail="too-large")
            try:
                # Preserve Path.read_text's universal-newline handling after the byte cap.
                text = b"".join(chunks).decode("utf-8", errors="strict")
                return text.replace("\r\n", "\n").replace("\r", "\n")
            except UnicodeDecodeError:
                return IndexSnapshot(error="index-unreadable", detail="not-utf-8")
        finally:
            os.close(fd)

    result = bounded_root_call(read_raw)
    if result.kind == "stalled":
        return IndexSnapshot(error="root-stalled", detail="stalled")
    if result.kind == "failed":
        if result.detail == "ENOENT":
            return IndexSnapshot(error="index-missing")
        return IndexSnapshot(error="index-unreadable", detail=result.detail)
    if isinstance(result.value, IndexSnapshot):
        return result.value
    text = result.value
    complete_last = text.endswith("\n")
    lines = text.split("\n")
    if complete_last:
        lines = lines[:-1]
    header_idx = next(
        (
            i
            for i, line in enumerate(lines)
            if (c := split_cells(line))
            and [x.strip() for x in c] == list(INDEX_HEADERS)
        ),
        None,
    )
    if header_idx is None:
        return IndexSnapshot(error="index-malformed")
    snap, seen, position = IndexSnapshot(), set(), 0
    data = lines[header_idx + 2 :]
    for j, line in enumerate(data):
        if not line.strip():
            continue
        if j == len(data) - 1 and not complete_last:
            snap.partial_tail = True
            break
        position += 1
        cells = split_cells(line)
        if cells is None or len(cells) != len(INDEX_HEADERS):
            snap.error = f"index-malformed-row:{position}"
            break
        decoded = {k: unescape_cell(v) for k, v in zip(INDEX_HEADERS, cells)}
        if not decoded["file"]:
            snap.error = f"index-malformed-row:{position}"
            break
        if decoded["file"] in seen:
            snap.error = f"duplicate-file-cell:{position}"
            break
        seen.add(decoded["file"])
        snap.rows.append(Row(position, decoded, line))
    return snap


def canonical(address) -> str:
    return (address or "").strip().lower()


def address_list(cell) -> list[str]:
    return [canonical(a) for a in (cell or "").split(",") if a.strip()]


def names_seat(row: Row, seat: str) -> bool:
    seat = canonical(seat)
    return seat in address_list(row.cells["to"]) or seat in address_list(
        row.cells["cc"]
    )


def is_own(row: Row, seat: str) -> bool:
    return canonical(row.cells["from"]) == canonical(seat)


def row_to_line(row: Row, root: str) -> str:
    payload = dict(row.cells)
    payload["root"] = root
    return (
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        + "\n"
    )


def locate(snapshot: IndexSnapshot, cursor: dict) -> int | None:
    if cursor.get("file") is None:
        return -1
    return next(
        (i for i, r in enumerate(snapshot.rows) if r.cells["file"] == cursor["file"]),
        None,
    )


@dataclass
class Binding:
    seat: str
    root: str
    anchor: str | None
    binding_gen: int
    source: str


def _remaining(end: float) -> float:
    return max(0.0, end - time.monotonic())






def index_signature(path: Path):
    result = bounded_root_call(path.stat)
    if result.kind == "ok":
        st = result.value
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    if result.kind == "failed" and result.detail == "ENOENT":
        return None
    return SIGNATURE_STALLED


def follow(args) -> int:
    global _STOP_SESSION_LOCK, _STOP_WAKE
    session = resolve_session(args)
    if not valid_session_id(session):
        print("relay-monitor: invalid-session-id", file=sys.stderr)
        return 2
    _STOP_SIGNAL[:] = _EARLY_STOP  # stops that arrived while the module loaded (G4)
    _STOP_RELEASE.clear()
    previous = {}
    if threading.current_thread() is threading.main_thread():
        for signum in STOP_SIGNALS:  # before the lock and the leader record (fold F7)
            previous[signum] = signal.signal(signum, _request_stop)
    session_lock = None
    try:
        session_lock = SessionLock(session)
        if not session_lock.acquire():
            return 0
        _STOP_SESSION_LOCK = session_lock
        if previous:
            _STOP_WAKE = os.pipe()
            os.set_blocking(_STOP_WAKE[1], False)
        return _follow(args, session)
    finally:
        try:
            for lock in _STOP_RELEASE:
                lock.release()
        finally:
            _STOP_RELEASE.clear()
            if session_lock is not None:
                session_lock.release()
            _STOP_SESSION_LOCK = None
            wake, _STOP_WAKE = _STOP_WAKE, None
            if wake is not None:
                for fd in wake:
                    os.close(fd)
            for signum, handler in previous.items():
                signal.signal(signum, handler)


def _stopped_at_startup(leader: "WindowLock | None") -> int:
    if leader is not None:
        leader.release()
    stop_line(sys.stdout.fileno(), "terminated")
    return 0


class _DeliveryRefused(Exception):
    def __init__(self, value):
        self.value = value
        self.reason = value.cause.get("kind")
        super().__init__(self.reason)


@dataclass
class _DeliveryPage:
    answer: dict
    first: bool
    wait_number: int
    record: object
    at_ms: int
    claimed: bool = False
    acknowledged: int = 0
    offset: int = 0
    awaiting_ack: bool = False
    overflow_emitted: bool = False
    ambiguous_ack: bool = False
    ambiguous_overflow_emitted: bool = False


class _LastWaitWriter:
    """One write budget per owner, including across changes of binding."""

    def __init__(self, store, instance, read_binding, stop_reason):
        self.store = store
        self.instance = instance
        self.read_binding = read_binding
        self.stop_reason = stop_reason
        self.last_save = None

    def __call__(self, record, at_ms):
        if self.last_save is not None and time.monotonic() - self.last_save < 2.0:
            return
        try:
            # Read the binding outside the note lock. Never wait for a busy note.
            deadline = time.monotonic() + WRITE_BUDGET
            if self.stop_reason() is not None or self.read_binding() != record:
                return
            with self.store.state_lock(timeout=0):
                note = self.store.load()
                holder = note.get("leader")
                if (not isinstance(holder, dict) or holder.get("instance") != self.instance
                        or note.get("window") != record.window_key
                        or self.stop_reason() is not None or time.monotonic() >= deadline):
                    return
                note["last_wait"] = dict(instance=self.instance, window_key=record.window_key,
                                         session_id=record.session_id, generation=record.generation,
                                         at_ms=at_ms)
                self.store.save(note)
                self.last_save = time.monotonic()
        except (LockTimeout, OSError, ValueError):
            # Do not retry a missed stamp or consume the next slot.
            return


class _ApiDoorbell:
    """This instance owns both the service beat and the output turn."""

    def __init__(self, client, instance_id, emit, *, now=time.monotonic, can_deliver=lambda: True,
                 on_wait=lambda: None, record=None, on_complete=None):
        from delivery_interface import DOORBELL_POLL_INTERVAL_S

        self.client, self.instance_id, self.emit = client, instance_id, emit
        self.now, self.interval = now, DOORBELL_POLL_INTERVAL_S
        self.can_deliver = can_deliver
        self.on_wait = on_wait
        self.record = record
        self.on_complete = on_complete
        self.first = True
        self.after_handle = None
        self.backlog = False
        self.last_wait = None
        self.wait_number = 0
        self.ambiguous_ack_after = None
        self.overflow_announced = False
        self.pages: deque[_DeliveryPage] = deque()
        self.attempted: set[str] = set()

    def _call(self, operation, args, *, timeout=5.0, skip=()):
        value = self.client.call(operation, args, deadline=self.now() + timeout)
        if isinstance(value, _session_api().ApiErrorValue):
            if value.cause.get("kind") in skip:
                return None
            raise _DeliveryRefused(value)
        return value

    def report(self, state, reason=None):
        args = {"state": state, "instance_id": self.instance_id}
        if reason is not None:
            args["reason"] = reason
        return self._call("session.doorbell-state", args)

    def arm(self):
        self.report("armed", "backlog" if self.backlog else None)

    def _check_current(self):
        if not self.can_deliver():
            raise _DoorbellStopped()

    def _wait(self, timeout):
        self._check_current()
        args = {"instance_id": self.instance_id, "limit": "20",
                "timeout_ms": str(int(timeout * 1000))}
        if self.after_handle is not None:
            args["after_handle"] = self.after_handle
        self.last_wait = self.now()
        # Leave time to receive a reply after the server's full long poll.
        answer = self._call("delivery.wait", args, timeout=max(5.0, timeout + 1.0))
        # The first-wait callback may block on output. Capture the reply first.
        page = _DeliveryPage(answer, self.first, self.wait_number + 1, self.record,
                             time.time_ns() // 1_000_000)
        self.on_wait()
        return page

    def _read_page(self, timeout):
        page = self._wait(timeout)
        if page.first:
            self.first = False
            self.after_handle = page.answer["newest_handle"]
        self.wait_number = page.wait_number
        self.pages.append(page)

    def _acknowledge(self, args, page):
        answer = self._call("delivery.acknowledge", args, skip=("not_a_recipient",))
        if (page.claimed and isinstance(answer, dict)
                and answer.get("outcome") in ("first", "reoffer", "repeat")):
            page.acknowledged += 1

    def _ring_row(self, row, page):
        from delivery_lines import arrival_line

        self._check_current()
        args = {"relay_id": row["relay_id"], "holder_id": self.instance_id}
        if page.awaiting_ack:
            try:
                self._acknowledge(args, page)
            except _DeliveryRefused as error:
                if error.reason != "claim_not_held":
                    raise
                if page.first and self.after_handle is not None:
                    # The first-read bound excludes this row from later offers.
                    # Remember it until the other rows on this page are tried.
                    page.ambiguous_ack = True
                    return True
                return False
            else:
                return True
        self._check_current()
        claim = self._call("delivery.claim", {**args, "holder_kind": "doorbell"},
                           skip=("claim_held",))
        if claim is None:
            return True
        page.claimed = isinstance(claim, dict) and claim.get("claimed") == "true"
        self.emit(arrival_line(row))
        page.awaiting_ack = True
        self._acknowledge(args, page)
        return True

    def _reconcile_ambiguous_ack(self, page):
        from delivery_lines import overflow_line

        if self.ambiguous_ack_after is None or page.wait_number <= self.ambiguous_ack_after:
            return
        held = page.answer["held"]
        if held is None:
            return
        if int(held) > 0:
            if not self.overflow_announced:
                self.emit(overflow_line(int(held)))
                self.overflow_announced = True
                page.ambiguous_overflow_emitted = True
            if page.ambiguous_overflow_emitted:
                self._check_current()
                self.report("armed", "backlog")
                self.backlog = True
        self.ambiguous_ack_after = None

    def ring(self):
        from delivery_lines import overflow_line

        if not self.pages:
            self.attempted.clear()
            self._read_page(0 if self.first else self.interval)

        while self.pages:
            page = self.pages[0]
            if self.backlog and page.answer["held"] == "0":
                self._check_current()
                self.report("armed")
                self.backlog = False
            self._reconcile_ambiguous_ack(page)
            rows = page.answer["rows"]
            while page.offset < len(rows):
                row = rows[page.offset]
                relay_id = row["relay_id"]
                if relay_id not in self.attempted:
                    if self.now() - self.last_wait >= self.interval:
                        self._read_page(0)
                    if not self._ring_row(row, page):
                        # Keep the fixed first-read bound; the next wait
                        # determines whether to offer this or any other row.
                        self.pages.clear()
                        return
                    self.attempted.add(relay_id)
                page.offset += 1
                page.awaiting_ack = False
                page.claimed = False
            if page.ambiguous_ack:
                # A buffered heartbeat may still count this page's unrung rows.
                self.ambiguous_ack_after = self.wait_number
                page.ambiguous_ack = False
            more = int(page.answer["more"])
            if more > 0:
                if not page.overflow_emitted:
                    self.emit(overflow_line(more))
                    page.overflow_emitted = True
                    self.overflow_announced = True
                if page.first:
                    self._check_current()
                    self.report("armed", "backlog")
                    self.backlog = True
            self.pages.popleft()
            # Skipped, duplicate and ambiguous rows can reach the pop too.
            if self.on_complete is not None and page.acknowledged == len(rows):
                self.on_complete(page.record, page.at_ms)


class _DoorbellStopped(Exception):
    """A local stop reached the same output turn before its write finished."""


_DELIVERY_EXITS = {
    "session_replaced": ("replaced", "relay: replaced by another window"),
    "key_replaced": ("replaced", "relay: seat key was replaced"),
    "session_not_current": ("session-not-current", "relay: session not current. Follow the reconnect section of your role instructions."),
    "seat_stood_down": ("stood-down", "relay: seat stood down"),
    "team_closed": ("stood-down", "relay: your team was closed"),
}


def _announce_armed(store, sink, record, instance, stop_reason, *, home):
    """Reserve once, then try one complete U3 per writable turn before the first page."""
    import store_lock
    import window_record

    identity = dict(window_key=record.window_key, session_id=record.session_id,
                    generation=record.generation)
    reservation = dict(identity, instance=instance, state="reserved")

    def owner(note):
        return (note.get("leader") or {}).get("instance") == instance

    def reserve(note):
        previous = note.get("u3")
        if previous is not None:
            if not isinstance(previous, dict) or previous == {"state": "suppressed"}:
                return
            if all(previous.get(key) == value for key, value in identity.items()):
                return
        note["u3"] = reservation

    def mark_printed(note):
        if note.get("u3") == reservation:
            note["u3"]["state"] = "printed"

    def usable_pipe():
        return (stat.S_ISFIFO(os.fstat(sink.fd).st_mode)
                and fcntl.fcntl(sink.fd, fcntl.F_GETFL) & os.O_NONBLOCK)

    try:
        saved = store.update_owner(instance, reserve)
        # Only this invocation installed the reservation. A restart cannot retry it.
        if saved is None or saved.get("u3") is not reservation:
            return
        address = record.seat_address
        frame = f"relay-monitor: armed for {address}\n".encode("utf-8")
        if not address.isprintable() or len(frame) >= select.PIPE_BUF or not usable_pipe():
            return

        while stop_reason() is None:
            if not sink.wait_writable(WRITE_BUDGET):
                if window_record.read(record.window_key, home=home) != record:
                    return
                continue
            # Neither the note lock nor WINDOWS spans a pipe wait. Do not call
            # connected_record here: it can itself take the note lock.
            if stop_reason() is not None:
                return
            with store_lock.held(store_lock.WINDOWS, home=home, deadline=None):
                if window_record.read(record.window_key, home=home) != record:
                    return
                if _STOP_SIGNAL or not usable_pipe():
                    return
                count = sink.write(frame)
            if count:
                if count == len(frame):
                    store.update_owner(instance, mark_printed)
                return
            # A zero-byte attempt is safe to retry only for the original owner.
            with store.state_lock(timeout=WRITE_BUDGET):
                note = store.load()
                if not owner(note) or note.get("u3") != reservation:
                    return
    except (LockTimeout, store_lock.StoreLockBusy, OSError, ValueError):
        # U3 is optional. Keep any saved reservation and still serve the page.
        return


def _utc_stamp():
    from datetime import datetime, timezone

    return datetime.fromtimestamp(time.time(), timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _connection_fields(client):
    identity = getattr(client, "connect_identity", None)
    return {name: getattr(identity, name, None)
            for name in ("store_id", "runtime_instance_id", "build_id", "schema_digest")}


def _serve_api_doorbell(
    record, instance_id, emit, stop_reason, *, home, pause, on_refused, read_record=None,
    on_armed=None, on_retry=None, on_disarmed=None, on_first_wait=None, on_complete=None, on_served=None,
    on_mismatch=None,
):
    import pending_ends
    from adapters.connect import delivery_session_matches

    api = _session_api()
    worker = None
    refused = None
    initial = record
    current_record = read_record if read_record is not None else lambda: initial

    def current():
        return stop_reason() is None and current_record() == record

    def emit_current(line):
        if not current():
            raise _DoorbellStopped()
        emit(line)

    retry_reason = None
    disarm_pending = False

    def disarm():
        nonlocal disarm_pending
        disarm_pending = on_disarmed is not None and not on_disarmed()

    def update_retry(reason):
        nonlocal retry_reason
        if on_retry is not None and reason != retry_reason and on_retry(reason):
            retry_reason = reason

    def retry(reason):
        disarm()
        update_retry(reason)

    def on_wait():
        # Only an answered wait confirms local readiness. Retry if the note was busy.
        if (on_armed is not None or on_first_wait is not None) and current():
            if on_armed is not None:
                on_armed(arm)
            if loop.first and on_first_wait is not None:
                on_first_wait(record)
        update_retry(None)

    def new_loop():
        return _ApiDoorbell(None, instance_id, emit_current, can_deliver=current, on_wait=on_wait,
                            record=record, on_complete=on_complete)

    loop = new_loop()
    last_mismatch = None
    try:
        while stop_reason() is None:
            candidate = current_record()
            if refused is not None:
                # Missing and unreadable records give no evidence of a new connection.
                if candidate is None or candidate == record:
                    pause()
                    continue
                refused = None
            if candidate != record:
                last_mismatch = None
            if candidate != record or disarm_pending:
                disarm()
            if disarm_pending or candidate is None:
                pause()
                continue
            if candidate != record:
                record = candidate
                loop = new_loop()
            client = None
            mismatch = False
            # Only the open below can extend a run. Any other result, even
            # the same refusal from a later service call, breaks the run.
            previous, last_mismatch = last_mismatch, None
            opening = False
            try:
                key = api.read_key_file(record.key_path)
                ready, digest = api.read_ready_record(record.ready_path)
                opening = True
                client = api.ApiClient.open(ready, deadline=time.monotonic() + 5.0)
                opening = False
                loop.client = client
                resumed = loop._call("session.resume", {
                    "key_id": key.key_id, "key_secret": key.key_secret,
                    "session_id": record.session_id,
                })
                if current():
                    try:
                        matches = delivery_session_matches(record, resumed)
                    except KeyError:
                        matches = False
                    if not matches:
                        mismatch = True
                        return _DELIVERY_EXITS["session_not_current"]
                    loop.arm()
                    if on_armed is not None:
                        arm = dict(armed_at=_utc_stamp(), window=record.window_key,
                                   session=record.session_id, seat=record.seat_address,
                                   generation=record.generation, ready_sha256=digest,
                                   **_connection_fields(client))
                    if on_served is not None:
                        on_served(record)
                    if worker is None:
                        worker = pending_ends.ReplayWorker(client_factory=api.ApiClient.open, home=home, clock=time)
                        worker.start()
                    while current():
                        loop.ring()
            except _DeliveryRefused as error:
                if error.reason in _DELIVERY_EXITS and current_record() in (None, record):
                    # Claim the single off attempt before the call. Window loss
                    # during that call must not send a second report in finally.
                    refused = _DELIVERY_EXITS[error.reason]
                    with contextlib.suppress(_DeliveryRefused, api.EndpointUnavailable, api.LocalRefusal):
                        loop.report("off", refused[0])
                elif current():
                    reason = error.reason
                    retry(reason if isinstance(reason, str) and reason else error.value.code)
            except api.EndpointUnavailable as error:
                if current():
                    retry(error.outcome)
            except api.LocalRefusal as error:
                if current():
                    if opening and error.kind == "ready_file_mismatch":
                        last_mismatch = (record.session_id, record.generation, record.ready_path, digest)
                        if last_mismatch == previous and stop_reason() is None:
                            if on_mismatch is not None:
                                on_mismatch(record)
                            return "version-mismatch", MISMATCH_LINE
                    retry(error.kind)
            except _DoorbellStopped:
                pass
            finally:
                if client is not None:
                    if not mismatch and refused is None and stop_reason() == "window-gone":
                        with contextlib.suppress(_DeliveryRefused, api.EndpointUnavailable, api.LocalRefusal):
                            loop.report("off", "window-gone")
                    client.close()
            if refused is not None:
                if worker is not None:
                    worker.cancel()
                    worker = None
                retry_reason = None
                # Retry a busy note without contacting the engine.
                while not on_refused(record, *refused):
                    if stop_reason() is not None:
                        break
                    pause()
            if stop_reason() is None:
                pause()
        reason = stop_reason()
        return reason, "relay: window gone" if reason == "window-gone" else None
    finally:
        if worker is not None:
            worker.cancel()


def _write_mismatch(sink, line: str, *, partial: bool) -> int:
    frame = (("\n" if partial else "") + line + "\n").encode("utf-8")
    end = time.monotonic() + 1.0
    offset = 0
    try:
        while offset < len(frame):
            if time.monotonic() >= end:
                raise TimeoutError
            written = sink.write(frame[offset:])
            if not written:
                sink.wait_writable(min(0.1, _remaining(end)))
            offset += written
        sink.flush()
    except OSError:
        print("relay-monitor: version mismatch (line not shown)", file=sys.stderr)
        return 1
    return 0


def reader_closed(fd: int) -> bool:
    """Only the platform's pipe event proves closure. A full pipe is inconclusive."""
    if sys.platform == "darwin":
        proof = select.POLLHUP
    elif sys.platform == "linux":
        proof = select.POLLERR
    else:
        return False
    try:
        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
            return False
        probe = select.poll()
        probe.register(fd, select.POLLOUT)
        return any(key == fd and mask & proof and not mask & select.POLLNVAL
                   for key, mask in probe.poll(0))
    except (OSError, ValueError, OverflowError):
        return False


def _follow(args, session: str) -> int:
    host = decide_host(args, None, os.environ)
    if _STOP_SIGNAL:
        return _stopped_at_startup(None)
    win = follow_window(host, session)
    store = NoteStore(session)
    if isinstance(win, window.Unresolved):
        def unresolved(note):
            if not bound_refusal(note.get("exit")) and not bound_mismatch(note.get("exit")):
                note["exit"] = None
            note.update(phase="unavailable", window=None, leader=None)
            set_reason(note, "window-identity-unreadable", win.reason)
        store.update(unresolved)
        return 0
    window_key = win.key if isinstance(win, window.Window) else session_window_key(session)
    leader = WindowLock(window_key)
    if _STOP_SIGNAL:
        return _stopped_at_startup(None)
    if not leader.acquire():
        return 0  # another doorbell holds this window: an extra tier copy or a re-arm exits silently
    _STOP_RELEASE[:] = [leader]
    if os.environ.get("ADT_TEST_STARTUP_LOCK_READY"):
        # Test-only: this child acquired the lock and installed its stop-release handoff.
        ready_fd = os.open(
            os.environ["ADT_TEST_STARTUP_LOCK_READY"], os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
        )
        os.close(ready_fd)
    if TEST_STARTUP_DELAY:
        time.sleep(TEST_STARTUP_DELAY)
    pid = os.getpid()
    started = process_start_time(pid)
    start_id = window.process_start_id(pid)
    if _STOP_SIGNAL or not leader.stamp(None, pid, started, start_id=start_id):  # status reads `starting` (F2)
        return _stopped_at_startup(leader)  # a stop before or during the stamp (fold 2 G1)
    me = leader_record(getattr(args, "plugin_root", None), started, start_id=start_id)
    if _STOP_SIGNAL or not leader.stamp(me["instance"], me["pid"], me["start_time"], start_id=me.get("start_id")):
        return _stopped_at_startup(leader)  # stopped before any leader record was written
    home = Path.home()

    def read_binding():
        if not isinstance(win, window.Window):
            return None
        # Follow identifies the window by thread, not the host session
        # identifier that adt connect recorded for that window.
        return resolve_binding(window_key, host, home=home)

    def needs_identity(note):
        return note.get("u3") == {"state": "suppressed"}

    def bind_suppression(note, record):
        # Only the owner may turn the pending marker into a session entry.
        if (record is not None and needs_identity(note)
                and (note.get("leader") or {}).get("instance") == me["instance"]):
            note["u3"] = dict(state="suppressed", window_key=window_key, session_id=record.session_id,
                              generation=record.generation, instance=me["instance"])

    def start_owner(note):
        note.pop("standbys", None)
        note.pop("delivery_retry", None)
        if note.get("reason") == "window-identity-unreadable":
            set_reason(note, None)
        note.update(leader=me, window=window_key, phase="waiting-for-binding",
                    frame=None, stop_rearm=None)
        if host in ("claude-code", "codex"):
            note["host"] = host
        if needs_identity(note):
            bind_suppression(note, read_binding())

    # A stop can release the window after the stamp. Check inside the note
    # lock so a predecessor cannot overwrite a successor's publication.
    with store.state_lock():
        note = store.load()
        publish = leader.holder_instance() == me["instance"] and not _STOP_SIGNAL
        if publish:
            start_owner(note)
            pending_suppression = needs_identity(note)
            store.save(note)
    if not publish:
        return _stopped_at_startup(leader)
    watch = (
        window.ExitWatch(win.pid, win.start_id if os.path.isdir("/proc/self") else win.proc_start_utc)
        if isinstance(win, window.Window) and win.host == "claude-code" and win.pid is not None
        else None
    )  # window liveness without a process per poll (fold F6)

    def connected_record():
        nonlocal pending_suppression
        record = read_binding()
        if pending_suppression and record is not None:
            def bind_pending(note):
                bind_suppression(note, record)
            store.update_owner(me["instance"], bind_pending, timeout=None)
            pending_suppression = False
        return record

    def stop_reason():
        if _STOP_SIGNAL:
            return "terminated"
        if watch is not None and watch.gone():
            return "window-gone"
        if host == "codex" and reader_closed(output_fd):
            return "reader-closed"
        return None

    def pause():
        end = time.monotonic() + BACKOFF
        while stop_reason() is None and (remaining := end - time.monotonic()) > 0:
            _follow_wait(min(0.1, remaining))

    output_fd = sys.stdout.fileno()
    sink = FdSink(output_fd)
    partial_write = False
    published_armed = False

    def emit(line):
        nonlocal partial_write
        frame = (line + "\n").encode("utf-8")
        offset = 0
        # A blocked host gets no beat from a different thread. The service
        # derives not-heard while this turn waits for the output to finish.
        while offset < len(frame):
            if stop_reason() is not None:
                raise _DoorbellStopped()
            written = sink.write(frame[offset:])
            if not written:
                sink.wait_writable(0.1)
            offset += written
            partial_write = 0 < offset < len(frame)
        sink.flush()

    def write_exit(line):
        # One attempt, even if a full pipe cannot take the frame.
        prefix = "\n" if partial_write else ""
        with contextlib.suppress(OSError):
            fd = sys.stdout.fileno()
            if stat.S_ISFIFO(os.fstat(fd).st_mode) and os.get_blocking(fd):
                return
            os.write(fd, f"{prefix}{line}\n".encode("utf-8"))

    def publish_refusal(record, reason, line):
        nonlocal published_armed

        def set_refusal(note):
            note["leader"].update(doorbell_armed=False, arm=None)
            note.pop("delivery_retry", None)
            note["exit"] = dict(reason=reason, detail=None, at=now_stamp(),
                                **connection_identity(record, me["instance"]))
        try:
            saved = store.update_owner(me["instance"], set_refusal)
        except LockTimeout:
            return False
        published_armed = False
        if saved is not None:
            write_exit(line)
        return True

    served = refused = None

    def remember_mismatch(record):
        nonlocal refused
        refused = record

    def remember_service(record):
        nonlocal served
        served = connection_identity(record, me["instance"])

    try:
        reason, exit_line = stop_reason(), None
        if reason is None:
            def delivery_retry(retry):
                def set_retry(note):
                    if retry is None:
                        note.pop("delivery_retry", None)
                    else:
                        note["delivery_retry"] = retry
                try:
                    store.update_owner(me["instance"], set_retry)
                except LockTimeout:
                    return False
                return True

            def publish_armed(armed, arm=None):
                nonlocal published_armed
                if published_armed == armed:
                    return True
                def set_arm(note):
                    note["leader"].update(doorbell_armed=armed, arm=arm)
                    if armed:
                        clear_exit(note)
                try:
                    store.update_owner(me["instance"], set_arm)
                except LockTimeout:
                    return False
                published_armed = armed
                return True

            def first_wait(record):
                _announce_armed(store, sink, record, me["instance"], stop_reason, home=home)

            reason, exit_line = _serve_api_doorbell(
                connected_record(), me["instance"], emit, stop_reason, home=home, pause=pause,
                read_record=connected_record, on_armed=lambda arm: publish_armed(True, arm),
                on_retry=delivery_retry, on_disarmed=lambda: publish_armed(False),
                on_first_wait=first_wait, on_refused=publish_refusal, on_served=remember_service,
                on_mismatch=remember_mismatch,
                on_complete=_LastWaitWriter(store, me["instance"], read_binding, stop_reason))
        if reason == "terminated":
            _test_stop_delay()
        if reason == "window-gone" and isinstance(win, window.Window):
            _finish_window_session(win.key, "claude-code", end=time.monotonic() + STATUS_BUDGET)
        if reason == "reader-closed":
            # Even stderr can block while this follower holds both locks.
            record_own_exit(store, reason="transport-failed", instance=me["instance"], served=served,
                            detail="output reader closed", quiet=True)
            return 1
        record_own_exit(store, reason=reason, instance=me["instance"], served=served, refused=refused)
        if reason == "version-mismatch":
            # Keep the window through the last byte. The finally releases it.
            return _write_mismatch(sink, exit_line, partial=partial_write)
        leader.release()
        if reason in ("terminated", "window-gone"):
            stop_line(sys.stdout.fileno(), reason.replace("-", " "), end_partial=partial_write)
        elif exit_line is not None:
            write_exit(exit_line)
        return 0
    except (TransportFailed, BrokenPipeError) as exc:
        record_own_exit(store, reason="transport-failed", instance=me["instance"], served=served,
                        detail=str(exc))
        print(f"relay-monitor: transport failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        try:
            record_own_exit(store, reason="follower-error", instance=me["instance"], served=served,
                            detail=type(exc).__name__)
        except Exception as failure:
            print(f"relay-monitor: follower error: {type(exc).__name__} (not recorded: {type(failure).__name__})",
                  file=sys.stderr)
        else:
            print(f"relay-monitor: follower error: {type(exc).__name__}", file=sys.stderr)
        raise
    finally:
        leader.release()
        if watch is not None:
            watch.close()

MODES["follow"] = follow


def read_payload() -> dict:
    try:
        return json.load(sys.stdin) or {}
    except (ValueError, OSError, RecursionError):
        return {}


def emit_json(doc: dict) -> int:
    try:
        sys.stdout.write(json.dumps(doc))
        sys.stdout.flush()
    except OSError:
        return 1
    return 0


def _stop_output(sink, lines, end):
    doc = {"decision": "block", "reason": "\n".join(lines)} if lines else {}
    data = json.dumps(doc, ensure_ascii=False).encode("utf-8")
    offset = 0
    while offset < len(data):
        remaining = _remaining(end)
        if remaining <= 0:
            return False
        written = sink.write(data[offset:])
        if not written:
            sink.wait_writable(remaining)
        offset += written
    sink.flush()
    return True


def _window_has_doorbell(key, end):
    with root_budget(cap=min(end, time.monotonic() + 0.1)):
        observed = bounded_root_call(lambda: WindowLock(key).holder())
    if observed.kind != "ok":
        return None
    stamp = observed.value
    if stamp is None:
        return False
    if stamp.get("pid") is None:
        return None
    liveness = process_liveness(stamp, min(0.1, _remaining(end)))
    if liveness == PROC_UNKNOWN:
        return None
    return liveness == PROC_ALIVE


def _warning_state(note):
    state = note.get("mismatch_warned")
    if not isinstance(state, dict) or type(state.get("seq")) is not int or not isinstance(state.get("digests"), list):
        return {}
    return state


def _mismatch_exit(note):
    previous = note.get("exit")
    return previous if isinstance(previous, dict) and previous.get("reason") == "version-mismatch" else None


def _warning_allowed(read, note, record, end):
    if read == "unreadable":
        return False
    return not _mismatch_exit(note) or _window_has_doorbell(record.window_key, end) is False


def _warn_mismatch(store, record, digest, inactive, end, read, note):
    """A pending digest covers a partial write, including a failed final save."""
    sink = FdSink(sys.stdout.fileno())

    def write(show):
        return _stop_output(sink, [MISMATCH_LINE] if show else [], end)

    if not _warning_allowed(read, note, record, end):
        return write(False)
    binding = [record.session_id, record.generation]
    started = False
    try:
        store = NoteStore(store.session)
        with store.state_lock(timeout=min(WRITE_BUDGET, _remaining(end))):
            read, note = store.checked()
            allowed = _warning_allowed(read, note, record, end)
            state = _warning_state(note)
            same = state.get("binding") == binding
            warned = state["digests"] if same else []
            pending = same and state.get("pending") == digest
            if not allowed or digest in warned or (pending and not inactive):
                started = True
                return write(False)
            state = dict(binding=binding, digests=warned, pending=digest, seq=state.get("seq", 0) + 1)
            note["mismatch_warned"] = state
            store.save(note)
            started = True
            if not write(True):
                return False
            state.update(digests=[*warned, digest], pending=None, seq=state["seq"] + 1)
            with contextlib.suppress(OSError):
                store.save(note)
            return True
    except (LockTimeout, OSError):
        if started:
            return False
        # The last ownership check allowed this write. Without durable state
        # only an explicitly inactive Stop hook can block this turn.
        return write(inactive)


def _clear_warning(store, record, previous, end):
    binding = [record.session_id, record.generation]
    if previous.get("binding") != binding or not (previous.get("digests") or previous.get("pending")):
        return
    with contextlib.suppress(LockTimeout, OSError), store.state_lock(timeout=min(WRITE_BUDGET, _remaining(end))):
        read, note = store.checked()
        state = _warning_state(note)
        if read == "ok" and state.get("binding") == binding and state.get("seq") == previous["seq"]:
            state.update(digests=[], pending=None, seq=state["seq"] + 1)
            store.save(note)


def _matches_exit(entry, record):
    return (bound_mismatch(entry) and entry["window_key"] == record.window_key
            and entry["session_id"] == record.session_id and entry["generation"] == record.generation)


def _hook_record(key, session, end):
    if not _remaining(end):
        return None
    with root_budget(cap=min(end, time.monotonic() + WRITE_BUDGET)):
        result = bounded_root_call(lambda: resolve_binding(key, "codex", home=Path.home(), session=session))
    return result.value if result.kind == "ok" else None


def _emit_stop(store, record, lines, end, prior):
    """Keep the relay document independent of a busy lock or a change of owner."""
    sink = FdSink(sys.stdout.fileno())
    started = False
    try:
        with store.state_lock(timeout=min(WRITE_BUDGET, _remaining(end))):
            _, note = store.checked()
            current = _mismatch_exit(note)
            if (_matches_exit(current, record) and current["instance"] == prior["instance"]
                    and not current.get("notice_shown")
                    and _window_has_doorbell(record.window_key, end) is False
                    and _hook_record(record.window_key, record.host_session_id, end) == record):
                started = True
                if not _stop_output(sink, [*lines, MATCH_AGAIN_LINE], end):
                    return False
                current["notice_shown"] = True
                with contextlib.suppress(OSError):
                    store.save(note)
                return True
    except (LockTimeout, OSError):
        if started:
            return False
    return _stop_output(sink, lines, end)


def drain(args) -> int:
    end = time.monotonic() + min(DRAIN_DEADLINE, float(getattr(args, "deadline", DRAIN_DEADLINE)))
    call_end = end - DRAIN_EXIT_RESERVE
    payload = read_payload()
    if (decide_host(args, payload, os.environ) != "codex"
            or os.environ.get("ADT_CODEX_FORK") == "0"):
        return emit_json({})
    session = resolve_session(args, payload)
    if not valid_session_id(session) or _remaining(end) <= 0:
        return emit_json({})
    win = follow_window("codex", session)
    window_key = win.key
    home = Path.home()
    api = _session_api()
    client = None
    output_started = False
    record = None
    inactive = payload.get("stop_hook_active") is False
    opened = False
    store = None
    read, before = "unreadable", {}

    def emit(lines):
        nonlocal output_started
        output_started = True  # never append another JSON object after output starts
        prior = _mismatch_exit(before)
        if (opened and inactive and _matches_exit(prior, record) and not prior.get("notice_shown")):
            return _emit_stop(store, record, lines, end, prior)
        return _stop_output(FdSink(sys.stdout.fileno()), lines, end)

    try:
        with root_budget(cap=min(call_end, time.monotonic() + ROOT_BUDGET)):
            target = bounded_root_call(lambda: resolve_binding(window_key, "codex", home=home, session=session))
            if target.kind != "ok" or target.value is None:
                return emit_json({})
            record = target.value
            def select_endpoint():
                check = _check_schema(record, call_end)
                key = api.read_key_file(record.key_path) if check.state == "match" else None
                return check, key
            selected = bounded_root_call(select_endpoint)
        if selected.kind != "ok":
            return emit_json({})
        check, key = selected.value
        if valid_session_id(win.thread_id):
            store = NoteStore(win.thread_id, read_only=True)
            read, before = store.checked()
        if check.state == "mismatch" and store is not None:
            output_started = True
            return int(not _warn_mismatch(store, record, check.sha256, inactive, end, read, before))
        if check.state != "match":
            return emit_json({})
        from adapters.connect import acknowledge_delivery, delivery_session_matches

        ready = check.ready
        credentials = {"session_id": record.session_id, "key_id": key.key_id, "key_secret": key.key_secret}

        def ack_deadline():
            now = time.monotonic()
            if now >= call_end:
                raise api.EndpointUnavailable("not_performed")
            return min(now + 5.0, call_end)

        def reconnect(bound):
            nonlocal client
            client.close()
            client = api.ApiClient.open(ready, deadline=bound)
            resumed = client.call("session.resume", credentials, deadline=bound)
            if isinstance(resumed, api.ApiErrorValue) or not delivery_session_matches(record, resumed):
                raise api.EndpointUnavailable("unknown")
            return client

        deadline = ack_deadline()
        client = api.ApiClient.open(ready, deadline=deadline)
        opened = True
        if store is not None:
            _clear_warning(store, record, _warning_state(before), end)
        resumed = client.call("session.resume", credentials, deadline=deadline)
        if isinstance(resumed, api.ApiErrorValue):
            if resumed.cause.get("kind") == "runtime_not_ready":
                return int(not emit([]))
            return emit_json({})
        if not delivery_session_matches(record, resumed):
            return emit_json({})
        holder = uuid.uuid4().hex
        page = client.call("delivery.list", {"claim": "true", "holder_kind": "drain", "holder_id": holder},
                           deadline=deadline)
        if isinstance(page, api.ApiErrorValue):
            if page.cause.get("kind") == "runtime_not_ready":
                return int(not emit([]))
            return emit_json({})
        from delivery_lines import arrival_line
        from pending_ends import drain_share

        rows = page["rows"]
        if not emit([arrival_line(row) for row in rows]):
            return 1
        for row in rows:
            if _remaining(call_end) <= 0:
                break
            # The one Stop document is fully written before any claimed row is acknowledged.
            acknowledge_delivery(client, {"relay_id": row["relay_id"], "holder_id": holder},
                                 deadline=ack_deadline, reconnect=reconnect, clock=time)
        share = min(2.0, _remaining(call_end))
        if share > 0:
            drain_share(ready_path=ready.path, home=home, share_s=share, clock=time,
                        open_record=lambda *, deadline: api.ApiClient.open(ready, deadline=deadline))
        return 0
    except api.EndpointUnavailable:
        if not output_started and record is not None:
            try:
                return int(not emit([]))
            except OSError:
                return 1
        return 0 if output_started else emit_json({})
    except api.LocalRefusal:
        return 0 if output_started else emit_json({})
    except OSError:
        return 1 if output_started else emit_json({})
    finally:
        if client is not None:
            client.close()


MODES["drain"] = drain


def relay_program(plugin_root: str | None) -> Path:
    """The `relay` program run_relay starts: the plugin root's when one is given, else this tree's."""
    return (
        Path(plugin_root) / "tools" / "relay"
        if plugin_root
        else Path(__file__).resolve().parent.parent / "relay"
    )


def run_relay(plugin_root: str | None, *argv, timeout=10.0):
    relay = relay_program(plugin_root)
    try:
        proc = subprocess.run(
            [sys.executable, str(relay), *argv],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        # erratum 2: a call that runs out of time is no answer; the monitor cannot tell a hung engine from a slow
        # machine, so it reports only what it saw
        return {"code": "E-NO-ANSWER", "detail": f"no answer within {timeout:.1f}s"}, 124
    except (OSError, subprocess.SubprocessError) as exc:
        return {"code": "E-EXEC", "detail": str(exc)}, 1
    text = proc.stdout.strip() or proc.stderr.strip()
    try:
        return json.loads(text), proc.returncode
    except ValueError:
        return {"raw": proc.stderr.strip() or text}, proc.returncode


def check_identity(plugin_root: str | None, root: str | None, budget: float = IDENTITY_BUDGET):
    end = time.monotonic() + budget  # one deadline across both engine calls (DD A6, item 8)
    client, rc = run_relay(plugin_root, "version", timeout=max(0.05, end - time.monotonic()))
    if isinstance(client, dict) and client.get("code") == "E-NO-ANSWER":
        return "no-answer", {"kit": None, "fp": None}, None
    client = client if isinstance(client, dict) else {}
    client_id = (
        {"kit": client.get("kit"), "fp": client.get("fingerprint")}
        if rc == 0
        else {"kit": None, "fp": None}
    )
    if not root:
        return "hand-root", client_id, None
    engine = bounded_root_call(lambda: os.path.isdir(os.path.join(root, ".engine")))
    if engine.kind != "ok":
        return "unchecked", client_id, None
    if not engine.value:
        return "hand-root", client_id, None
    if end - time.monotonic() <= 0.05:
        return "no-answer", client_id, None
    status_doc, rc = run_relay(plugin_root, "status", "--root", root, timeout=end - time.monotonic())
    status_doc = status_doc if isinstance(status_doc, dict) else {}
    if rc != 0:
        raw = status_doc.get("raw") or ""
        lines = raw.splitlines() if isinstance(raw, str) else []
        code = status_doc.get("code") or (lines[0] if lines else "")
        reason = (
            code[2:].lower()
            if isinstance(code, str) and re.fullmatch(r"E-[A-Z0-9-]+", code)
            else "unknown"
        )
        return reason, client_id, status_doc
    daemon_doc = status_doc.get("daemon")
    ident = daemon_doc.get("identity") if isinstance(daemon_doc, dict) else None
    ident = ident if isinstance(ident, dict) else {}
    daemon = {"kit": ident.get("kit"), "fp": ident.get("fp")}
    if not all(
        isinstance(value, str) and value
        for identity in (client_id, daemon)
        for value in identity.values()
    ):
        return "unknown", client_id, daemon
    return ("ok" if daemon == client_id else "version-mismatch"), client_id, daemon


def readiness(store: NoteStore, _between=None, *, ps_timeout: float = 5.0):
    """The doorbell's state, read without taking any lock (fold F2, F3).

    The window lock is never taken here: a probe holding it, even briefly, makes a doorbell that starts in
    that moment exit as a second copy.  The holder is read from the stamp it wrote into the lock file (its
    instance, pid and start time; a release empties it), and the note is read whole without the state lock
    because every write replaces it atomically.
    """
    key = store.load().get("window")
    stamp = WindowLock(
        key if valid_window_key(key) else session_window_key(store.session),
        read_only=store.read_only,
    ).holder()
    if _between is not None:
        _between()
    note = store.load()
    return _state_at_stamp(note, stamp, ps_timeout), note


def _state_at_stamp(note, stamp, ps_timeout):
    leader = note.get("leader") or {}
    held = doorbell_note.live_holder(stamp, leader, process_liveness, ps_timeout)
    if not held:
        return (
            "unavailable" if note.get("leader") is None and (
                note.get("exit") or note.get("reason") == "window-identity-unreadable"
            ) else "not-started"
        )
    leader = note.get("leader")
    if not stamp["instance"] or not leader or leader.get("instance") != stamp["instance"]:
        return "starting"
    if leader.get("doorbell_armed") is True:
        return "armed"
    if note.get("phase") == "unavailable":
        return "unavailable"
    return "waiting-for-binding"


def printable_text(text: str) -> str:
    """Render untrusted diagnostic text without terminal or line controls."""
    return "".join(char if 32 <= ord(char) <= 126 else ascii(char)[1:-1] for char in text)


NOT_CONNECTED = "not connected — ask for your seat name and key"


def status_window_record(store, note, host, *, read_only=False):
    session = store.session
    if host == "codex":
        key = "cx-" + session
    elif host == "claude-code":
        key = note.get("window")
        if not valid_window_key(key) or key.startswith("sess-"):
            if read_only:
                return None  # no window discovery or owner writes without a recorded key
            resolved = follow_window(host, session)
            if not isinstance(resolved, window.Window):
                return None
            key = resolved.key
    elif host in (None, "host-unknown"):
        # A standalone status command may have no hook environment or prior note.
        return resolve_binding("cx-" + session, "codex", home=Path.home(), session=session)
    else:
        return None
    return resolve_binding(key, host, home=Path.home(), session=session)


@dataclass(frozen=True)
class _SchemaCheck:
    state: str = "uncertain"
    ready: object = None
    sha256: str | None = None
    unavailable: bool = False
    saw_foreign: bool = False


def _check_schema(record, end):
    """Use the caller's bounded slot. Never open a socket or reread a matching file."""
    if record is None or not _remaining(end):
        return _SchemaCheck()
    api = _session_api()
    foreign = False
    try:
        own = api._registry_and_digest()[1]
        if not own or not _remaining(end):
            return _SchemaCheck()
        ready, digest = api.read_ready_record(record.ready_path)
        foreign = ready.schema_digest != own
        if not _remaining(end):
            return _SchemaCheck(saw_foreign=foreign)
        if not foreign:
            return _SchemaCheck("match", ready, digest)
        if _remaining(end) <= 0.1:
            return _SchemaCheck(saw_foreign=True)
        time.sleep(0.1)
        if not _remaining(end):
            return _SchemaCheck(saw_foreign=True)
        again, second = api.read_ready_record(record.ready_path)
        if _remaining(end) and second == digest and again.schema_digest != own:
            return _SchemaCheck("mismatch", ready, digest, saw_foreign=True)
    except api.EndpointUnavailable:
        return _SchemaCheck(unavailable=True, saw_foreign=foreign)
    except (OSError, api.LocalRefusal):
        pass
    return _SchemaCheck(saw_foreign=foreign)


def watched_service_identity(record, end):
    api = _session_api()
    check = _check_schema(record, end)
    if check.state == "mismatch":
        return check.state, {"answer": "mismatch"}
    if check.unavailable or not _remaining(end):
        return "uncertain", {"answer": "no-answer"}
    if check.state != "match":
        return check.state, {"answer": "unchecked"}
    try:
        with contextlib.closing(api.ApiClient.open(check.ready, deadline=end)) as client:
            return check.state, dict(answer="ok", **_connection_fields(client))
    except api.EndpointUnavailable:
        return check.state, {"answer": "no-answer"}
    except api.LocalRefusal:
        return check.state, {"answer": "unchecked"}


def _observe_engine(record, end):
    if record is None:
        return "uncertain", {"answer": "unchecked"}
    engine_end = min(end, time.monotonic() + IDENTITY_BUDGET)
    with root_budget(cap=engine_end):
        result = bounded_root_call(lambda: watched_service_identity(record, engine_end))
    if result.kind == "ok":
        return result.value
    return "uncertain", {"answer": "no-answer" if result.kind == "stalled" else "unchecked"}


def status_line(store: NoteStore, plugin_root: str | None, *, end: float | None = None,
                host: str | None = None, observation=None) -> str:
    """One status line within `end` (default STATUS_BUDGET from now): reads that run out print `-` (fold F3)."""
    end = time.monotonic() + STATUS_BUDGET if end is None else end
    state, note = readiness(store, ps_timeout=min(PS_BUDGET, _remaining(end)))
    ident, client_id, daemon = "unchecked", {}, None
    if host == "host-unknown" or host is None:
        host = note.get("host")
    with root_budget(cap=end):
        record_read = bounded_root_call(lambda: status_window_record(store, note, host))
    record = record_read.value if record_read.kind == "ok" else None
    connected = record is not None
    if connected:
        schema, engine = _observe_engine(record, end)
        answer = engine["answer"]
        if observation is not None:
            observation.update(record=record, schema=schema, answered=answer == "ok")
        ident = "v3" if answer == "ok" else answer
    elif note.get("root"):
        # Upgrade-only diagnostics for a legacy Stop note, never a doorbell binding.
        cache, now = note.get("identity_cache") or {}, time.time()
        if (
            cache.get("root") == note["root"]
            and cache.get("plugin_root") == plugin_root
            and cache.get("ident") != "no-answer"
            and 0 <= now - float(cache.get("at") or 0) < IDENTITY_TTL
        ):
            ident, client_id, daemon = cache.get("ident"), cache.get("client") or {}, cache.get("daemon")
        else:
            budget = min(IDENTITY_BUDGET, _remaining(end))
            ident, client_id, daemon = (
                check_identity(plugin_root, note.get("root"), budget) if budget > 0.05 else ("no-answer", {}, None)
            )
            # keyed by root and plugin root; no-answer and unchecked are not reused (erratum 2, PR 78 F1)
            cache = None if ident in ("no-answer", "unchecked") else {
                "root": note["root"], "plugin_root": plugin_root, "at": now, "ident": ident,
                "client": client_id, "daemon": daemon,
            }
        if not store.read_only:
            with contextlib.suppress(LockTimeout):
                store.update(
                    lambda n: n.update(
                        {"client_identity": client_id, "daemon_identity": daemon, "identity_cache": cache}
                    ),
                    timeout=min(WRITE_BUDGET, _remaining(end)),
                )
    reason = shown_exit_reason(note) if state == "unavailable" and note.get("leader") is None and note.get("exit") else note.get("reason")
    suffix = f": {reason}" if state == "unavailable" and reason else ""
    binding = "window" if connected else "none"
    legacy_cursor = (note["progress"].get(note.get("root") or "") or {}).get("file")
    cur = "-" if connected else legacy_cursor or "-"

    def fp(d):
        return (
            f"{d.get('kit')}@{(d.get('fp') or '')[:8]}" if d and d.get("kit") else "-"
        )

    daemon_txt = {
        "v3": "v3",
        "hand-root": "hand-root",
        "daemon-down": "down",
        "unchecked": "-",
        "no-answer": "-",
    }.get(ident, fp(daemon))
    own = (note.get("leader") or {}).get("doorbell") or {}
    doorbell_txt = f"{own.get('kit') or '-'}@{own.get('sha') or '-'}" if own else "-"
    import pending_ends
    try:
        pending, malformed = pending_ends._scan(home=Path.home(), deadline=end)
    except TimeoutError:
        pending_cells = " pending-ends=- credential-failed=-"
        malformed = []
    else:
        pending_cells = f" pending-ends={len(pending)} credential-failed={sum(pe.credential_failed for pe in pending)}"
    pending_lines = ["pending-end unreadable: " + json.dumps(str(path), ensure_ascii=False) for path in malformed]
    line = (
        f"relay-monitor: {state}{suffix} "
        f"seat={record.seat_address if connected else '-'} "
        f"root=- cursor={cur} "
        f"binding={binding} window={note.get('window') or '-'} doorbell={doorbell_txt} client={fp(client_id)} "
        f"daemon={daemon_txt} "
        f"schema={(own.get('schema_digest') or '-')[:8]} generation={record.generation if connected else '-'} "
        f"{'engine=' + ident + ' ' if ident in ('no-answer', 'mismatch') else ''}"
        f"updated={note.get('updated') or '-'}{pending_cells}"
        f"{' delivery-retry=' + printable_text(note['delivery_retry']) if note.get('delivery_retry') else ''}"
        f"{' identity=mismatch' if ident == 'version-mismatch' else ''}"
    )
    raw = (daemon or {}).get("raw") or ""
    remedy = next(
        (text for text in raw.splitlines() if text.startswith("remedy:")), None
    )
    if ident == "version-mismatch" and not remedy:
        remedy = "remedy: align the relay client and daemon installs before filing; delivery remains available"
    if ident == "no-answer" and not remedy:
        if connected:
            remedy = ("remedy: the engine check did not answer within 1.0 s; "
                      "run adt engine status to see the service's state")
        else:
            command = shlex.join([sys.executable, str(relay_program(plugin_root)), "status", "--root", note["root"]])
            remedy = (
                f"remedy: the engine check did not answer within {IDENTITY_BUDGET:.1f} s; run {command}"
                " to see the daemon's state"
            )
    diagnostics = [printable_text(text) for text in (line, *pending_lines, remedy) if text]
    if not connected:
        diagnostics.append(NOT_CONNECTED)
    return "\n".join(diagnostics)


def _plugin_digest(root: Path) -> str | None:
    """A30 hashes text paths in code-point order, including the final LF."""
    import hashlib

    files = {}
    try:
        if not stat.S_ISDIR(root.lstat().st_mode):
            return None
        pending = [root / "hooks", root / "tools"]
        while pending:
            directory = pending.pop()
            if not stat.S_ISDIR(directory.lstat().st_mode):
                return None
            for path in directory.iterdir():
                relative = path.relative_to(root).as_posix()
                relative.encode("utf-8")
                if "\n" in relative:
                    return None
                mode = path.lstat().st_mode
                if stat.S_ISDIR(mode):
                    if path.name != "__pycache__":
                        pending.append(path)
                elif stat.S_ISREG(mode):
                    if path.name != "__pycache__" and not path.name.endswith(".pyc"):
                        files[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
                else:
                    return None
    except (OSError, ValueError):
        return None
    rows = "".join(f"{files[name]} {name}\n" for name in sorted(files))
    return hashlib.sha256(rows.encode("utf-8")).hexdigest()


def _plugin_status(root):
    path = Path(root)
    if not path.is_absolute():
        return None
    for folder in (".claude-plugin", ".codex-plugin"):
        manifest = path / folder / "plugin.json"
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        name = data.get("name") if isinstance(data, dict) else None
        if isinstance(name, str) and name:
            return dict(name=name, tree_sha256=_plugin_digest(path))
    return None


def _status_document(store, host, end):
    # All monitor evidence comes from this single note, even during a handoff.
    snapshot = bounded_root_call(store.checked)
    read, note = snapshot.value if snapshot.kind == "ok" else ("unreadable", default_note())
    key = note.get("window")
    stamp = None
    if valid_window_key(key):
        held = bounded_root_call(lambda: WindowLock(key, read_only=True).holder())
        if held.kind == "ok":
            stamp = held.value
    state = _state_at_stamp(note, stamp, min(PS_BUDGET, _remaining(end)))
    current = bounded_root_call(lambda: status_window_record(store, note, host, read_only=True))
    record = current.value if current.kind == "ok" else None
    leader = note.get("leader") or {}
    alive = process_liveness(leader, min(PS_BUDGET, _remaining(end))) if leader else PROC_DEAD
    if read == "unreadable":
        alive = PROC_UNKNOWN
    previous = shown_exit_reason(note) if not leader or alive == PROC_DEAD else None
    reason = previous if previous and state == "unavailable" else note.get("reason")
    own = leader.get("doorbell") or {}
    monitor = {k: own.get(k) for k in ("kit", "sha256", "schema_digest")}
    monitor["loaded"] = own.get("loaded", "absent")
    _, engine = _observe_engine(record, end)
    plugin = None
    if leader.get("plugin_root"):
        observed = bounded_root_call(lambda: _plugin_status(leader["plugin_root"]))
        if observed.kind == "ok":
            plugin = observed.value
    warning = _warning_state(note)
    if record is not None and warning.get("binding") != [record.session_id, record.generation]:
        warning = {}  # display only. A new binding cannot clear the old sequence.
    generation = record.generation if record else None
    display = dict(doorbell=f"{own.get('kit') or '-'}@{own.get('sha') or '-'}" if own else "-",
                   schema=(own.get("schema_digest") or "-")[:8], generation=generation)
    return dict(
        format="adt-monitor-status-v1", checked_at=_utc_stamp(), host=host, host_session=store.session,
        window=record.window_key if record else None, session=record.session_id if record else None,
        seat=record.seat_address if record else None, generation=generation,
        state=state, reason=reason, exit=previous,
        leader=dict(instance=leader.get("instance"), pid=leader.get("pid"),
                    start_id=leader.get("start_id"), alive=alive),
        monitor=monitor, arm=leader.get("arm") if leader.get("doorbell_armed") else None,
        status_engine=engine,
        drain_warning="version-mismatch" if warning.get("digests") or warning.get("pending") else None,
        plugin=plugin or dict(name=None, tree_sha256=None), hook_config="not-proven", display=display,
    )


def status(args) -> int:
    end = time.monotonic() + STATUS_BUDGET
    with root_budget(cap=end):
        session = resolve_session(args)
        if not valid_session_id(session):
            print("relay-monitor: invalid-session-id", file=sys.stderr)
            return 2
        store = NoteStore(session, read_only=True)
        if getattr(args, "json", False):
            return emit_json(_status_document(store, decide_host(args, None, os.environ), end))
        print(status_line(store, args.plugin_root, end=end, host=decide_host(args, None, os.environ)))
        return 0


FALLBACK_OVERRIDE_TEXT = (
    "relay-monitor: fallback: pointer (ADT_CODEX_FORK=0);"
    " relays reach this seat by the operator's pointer bl"
    "ock."
)


def _session_api():
    # Keep the API client lazy on unconnected paths.
    from relay_engine import api_client
    return api_client


def resolve_binding(window_key, host, *, home, session=None):
    record = _read_matching_window(window_key, host, home=home, session=session)
    return record if record is not None and record.connected else None


def _read_matching_window(window_key, host, *, home, session=None):
    import window_record

    try:
        record = window_record.read(window_key, home=home)
    except ValueError:
        return None
    if record is None or record.host != host or (
        session is not None and record.host_session_id != session
    ):
        return None
    return record


def _send_window_end(record, pending, *, end, drop=False):
    def deadline():
        now = time.monotonic()
        return min(now + 5, end) if now < end else None

    if deadline() is None:
        return "kept"
    api = _session_api()
    try:
        key = api.read_key_file(record.key_path)
    except api.LocalRefusal:
        return "credential-failed"
    credentials = {"key_id": key.key_id, "key_secret": key.key_secret, "session_id": record.session_id}
    try:
        ready = api.read_ready_file(record.ready_path)
        bound = deadline()
        if bound is None:
            return "kept"
        with contextlib.closing(api.ApiClient.open(ready, deadline=bound)) as client:
            calls = [("session.resume", credentials)]
            if drop:
                calls.append(("session.doorbell-state", {
                    "state": "off", "reason": "new-conversation", "instance_id": pending.operation_key,
                }))
            calls.append(("session.end", {**credentials, "operation_key": pending.operation_key}))
            for op, args in calls:
                bound = deadline()
                if bound is None:
                    return "kept"
                result = client.call(op, args, deadline=bound)
                if isinstance(result, api.ApiErrorValue):
                    if op == "session.doorbell-state":
                        # A report is not an end and proves neither outcome.
                        continue
                    kind = result.cause.get("kind")
                    if kind in ("session_not_current", "seat_stood_down"):
                        return "deleted"
                    return "credential-failed" if kind in ("key_rejected", "key_replaced") else "kept"
    except (api.LocalRefusal, api.EndpointUnavailable):
        return "kept"
    return "deleted"


def _finish_window_session(window_key, host, *, end, session=None, refuse_session=None, drop=False) -> bool:
    from dataclasses import replace

    import pending_ends
    import store_lock
    import window_record

    home = Path.home()
    record = _read_matching_window(window_key, host, home=home, session=session)
    if record is None or not record.connected or record.host_session_id == refuse_session:
        return False
    stamp = int(time.time() * 1000)
    service_end = end - SESSION_CLOSE_RESERVE
    pending = pending_ends.PendingEnd(
        host=record.host, host_session_id=record.host_session_id, project_id=record.project_id,
        session_id=record.session_id, generation=record.generation, key_path=record.key_path,
        created_ms=stamp, last_attempt_ms=None, credential_failed=False, next_eligible_ms=0,
        operation_key=uuid.uuid4().hex, ready_path=record.ready_path,
    )
    try:
        with store_lock.held(store_lock.WINDOWS, home=home, deadline=service_end):
            if window_record.read(window_key, home=home) != record:
                return False
            with store_lock.held(store_lock.PENDING_ENDS, home=home, deadline=service_end):
                claimed = pending_ends.get_or_create(pending, home=home)
                if claimed is None or not window_record.mark_not_connected_if(record, home=home):
                    return False
    except (store_lock.StoreLockBusy, OSError, ValueError):
        # If marking failed after publication, an independent sender owns the durable key.
        return False

    if time.monotonic() >= service_end or claimed.next_eligible_ms > stamp:
        return True
    stamped = replace(claimed, last_attempt_ms=stamp)
    try:
        with store_lock.held(store_lock.PENDING_ENDS, home=home, deadline=service_end):
            if not pending_ends.replace_if(claimed, stamped, home=home):
                return True
        outcome = _send_window_end(record, stamped, end=service_end, drop=drop)
        if outcome != "kept":
            new = None if outcome == "deleted" else replace(
                stamped, credential_failed=True, next_eligible_ms=stamp + 3600000)
            with store_lock.held(store_lock.PENDING_ENDS, home=home, deadline=service_end):
                pending_ends.replace_if(stamped, new, home=home)
    except (store_lock.StoreLockBusy, OSError, ValueError, ImportError):
        # Never unwind a completed claim or discard a stamped key after transport uncertainty.
        pass
    return True


def session_end(args) -> int:
    end = time.monotonic() + SESSION_END_BUDGET
    payload = read_payload()
    session = resolve_session(args, payload)
    if valid_session_id(session) and decide_host(args, payload, os.environ) == "codex":
        _finish_window_session("cx-" + session, "codex", end=end, session=session)
    # A Claude SessionEnd can mean clear, resume or a later parent exit.
    # The actual Claude parent-liveness exit is the only window-gone path.
    return 0


def _session_recovery(session, source, observation, end):
    win = follow_window("codex", session)
    if not valid_session_id(win.thread_id):
        return None
    record = _hook_record(win.key, session, end)
    if record is None:
        return None
    _, note = NoteStore(win.thread_id, read_only=True).checked()
    entry = _mismatch_exit(note)
    if not entry or _window_has_doorbell(win.key, end) is not False or not _remaining(end):
        return None
    observed = observation.get("record")
    if observed == record:
        schema, answered = observation["schema"], observation["answered"]
    elif observed is not None and observed.window_key == win.key:
        return None  # This window changed after the ordinary status observation.
    else:
        schema, engine = _observe_engine(record, end)
        answered = engine["answer"] == "ok"
    if _hook_record(win.key, session, end) != record:
        return None
    if schema == "mismatch":
        return MISMATCH_LINE
    if (source in ("clear", "compact", "fork") and schema == "match" and answered
            and _matches_exit(entry, record)):
        return MATCH_AGAIN_LINE
    return None


def session_start(args) -> int:
    end = time.monotonic() + STATUS_BUDGET
    with root_budget(cap=end):
        payload = read_payload()
        session = resolve_session(args, payload)
        if not valid_session_id(session):
            reason = "no-session-identity" if session is None else "invalid-session-id"
            return emit_json(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "SessionStart",
                        "additionalContext": f"relay-monitor: {reason}",
                    }
                }
            )
        store = NoteStore(session)
        host = decide_host(args, payload, os.environ)
        plugin_root = (
            args.plugin_root
            or os.environ.get("CLAUDE_PLUGIN_ROOT")
            or os.environ.get("PLUGIN_ROOT")
            or str(Path(__file__).resolve().parents[2])
        )
        source = payload.get("source")
        dropped = False
        if host == "claude-code" and source in ("clear", "fork", "resume"):
            resolved = bounded_root_call(lambda: follow_window(host, session))
            if resolved.kind == "ok" and isinstance(resolved.value, window.Window):
                dropped = _finish_window_session(resolved.value.key, host, end=end, refuse_session=session, drop=True)
        observation = {}
        lines = [status_line(store, plugin_root, end=end, host=host, observation=observation)]
        if dropped and NOT_CONNECTED not in lines[0].splitlines():
            lines.append(NOT_CONNECTED)

        def note_update(fn):  # a busy note is not waited on (fold F3, G2)
            with contextlib.suppress(LockTimeout):
                store.update(fn, timeout=min(WRITE_BUDGET, _remaining(end)))

        if host in ("host-ambiguous", "host-unknown"):
            note_update(lambda n: set_reason(n, host))
        elif host == "codex":
            override = (
                os.environ.get("ADT_CODEX_FORK") == "0"
            )  # the only stock signal the kit honours (erratum-1 A)
            note_update(lambda n: n.update({"host": "codex", "codex_fork_override": override}))
            if source == "resume":
                record = _read_matching_window("cx-" + session, host, home=Path.home(), session=session)
                if record is not None and not record.connected:
                    lines.append("not connected — run adt connect --key " + shlex.quote(record.key_path))
                    lines.append("If `monitor` is absent from your advertised tool surface, run `adt connect` "
                                 "with `--without-monitor-tool`.")
            if override:
                lines.append(FALLBACK_OVERRIDE_TEXT)
            else:
                notice = _session_recovery(session, source, observation, end)
                if notice:
                    lines.append(notice)
        else:
            note_update(lambda n: n.update({"host": "claude-code"}))
        return emit_json(
            {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": "\n".join(lines),
                }
            }
        )


MODES["session-start"] = session_start
MODES["session-end"] = session_end
MODES["status"] = status


def notify(title: str, text: str, notifier: str = "osascript") -> None:
    text = text.encode("utf-8")[:200].decode("utf-8", "ignore")
    if notifier == "none":
        return
    argv = (
        ["terminal-notifier", "-title", title, "-message", text]
        if notifier == "terminal-notifier"
        else [
            "osascript",
            "-e",
            "on run argv",
            "-e",
            "display notification (item 2 of argv) with title (item 1 of argv)",
            "-e",
            "end run",
            title,
            text,
        ]
    )
    subprocess.run(argv, check=True, timeout=10, capture_output=True)


def operator_scan(roots, *, notifier: str, since: str | None = None) -> int:
    store, fired = NoteStore("operator"), 0
    for root in roots:
        with root_budget():
            snap = read_index(Path(root) / "INDEX.md")
        if snap.error in INDEX_UNAVAILABLE:
            continue
        cursor = store.load()["progress"].get(root)
        if cursor is None:
            if since:
                cursor = next(
                    (
                        {"file": r.cells["file"], "position": r.position}
                        for r in snap.rows
                        if r.cells["file"] == since
                    ),
                    None,
                )
            if cursor is None:
                cursor = (
                    {
                        "file": snap.rows[-1].cells["file"],
                        "position": snap.rows[-1].position,
                    }
                    if snap.rows
                    else dict(SENTINEL)
                )
            store.update(lambda n: n["progress"].__setitem__(root, cursor))
        start = locate(snap, cursor)
        if start is None:
            store.update(lambda n: set_reason(n, f"cursor-not-found:{root}"))
            continue
        for row_ in snap.rows[start + 1 :]:
            if names_seat(row_, "operator"):
                line = row_to_line(row_, root)
                sys.stdout.write(line)
                sys.stdout.flush()
                try:
                    notify(
                        f"relay: {row_.cells['from']} -> operator "
                        f"({row_.cells['phase']})",
                        line.strip(),
                        notifier,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    reason = f"notify-failed: {exc}"
                    store.update(lambda n: set_reason(n, reason))
                fired += 1
            store.update(
                lambda n: n["progress"].__setitem__(
                    root, {"file": row_.cells["file"], "position": row_.position}
                )
            )
    return fired


def operator(args) -> int:
    roots, last = (args.root or [os.getcwd()]), None
    while True:
        sig = tuple(index_signature(Path(r) / "INDEX.md") for r in roots)
        if sig != last:
            operator_scan(roots, notifier=args.notifier, since=args.since)
            last = sig
        time.sleep(POLL_INDEX)


MODES["operator"] = operator


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="relay-monitor")
    sub = parser.add_subparsers(dest="mode", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--host", default="auto")
    common.add_argument("--session")
    common.add_argument("--plugin-root")
    p = sub.add_parser("follow", parents=[common])
    p.add_argument("--anchor")
    p = sub.add_parser("drain", parents=[common])
    p.add_argument("--deadline", type=float, default=DRAIN_DEADLINE)
    sub.add_parser("session-start", parents=[common])
    sub.add_parser("session-end", parents=[common])
    sub.add_parser("status", parents=[common]).add_argument("--json", action="store_true")
    p = sub.add_parser("operator", parents=[common])
    p.add_argument("--root", action="append", default=[])
    p.add_argument("--since")
    p.add_argument(
        "--notifier",
        choices=("osascript", "terminal-notifier", "none"),
        default="osascript",
    )
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    handler = MODES[args.mode]
    try:
        return handler(args)
    except Exception:
        # Hooks consume untrusted payloads and must not interrupt their host.
        # Other modes retain their ordinary error reporting.
        if args.mode in ("drain", "session-start", "session-end"):
            return 0
        raise


if __name__ == "__main__":
    raise SystemExit(main())
