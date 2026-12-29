"""Read the local doorbell note without turning damage into a fresh session."""

from __future__ import annotations

from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import re
import stat
import sys
import time


@dataclass(frozen=True)
class Missing:
    """The initial open found no note."""


@dataclass(frozen=True)
class Malformed:
    """The note is not a UTF-8 JSON object with unambiguous keys."""


@dataclass(frozen=True)
class Unreadable:
    """The note could not be opened or read."""

    error: OSError


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate note key")
    return result


def _invalid_constant(value: str):
    raise ValueError("invalid JSON constant")


def _read_bytes(path: Path) -> bytes | Missing | Unreadable:
    """Only ENOENT at open proves absence. Never follow a link or wait on a pipe."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        return Missing() if exc.errno == errno.ENOENT else Unreadable(exc)

    try:
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return Unreadable(OSError(errno.EINVAL, "not a regular note"))
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read()
        finally:
            os.close(fd)
    except OSError as exc:
        return Unreadable(exc)
    return data


def read_note(path: Path) -> dict | Missing | Malformed | Unreadable:
    data = _read_bytes(path)
    if not isinstance(data, bytes):
        return data
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object,
                           parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        return Malformed()
    return value if isinstance(value, dict) else Malformed()


def read_stamp(path: Path) -> dict | Missing | Malformed | Unreadable:
    """Only an absent file or a zero-byte stamp permits recovery without a PID."""
    data = _read_bytes(path)
    if not isinstance(data, bytes):
        return data
    if not data:
        return Missing()
    try:
        text = data.decode("utf-8").strip()
        stamp = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    except json.JSONDecodeError:
        # Old followers wrote the instance alone. Never reinterpret a torn object.
        if not text or text.startswith("{"):
            return Malformed()
        return {"instance": text}
    except (ValueError, RecursionError):
        return Malformed()
    if not isinstance(stamp, dict) or "instance" not in stamp:
        return Malformed()
    return stamp


def valid_session_id(session) -> bool:
    return (
        isinstance(session, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", session) is not None
        and ".." not in session
    )


def note_folder() -> Path:
    return Path(os.environ.get("TMPDIR") or "/tmp") / "adt-relay-monitor"


def read_holder(path: Path) -> dict | None:
    """Observe the lock stamp without acquiring or creating a lock."""
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    if not text:
        return None
    try:
        stamp = json.loads(text)
    except (ValueError, RecursionError):
        return {"instance": text, "pid": None, "start_time": None}
    if not isinstance(stamp, dict) or "instance" not in stamp or not isinstance(stamp.get("instance"), (str, type(None))):
        return None
    return stamp  # instance None: taken, leader record not yet made


PROC_ALIVE, PROC_DEAD, PROC_UNKNOWN = "alive", "dead", "unknown"


def process_probe(pid: int) -> str:
    try:
        os.kill(pid, 0)
    except OverflowError:
        return PROC_DEAD
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return PROC_DEAD
        if exc.errno == errno.EPERM:
            return PROC_ALIVE
        return PROC_UNKNOWN
    return PROC_ALIVE


def process_liveness(record: dict | None, timeout: float, *, window, probe_pid, start_time) -> str:
    if not isinstance(record, dict):
        return PROC_DEAD
    pid = record.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return PROC_DEAD
    probe = probe_pid(pid)
    if probe == PROC_DEAD:
        return PROC_DEAD
    recorded_id = record.get("start_id")
    if isinstance(recorded_id, str) and recorded_id:
        observed_id = window.process_start_id(pid)
        if observed_id is not None:
            return PROC_DEAD if recorded_id != observed_id else probe
        linux_id = re.fullmatch(r"linux:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}:([0-9]+)", recorded_id)
        if linux_id:
            ticks = window.linux_partial_start_ticks(pid)
            if ticks is not None and str(ticks) != linux_id[1]:
                return PROC_DEAD
        elif sys.platform == "darwin" and re.fullmatch(r"darwin:[0-9]+\.[0-9]{6}", recorded_id):
            recorded = record.get("start_time")
            if recorded:
                row = window.ps_process_table(pid, timeout)
                # An unknown start leaves the process probe as the only liveness evidence.
                if row is not None and window._within_a_second(recorded, row[2]) is False:
                    return PROC_DEAD
        return probe
    recorded = record.get("start_time")
    observed = start_time(pid, timeout)
    if recorded is not None and observed is not None:
        return PROC_ALIVE if recorded == observed else PROC_DEAD
    return probe


def live_holder(stamp, leader, liveness, timeout):
    """An old stamp without a PID delegates to the same instance's leader record."""
    if stamp is None:
        return False
    process = stamp
    if stamp.get("pid") is None:
        if not leader or not stamp["instance"] or leader.get("instance") != stamp["instance"]:
            return False
        process = leader
    return liveness(process, timeout) != PROC_DEAD


