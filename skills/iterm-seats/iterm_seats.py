#!/usr/bin/env python3
"""Open a v3-engine project's seats in the confirmed iTerm window or a new one.

The script reads one seat file and checks iTerm for the window selection.
It uses tools/adapters/window.py to check the session that runs this script.
The seat file's first line is ``project PROJECT``.
A key row is ``ADDRESS KEY_PATH SKILL``.
A boot row is ``ADDRESS BOOT_PATH SKILL RELAY_ID``.
A choice line saves client settings for one full address: ``choice ADDRESS key=value ...``.
The script never opens, reads, copies or prints a key file or a boot file, and it never lists a folder.
It calls no daemon and no relay command, and it writes no file.

Subcommands:

* ``table SEAT_FILE`` prints the confirmation table.
* ``open SEAT_FILE`` opens the confirmed layout in the selected window or a new one.
  With ``--dry-run``, or on a host without iTerm, it prints every command line and the layout, and opens nothing.

Each ``--set LINE`` applies one line of the operator's changes, in the grammar the table shows.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import selectors
import shlex
import subprocess
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Mapping

# The v3 engine's role words (relay_engine.addresses.ROLE_WORDS) and its retired aliases.
PLANNER_ROLES = ("master-planner", "orchestrator-planner", "domain-planner", "planner")
REVIEWER_ROLES = ("master-reviewer", "orchestrator-reviewer", "domain-reviewer", "reviewer")
BUILDER_ROLES = ("implementer",)
ROLE_WORDS = PLANNER_ROLES + REVIEWER_ROLES + BUILDER_ROLES
RETIRED_ROLE_WORDS = ("pair-planner", "pair-implementer")

MAKES = ("claude", "codex")
MODES = ("stock", "bypass")
DEFAULT = "default"
VALUE_SHAPE = re.compile(r"[A-Za-z0-9._-]+\Z")
NAME_SHAPE = re.compile(r"[a-z0-9][a-z0-9-]*\Z")
PROJECT_LIMIT = 32
TEAM_LIMIT = 64
SKILL_SHAPE = re.compile(r"[A-Za-z0-9._-]+(:[A-Za-z0-9._-]+)?\Z")
OTHER_PROJECT = "other project"
RETIRED_ROLE = "retired role word"
RELATIVE_KEY = "relative key path"
BOOT_ROW_NEEDS_RELAY_ID = "boot row needs its relay id"
BOOT_RELAY_ID_INVALID = "boot row relay id is not valid"
BOOT_PATH_NEEDS_QUOTES = "boot path needs shell quotes"
_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_BOOT_END = re.compile(rf"/projects/({_UUID})/keys/{_UUID}/{_UUID}\.boot\Z")
REPEATED = "repeated address"
REFUSALS: dict[str, str] = {
    "R7": "iTerm is not present on this host, so iTerm window ID {window} cannot be used; "
          "show the table again without a window line",
    "R17": "the caller is not the caller that the table checked, or it cannot be checked now; show the table again",
    "R20": "no window is chosen; show the table again and choose one with the change line: window ID, or window new",
    "R9": "iTerm did not answer ({category}); check that iTerm runs and that this client may control iTerm in "
          "System Settings, Privacy & Security, Automation; then show the table again",
    "R21": "iTerm window ID {window} is not open; show the table again and choose a window",
    "R23": "iTerm window ID {window} no longer holds the terminal session that the table checked, or iTerm was "
           "started again; show the table again and choose a window",
    "R24": "the iTerm process could not be read, or more than one iTerm process runs, so iTerm window ID {window} "
           "cannot be checked; show the table again and choose a window",
    "R25": "iTerm window ID {window} has no pane with a terminal, so it cannot be checked; "
           "show the table again and choose another window, or window new",
    "R18": "the repository, launch scope, window, team order, or a seat, its key or boot path, the relay id of a boot row, its tab, skill, make, model, effort or mode is not the one that the table checked; show the table again",
    "R19": "open needs --selection-check with the value that the table showed; show the table again",
}

# The fixed AppleScript source. Every command line, name and title reaches it
# only as an item of ``on run argv``; no data is ever put into this text.
_TAB_HEADER = (
    "set tabTitle to item i of argv",
    "set nLeft to (item (i + 1) of argv) as integer",
    "set nRight to (item (i + 2) of argv) as integer",
    "set i to i + 3",
    # Only the plain shell has a five-character pane name. Even a single-letter
    # team plus a dot and the shortest role is longer. Tab titles can coincide.
    "set isShellTab to ((length of (item i of argv)) = 5)",
)
_FILL_TAB = (
    'if isShellTab then log "iterm-seats progress shell created"',
    "set leftTop to current session of t",
    "if nRight > 0 then",
    "tell leftTop to set rightTop to (split vertically with default profile)",
    "end if",
    "set leftPanes to {leftTop}",
    "set lastPane to leftTop",
    "repeat (nLeft - 1) times",
    "tell lastPane to set lastPane to (split horizontally with default profile)",
    "set end of leftPanes to lastPane",
    "end repeat",
    "set rightPanes to {}",
    "if nRight > 0 then",
    "set rightPanes to {rightTop}",
    "set lastPane to rightTop",
    "repeat (nRight - 1) times",
    "tell lastPane to set lastPane to (split horizontally with default profile)",
    "set end of rightPanes to lastPane",
    "end repeat",
    "end if",
    "set n to count of leftPanes",
    "if n > 1 then",
    "try",
    "set total to 0",
    "repeat with k from 1 to n",
    "set total to total + (rows of (item k of leftPanes))",
    "end repeat",
    "repeat with k from 1 to n",
    "set rows of (item k of leftPanes) to (total div n)",
    "end repeat",
    "end try",
    "end if",
    "set n to count of rightPanes",
    "if n > 1 then",
    "try",
    "set total to 0",
    "repeat with k from 1 to n",
    "set total to total + (rows of (item k of rightPanes))",
    "end repeat",
    "repeat with k from 1 to n",
    "set rows of (item k of rightPanes) to (total div n)",
    "end repeat",
    "end try",
    "end if",
    "try",
    "set title of t to tabTitle",
    "end try",
    "set panes to leftPanes & rightPanes",
    "repeat with k from 1 to count of panes",
    "set s to item k of panes",
    "set name of s to (item i of argv)",
    "if not isShellTab then",
    'log ("iterm-seats progress attempt " & nextSeat)',
    "set nextSeat to nextSeat + 1",
    "end if",
    "tell s to write text (item (i + 1) of argv)",
    'if not isShellTab then log ("iterm-seats progress written " & (nextSeat - 1))',
    "set i to i + 2",
    "end repeat",
)

APPLESCRIPT = (
    "on run argv",
    "set nextSeat to 1",
    "try",
    'tell application "iTerm"',
    "activate",
    "set i to 1",
    "set firstTab to true",
    "repeat while i is less than or equal to (count of argv)",
    *_TAB_HEADER,
    'if isShellTab then log "iterm-seats progress shell attempt"',
    "if firstTab then",
    "set w to (create window with default profile)",
    "set t to current tab of w",
    "set firstTab to false",
    "else",
    "tell w to set t to (create tab with default profile)",
    "end if",
    *_FILL_TAB,
    "end repeat",
    "end tell",
    'log "iterm-seats progress done"',
    "on error errText number errNum",
    'log ("iterm-seats progress stop-before " & nextSeat & " " & errNum)',
    "end try",
    "end run",
)


# Each create uses the window object that just passed all four checks.
# Only a successful check permits a shell attempt record.
CHOSEN_APPLESCRIPT = (
    "on run argv",
    "set nextSeat to 1",
    "set firstTab to true",
    "set addedTabs to {}",
    "set processText to item 1 of argv",
    "set expectedProcess to item 2 of argv",
    "set wantedID to (item 3 of argv) as integer",
    "set anchorID to item 4 of argv",
    "set anchorTTY to item 5 of argv",
    "set i to 6",
    "try",
    "repeat while i is less than or equal to (count of argv)",
    *_TAB_HEADER,
    "try",
    "set observedProcess to do shell script processText",
    "on error",
    "error number 9023",
    "end try",
    "considering case",
    "if observedProcess is not expectedProcess then error number 9023",
    "end considering",
    'tell application "iTerm"',
    "if not (exists window id wantedID) then error number 9021",
    "set w to window id wantedID",
    "try",
    "set anchorCount to 0",
    "set observedTTY to missing value",
    "considering case",
    "repeat with tabRef in tabs of w",
    "repeat with sessionRef in sessions of tabRef",
    "if (unique ID of sessionRef) is anchorID then",
    "set anchorCount to anchorCount + 1",
    "set observedTTY to tty of sessionRef",
    "end if",
    "end repeat",
    "end repeat",
    "if anchorCount is not 1 then error number 9023",
    "if observedTTY is not anchorTTY then error number 9023",
    "end considering",
    "on error",
    "error number 9023",
    "end try",
    "if firstTab then set originalTab to current tab of w",
    'if isShellTab then log "iterm-seats progress shell attempt"',
    "tell w to set t to (create tab with default profile)",
    "set firstTab to false",
    "set end of addedTabs to t",
    *_FILL_TAB,
    "if i > (count of argv) then",
    "try",
    "if (current tab of w) is in addedTabs then select originalTab",
    "end try",
    "end if",
    "end tell",
    "end repeat",
    'log "iterm-seats progress done"',
    "on error errText number errNum",
    "if firstTab and errNum is 9021 then",
    'log "iterm-seats progress refused R21"',
    "else if firstTab and errNum is 9023 then",
    'log "iterm-seats progress refused R23"',
    "else",
    'log ("iterm-seats progress stop-before " & nextSeat & " " & errNum)',
    "end if",
    "end try",
    "end run",
)


# Only process lookup failures and negative checks give 9027. Keep the
# original error number if iTerm fails while reading the pane or window.
# iTerm can reject "contents of" a loop reference. Keep only the ID and tty.
SESSION_APPLESCRIPT = (
    "on run argv",
    "set nextSeat to 1",
    "set firstTab to true",
    "set addedTabs to {}",
    "set processText to item 1 of argv",
    "set expectedProcess to item 2 of argv",
    "set wantedID to (item 3 of argv) as integer",
    "set anchorID to item 4 of argv",
    "set anchorTTY to item 5 of argv",
    "set i to 6",
    "try",
    "repeat while i is less than or equal to (count of argv)",
    *_TAB_HEADER,
    "try",
    "set observedProcess to do shell script processText",
    "on error",
    "error number 9027",
    "end try",
    "considering case",
    "if observedProcess is not expectedProcess then error number 9027",
    "end considering",
    'tell application "iTerm"',
    "set anchorCount to 0",
    "set actualID to missing value",
    "set observedTTY to missing value",
    "considering case",
    "repeat with candidateWindow in windows",
    "repeat with tabRef in tabs of candidateWindow",
    "repeat with sessionRef in sessions of tabRef",
    "if (unique ID of sessionRef) is anchorID then",
    "set anchorCount to anchorCount + 1",
    "set actualID to id of candidateWindow",
    "set observedTTY to tty of sessionRef",
    "end if",
    "end repeat",
    "end repeat",
    "end repeat",
    "if anchorCount is not 1 then error number 9027",
    "if actualID is not wantedID then error number 9027",
    "if observedTTY is not anchorTTY then error number 9027",
    "end considering",
    "set w to window id actualID",
    "if firstTab then set originalTab to current tab of w",
    'if isShellTab then log "iterm-seats progress shell attempt"',
    "tell w to set t to (create tab with default profile)",
    "set firstTab to false",
    "set end of addedTabs to t",
    *_FILL_TAB,
    "if i > (count of argv) then",
    "try",
    "if (current tab of w) is in addedTabs then select originalTab",
    "end try",
    "end if",
    "end tell",
    "end repeat",
    'log "iterm-seats progress done"',
    "on error errText number errNum",
    "if firstTab and errNum is 9027 then",
    'log "iterm-seats progress refused R27"',
    "else",
    'log ("iterm-seats progress stop-before " & nextSeat & " " & errNum)',
    "end if",
    "end try",
    "end run",
)


class Refused(ValueError):
    """An input the script refuses, with the reason for the operator."""


@dataclass(frozen=True)
class Target:
    mode: str
    window_id: int | None
    session_id: str | None = None


_SESSION_ID = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")


def parse_session(line: str) -> Target:
    words = line.split()
    if len(words) == 3 and words[:2] == ["window", "session"] and _SESSION_ID.fullmatch(words[2]):
        return Target("session", None, words[2])
    raise Refused("use window session with one full iTerm session ID and no prefix")


_SESSION_REFUSALS = {
    "R7": "iTerm is not present on this host, so iTerm session ID {session} cannot be used; "
          "show the table again without a window line",
    "R24": "the iTerm process could not be read, or more than one iTerm process runs, so iTerm session ID {session} "
           "cannot be checked; show the table again and choose a window or a session",
    "R26": "iTerm session ID {session} is not open, has no terminal, or stands in more than one open pane; "
           "show the table again and choose a window or a session",
    "R27": "iTerm session ID {session} can no longer be confirmed as the table showed it: it was closed or moved "
           "to another window, it lost or changed its terminal, more than one pane has this ID, or the iTerm process "
           "changed or could not be read; show the table again and choose a window or a session",
}


def refusal_text(code: str, target: Target, pin: Pin | None = None) -> str:
    if target.mode == "caller":
        if code in CALLER_REFUSALS:
            return CALLER_REFUSALS[code]
        if code in ("R21", "R23"):
            return REFUSALS[code].format(window=pin.window_id)
    if target.mode == "session" and code in _SESSION_REFUSALS:
        return _SESSION_REFUSALS[code].format(session=target.session_id)
    return REFUSALS[code].format(window=target.window_id)


def default_target(present: bool) -> Target:
    return Target("not chosen" if present else "none", None)


WINDOW_USAGE = ("use window ID, where ID is the number of a listed iTerm window, "
                "or use window new, which needs no list")


def parse_window(line: str) -> Target:
    words = line.split()
    if words[:2] == ["window", "session"]:
        return parse_session(line)
    if len(words) == 2 and words[0] == "window":
        if words[1] in ("new", "caller"):
            return Target(words[1], None)
        if re.fullmatch(r"[1-9][0-9]{0,18}", words[1]):
            return Target("chosen", int(words[1]))
    raise Refused(WINDOW_USAGE)


class ProcessUnreadable(Exception):
    """The process read failed or gave an invalid result."""


class ProcessNotUnique(Exception):
    """One or more additional iTerm processes could receive the Apple events."""


@dataclass(frozen=True)
class ItermProcess:
    pid: int
    started: str

    def line(self) -> str:
        return f"{self.pid} {self.started}"


# Use the same text in /bin/sh and in AppleScript's do shell script.
# Check ps separately so that a successful selector cannot mask a failed read.
# A server copy counts too. The executable path alone cannot distinguish it.
ITERM_PROCESSES = r"""export TZ=UTC LC_ALL=C
rows=$(/bin/ps -xww -o pid= -o lstart= -o comm=) || exit 1
printf '%s\n' "$rows" | /usr/bin/awk '
/\/iTerm[.]app\/Contents\/MacOS\/iTerm2$/ {
    sub(/^[ \t]+/, "")
    pid = $1
    if (!sub(/^[1-9][0-9]*[ \t]+/, "")) exit 2
    if (length($0) < 26 || substr($0, 25, 1) !~ /[ \t]/) exit 2
    print pid, substr($0, 1, 24)
}'"""


