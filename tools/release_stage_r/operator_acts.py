"""Run only checked product acts with the operator on the native terminal."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from .rows import StepRecord
from .write_scope import permit_r10_child

# Only the two synthetic producers stop after filing their final notices.
_FIXTURE_TEAMS = {'r10-fixture': 'r10fixture', 'r10-undo': 'r10undo'}
QUESTIONS = {
    'store-migration-team-prompt': ('team', 'f'),
    'store-migration-yes-prompt': ('project', 'yes'),
}

_CHECKED = (
    ("store", "migrate", "start"),
    ("store", "migrate", "continue"),
    ("store", "migrate", "undo"),
    ("store", "unmark"),
)


def has_terminal():
    if not sys.stdin.isatty():
        return False
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError:
        return False
    os.close(fd)
    return True


# The child must not read from the terminal before it is foreground.
# This latch sends one byte, not terminal input or an operator answer.
_FOREGROUND_EXEC = """
import os, sys
fd = int(sys.argv[1])
go = os.read(fd, 1)
os.close(fd)
if go != b"1":
    sys.exit(125)
os.execv(sys.argv[2], sys.argv[2:])
"""


def _foreground(tty, group):
    # tcsetpgrp must also work when reclaiming the terminal from a child.
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTTOU})
    try:
        os.tcsetpgrp(tty, group)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def _signal_group(group, sig):
    try:
        os.killpg(group, sig)
    except (ProcessLookupError, PermissionError):
        # A privileged descendant can remain after our direct child exits.
        # A denied signal must not replace the original exception.
        return False
    return True


def _stop_group(proc):
    try:
        if _signal_group(proc.pid, signal.SIGTERM):
            # Give the CLI and sudo monitor a short chance to close their own
            # children. Escalate even if the CLI already exited.
            time.sleep(0.2)
            _signal_group(proc.pid, signal.SIGKILL)
    finally:
        proc.wait()


def _observe_line(proc, expected):
    # Observe stdout only. The child still reads directly from the terminal.
    matched = False
    pending = bytearray()
    while True:
        data = os.read(proc.stdout.fileno(), 4096)
        if not data:
            break
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
        for byte in data:
            if byte == 10:
                matched |= pending == expected
                pending.clear()
            elif len(pending) <= len(expected):
                pending.append(byte)
    return proc.wait(), expected if matched else None


def _run_foreground(command, *, cwd, observe_line=None, env=None):
    tty = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    original = os.getpgrp()
    try:
        if os.tcgetpgrp(tty) != original:
            raise OSError("operator command is not in the foreground")
        read_fd, write_fd = os.pipe()
        proc = None
        try:
            launcher = (sys.executable, "-c", _FOREGROUND_EXEC, str(read_fd), *command)
            with permit_r10_child('operator', launcher, cwd):
                proc = subprocess.Popen(launcher, cwd=cwd, process_group=0, pass_fds=(read_fd,),
                                        stdout=subprocess.PIPE if observe_line is not None else None, env=env)
            _foreground(tty, proc.pid)
            os.write(write_fd, b"1")
            # The operator controls the foreground act, including Control-C.
            if observe_line is None:
                status, line = proc.wait(), None
            else:
                status, line = _observe_line(proc, observe_line)
            return subprocess.CompletedProcess(command, status, stdout=line)
        except BaseException:
            if proc is not None:
                _stop_group(proc)
            raise
        finally:
            try:
                if proc is not None:
                    _foreground(tty, original)
            finally:
                if proc is not None and proc.stdout is not None:
                    proc.stdout.close()
                os.close(read_fd)
                os.close(write_fd)
    finally:
        os.close(tty)


class Session:
    """Use the product CLI's installed check. Never read or send a password."""

    def __init__(self, repo, *, terminal=None, run=None, scratch=None):
        self.repo = Path(repo)
        self.scratch = scratch
        self.terminal = has_terminal if terminal is None else terminal
        self.run = _run_foreground if run is None else run
        self._fixture_project = None

    def _guidance(self, phase, args):
        if phase == 'real-root':
            print('Answer truthfully about your own teams. The harness records the decisions '
                  'in the answer pin.', file=sys.stderr, flush=True)
        elif phase == 'fixture':
            # Each fixture start is followed by its own continue in the same scratch.
            if args[:3] == ('store', 'migrate', 'start'):
                self._fixture_project = args[3]
            elif args[:3] == ('store', 'migrate', 'continue'):
                from relay_engine import strings

                project = self._fixture_project
                if project not in _FIXTURE_TEAMS:
                    raise ValueError('No fixture answers for this migration')
                fields = {'project': project, 'team': _FIXTURE_TEAMS[project]}
                print('Fixture only. If prompted, use these answers.', file=sys.stderr)
                for key, (field, answer) in QUESTIONS.items():
                    print(strings.render(key, **{field: fields[field]}), answer,
                          file=sys.stderr, flush=True)

    def act(self, *args):
        command = (sys.executable, str(self.repo / "tools/adt"), *args)
        label = "adt " + " ".join(args)
        expected = "installed operator check accepts and the command exits 0"
        if not any(args[:len(prefix)] == prefix for prefix in _CHECKED):
            return StepRecord(label, command, 2, f"{label}: not a checked Stage R act", expected)
        if not self.terminal():
            return StepRecord(label, command, 2, f"{label}: operator terminal required", expected)
        wanted = None
        options = {}
        if self.scratch is not None:
            from .migration import _fixtures_env

            from .write_scope import step_scratch

            scratch = step_scratch(self.scratch)
            options['env'] = _fixtures_env(scratch)
            self._guidance(scratch.name, args)
        else:
            scratch = self.repo
        if args[:2] == ('store', 'unmark') and len(args) >= 3:
            from relay_engine import strings

            wanted = strings.render('store-unmark-no-offer', job=args[2]).encode('utf-8')
            options['observe_line'] = wanted
        try:
            # Inherit stdin and stderr. Only unmark observes one stdout line,
            # and the observer displays its output immediately on the terminal.
            result = self.run(command, cwd=scratch, **options)
            code = result.returncode
        except OSError as error:
            return StepRecord(label, command, 1, f"{label}: could not start ({error.strerror or str(error)})", expected)
        message = f"{label}: exit {code}"
        if wanted is not None and result.stdout == wanted:
            message = {'diagnostic': 'store-unmark-no-offer', 'job': args[2]}
        return StepRecord(label, command, code, message, expected)


def run_rows(session, out, head, *, archive_root, copy=None, manifest=None, pin=None):
    from .migration import MigrationRun, run_r10

    if copy is not None and archive_root is None:
        raise ValueError('supply an explicit archive root')
    run = MigrationRun(session, out, head)
    real_root = None if copy is None else lambda: run.real_root(copy, manifest, pin, archive_root=archive_root)
    return [run_r10(fixture=run.fixtures, real_root=real_root)]