def valid_process(record: dict) -> bool:
    """Reject noncanonical identities before a text mismatch can imply PID reuse."""
    from adapters import window

    instance = record.get("instance")
    if instance is not None and (not isinstance(instance, str) or not instance):
        return False
    pid = record.get("pid")
    if type(pid) is not int or not 1 <= pid <= 2147483647:
        return False
    start_id = record.get("start_id")
    if start_id is not None:
        if sys.platform == "darwin":
            pattern = r"darwin:(?:0|[1-9][0-9]*)\.[0-9]{6}"
        elif sys.platform == "linux":
            pattern = r"linux:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}:(?:0|[1-9][0-9]*)"
        else:
            return False
        if not isinstance(start_id, str) or not re.fullmatch(pattern, start_id):
            return False
    started = record.get("start_time")
    if started is None:
        return True
    if not isinstance(started, str):
        return False
    try:
        return started == time.strftime(window.LSTART, time.gmtime(window.lstart_epoch(started)))
    except (ValueError, OverflowError, OSError):
        return False


def holder_state(stamp, leader, liveness, timeout) -> str:
    """Keep an uncertain holder distinct from a dead one for the doorbell command."""
    if isinstance(stamp, Missing):
        return PROC_DEAD
    if not isinstance(stamp, dict) or "instance" not in stamp:
        return PROC_UNKNOWN
    process = stamp
    if stamp.get("pid") is None:
        if not stamp["instance"] or not isinstance(leader, dict) or leader.get("instance") != stamp["instance"]:
            return PROC_UNKNOWN
        process = leader
    if not valid_process(process):
        return PROC_UNKNOWN
    return liveness(process, timeout)


LOCAL_EXITS = frozenset({"transport-failed", "follower-error", "window-gone", "terminated"})


def bound(entry) -> bool:
    """A partial or inferred entry cannot identify a served or refused connection."""
    return (isinstance(entry, dict) and not entry.get("inferred")
            and all(isinstance(entry.get(k), str) and entry[k] for k in ("instance", "window_key", "session_id"))
            and type(entry.get("generation")) is int and entry["generation"] >= 0)


@dataclass(frozen=True)
class State:
    kind: str
    seat: str | None = None
    seconds: int = 0
    reason: str | None = None


def doorbell_state(window_key, follow_key, host, pair_session, *, home, now_ms) -> State:
    """Use only this pair's record, lock stamp and follow note, in that order."""
    from adapters import window, window_record
    from relay_engine import account_layout
    from adapters.delivery_interface import NOT_HEARD_AFTER_S

    try:
        record = window_record.read_checked(window_key, home=home)
    except ValueError:
        return State("unknown")
    if isinstance(record, window_record.Absent):
        return State("not connected")
    if (not isinstance(record, window_record.WindowRecord) or record.window_key != window_key
            or record.host != host or record.host_session_id != pair_session):
        return State("unknown")
    if not record.connected:
        return State("not connected")
    if not valid_session_id(follow_key):
        return State("unknown")
    seat = record.seat_address
    stamp = read_stamp(account_layout.windows(home) / f"{window_key}.lock")
    note = read_note(note_folder() / f"{follow_key}.json")
    if not isinstance(note, (dict, Missing)):
        return State("unknown")

    def liveness(process, timeout):
        return process_liveness(process, timeout, window=window, probe_pid=process_probe,
                                start_time=window.process_start)

    leader = note.get("leader") if isinstance(note, dict) else None
    if leader is not None and not isinstance(leader, dict):
        return State("unknown")
    holder = holder_state(stamp, leader, liveness, 5.0)
    if holder == PROC_UNKNOWN:
        return State("uncertain", seat)
    held = holder == PROC_ALIVE
    if isinstance(note, Missing):
        return State("uncertain" if held else "not started", seat)
    instance = stamp["instance"] if held else None

    def matches(entry):
        return (bound(entry) and entry["window_key"] == window_key
                and entry["session_id"] == record.session_id and entry["generation"] == record.generation
                and (not held or entry["instance"] == instance))

    last = note.get("last_wait")
    answered = matches(last) and type(last.get("at_ms")) is int and last["at_ms"] >= 0
    age = now_ms - (last["at_ms"] if answered else record.written_at_ms)
    seconds = max(0, age // 1000)
    if held and (not instance or not leader or leader.get("instance") != instance):
        return State("starting", seat, seconds)
    previous = note.get("exit")
    if matches(previous):
        reason = previous.get("reason")
        if not isinstance(reason, str) or not reason:
            return State("unknown")
        if held and reason in LOCAL_EXITS:
            return State("not heard", seat, seconds)
        return State("off", seat, reason=reason)
    if not held:
        return State("not running", seat, seconds)
    if answered and 0 <= age <= NOT_HEARD_AFTER_S * 1000:
        return State("armed", seat)
    return State("not heard", seat, seconds)