def iterm_process() -> ItermProcess | None:
    try:
        result = subprocess.run(["/bin/sh", "-c", ITERM_PROCESSES], capture_output=True,
                                encoding="ascii", timeout=60)
    except (OSError, subprocess.TimeoutExpired, UnicodeError) as error:
        raise ProcessUnreadable from error
    if result.returncode:
        raise ProcessUnreadable
    lines = result.stdout.splitlines()
    if not lines:
        return None
    if len(lines) != 1:
        raise ProcessNotUnique
    match = re.fullmatch(r"([1-9][0-9]{0,9}) ([A-Z][a-z]{2} [A-Z][a-z]{2} [ 0-3][0-9] "
                         r"[0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4})", lines[0])
    if not match:
        raise ProcessUnreadable
    return ItermProcess(int(match[1]), match[2])


_CHOOSE_WINDOW = "; show the table again and choose a window"
_UNKNOWN_WINDOW = ", so the caller's window is not known" + _CHOOSE_WINDOW
CALLER_REFUSALS: dict[str, str] = {
    "R1": "the environment of this session names iTerm, but has no iTerm session ID" + _UNKNOWN_WINDOW,
    "R2": "the iTerm session ID of this session is not in the expected form" + _UNKNOWN_WINDOW,
    "R3": "the environment of this session names tmux" + _UNKNOWN_WINDOW,
    "R4": "the environment of this session names a Codex thread, and the kit cannot yet find the iTerm "
          "session of a Codex thread" + _CHOOSE_WINDOW,
    "R4b": "the environment of this session names Codex, and the kit cannot yet find the iTerm "
           "session of a Codex session" + _CHOOSE_WINDOW,
    "R5": "the terminal of this session's client was not found" + _UNKNOWN_WINDOW,
    "R6": "this session's own terminal and its client's terminal differ" + _UNKNOWN_WINDOW,
    "R7": "iTerm is not present on this host, so the caller's window cannot be used; "
          "show the table again without a window line",
    "R8": "iTerm is not running" + _UNKNOWN_WINDOW,
    "R9": "iTerm did not answer ({category}); check that iTerm runs and that this client may control "
          "iTerm in System Settings, Privacy & Security, Automation; then show the table again and choose a window",
    "R10": "iTerm has no session with the iTerm session ID of this session" + _UNKNOWN_WINDOW,
    "R11": "the iTerm session with the ID of this session uses another terminal, so it is not this session's" + _CHOOSE_WINDOW,
    "R12": "more than one iTerm session matches this session" + _UNKNOWN_WINDOW,
    "R13": 'the change line "window caller" needs an iTerm session, and this session has no iTerm session ID' + _CHOOSE_WINDOW,
    "R24": "ADT cannot verify the caller's window. It cannot read the iTerm process or found more than one. "
           "Show the table again. Select a window.",
}


def _codex_refusal(environ: Mapping[str, str]) -> str | None:
    if "CODEX_THREAD_ID" in environ:
        return "R4"
    return "R4b" if environ.get("ADT_HOST") == "codex" else None


def session_uuid(environ: Mapping[str, str]) -> str:
    """Check the position prefix, but use only the UUID for lookup."""
    prefix, _, uuid = environ.get("ITERM_SESSION_ID", "").partition(":")
    if not re.fullmatch(r"w[0-9]+t[0-9]+p[0-9]+", prefix) or not _SESSION_ID.fullmatch(uuid):
        raise Refused(CALLER_REFUSALS["R2"])
    return uuid


def environment_refusal(window: str, environ: Mapping[str, str]) -> str | None:
    if window != "caller":
        return None
    refusal = _codex_refusal(environ)
    if refusal:
        return refusal
    if "TMUX" in environ:
        return "R3"
    if "ITERM_SESSION_ID" not in environ:
        iterm = environ.get("TERM_PROGRAM") == "iTerm.app" or environ.get("LC_TERMINAL") == "iTerm2"
        return "R1" if iterm else "R13"
    try:
        session_uuid(environ)
    except Refused:
        return "R2"
    return None


def caller_process() -> ItermProcess:
    if not iterm_present():
        raise Refused(CALLER_REFUSALS["R7"])
    try:
        process = iterm_process()
    except (ProcessUnreadable, ProcessNotUnique) as error:
        raise Refused(CALLER_REFUSALS["R24"]) from error
    if process is None:
        raise Refused(CALLER_REFUSALS["R8"])
    return process


class Unreadable(Exception):
    """The caller measurement failed or was incomplete."""


_WINDOW = None


def _load_window():
    """Load the adapter from this kit only when measuring a caller."""
    global _WINDOW
    if _WINDOW is not None:
        return _WINDOW
    name = f"_iterm_seats_window_{id(globals())}"
    previous = sys.dont_write_bytecode
    try:
        path = Path(__file__).resolve().parents[2] / "tools" / "adapters" / "window.py"
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise ImportError(path)
        module = importlib.util.module_from_spec(spec)
        # Python 3.9 dataclasses need the module during execution.
        sys.modules[name] = module
        sys.dont_write_bytecode = True
        spec.loader.exec_module(module)
        for field in ("Window", "LinuxProcessRow", "SHELLS", "MAX_DEPTH", "process_row",
                      "process_start_id", "window_identity", "lstart_epoch"):
            getattr(module, field)
        _WINDOW = module
        return module
    except Exception as error:
        raise Unreadable from error
    finally:
        sys.dont_write_bytecode = previous
        if _WINDOW is None:
            sys.modules.pop(name, None)


class ProcessReader:
    @property
    def pid(self) -> int:
        return os.getpid()

    def getsid(self, pid: int) -> int:
        return os.getsid(pid)

    def row(self, pid: int) -> tuple[int, str] | None:
        adapter = _load_window()
        try:
            row = adapter.process_row(pid)
        except (OSError, UnicodeError) as error:
            raise Unreadable from error
        if isinstance(row, adapter.LinuxProcessRow):
            return row.ppid, row.name
        return None if row is None else (row[0], row[1])

    def process_start_id(self, pid: int) -> str | None:
        return _load_window().process_start_id(pid)

    def window_identity(self, environ: Mapping[str, str], pid: int):
        return _load_window().window_identity(environ, pid)

    def terminal(self, pid: int) -> str | None:
        """Read the controlling terminal independently of redirected descriptors."""
        try:
            result = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "tty="], capture_output=True,
                                    encoding="ascii", timeout=60)
        except (OSError, subprocess.TimeoutExpired, UnicodeError) as error:
            raise Unreadable from error
        lines = result.stdout.splitlines()
        if result.returncode or len(lines) != 1:
            raise Unreadable
        tty = lines[0].strip(" \t")
        if tty == "??":
            return None
        terminal = local_terminal("/dev/" + tty)
        if terminal is None:
            raise Unreadable
        return terminal


@dataclass(frozen=True)
class ClientFacts:
    pid: int
    start_id: str
    terminal: str


@dataclass(frozen=True)
class Facts:
    t_own: str | None
    leader: tuple[int, str]
    chain: tuple[tuple[int, str], ...]
    client: ClientFacts | None = None


def own_terminal(processes: ProcessReader) -> Facts:
    """Keep the complete walk even when the script has no terminal."""
    adapter = _load_window()
    script = processes.pid
    try:
        leader = processes.getsid(script)
    except OSError as error:
        raise Unreadable from error
    terminal = processes.terminal(script)
    pid = script
    seen = set()
    chain = []
    for _ in range(adapter.MAX_DEPTH):
        if pid <= 0 or pid in seen:
            raise Unreadable
        seen.add(pid)
        start = processes.process_start_id(pid)
        if not start:
            raise Unreadable
        row = processes.row(pid)
        if row is None or processes.process_start_id(pid) != start:
            raise Unreadable
        if pid == leader:
            return Facts(terminal, (pid, start), tuple(chain))
        parent, name = row
        command = os.path.basename(name).lstrip("-")
        if not command:
            raise Unreadable
        if pid != script and command not in adapter.SHELLS:
            chain.append((pid, start))
        pid = parent
    raise Unreadable


def client_facts(environ: Mapping[str, str], processes: ProcessReader) -> ClientFacts | None:
    """Only a direct client with a stable kernel identity can supply a terminal."""
    if _codex_refusal(environ):
        return None
    adapter = _load_window()
    try:
        window = processes.window_identity(environ, processes.pid)
    except Exception:
        return None
    if not isinstance(window, adapter.Window) or window.host != "claude-code" or window.direct_match is not True:
        return None
    pid = window.pid
    if type(pid) is not int or pid <= 0 or not isinstance(window.proc_start_utc, str):
        return None
    start = processes.process_start_id(pid)
    match = re.fullmatch(r"darwin:([0-9]+)\.[0-9]{6}", start or "")
    if not match:
        return None
    try:
        seconds = adapter.lstart_epoch(window.proc_start_utc)
    except (ValueError, OverflowError):
        return None
    if match[1] != str(seconds):
        return None
    terminal = processes.terminal(pid)
    if processes.process_start_id(pid) != start:
        raise Unreadable
    return ClientFacts(pid, start, terminal) if terminal is not None else None


def caller_facts(environ: Mapping[str, str], processes: ProcessReader) -> Facts:
    """A failed read cannot establish the absence of a terminal."""
    try:
        own = own_terminal(processes)
        client = client_facts(environ, processes)
    except Unreadable:
        raise Refused(CALLER_REFUSALS["R5"]) from None
    if own.t_own is None and client is None:
        raise Refused(CALLER_REFUSALS["R5"])
    if own.t_own is not None and client is not None and own.t_own != client.terminal:
        raise Refused(CALLER_REFUSALS["R6"])
    return replace(own, client=client)


@dataclass(frozen=True)
class CallerKey:
    path: str
    uuid: str
    terminal: str
    window_id: int
    leader: tuple[int, str] | None
    chain: tuple[tuple[int, str], ...]
    client_pid: int | None
    client_start_id: str | None


def caller_key(facts: Facts, uuid: str, window_id: int) -> CallerKey:
    """Bind the client on both paths. Only an own terminal binds the chain."""
    client = facts.client
    if facts.t_own is not None:
        return CallerKey("own terminal", uuid, facts.t_own, window_id, facts.leader, facts.chain,
                         client.pid if client else None, client.start_id if client else None)
    if client is None:
        raise Refused(CALLER_REFUSALS["R5"])
    return CallerKey("direct client", uuid, client.terminal, window_id, None, (), client.pid, client.start_id)


@dataclass(frozen=True)
class Choice:
    make: str = "claude"
    model: str = DEFAULT
    effort: str = DEFAULT
    mode: str = "stock"
    out: bool = False


@dataclass(frozen=True)
class Seat:
    number: int
    address: str  # as the engine printed it: TEAM.ROLE@PROJECT
    key: str
    skill: str
    role: str = ""
    team: str = ""  # the team of the address
    group: str = ""  # the team whose tab holds the seat
    second_builder: bool = False
    left_out: str = ""  # the reason when the seat gives no pane
    line: int = 0
    kind: str = "key"
    relay_id: str = ""

    @property
    def name(self) -> str:
        """The address without @PROJECT, as the table and the layout show it."""
        return self.address if self.left_out else self.address.partition("@")[0]


@dataclass
class Plan:
    project: str
    seats: list[Seat]
    choices: dict[str, Choice] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)
    target: Target | None = None


@dataclass(frozen=True)
class NewTeam:
    number: int
    project: str
    team: str
    skill: str

    @property
    def address(self) -> str:
        return f"{self.team}.planner@{self.project}"


@dataclass
class NewTeams:
    project: str
    parent: str
    rows: list[NewTeam]
    selection: Plan = field(init=False)

    def __post_init__(self) -> None:
        # Reuse the issued table's choice and order rules. No row carries a key.
        seats = [Seat(r.number, r.address, "", r.skill, role="planner", team=r.team, group=r.team,
                      kind="new teams") for r in self.rows]
        self.selection = Plan(self.project, seats)

    @property
    def choices(self) -> dict[str, Choice]:
        return self.selection.choices


@dataclass(frozen=True)
class Pane:
    address: str
    command: str


@dataclass(frozen=True)
class Tab:
    title: str
    left: tuple[Pane, ...]
    right: tuple[Pane, ...]


# ---------------------------------------------------------------- seat file

def parse_address(address: str) -> tuple[str, str, str] | None:
    """Return (team, role, project) for ``TEAM.ROLE@PROJECT``, or None if the token does not parse."""
    seat, at, project = address.partition("@")
    if not at or "@" in project:
        return None
    team, dot, role = seat.partition(".")
    if not dot or "." in role or not role:
        return None
    if not NAME_SHAPE.match(team) or len(team) > TEAM_LIMIT:
        return None
    if not NAME_SHAPE.match(project) or len(project) > PROJECT_LIMIT:
        return None
    if role not in ROLE_WORDS and role not in RETIRED_ROLE_WORDS:
        return None
    return team, role, project


def _content_lines(text: str):
    for number, line in enumerate(text.splitlines(), 1):
        if line.strip() and not line.lstrip().startswith("#"):
            yield number, line


def boot_identity(address: str, boot_path: str) -> tuple[str, str]:
    """Return the expected seat and project from the row, without reading the file."""
    ending = _BOOT_END.search(boot_path)
    if ending is None:
        raise ValueError("invalid boot path")
    return address.partition("@")[0], ending[1]


def _new_teams_header(head: list[str]) -> bool:
    return (len(head) == 5 and head[:4] == ["new", "teams", "in", "project"]
            and len(head[4]) <= PROJECT_LIMIT and bool(NAME_SHAPE.fullmatch(head[4])))


def parse_seat_file(text: str) -> Plan:
    """Parse the seat file. A line that gives no pane is kept as a left-out seat with its reason."""
    lines = list(_content_lines(text))
    if not lines:
        raise Refused("the seat file is empty; its first line must be: project PROJECT")
    first, head = lines[0][0], lines[0][1].split()
    if _new_teams_header(head):
        raise Refused("this file is for new teams; use table-new and open-new")
    if len(head) != 2 or head[0] != "project" or not NAME_SHAPE.match(head[1]) or len(head[1]) > PROJECT_LIMIT:
        raise Refused(f"line {first} of the seat file must be: project PROJECT")
    project = head[1]
    seats: list[Seat] = []
    saved = []
    counts: dict[str, int] = {}
    for number, line in lines[1:]:
        fields = line.split()
        if fields[0] == "choice":
            saved.append((number, fields[1:]))
            continue
        # Count even malformed replacements so an old key cannot give a pane.
        address = fields[0]
        counts[address] = counts.get(address, 0) + 1
        if len(fields) not in (3, 4):
            seats.append(Seat(0, f"line {number}", "", "", left_out=f"malformed line {number}", line=number))
            continue
        address, key, skill = fields[:3]
        boot = key.endswith(".boot")
        relay_id = fields[3] if len(fields) == 4 else ""
        found = parse_address(address)
        if found is None or not SKILL_SHAPE.match(skill) or (relay_id and not boot):
            seats.append(Seat(0, address, "", "", left_out=f"malformed line {number}", line=number))
            continue
        team, role, seat_project = found
        reason = ""
        if seat_project != project:
            reason = OTHER_PROJECT
        elif role in RETIRED_ROLE_WORDS:
            reason = RETIRED_ROLE
        elif not os.path.isabs(key):
            reason = RELATIVE_KEY
        elif boot:
            if not relay_id:
                reason = BOOT_ROW_NEEDS_RELAY_ID
            elif not _BOOT_END.search(key):
                reason = f"malformed line {number}"
            elif shlex.quote(key) != key:
                reason = BOOT_PATH_NEEDS_QUOTES
            elif not re.fullmatch(_UUID, relay_id):
                reason = BOOT_RELAY_ID_INVALID
        seats.append(Seat(0, address, key if not reason else "", skill, role=role, team=team, group=team,
                          left_out=reason, line=number, kind="boot" if boot else "key",
                          relay_id=relay_id if not reason else ""))
    seats = [replace(s, key="", relay_id="", left_out=REPEATED)
             if counts.get(s.address, 0) > 1 and not s.left_out.startswith("malformed")
             else s for s in seats]
    seats = _second_builders(seats)
    placed = sorted((s for s in seats if not s.left_out), key=lambda s: (_group_rank(seats, s.group), _column_rank(s), s.name))
    others = [s for s in seats if s.left_out]
    numbered = [replace(s, number=n) for n, s in enumerate(placed + others, 1)]
    plan = Plan(project=project, seats=numbered)
    _saved_choices(plan, saved, set(counts), "seat file")
    return plan


def _saved_choices(plan: Plan, saved: list[tuple[int, list[str]]], addresses: set[str], source: str) -> None:
    seen = set()
    live = {s.address for s in plan.seats if not s.left_out}
    for number, words in saved:
        try:
            if not words:
                raise Refused("a choice line needs an address")
            address, *settings = words
            if address not in addresses or parse_address(address) is None:
                raise Refused(f"no seat {address} in this file")
            if address in seen:
                raise Refused(f"a second choice line for {address}")
            seen.add(address)
            if not settings:
                raise Refused(f"no change given for {address}")
            changes = _changes(settings, saved=True)
            if changes.get("mode") == "bypass" and "make" not in changes:
                raise Refused("a choice line with mode=bypass must name its make")
            if address in live:
                plan.choices[address] = Choice(**changes)
        except Refused as error:
            raise Refused(f"line {number} of the {source}: {error}") from error


def parse_new_teams(text: str) -> NewTeams:
    lines = list(_content_lines(text))
    head = lines[0][1].split() if lines else []
    if head[:1] == ["project"]:
        raise Refused("this file is for issued seats; use table and open")
    if not _new_teams_header(head):
        raise Refused("the first line of this file must be: new teams in project PROJECT")
    project = head[4]
    second = lines[1][1].split() if len(lines) > 1 else []
    parent = parse_address(second[1]) if len(second) == 2 and second[0] == "parent" else None
    roles = ("orchestrator-planner", "domain-planner", "master-planner")
    if not parent or parent[1] not in roles or parent[2] != project:
        raise Refused("the second line of this file must be: parent TEAM.ROLE@PROJECT, "
                      "with the role orchestrator-planner, domain-planner or master-planner")

    rows = []
    saved = []
    seen = set()
    for number, line in lines[2:]:
        words = line.split()
        if words[0] == "choice":
            saved.append((number, words[1:]))
            continue
        if len(words) != 2:
            raise Refused(f"line {number}: a new team row is TEAM SKILL, with no key path")
        team, skill = words
        if not NAME_SHAPE.fullmatch(team) or len(team) > TEAM_LIMIT:
            raise Refused(f"line {number}: a team name has at most 64 characters, "
                          "only a to z, 0 to 9 and -, and starts with a letter or a digit")
        if skill not in ("adt-orchestrator:pair-planner", "adt-master:pair-planner"):
            raise Refused(f"line {number}: the skill must be adt-orchestrator:pair-planner or adt-master:pair-planner")
        if team == parent[0]:
            raise Refused(f"team {team} is the parent, so it is not new")
        if team in seen:
            raise Refused(f"team {team} is named twice")
        seen.add(team)
        rows.append(NewTeam(len(rows) + 1, project, team, skill))
    if not rows:
        raise Refused("this file has no row for a new team")
    plan = NewTeams(project, second[1], rows)
    _saved_choices(plan.selection, saved, {r.address for r in rows}, "new teams file")
    return plan


def _second_builders(seats: list[Seat]) -> list[Seat]:
    """A team TEAM-b whose only seat is implementer is TEAM's second builder, when TEAM is in the file."""
    placed = [s for s in seats if not s.left_out]
    teams_in_file = {s.team for s in placed}
    out = []
    for seat in seats:
        base = seat.team[:-2]
        only = [s for s in placed if s.team == seat.team]
        if (not seat.left_out and seat.role == "implementer" and seat.team.endswith("-b") and base
                and base in teams_in_file and only == [seat]):
            seat = replace(seat, group=base, second_builder=True)
        out.append(seat)
    return out


def _tier(seats: list[Seat], group: str) -> int:
    roles = {s.role for s in seats if s.group == group and not s.left_out}
    if any(r.startswith("master-") for r in roles):
        return 0
    if any(r.startswith("orchestrator-") for r in roles):
        return 1
    return 2


def _group_rank(seats: list[Seat], group: str, order: list[str] | None = None) -> tuple[int, int, str]:
    position = order.index(group) if order and group in order else len(order or ())
    return _tier(seats, group), position, group


def _column_rank(seat: Seat) -> tuple[int, int, int]:
    """(column, group, role order): column 1 is the right, planner column."""
    if seat.role in PLANNER_ROLES:
        return 1, 0, PLANNER_ROLES.index(seat.role)
    if seat.role in REVIEWER_ROLES:
        return 0, 0, REVIEWER_ROLES.index(seat.role)
    return 0, 2 if seat.second_builder else 1, BUILDER_ROLES.index(seat.role)


def teams(plan: Plan) -> list[str]:
    """The tab teams in default order: master teams, then orchestrator teams, then the others, each by name."""
    groups = {s.group for s in plan.seats if not s.left_out}
    return sorted(groups, key=lambda g: _group_rank(plan.seats, g))


# ---------------------------------------------------------------- choices

def _target(plan: Plan, token: str) -> list[Seat]:
    if token == "all":
        return [s for s in plan.seats if not s.left_out]
    by_number = {str(s.number): s for s in plan.seats}
    by_address = {s.address: s for s in plan.seats}
    by_name = {s.name: s for s in plan.seats if not s.left_out}
    seat = by_number.get(token) or by_address.get(token) or by_name.get(token)
    if seat is None:
        raise Refused(f"no seat {token!r} in the table")
    if seat.left_out:
        raise Refused(f"seat {token} gives no pane: {seat.left_out}")
    return [seat]


def apply_line(plan: Plan, line: str) -> None:
    """Apply one change line: ``N|ADDRESS|all key=value ...``, ``N out``, ``N in``, ``order TEAM ...`` or ``window ID|new|caller|session ID``."""
    words = line.split()
    if not words:
        raise Refused("an empty change line")
    if words[0] == "window":
        plan.target = parse_window(line)
        return
    if words[0] == "order":
        known = teams(plan)
        named = words[1:]
        unknown = [t for t in named if t not in known]
        if unknown:
            raise Refused(f"no team {' '.join(unknown)} in this seat file; teams: {' '.join(known)}")
        if len(set(named)) != len(named):
            raise Refused("a team is named twice in the order")
        plan.order = named
        return
    targets = _target(plan, words[0])
    if len(words) == 1:
        raise Refused(f"no change given for {words[0]}")
    changes = _changes(words[1:])
    for seat in targets:
        choice = choice_for(plan, seat)
        if changes.get("make", choice.make) != choice.make and "mode" not in changes:
            choice = replace(choice, mode="stock")
        plan.choices[seat.address] = replace(choice, **changes)


def _changes(words: list[str], *, saved: bool = False) -> dict[str, str | bool]:
    """Validate the entire line before changing any seat."""
    changes = {}
    for word in words:
        if word in ("out", "in"):
            if saved:
                raise Refused("a choice line cannot contain in or out")
            if "out" in changes:
                raise Refused("in/out is given twice in one line")
            changes["out"] = word == "out"
            continue
        key, eq, value = word.partition("=")
        if not eq:
            raise Refused(f"{word!r} is not key=value, out or in")
        if key == "make":
            if value not in MAKES:
                raise Refused(f"make must be one of {', '.join(MAKES)}")
        elif key == "mode":
            if value not in MODES:
                raise Refused(f"mode must be one of {', '.join(MODES)}")
        elif key in ("model", "effort"):
            if not VALUE_SHAPE.match(value):
                raise Refused(f"{key} holds only letters, digits, '.', '-' and '_'")
        else:
            raise Refused(f"no value {key!r}; the values are make, model, effort and mode")
        if key in changes:
            raise Refused(f"{key} is given twice" + ("" if saved else " in one line"))
        changes[key] = value
    return changes


def choice_for(plan: Plan | NewTeams, seat: Seat | NewTeam) -> Choice:
    return plan.choices.get(seat.address, Choice())


@dataclass(frozen=True)
class Pin:
    process: ItermProcess
    window_id: int
    session_id: str
    terminal: str


# Return a JSON array of text fields. A tab name can contain any delimiter,
# including a line break. Never parse the name as part of the protocol.
_READ_BEGIN = '''use framework "Foundation"
use scripting additions
on run argv
if not (application "iTerm" is running) then error number -600
set fieldsOut to {}
tell application "iTerm"
'''
_READ_END = '''end tell
set payload to current application's NSJSONSerialization's dataWithJSONObject:fieldsOut options:0 |error|:(missing value)
set replyText to current application's NSString's alloc()'s initWithData:payload encoding:4
return replyText as text
end run'''

# Preserve the session ID even when iTerm has no tty for the pane.
# An absent value and the literal text "missing value" must never look alike.
_READ_PANES = '''repeat with s in panesHere
set end of fieldsOut to (unique ID of s as text)
set paneTTY to tty of s
if paneTTY is missing value then
set end of fieldsOut to "absent"
set end of fieldsOut to ""
else
set end of fieldsOut to "tty"
set end of fieldsOut to (paneTTY as text)
end if
end repeat
'''

LIST_WINDOWS = _READ_BEGIN + '''repeat with w in windows
set tabsHere to tabs of w
set end of fieldsOut to (id of w as text)
set end of fieldsOut to (count of tabsHere) as text
set tabCounted to 0
repeat with t in tabsHere
set tabCounted to tabCounted + 1
if tabCounted <= 4 then
set tabName to title of t
if tabName is missing value or tabName is "" then set tabName to name of current session of t
set end of fieldsOut to (tabName as text)
end if
set panesHere to sessions of t
set end of fieldsOut to (count of panesHere) as text
''' + _READ_PANES + '''end repeat
end repeat
''' + _READ_END

WINDOW_SESSIONS = _READ_BEGIN + '''set wantedID to item 1 of argv
repeat with w in windows
if (id of w as text) is wantedID then
set end of fieldsOut to "found"
repeat with t in tabs of w
set panesHere to sessions of t
''' + _READ_PANES + '''end repeat
exit repeat
end if
end repeat
''' + _READ_END


class ItermNoAnswer(Exception):
    """Only a category may reach the table or refusal, never a raw error."""


def read_iterm(source: str, argv: list[str], timeout_s: float) -> list[str]:
    try:
        result = subprocess.run(["osascript", "-e", source, *argv], capture_output=True,
                                encoding="utf-8", timeout=timeout_s)
    except subprocess.TimeoutExpired:
        raise ItermNoAnswer("no reply in time") from None
    except OSError as error:
        raise ItermNoAnswer(f"error number {error.errno}") from None
    except UnicodeError:
        raise ItermNoAnswer("error number -1700") from None
    if result.returncode:
        match = re.search(r"\((-?\d+)\)\s*\Z", result.stderr)
        number = match[1] if match else str(result.returncode)
        category = {"-1743": "not allowed to control iTerm", "-1712": "no reply in time"}
        raise ItermNoAnswer(category.get(number, f"error number {number}"))
    try:
        fields = json.loads(result.stdout)
    except (ValueError, RecursionError):
        raise ItermNoAnswer("error number -1700") from None
    if not isinstance(fields, list) or not all(isinstance(value, str) for value in fields):
        raise ItermNoAnswer("error number -1700")
    return fields


NO_TERMINAL = " (not usable: no pane has a terminal)"


@dataclass(frozen=True)
class WindowEntry:
    window_id: int
    tab_count: int
    names: tuple[str, ...]
    anchor: tuple[str, str] | None

    def line(self) -> str:
        unit = "tab" if self.tab_count == 1 else "tabs"
        names = []
        for name in self.names[:4]:
            printable = "".join(c for c in name if c.isprintable())
            names.append(json.dumps(printable[:24], ensure_ascii=False))
        mark = NO_TERMINAL if self.anchor is None else ""
        return f"  window {self.window_id}: {self.tab_count} {unit}, " + ", ".join(names) + mark


def _pane(session_id: str, kind: str, terminal: str) -> tuple[str, str | None]:
    if not session_id.isprintable() or session_id in ("", "missing value"):
        raise ItermNoAnswer("error number -1700")
    if kind == "absent" and terminal == "":
        return session_id, None
    if kind != "tty" or not terminal.isprintable() or terminal in ("", "missing value"):
        raise ItermNoAnswer("error number -1700")
    return session_id, terminal


def _count(value: str) -> int:
    if not re.fullmatch("[1-9][0-9]{0,8}", value):
        raise ItermNoAnswer("error number -1700")
    return int(value)


def list_windows() -> list[WindowEntry]:
    windows, _ = _read_windows()
    return windows


def _read_windows() -> tuple[list[WindowEntry], list[SessionEntry]]:
    """Keep every pane for caller proof, including panes after the window anchor."""
    entries = []
    fields = iter(read_iterm(LIST_WINDOWS, [], 60))
    windows = []
    seen = set()
    try:
        for number in fields:
            if not re.fullmatch("[1-9][0-9]{0,18}", number) or number in seen:
                raise ItermNoAnswer("error number -1700")
            seen.add(number)
            tabs = _count(next(fields))
            names = []
            anchor = None
            for index in range(tabs):
                if index < 4:
                    names.append(next(fields))
                for _ in range(_count(next(fields))):
                    session, terminal = _pane(next(fields), next(fields), next(fields))
                    entries.append(SessionEntry(int(number), index + 1, session, terminal))
                    if anchor is None and terminal is not None:
                        anchor = session, terminal
            windows.append(WindowEntry(int(number), tabs, tuple(names), anchor))
    except StopIteration:
        raise ItermNoAnswer("error number -1700") from None
    return windows, entries


def window_sessions(window_id: int) -> list[tuple[str, str | None]] | None:
    fields = read_iterm(WINDOW_SESSIONS, [str(window_id)], 60)
    if not fields:
        return None
    if fields[0] != "found" or len(fields) % 3 != 1:
        raise ItermNoAnswer("error number -1700")
    return [_pane(*fields[i:i + 3]) for i in range(1, len(fields), 3)]


def _session_table(process: ItermProcess, target: Target,
                   entries: list[SessionEntry]) -> tuple[list[str], Pin | None, str]:
    pin = None
    if target.mode == "session":
        pin = session_pin(process, entries, target.session_id)
        if pin is None:
            raise Refused(refusal_text("R26", target))
    elif target.mode == "chosen":
        pin = window_pin(process, entries, target.window_id)
        if pin is None:
            found = any(entry.window_id == target.window_id for entry in entries)
            raise Refused(refusal_text("R25" if found else "R21", target))

    # The footer suggests a window by the L2 rule. Never suggest a session.
    example = "window new"
    for entry in entries:
        if entry.session_id != "missing value" and entry.terminal not in (None, "missing value"):
            example = f"window {entry.window_id}, or window new"
            break
    return ["Open iTerm sessions:", *(session_line(entry) for entry in entries)], pin, example


@dataclass(frozen=True)
class TableWindow:
    target: Target
    lines: list[str]
    pin: Pin | None = None
    example: str = "window new"
    key: CallerKey | None = None

    def value(self, part1: str) -> str:
        if self.target.mode == "not chosen":
            return "none, because no window is chosen"
        if self.key is not None:
            return part1 + "-" + caller_pin_check(part1, self.key, self.pin.process)
        if self.pin is not None:
            return part1 + "-" + pin_check(part1, self.pin)
        return part1


def window_list(target: Target) -> tuple[list[str], Pin | None]:
    table = _table_list(target, False)
    return table.lines, table.pin


def _window_table(process: ItermProcess, target: Target,
                  windows: list[WindowEntry]) -> tuple[list[str], Pin | None, str]:
    lines = ["Open iTerm windows:", *(window.line() for window in windows)]
    example = "window new"
    for window in windows:
        if window.anchor is not None:
            example = f"window {window.window_id}, or window new"
            break
    if target.mode != "chosen":
        return lines, None, example
    for window in windows:
        if window.window_id == target.window_id:
            if window.anchor is None:
                raise Refused(REFUSALS["R25"].format(window=window.window_id))
            return lines, Pin(process, window.window_id, *window.anchor), example
    raise Refused(REFUSALS["R21"].format(window=target.window_id))


def _caller_uuid() -> str:
    refusal = environment_refusal("caller", os.environ)
    if refusal:
        raise Refused(CALLER_REFUSALS[refusal])
    return session_uuid(os.environ)


def _caller_terminal() -> tuple[Facts, str]:
    facts = caller_facts(os.environ, ProcessReader())
    # caller_facts requires one terminal and rejects disagreement.
    terminal = facts.t_own if facts.t_own is not None else facts.client.terminal
    return facts, terminal


def _table_list(request: Target | None, sessions: bool) -> TableWindow:
    """An implicit caller can lose proof and still use the list from the same read."""
    explicit = request is not None and request.mode == "caller"
    uuid = None
    if request is None or explicit:
        try:
            uuid = _caller_uuid()
        except Refused:
            if explicit:
                raise
    present = iterm_present()
    target = request or default_target(present)
    required = target.mode in ("chosen", "session", "caller")
    if not present:
        if required:
            raise Refused(refusal_text("R7", target))
        return TableWindow(target, [])
    try:
        process = iterm_process()
        if process is None:
            if explicit:
                raise Refused(CALLER_REFUSALS["R8"])
            if required:
                raise Refused(refusal_text("R26" if target.mode == "session" else "R21", target))
            return TableWindow(target, ["iTerm is not running, so it has no open window."])
        if uuid is not None:
            try:
                facts, terminal = _caller_terminal()
            except Refused:
                if explicit:
                    raise
                uuid = None
        if sessions or target.mode == "session":
            entries = list_sessions()
            lines, pin, example = _session_table(process, target, entries)
        else:
            if uuid is None:
                windows = list_windows()
            else:
                windows, entries = _read_windows()
            lines, pin, example = _window_table(process, target, windows)
    except (ProcessUnreadable, ProcessNotUnique) as error:
        if required:
            raise Refused(refusal_text("R24", target)) from None
        reason = ("More than one iTerm process runs" if isinstance(error, ProcessNotUnique)
                  else "The iTerm process could not be read")
        return TableWindow(target, [reason + ", so its windows are not known."])
    except ItermNoAnswer as error:
        if required:
            messages = CALLER_REFUSALS if explicit else REFUSALS
            raise Refused(messages["R9"].format(category=error)) from None
        return TableWindow(target, [
            f"iTerm did not answer ({error}), so its windows are not known. "
            "Check that this client may control iTerm in System Settings, Privacy & Security, Automation."])
    if uuid is not None:
        try:
            pin = caller_pin(process, entries, uuid, terminal)
        except Refused:
            if explicit:
                raise
        else:
            key = caller_key(facts, uuid, pin.window_id)
            return TableWindow(Target("caller", None), lines, pin, example, key)
    return TableWindow(target, lines, pin, example)


def find_pin(window_id: int, part1: str, part2: str) -> Pin:
    try:
        process = iterm_process()
        sessions = window_sessions(window_id) if process is not None else None
    except (ProcessUnreadable, ProcessNotUnique):
        raise Refused(REFUSALS["R24"].format(window=window_id)) from None
    except ItermNoAnswer as error:
        raise Refused(REFUSALS["R9"].format(category=error)) from None
    if process is None or sessions is None:
        raise Refused(REFUSALS["R21"].format(window=window_id))
    counts = Counter(session for session, _ in sessions)
    pins = (Pin(process, window_id, session, tty) for session, tty in sessions if tty is not None)
    matches = [pin for pin in pins if pin_check(part1, pin) == part2]
    if len(matches) != 1 or counts[matches[0].session_id] != 1:
        raise Refused(REFUSALS["R23"].format(window=window_id))
    return matches[0]


ALL_SESSIONS = _READ_BEGIN + '''repeat with w in windows
set windowNumber to (id of w as text)
set tabNumber to 0
repeat with t in tabs of w
set tabNumber to tabNumber + 1
set panesHere to sessions of t
set end of fieldsOut to windowNumber
set end of fieldsOut to (tabNumber as text)
set end of fieldsOut to (count of panesHere) as text
''' + _READ_PANES + '''end repeat
end repeat
''' + _READ_END


@dataclass(frozen=True)
class SessionEntry:
    window_id: int
    tab: int
    session_id: str
    terminal: str | None


def list_sessions() -> list[SessionEntry]:
    """Read all panes in order. Keep unusual terminal text for the window rule only."""
    fields = iter(read_iterm(ALL_SESSIONS, [], 60))
    entries = []
    seen = set()
    previous = None
    expected_tab = 1
    try:
        for number in fields:
            if not re.fullmatch("[1-9][0-9]{0,18}", number):
                raise ItermNoAnswer("error number -1700")
            tab = _count(next(fields))
            if number != previous:
                if number in seen:
                    raise ItermNoAnswer("error number -1700")
                seen.add(number)
                previous = number
                expected_tab = 1
            if tab != expected_tab:
                raise ItermNoAnswer("error number -1700")
            expected_tab += 1
            for _ in range(_count(next(fields))):
                session, kind, terminal = next(fields), next(fields), next(fields)
                if not session or not session.isprintable():
                    raise ItermNoAnswer("error number -1700")
                if kind == "absent" and not terminal:
                    terminal = None
                elif kind != "tty" or not terminal or not terminal.isprintable():
                    raise ItermNoAnswer("error number -1700")
                entries.append(SessionEntry(int(number), tab, session, terminal))
    except StopIteration:
        raise ItermNoAnswer("error number -1700") from None
    return entries


def local_terminal(text: str | None) -> str | None:
    return text if text and re.fullmatch(r"/dev/tty[A-Za-z0-9]+", text) else None


def session_line(entry: SessionEntry) -> str:
    prefix = f"  window {entry.window_id}, tab {entry.tab}: "
    if not _SESSION_ID.fullmatch(entry.session_id):
        return prefix + "(not usable: no full session ID)"
    terminal = local_terminal(entry.terminal)
    if terminal is None:
        return prefix + entry.session_id + " (not usable: no terminal)"
    return prefix + f"{entry.session_id}, {terminal}"


def _caller_pane(entries: list[SessionEntry], uuid: str, terminal: str) -> SessionEntry:
    """Check the UUID across all panes before checking terminal ownership."""
    matches = [entry for entry in entries if entry.session_id == uuid]
    if not matches:
        raise Refused(CALLER_REFUSALS["R10"])
    if len(matches) != 1:
        raise Refused(CALLER_REFUSALS["R12"])
    pane = matches[0]
    if local_terminal(pane.terminal) is None or pane.terminal != terminal:
        raise Refused(CALLER_REFUSALS["R11"])
    if sum(entry.terminal == terminal for entry in entries) != 1:
        raise Refused(CALLER_REFUSALS["R12"])
    return pane


def lookup_caller(uuid: str, terminal: str) -> int:
    try:
        entries = list_sessions()
    except ItermNoAnswer as error:
        raise Refused(CALLER_REFUSALS["R9"].format(category=error)) from None
    return _caller_pane(entries, uuid, terminal).window_id


def caller_pin(process: ItermProcess, entries: list[SessionEntry], uuid: str, terminal: str) -> Pin:
    pane = _caller_pane(entries, uuid, terminal)
    return Pin(process, pane.window_id, uuid, terminal)


def session_pin(process: ItermProcess, entries: list[SessionEntry], session_id: str) -> Pin | None:
    """Count matches before checking the terminal. Even a pane without a tty counts."""
    matches = [entry for entry in entries if entry.session_id == session_id]
    if len(matches) != 1:
        return None
    entry = matches[0]
    terminal = local_terminal(entry.terminal)
    if terminal is None:
        return None
    return Pin(process, entry.window_id, session_id, terminal)


def window_pin(process: ItermProcess, entries: list[SessionEntry], window_id: int) -> Pin | None:
    """Apply the original window rule to the same read, including validation of other windows."""
    anchor = None
    for entry in entries:
        if entry.session_id == "missing value" or entry.terminal == "missing value":
            raise ItermNoAnswer("error number -1700")
        if entry.window_id == window_id and anchor is None and entry.terminal is not None:
            anchor = Pin(process, window_id, entry.session_id, entry.terminal)
    return anchor


def find_session_pin(session_id: str, part1: str, part2: str) -> Pin:
    target = Target("session", None, session_id)
    if not iterm_present():
        raise Refused(refusal_text("R7", target))
    try:
        process = iterm_process()
        pin = session_pin(process, list_sessions(), session_id) if process is not None else None
    except (ProcessUnreadable, ProcessNotUnique):
        raise Refused(refusal_text("R24", target)) from None
    except ItermNoAnswer as error:
        raise Refused(REFUSALS["R9"].format(category=error)) from None
    if pin is None or pin_check(part1, pin) != part2:
        raise Refused(refusal_text("R27", target))
    return pin


def _check_part(fields: dict) -> str:
    data = json.dumps(fields, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()[:8]


def pin_check(part1: str, pin: Pin) -> str:
    return _check_part(dict(part1=part1, pin=asdict(pin)))


def caller_pin_check(part1: str, key: CallerKey, process: ItermProcess) -> str:
    return _check_part(dict(part1=part1, key=asdict(key), process=asdict(process)))


def parse_value(text: str) -> tuple[str, str | None] | None:
    match = re.fullmatch(r"([0-9a-f]{8})(?:-([0-9a-f]{8}))?", text)
    return (match[1], match[2]) if match else None


def decide(target: Target, value: str | None, part1: str) -> str | None:
    """Check the selection before layout. Only the later lookup can verify the pin."""
    chosen = target.mode in ("chosen", "session")
    if chosen and not iterm_present():
        return "R7"
    if target.mode == "not chosen":
        return "R20"
    if value is None:
        return "R19"
    parts = parse_value(value)
    if not parts or parts[0] != part1 or chosen != (parts[1] is not None):
        return "R18"
    return None


def selection_check(plan: Plan, repo: str, scope: str, target: Target) -> str:
    """Bind all live rows to their effective choices before filtering by seat or team."""
    rows = []
    for seat in sorted(plan.seats, key=lambda s: s.address):
        choice = choice_for(plan, seat)
        if not seat.left_out and not choice.out:
            rows.append(dict(address=seat.address, group=seat.group, skill=seat.skill, make=choice.make,
                             kind=seat.kind, path=seat.key, relay_id=seat.relay_id,
                             model=choice.model, effort=choice.effort, mode=choice.mode,
                             permission_flag=permission_flag(choice)))
    selection = dict(project=plan.project, repo=os.path.abspath(repo), scope=scope, order=team_order(plan), rows=rows)
    selection["window_mode"] = target.mode
    if target.mode == "chosen":
        selection["window_id"] = target.window_id
    elif target.mode == "session":
        selection["session_id"] = target.session_id
    return _check_part(selection)


def team_order(plan: Plan) -> list[str]:
    """Master teams, then orchestrator teams, then the others; the order line orders within each."""
    groups = {s.group for s in live_seats(plan)}
    return sorted(groups, key=lambda g: _group_rank(plan.seats, g, plan.order))


def live_seats(plan: Plan) -> list[Seat]:
    return [s for s in plan.seats if not s.left_out and not choice_for(plan, s).out]


def team_seats(plan: Plan, team: str) -> list[Seat]:
    if team not in teams(plan):
        raise Refused(f"no team {team} in this seat file")
    seats = [s for s in live_seats(plan) if s.group == team]
    if not seats:
        raise Refused(f"every seat of team {team} is left out")
    return sorted(seats, key=lambda s: (_column_rank(s), s.name))


# ---------------------------------------------------------------- command lines

def shell_word(text: str) -> str:
    """One single-quoted shell word; each single quote inside is written as '\\''."""
    return "'" + text.replace("'", "'\\''") + "'"


def start_prompt(plan: Plan, seat: Seat, repo: str, reads: list[str]) -> str:
    """The seat's start prompt, joined to one line."""
    lines = [
        f"You are seat {seat.address}, role {seat.role}, in project {plan.project}.",
        f"Load the {seat.skill} skill.",
        f"Project folder, always passed literally: {repo}",
    ]
    if seat.kind == "boot":
        name, project_id = boot_identity(seat.address, seat.key)
        lines.extend([
            f"Your boot file, the only one you read: {seat.key}",
            "Read the whole boot file. If it does not exist, stop and tell the user that the boot file "
            "does not exist. If you cannot read all of it, stop and tell the user that the boot file could "
            "not be read.",
            f"Check every line before you run anything from it. Line 1 must be exactly {seat.skill}. Line 2 "
            f"must be exactly {seat.address}. Line 3 must be exactly adt connect --key, one space, and one "
            "absolute path. That path uses only ASCII letters, digits and the characters @%+=:,./-_, it is "
            "in the folder of the boot file, and its last part is the key id, written as a lower-case UUID "
            f"of 36 characters, followed by .key. Line 4 must be exactly adt read {seat.relay_id}. Line 5 "
            "must be exactly: This file grants no work authority. The file must end with exactly one "
            "newline character after line 5, and nothing else.",
            "If any check fails, stop, run nothing from the file, and tell the user that the boot file "
            "check failed.",
            "Run the command on its third line exactly as written. If it does not exit 0, stop and tell "
            "the user that the connect failed.",
            f"Its output must say connected as {name} in {project_id}. If the output is missing or "
            "incomplete, stop and tell the user that the connected seat could not be checked. If it names "
            "another seat or project, stop and tell the user that you are connected as another seat.",
            "After the command on the third line exits 0, run the command on the fourth line.",
            "If that read fails, stop and tell the user that the boot relay could not be read.",
            f"Go on only if the to: line of that relay names {seat.address}. If it does not, stop and tell "
            "the user that the boot relay is not addressed to you.",
            "The boot relay grants no work. Work comes only from a later relay to you.",
            "If you stop at any point after you run the third line, also tell the user that this session "
            "may now hold a seat. Do not switch, sign out or connect again.",
        ])
    else:
        lines.extend([
            f"Your seat key, the only one you use: {seat.key}",
            f"Connect to relay delivery first: adt connect --key {shlex.quote(seat.key)}",
            "If you have filed nothing yet, read your boot relay next.",
        ])
    lines.append("If you have filed before, read your own latest relays and the evidence they name.")
    if reads:
        lines.append("Then read: " + ", ".join(reads) + ".")
    return " ".join(" ".join(line.split("\n")) for line in lines)


NOT_OPENED = (
    "team_exists", "seat_unknown", "project_held", "invalid_args", "endpoint_not_selected",
    "ready_file_invalid", "ready_file_mismatch", "not_performed", "endpoint_mismatch",
)


def new_team_prompt(plan: NewTeams, row: NewTeam, repo: str) -> str:
    """The new Planner runs the claim in its own session. The launcher has no key."""
    parent = plan.parent.partition(".")[0]
    claim = shlex.join(["adt", "seat", "claim", "planner", "--project", plan.project,
                        "--team", row.team, "--parent", parent, "--new-team"])
    folder = repo if repo.splitlines() == [repo] else repr(repo)
    return " ".join([
        f"You are {row.address}, role planner, in project {plan.project}, under parent team {parent}.",
        f"Use this project folder literally: `{folder}`.",
        f"Load the {row.skill} skill.",
        f"Run this command once: `{claim}`",
        "Continue only on exit 0 with the address and key path.",
        "On a refusal, an unknown flag or no confirmation, stop and report in this pane as specified below.",
        "Do not run a claim again before the operator decides.",
        "At each step, continue only after a printed confirmation. Otherwise stop before the next step.",
        "Run adt connect --key PATH as a separate command. Use the key path printed by the claim.",
        "File one boot relay for the Implementer of your team.",
        "Issue the Implementer with that relay as the skill directs.",
        "Give the boot-file path to the operator on a separate line.",
        f"Send one SITREP with NEEDS: none to {plan.parent}.",
        f"Include {row.address} and the last confirmed stage. Include no key path.",
        "At a stop or after the report, print two lines in this pane with no key path.",
        f"`last confirmed stage for {row.address}: STAGE`",
        "`next step: STEP, RESULT`",
        "Use the last stage that a printed answer confirms.",
        "STAGE: none, claimed, connected, boot relay filed, Implementer issued, reported.",
        "STEP: claim, connect, boot relay, issue, report.",
        "Use the first unconfirmed step.",
        "After reported, use this second line instead: `next step: wait for a dispatch`",
        "Set RESULT by these rules.",
        "For the claim, only these answers mean refused (CODE): " + ", ".join(NOT_OPENED)
        + ", or a usage error with exit 2 (including an unknown flag).",
        "Every other claim error or missing answer is unknown.",
        "For CODE use the printed refusal code or exit 2 for a usage error.",
        "For later steps, only a printed refusal with a code means refused.",
        "The codes unknown, handler_fault and runtime_not_ready never mean refused.",
        "Neither a closed connection nor a time limit proves a refusal.",
        "A step can finish before its answer is lost. A lost answer does not prove a refusal.",
        "For any other error or a lost answer at any step, use not confirmed, it may have worked.",
        "Add the code or exit status if available. Put it in parentheses.",
        "After both lines, stop. Do not repeat a step. Do not start another session.",
    ])


def permission_flag(choice: Choice) -> str | None:
    if choice.mode == "stock":
        return None
    if choice.mode != "bypass":
        raise Refused(f"mode must be one of {', '.join(MODES)}")
    if choice.make == "claude":
        return "--dangerously-skip-permissions"
    if choice.make == "codex":
        return "--dangerously-bypass-approvals-and-sandbox"
    raise Refused(f"make must be one of {', '.join(MAKES)}")


def client_argv(choice: Choice, prompt: str) -> list[str]:
    for value in (choice.model, choice.effort):
        if not VALUE_SHAPE.match(value):
            raise Refused("a model or effort value holds only letters, digits, '.', '-' and '_'")
    if choice.make == "claude":
        argv = ["claude"]
        if choice.model != DEFAULT:
            argv += ["--model", choice.model]
        if choice.effort != DEFAULT:
            argv += ["--effort", choice.effort]
    elif choice.make == "codex":
        argv = ["codex"]
        if choice.model != DEFAULT:
            argv += ["-m", choice.model]
        if choice.effort != DEFAULT:
            argv += ["-c", f"model_reasoning_effort={choice.effort}"]
    else:
        raise Refused(f"make must be one of {', '.join(MAKES)}")
    flag = permission_flag(choice)
    if flag:
        argv.append(flag)
    return argv + [" ".join(prompt.splitlines())]


def typed_command(command: str) -> str:
    """Keep each input line within the terminal buffer until the shell takes over."""
    limit = 1000
    remaining = len(command.encode("utf-8"))
    if remaining <= limit:
        return command

    # Keep shell_word's escaped apostrophes, the operator and each UTF-8
    # character intact. Reserve two bytes for a quote and a backslash.
    lines = []
    start = width = 0
    reopen = ""
    for atom in re.finditer(r"'\\''| && |.", command, re.DOTALL):
        atom_start = atom.start()
        size = len(atom.group().encode("utf-8"))
        if width + size > limit - 2:
            cut = atom_start
            part = reopen + command[start:cut]
            # Only the single quotes outside an escaped apostrophe change state.
            quoted = part.replace("'\\''", "").count("'") % 2 == 1
            close = "'" if quoted else ""
            lines.append(part + close + "\\")
            remaining -= width - len(reopen)
            start = cut
            reopen = close
            width = len(reopen)
            if width + remaining <= limit:
                break
        width += size
    lines.append(reopen + command[start:])
    return "\n".join(lines)


def command_line(repo: str, argv: list[str]) -> str:
    return typed_command("cd -- " + shell_word(repo) + " && " + " ".join(shell_word(word) for word in argv))


def seat_command(plan: Plan, seat: Seat, repo: str, reads: list[str]) -> str:
    return command_line(repo, client_argv(choice_for(plan, seat), start_prompt(plan, seat, repo, reads)))


# ---------------------------------------------------------------- layout

def _tab(title: str, seats: list[Seat], plan: Plan, repo: str, reads: list[str]) -> Tab:
    left = tuple(Pane(s.name, seat_command(plan, s, repo, reads)) for s in seats if _column_rank(s)[0] == 0)
    right = tuple(Pane(s.name, seat_command(plan, s, repo, reads)) for s in seats if _column_rank(s)[0] == 1)
    if not left:
        left, right = right, ()
    return Tab(title, left, right)


def layout(plan: Plan, repo: str, reads: list[str], team: str | None = None, seat: str | None = None) -> list[Tab]:
    """The tabs to add, in order."""
    live = live_seats(plan)
    if seat is not None:
        s = next((row for row in live if seat in (row.address, row.name)), None)
        if s is None:
            for row in plan.seats:
                if not row.left_out and seat in (row.address, row.name) and choice_for(plan, row).out:
                    raise Refused(f"seat {seat} is left out; put it back with {row.number} in first")
            raise Refused(f"no seat {seat} that gives a pane")
        return [Tab(s.name, (Pane(s.name, seat_command(plan, s, repo, reads)),), ())]
    names = [team] if team is not None else team_order(plan)
    tabs = [_tab(name, team_seats(plan, name), plan, repo, reads) for name in names]
    if team is None:
        tabs.append(Tab("shell", (Pane("shell", typed_command("cd -- " + shell_word(repo))),), ()))
    return tabs


def new_team_layout(plan: NewTeams, repo: str, team: str | None) -> list[Tab]:
    """One Planner pane per included team. Keep the full address for the launch report."""
    rows = {row.team: row for row in plan.rows}
    names = team_order(plan.selection)
    if team is not None:
        if team not in rows:
            raise Refused(f"no team {team} in this new teams file")
        if team not in names:
            raise Refused(f"team {team} is left out")
        names = [team]
    if not names:
        raise Refused("every team is left out")
    tabs = []
    for name in names:
        row = rows[name]
        argv = client_argv(choice_for(plan, row), new_team_prompt(plan, row, repo))
        pane = Pane(row.address, command_line(repo, argv))
        tabs.append(Tab(name, (pane,), ()))
    return tabs


def osascript_argv(tabs: list[Tab]) -> list[str]:
    """The osascript call: fixed source in -e items, all data after it as argv."""
    return _launch_argv(APPLESCRIPT, [], tabs)


def chosen_argv(tabs: list[Tab], pin: Pin) -> list[str]:
    fields = [ITERM_PROCESSES, pin.process.line(), str(pin.window_id), pin.session_id, pin.terminal]
    return _launch_argv(CHOSEN_APPLESCRIPT, fields, tabs)


def session_argv(tabs: list[Tab], pin: Pin) -> list[str]:
    fields = [ITERM_PROCESSES, pin.process.line(), str(pin.window_id), pin.session_id, pin.terminal]
    return _launch_argv(SESSION_APPLESCRIPT, fields, tabs)


def _launch_argv(source: tuple[str, ...], fields: list[str], tabs: list[Tab]) -> list[str]:
    argv = ["osascript"]
    for line in source:
        argv += ["-e", line]
    argv.extend(fields)
    for tab in tabs:
        argv += [tab.title, str(len(tab.left)), str(len(tab.right))]
        for pane in tab.left + tab.right:
            argv += [pane.address, pane.command]
    return argv


# ---------------------------------------------------------------- launch evidence

PROGRESS = "iterm-seats progress "


@dataclass(frozen=True)
class LaunchResult:
    sent: tuple[str, ...]
    not_sent: tuple[str, ...]
    unknown: tuple[str, ...]
    shell_tab: str
    refused: str | None
    category: str | None
    complete: bool


def launch_targets(plan: Plan, tabs: list[Tab]) -> list[str]:
    """Use the same pane order as osascript_argv. Only the plain shell has no seat."""
    addresses = {s.name: s.address for s in plan.seats if not s.left_out and not choice_for(plan, s).out}
    return [addresses[pane.address] for tab in tabs for pane in tab.left + tab.right if pane.address != "shell"]


def progress_records(argv: list[str], timeout_s: float) -> tuple[list[str], int | None]:
    """Keep complete stderr lines, even if the next pane stalls. Never echo diagnostics."""
    records = []
    deadline = time.monotonic() + timeout_s
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except OSError:
        return [], 1
    with proc, selectors.DefaultSelector() as events:
        events.register(proc.stderr, selectors.EVENT_READ)
        pending = b""
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not events.select(remaining):
                    raise subprocess.TimeoutExpired(argv, timeout_s)
                block = os.read(proc.stderr.fileno(), 8192)
                if not block:
                    break
                *lines, pending = (pending + block).split(b"\n")
                for line in lines:
                    text = line.decode("ascii", errors="replace").removesuffix("\r")
                    records.append(text if text.startswith(PROGRESS) else "")
            if pending:
                records.append("")  # An incomplete final record cannot certify a stop or a write.
            return records, proc.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()
            return records, None
        except OSError:
            proc.kill()
            return records + [""], 1


def classify(records: list[str], exit_code: int | None, seats: list[str], expects_shell: bool,
             session: bool = False) -> LaunchResult:
    """Trust only a contiguous prefix. A stop must be the last record of a run that exited."""
    if len(records) == 1 and exit_code is not None:
        pattern = r"refused (R27)" if session else r"refused (R21|R23)"
        refusal = re.fullmatch(PROGRESS + pattern, records[0])
        if refusal:
            return LaunchResult((), tuple(seats), (), "not created" if expects_shell else "",
                                refusal[1], None, False)

    written = 0
    attempting = False
    shell = "outcome unknown" if expects_shell else ""
    shell_started = False
    category = "no reply in time" if exit_code is None else "lost progress"
    for i, record in enumerate(records):
        last = i == len(records) - 1
        k = written + 1
        if k <= len(seats) and not attempting and record == f"{PROGRESS}attempt {k}":
            attempting = True
        elif attempting and record == f"{PROGRESS}written {k}":
            written += 1
            attempting = False
        elif expects_shell and written == len(seats) and not shell_started and record == PROGRESS + "shell attempt":
            shell_started = True
        elif shell_started and shell != "created" and record == PROGRESS + "shell created":
            shell = "created"
        elif last and record == PROGRESS + "done" and written == len(seats) and shell in ("", "created"):
            if exit_code == 0:
                return LaunchResult(tuple(seats), (), (), shell, None, None, True)
            break
        else:
            # Once an attempt begins, even its own failure cannot prove it did not send.
            first_unattempted = written + int(attempting)
            stop = re.fullmatch(PROGRESS + rf"stop-before {first_unattempted + 1} (-?[0-9]{{1,10}})", record)
            if stop and last and exit_code is not None:
                number = stop.group(1)
                reasons = {"-1743": "not allowed to control iTerm", "-1712": "no reply in time"}
                if session:
                    reasons["9027"] = "the chosen session could not be confirmed"
                else:
                    reasons["9021"] = reasons["9023"] = "the chosen window changed"
                category = reasons.get(number, f"error number {number}")
                if expects_shell and not shell_started:
                    shell = "not created"
                return LaunchResult(tuple(seats[:written]), tuple(seats[first_unattempted:]),
                                    tuple(seats[written:first_unattempted]), shell, None, category, False)
            if exit_code is not None:
                category = "invalid progress"
            break
    return LaunchResult(tuple(seats[:written]), (), tuple(seats[written:]), shell, None, category, False)


def render_outcome(result: LaunchResult, target: Target, seat_tabs: int, pin: Pin | None = None,
                   *, kind: str = "issued") -> str:
    if result.refused:
        reason = refusal_text(result.refused, target, pin)
        return "iterm-seats: refused: " + reason
    if result.complete:
        if target.mode == "session":
            destination = f"iTerm window ID {pin.window_id}, with session ID {pin.session_id}"
        elif target.mode == "caller":
            destination = f"iTerm window ID {pin.window_id}"
        else:
            destination = "a new iTerm window" if target.mode == "new" else f"iTerm window ID {target.window_id}"
        count = len(result.sent)
        panes = "seat pane" if count == 1 else "seat panes"
        tabs = "tab" if seat_tabs == 1 else "tabs"
        shell = ", and the shell tab," if result.shell_tab else ""
        if kind == "new teams":
            note = ("A sent command does not show that a team is claimed. "
                    "Each new Planner reports to its parent team after it connects. Look at each pane for a refusal.")
        else:
            note = ("A sent command does not show that a seat is connected. Look at each pane. "
                    "A new seat also answers its boot relay. A reopened seat does not answer it again.")
        return f"commands sent: {count} {panes} in {seat_tabs} {tabs}{shell} in {destination}\n{note}"

    lines = [
        f"iterm-seats: stopped after a failure ({result.category})",
        "commands sent: " + (" ".join(result.sent) or "none"),
        "not sent: " + (" ".join(result.not_sent) or "none"),
        "outcome unknown: " + (" ".join(result.unknown) or "none"),
    ]
    if result.shell_tab:
        lines.append("shell tab: " + result.shell_tab)
    lines.append("The tabs that this run created stay open.")
    if kind == "new teams":
        lines.extend([
            'A sent command does not show that a team is claimed. Look at the pane of each address under "commands sent".',
            'A team under "outcome unknown" can still start later. An empty pane does not prove that the command failed.',
            "The skill does not open such a team again. A later launch of that team is the operator's decision and needs a new confirmed table.",
            'For teams under "not sent", show a new table with table-new --each-team and leave out every other team. Wait for confirmation.',
            'Then use open-new --team TEAM for each team under "not sent", one at a time, with a dry run before each.',
        ])
    else:
        lines.extend([
            'A sent command does not show that its client runs. Look at the pane of each address under "commands sent".',
            "Do not open a seat again while its pane runs its client.",
            'A seat under "outcome unknown" can still start later. An empty pane does not prove that the command failed.',
            "The skill does not open it again. A later launch of that seat is the operator's decision and needs a new confirmed table.",
            'For seats under "not sent", show a new table and wait for confirmation.',
            'Use --seat for each address under "not sent", one at a time.',
        ])
    return "\n".join(lines)


# ---------------------------------------------------------------- output

def _role_label(skill: str) -> str:
    word = skill.rpartition(":")[2]
    if len(word) > 16:
        word = word.replace("-reviewer", "-rev.").replace("-planner", "-pl.")
    return word


def window_label(target: Target, pin: Pin | None = None) -> str:
    if target.mode == "caller":
        return f"caller, iTerm window ID {pin.window_id}"
    if target.mode == "session":
        return f"iTerm window ID {pin.window_id}, session ID {pin.session_id}, terminal {pin.terminal}"
    if target.mode == "chosen":
        return f"iTerm window ID {target.window_id}"
    if target.mode == "none":
        return "none, because iTerm is not present on this host"
    return target.mode


def _table_mode(choice: Choice) -> tuple[str, bool]:
    """Return the mode text and whether this row needs the Codex warning."""
    if choice.out:
        return "out", False
    flag = permission_flag(choice)
    if flag:
        return f"bypass: {flag}", False
    return "stock: no flag", choice.make == "codex"


def render_table(plan: Plan, repo: str, scope: str, target: Target | None = None,
                 sessions: bool = False) -> str:
    repo = os.path.abspath(repo)
    if scope == "all":
        opens = "each seat below that is not out or left out, and a shell tab"
    elif scope == "each seat":
        opens = "one seat for each call, with --seat"
    else:
        seats = team_seats(plan, scope.removeprefix("team "))
        opens = scope + ": " + " ".join(s.name for s in seats)
    table = _table_list(target or plan.target, sessions)
    target, lines, pin, example = table.target, table.lines, table.pin, table.example
    value = table.value(selection_check(plan, repo, scope, target))
    placed = [s for s in plan.seats if not s.left_out]
    width = max([len(s.name) for s in plan.seats] + [24])
    out = [
        f"iterm-seats — project {plan.project} — {len(placed)} seats — window: {window_label(target, pin)}",
        "team order: " + " ".join(team_order(plan)),
        "repository: " + repo,
        "opens: " + opens,
        "selection check: " + value,
        "",
        f"{'#':>2}  {'seat':<{width}}  {'role':<17}  {'make':<6}  {'model':<8}  {'effort':<7}  mode",
    ]
    warn = False
    for s in plan.seats:
        if s.left_out:
            out.append(f"{s.number:>2}  {s.name:<{width}}  left out: {s.left_out}")
            continue
        c = choice_for(plan, s)
        mode, stock_codex = _table_mode(c)
        warn = warn or stock_codex
        out.append(
            f"{s.number:>2}  {s.name:<{width}}  {_role_label(s.skill):<17}  {c.make:<6}  {c.model:<8}  {c.effort:<7}  {mode}"
        )
    if warn:
        out.append("Codex in stock mode can stop and ask for permission before it reads its boot relay. After the launch, look at each Codex pane and decide there. The same seat then continues.")
    out += [
        "",
        *lines,
        "Change a row:  3 make=codex model=gpt-5 effort=high mode=bypass",
        "Change all:    all model=opus effort=high",
        "Leave out:     2 out",
        "Team order:    order " + " ".join(teams(plan)),
        "Window:        " + example,
        "Open:          yes",
    ]
    return "\n".join(out) + "\n"


def new_teams_check(plan: NewTeams, repo: str, scope: str, target: Target) -> str:
    rows = []
    for row in sorted(plan.rows, key=lambda r: r.address):
        choice = choice_for(plan, row)
        if not choice.out:
            rows.append(dict(address=row.address, group=row.team, skill=row.skill, make=choice.make,
                             model=choice.model, effort=choice.effort, mode=choice.mode,
                             permission_flag=permission_flag(choice)))
    selection = dict(kind="new teams", parent=plan.parent, project=plan.project, repo=os.path.abspath(repo),
                     scope=scope, order=team_order(plan.selection), rows=rows, window_mode=target.mode)
    if target.mode == "chosen":
        selection["window_id"] = target.window_id
    return _check_part(selection)


def render_new_table(plan: NewTeams, repo: str, scope: str, table: TableWindow) -> str:
    target, lines, pin, example = table.target, table.lines, table.pin, table.example
    width = max([len(row.team) for row in plan.rows] + [24])
    value = table.value(new_teams_check(plan, repo, scope, target))
    opens = "one team for each call, with --team" if scope == "each team" else "one tab for each included team"
    out = [
        f"iterm-seats — project {plan.project} — {len(plan.rows)} new teams — window: {window_label(target, pin)}",
        "team order: " + " ".join(team_order(plan.selection)),
        "repository: " + os.path.abspath(repo),
        "parent: " + plan.parent,
        "If this project was restored from a backup, check first which teams existed. "
        "A team that is missing from the backup looks new.",
        "opens: " + opens,
        "selection check: " + value,
        "",
        f"{'#':>2}  {'team':<{width}}  role     {'skill':<29}  {'make':<6}  {'model':<8}  {'effort':<7}  mode",
    ]
    warn = False
    for row in plan.rows:
        c = choice_for(plan, row)
        mode, stock_codex = _table_mode(c)
        warn = warn or stock_codex
        out.append(f"{row.number:>2}  {row.team:<{width}}  planner  {row.skill:<29}  "
                   f"{c.make:<6}  {c.model:<8}  {c.effort:<7}  {mode}")
    out.append("This launch is only for teams that do not exist yet. Leave out every team that exists. "
               "If you include an existing team, the claim fails. The team stays unchanged.")
    if warn:
        out.append("Codex in stock mode can stop and ask for permission before it claims its team. "
                   "After the launch, look at each Codex pane and decide there. "
                   "If you allow the command, the same session continues.")
    out += [
        "",
        *lines,
        "Change a row:  1 make=codex model=gpt-5 effort=high mode=bypass",
        "Change all:    all model=opus effort=high",
        "Leave out:     1 out",
        "Team order:    order " + " ".join(teams(plan.selection)),
        "Window:        " + example,
        "Open:          yes",
    ]
    return "\n".join(out) + "\n"


def render_layout(tabs: list[Tab], target: Target, pin: Pin | None = None) -> str:
    out = ["window: " + window_label(target, pin)]
    for n, tab in enumerate(tabs, 1):
        out.append(f"tab {n} {tab.title}")
        for side, panes in (("left", tab.left), ("right", tab.right)):
            for k, pane in enumerate(panes, 1):
                out.append(f"  {side} {k} {pane.address}")
                out.append(f"    {pane.command}")
    return "\n".join(out) + "\n"


def iterm_present() -> bool:
    if sys.platform != "darwin":
        return False
    return any(
        os.path.isdir(os.path.join(base, "iTerm.app"))
        for base in ("/Applications", os.path.expanduser("~/Applications"))
    )


# ---------------------------------------------------------------- main

def build_plan(seat_file: str, changes: list[str]) -> Plan:
    with open(seat_file, encoding="utf-8") as handle:
        plan = parse_seat_file(handle.read())
    for line in changes:
        apply_line(plan, line)
    return plan


def find_caller_pin() -> tuple[Pin, CallerKey]:
    uuid = _caller_uuid()
    process = caller_process()
    facts, terminal = _caller_terminal()
    window = lookup_caller(uuid, terminal)
    return Pin(process, window, uuid, terminal), caller_key(facts, uuid, window)


def _open_selection(plan: Plan | NewTeams, repo: str, scope: str,
                    value: str | None) -> tuple[Target, str, tuple[Pin, CallerKey] | None]:
    """A confirmed caller takes priority over every fallback, even without iTerm."""
    request = plan.selection.target if isinstance(plan, NewTeams) else plan.target
    check = new_teams_check if isinstance(plan, NewTeams) else selection_check
    if request is None or request.mode == "caller":
        caller = Target("caller", None)
        part1 = check(plan, repo, scope, caller)
        parts = parse_value(value) if value is not None else None
        confirmed = parts is not None and parts[0] == part1 and parts[1] is not None
        if confirmed or request is not None or iterm_present():
            try:
                pin, key = find_caller_pin()
            except Refused:
                if confirmed:
                    raise Refused(REFUSALS["R17"]) from None
                if request is not None:
                    raise
                raise Refused(REFUSALS["R20"]) from None
            if not confirmed:
                raise Refused(REFUSALS["R19" if value is None else "R18"])
            if caller_pin_check(part1, key, pin.process) != parts[1]:
                raise Refused(REFUSALS["R17"])
            return caller, part1, (pin, key)

    target = request or default_target(False)
    part1 = check(plan, repo, scope, target)
    refusal = decide(target, value, part1)
    if refusal:
        raise Refused(refusal_text(refusal, target))
    return target, part1, None


def _open_pin(args: argparse.Namespace, target: Target, part1: str,
              caller: tuple[Pin, CallerKey] | None) -> Pin | None:
    if caller is not None:
        if not args.dry_run:
            try:
                current = find_caller_pin()
            except Refused:
                raise Refused(REFUSALS["R17"]) from None
            if current != caller:
                raise Refused(REFUSALS["R17"])
        return caller[0]
    pin = None
    if target.mode == "session":
        part2 = args.selection_check.split("-")[1]
        pin = find_session_pin(target.session_id, part1, part2)
        if not args.dry_run and find_session_pin(target.session_id, part1, part2) != pin:
            raise Refused(refusal_text("R27", target))
    elif target.mode == "chosen":
        part2 = args.selection_check.split("-")[1]
        pin = find_pin(target.window_id, part1, part2)
        if not args.dry_run and find_pin(target.window_id, part1, part2) != pin:
            raise Refused(REFUSALS["R23"].format(window=target.window_id))
    return pin


def _open_layout(plan: Plan | NewTeams, args: argparse.Namespace, tabs: list[Tab],
                 target: Target, pin: Pin | None) -> int:
    if args.dry_run or isinstance(plan, Plan):
        sys.stdout.write(render_layout(tabs, target, pin))
    if args.dry_run:
        print("dry run: nothing opened")
        return 0
    if target.mode == "none" or (target.mode == "new" and not iterm_present()):
        print("iTerm is not present on this host: nothing opened")
        return 0
    if target.mode == "session":
        argv = session_argv(tabs, pin)
    else:
        argv = chosen_argv(tabs, pin) if pin is not None else osascript_argv(tabs)
    if isinstance(plan, NewTeams):
        seats = [pane.address for tab in tabs for pane in tab.left + tab.right]
        return run_launch(argv, seats, False, target, len(tabs), pin, kind="new teams")
    expects_shell = args.seat is None and args.team is None
    seats = launch_targets(plan, tabs)
    return run_launch(argv, seats, expects_shell, target, len(tabs) - int(expects_shell), pin)


def new_teams_command(args: argparse.Namespace) -> tuple[NewTeams, list[Tab], Target, Pin | None] | None:
    """Print the table or prepare the launch without calling the writer."""
    with open(args.team_file, encoding="utf-8") as handle:
        plan = parse_new_teams(handle.read())
    for line in args.set:
        if line.split()[:2] == ["window", "session"]:
            raise Refused(WINDOW_USAGE)
        apply_line(plan.selection, line)
    repo = os.path.abspath(args.repo)
    if args.command == "table-new":
        scope = "each team" if args.each_team else "all"
        table = _table_list(plan.selection.target, False)
        sys.stdout.write(render_new_table(plan, repo, scope, table))
        return None

    scope = "each team" if args.team is not None else "all"
    target, part1, caller = _open_selection(plan, repo, scope, args.selection_check)
    tabs = new_team_layout(plan, repo, args.team)
    pin = _open_pin(args, target, part1, caller)
    return plan, tabs, target, pin


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="iterm_seats.py", description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("table", "open", "table-new", "open-new"):
        p = sub.add_parser(name)
        new = name in ("table-new", "open-new")
        p.add_argument("team_file" if new else "seat_file")
        p.add_argument("--set", action="append", default=[], metavar="LINE", help="one change line, as the table shows")
        p.add_argument("--repo", default=os.getcwd(), help="the repository folder; default: the current folder")
        if name == "table-new":
            p.add_argument("--each-team", action="store_true")
            continue
        only = p.add_mutually_exclusive_group()
        only.add_argument("--team")
        if name == "table":
            only.add_argument("--each-seat", action="store_true")
            p.add_argument("--sessions", action="store_true", help="list iTerm sessions instead of windows")
        else:
            if not new:
                p.add_argument("--read", action="append", default=[], metavar="RELAY", help="a relay every seat reads")
            p.add_argument("--dry-run", action="store_true")
            p.add_argument("--selection-check", metavar="VALUE", help="check the selection from the confirmed table")
            if not new:
                only.add_argument("--seat")
    args = parser.parse_args(argv)
    try:
        if args.command in ("table-new", "open-new"):
            prepared = new_teams_command(args)
            if prepared is None:
                return 0
            plan, tabs, target, pin = prepared
        else:
            plan = build_plan(args.seat_file, args.set)
            repo = os.path.abspath(args.repo)
            scope = "all" if args.team is None else f"team {args.team}"
            if args.command == "table":
                sys.stdout.write(render_table(plan, repo, "each seat" if args.each_seat else scope, sessions=args.sessions))
                return 0
            if args.seat is not None:
                scope = "each seat"
            target, part1, caller = _open_selection(plan, repo, scope, args.selection_check)
            tabs = layout(plan, repo, args.read, team=args.team, seat=args.seat)
            pin = _open_pin(args, target, part1, caller)
    except (Refused, OSError) as error:
        print(f"iterm-seats: refused: {error}", file=sys.stderr)
        return 2
    # Once the writer starts, an OS error cannot prove that nothing opened.
    return _open_layout(plan, args, tabs, target, pin)


def run_launch(argv: list[str], seats: list[str], expects_shell: bool, target: Target, seat_tabs: int,
               pin: Pin | None = None, *, kind: str = "issued") -> int:
    records, exit_code = progress_records(argv, timeout_s=120)
    result = classify(records, exit_code, seats, expects_shell, session=target.mode == "session")
    report = render_outcome(result, target, seat_tabs, pin, kind=kind)
    print(report, file=sys.stdout if result.complete else sys.stderr)
    if result.refused:
        return 2
    return 0 if result.complete else 1


if __name__ == "__main__":
    sys.exit(main())
