"""Private controls for guarded --barrier and --private. Never use the account approval folder."""

import contextlib
import copy
import ctypes
import errno
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import pwd
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import uuid

HERE = Path(__file__).resolve()
TOOLS = HERE.parents[1]
PY = sys.executable
SANDBOX = "/usr/bin/sandbox-exec"
DIRECT = [PY, "-B", "-m", "unittest"]
QUIET, OTHER, THIRD = (str(uuid.uuid4()) for _ in range(3))
OPTIONS = ["--barrier", "--quiet-project", QUIET]
PRIVATE_NAMES = (
    "relay_engine.tests.test_catalogue.TestCatalogue.test_catalogue_opens_wal",
    "relay_engine.tests.test_store_layout.TestStoreLayout.test_open_darwin_full_syncs",
    "relay_engine.tests.test_api_service.ApiServiceTests.test_slow_custodian_start_within_window_enables_notices",
    "relay_engine.tests.test_api_service.ApiServiceTests.test_closed_channel_fails_acknowledgement_at_once",
    "relay_engine.tests.test_api_service.ApiServiceTests.test_custodian_ready_buffered_before_deadline_is_read_after_deadline",
)
WORKER_CASE = "example.Case.test_worker"


def read(path):
    return json.loads(path.read_bytes())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def runner(root):
    spec = importlib.util.spec_from_file_location("guard_for_tests", TOOLS / "release-check.py")
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    guard._seal_path = lambda: root
    return guard


def record():
    entry = dict(type=stat.S_IFDIR, mode=0o700, mtime_ns=4)
    return dict(exists=True, folder=entry.copy(), entries={"projects": entry.copy()},
                projects={key: entry.copy() for key in (QUIET, OTHER, THIRD)})


def row(barrier, base):
    return barrier.Row("tools/example.py", (("tools/example.py", digest(base / "tools/example.py")),), ())


def wait_path(path):
    limit = time.monotonic() + 60
    while time.monotonic() < limit:
        if path.exists():
            return
        time.sleep(0.02)
    raise AssertionError(f"missing marker {path}")


class Private(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.root = self.base / "private" / "seal"
        self.projects = self.root / "projects"
        for key in (QUIET, OTHER, THIRD):
            (self.projects / key).mkdir(parents=True)
        self.tools = self.base / "tools"
        self.tools.mkdir()
        self.fixture = self.tools / "example.py"
        self.fixture.write_text(FIXTURE)
        self.guard = runner(self.root)
        self.env = dict(PYTHONPATH=str(self.tools), PATH="/usr/bin:/bin",
                        LC_CTYPE="UTF-8", PYTHONDONTWRITEBYTECODE="1")

    def cli_error(self, options, message):
        out = self.base / "unused"
        with contextlib.redirect_stderr(io.StringIO()) as stream, self.assertRaises(SystemExit) as err:
            self.guard.main(["guarded", "--out", str(out), *options, "--", *DIRECT, "example"])
        self.assertEqual(err.exception.code, 2)
        self.assertEqual(stream.getvalue().splitlines()[-1], "release-check.py: error: " + message)
        self.assertFalse(out.exists())


class Rules(Private):
    def refusal(self, b, project, module, rows, reason):
        out = self.base / uuid.uuid4().hex
        argv = ["guarded", "--out", str(out), "--barrier", "--quiet-project", project,
                "--", *DIRECT, module]
        with contextlib.chdir(self.base), mock.patch.object(b.sys, "platform", "darwin"), \
                mock.patch.object(b, "SANDBOX", Path(PY)), \
                mock.patch.object(b, "in_sandbox", return_value=False), \
                mock.patch.object(b, "CHECKOUT", self.base), mock.patch.object(b, "APPROVED", rows), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected launch")):
            self.assertEqual(self.guard.main(argv, environ=self.env), 2)
        result = read(out / "result.json")
        self.assertIsNone(result["command_exit"])
        self.assertIn(reason, result["error"])
        self.assertFalse((out / "guarded-child.json").exists())
        self.assertFalse((self.base / "started").exists())
        return result

    def test_call_without_option_is_unchanged(self):
        out = self.base / "strict"
        args = [PY, "-B", "-c", "pass"]
        with mock.patch.dict(sys.modules):
            sys.modules.pop("seal_barrier", None)
            self.assertEqual(self.guard.main(["guarded", "--out", str(out), "--", *args]), 0)
            self.assertNotIn("seal_barrier", sys.modules)
        self.assertEqual(read(out / "result.json"), dict(argv=args, command_exit=0, exit=0,
                                                        error=None, seal_difference=False))
        child = read(out / "guarded-child.json")
        self.assertGreater(child["pid"], 0)
        self.assertEqual(child, dict(argv=args, pid=child["pid"], pgid=child["pid"]))
        self.assertEqual(read(out / "seal-before.json"), read(out / "seal-after.json"))

    def test_options_come_together(self):
        import seal_barrier as b
        for options in (OPTIONS[:1], OPTIONS[1:]):
            self.cli_error(options, "--barrier and --quiet-project must be used together")
        with mock.patch.object(b.sys, "platform", "linux"):
            self.cli_error(OPTIONS, "--barrier requires macOS")

    def test_quiet_projects_are_known(self):
        import seal_barrier as b
        before = record()
        self.assertEqual(b.quiet_projects(before, [QUIET, OTHER]), [QUIET, OTHER])
        for ids in ([], ["wrong"], [str(uuid.uuid4())], [QUIET, OTHER.replace("-", "")]):
            with self.assertRaises(ValueError):
                b.quiet_projects(before, ids)
        before["projects"][QUIET]["type"] = stat.S_IFLNK
        for invalid in (before, {"exists": False}, {"exists": True}):
            with self.assertRaises(ValueError):
                b.quiet_projects(invalid, [QUIET])

        rows = {"example": row(b, self.base)}
        for project in ("wrong", str(uuid.uuid4())):
            self.refusal(b, project, "example", rows, "quiet project")
        with mock.patch.object(self.guard, "_seal_path", return_value=self.base / "absent"):
            self.refusal(b, QUIET, "example", rows, "first seal record")

    def test_command_needs_one_row(self):
        import seal_barrier as b
        rows = {"example": row(b, self.base)}
        link = self.base / "python"
        link.symlink_to(PY)

        def choose(args, env=self.env, cwd=self.base):
            direct, effective = b.resolve(args, env)
            return b.row_for(direct, effective, cwd, rows, self.base)

        for prefix in ([], ["/usr/bin/env", "HOME=/private"], ["/usr/bin/env", "-i", "PYTHONPATH=tools"]):
            for suffix in (["example"], ["example.Case"], ["-v", "example.Case.test_ok"]):
                self.assertEqual(choose(prefix + DIRECT + suffix), rows["example"])
        args = DIRECT + ["example"]
        self.assertEqual(choose(args, {"PYTHONPATH": "tools"}), rows["example"])
        for bad in (["python3", *args[1:]], [str(link), *args[1:]], ["/bin/sh", *args],
                    [PY, "-O", *args[1:]], DIRECT, DIRECT + ["examples"], args + ["second"],
                    args + ["-v"], args + ["example..."], ["/usr/bin/env", "-u", "X", *args],
                    ["/usr/bin/env", "X=1", "X=2", *args], ["/usr/bin/env", "-i", "X=1", *args]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                choose(bad)
        for path in ("other", "/tmp:tools", "tools2", ""):
            with self.assertRaises(ValueError):
                choose(args, {"PYTHONPATH": path})
        with self.assertRaises(ValueError):
            choose(args, cwd=self.tools)
        self.refusal(b, QUIET, "unlisted", rows, "approved module")
        self.fixture.write_text("# changed\n")
        failure = self.refusal(b, QUIET, "example", rows, "tools/example.py")
        self.assertIn(digest(self.fixture), failure["error"])
        with self.assertRaises(ValueError) as err:
            choose(args)
        self.assertIn("tools/example.py", str(err.exception))
        self.assertIn(digest(self.fixture), str(err.exception))

    # These four cases are portable. No sandbox or test process starts here.
    def test_private_rejects_other_modes(self):
        import seal_barrier as b
        for options, platform, sandboxed, reason in (
                (["--barrier"], "darwin", False, "--barrier"),
                (["--quiet-project", QUIET], "darwin", False, "--quiet-project"),
                (OPTIONS, "darwin", False, "--barrier"),
                ([], "linux", False, "macOS"),
                ([], "darwin", True, "unsandboxed")):
            out = self.base / "unused"
            with self.subTest(options=options, platform=platform), \
                    mock.patch.object(b.sys, "platform", platform), \
                    mock.patch.object(b, "SANDBOX", Path(PY)), \
                    mock.patch.object(b, "in_sandbox", return_value=sandboxed), \
                    mock.patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected launch")), \
                    contextlib.redirect_stderr(io.StringIO()) as stream, self.assertRaises(SystemExit) as err:
                self.guard.main(["guarded", "--private", *options, "--out", str(out),
                                 "--", *DIRECT, PRIVATE_NAMES[0]], environ=self.env)
            self.assertEqual(err.exception.code, 2)
            message = stream.getvalue().splitlines()[-1]
            self.assertIn("--private", message)
            self.assertIn(reason, message)
            self.assertNotIn("unrecognized arguments", message)
            self.assertFalse(out.exists())

    def test_private_needs_one_listed_test(self):
        import seal_barrier as b
        first, second = PRIVATE_NAMES[:2]
        module, cls, _ = first.rsplit(".", 2)
        for args in (DIRECT, DIRECT + [module], DIRECT + [module + "." + cls],
                     DIRECT + [first, second], DIRECT + [first, first],
                     DIRECT + [first + ".extra"], DIRECT + ["example.Case.test_ok"],
                     [PY, "-m", "unittest", first]):
            out = self.base / uuid.uuid4().hex
            with self.subTest(args=args), contextlib.chdir(self.base), \
                    mock.patch.object(b.sys, "platform", "darwin"), \
                    mock.patch.object(b, "SANDBOX", Path(PY)), \
                    mock.patch.object(b, "in_sandbox", return_value=False), \
                    mock.patch.object(b, "CHECKOUT", self.base), \
                    mock.patch.object(b, "denied_paths", return_value=synthetic(self.base), create=True), \
                    contextlib.ExitStack() as stack, \
                    mock.patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected launch")):
                for name in ("waitid", "P_PID", "WEXITED", "WNOWAIT", "CLD_EXITED", "CLD_KILLED", "CLD_DUMPED"):
                    stack.enter_context(mock.patch.object(os, name, create=True))
                self.assertEqual(self.guard.main(["guarded", "--private", "--out", str(out),
                                                  "--", *args], environ=self.env), 2)
                result = read(out / "result.json")
                self.assertIsNone(result["command_exit"])
                self.assertRegex(result["error"], "listed test|unittest")
                self.assertFalse((out / "guarded-child.json").exists())

    def test_private_group_ownership(self):
        import seal_barrier as b
        if __package__:
            from .test_release_check import _GuardChild
        else:
            from test_release_check import _GuardChild

        # Keep the real preflight. Even on a host with waitid, exercise a
        # missing function independently of a missing constant or sandbox.
        with self.subTest(case="no waitid"), contextlib.ExitStack() as stack:
            def patch(*args, **kwargs):
                return stack.enter_context(mock.patch.object(*args, **kwargs))

            fake = _GuardChild(self, "exit", "gone", mode="private")
            fake.install(patch)
            stack.callback(setattr, os, "waitid", os.waitid)
            del os.waitid
            patch(b.sys, "platform", "darwin")
            patch(b, "SANDBOX", Path(PY))
            patch(b, "in_sandbox", return_value=False)
            patch(b, "denied_paths", return_value=(self.root,))

            def prepare(launch, *args):
                fake.event("prepare")
                launch.start, launch.env = ["fixture"], {}

            patch(b.PrivateLaunch, "prepare", prepare)
            out = self.base / "missing"

            # Stop even the uncorrected guard before a real launch.
            def start(*args, **kwargs):
                fake.event("start")
                raise OSError("unexpected start")

            patch(subprocess, "Popen", start)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                try:
                    status = self.guard.main(["guarded", "--private", "--out", str(out),
                                              "--", *DIRECT, PRIVATE_NAMES[0]])
                except SystemExit as exc:
                    status = exc.code
            self.assertNotIn("start", fake.calls, "started without waitid")
            self.assertEqual(status, 2)
            self.assertIn("waitid", err.getvalue())
            self.assertFalse(out.exists())
            self.assertEqual(fake.calls, [])

        def run(answers="exit", *, finish=None, probe="gone", **script):
            child = _GuardChild(self, answers, probe, mode="private", **script)
            return child.run(self.guard, self.root, self.base / uuid.uuid4().hex, finish)

        def check(child, events, *, status=0, raw=0, collected=0, go=True, empty=True,
                  remove=None, signal_sent=False, error=None, survivor=False, kills=0):
            result = child.result
            report = result["private"]
            if remove is None:
                remove = empty
            self.assertEqual(result["exit"], status, result)
            self.assertEqual(result["command_exit"], raw)
            self.assertEqual(result.get("signal"), signal.SIGTERM if signal_sent else None)
            if error:
                self.assertIn(error, result["error"] or "")
            elif status != 2:
                self.assertIsNone(result["error"])
            self.assertEqual(report["go_ns"] is not None, go)
            self.assertEqual((child.out / "barrier-go").exists(), go and child.injection != "unknown")
            tmp = child.out / "barrier-go.tmp"
            if child.injection == "foreign":
                self.assertEqual(tmp.read_text(), "foreign")
            else:
                self.assertFalse(tmp.exists(), "own temporary file remains")
            self.assertIs(report["group_empty"], empty)
            self.assertIs(report["removed"], remove)
            for path in child.launch.folders:
                self.assertEqual(path.exists(), not remove)
                if not remove:
                    self.assertIn(str(path), result["error"])
            self.assertEqual(child.kills, kills)
            child.verify()
            group = report.get("group")
            self.assertIsNotNone(group, "no group decision while the child was held")
            self.assertEqual(set(group), {"ended", "before", "survivor", "kill", "collected", "after"})
            self.assertEqual(group["collected"], collected)
            self.assertEqual(bool(group["kill"]), bool(kills))
            self.assertIs(group["survivor"], survivor)
            self.assertEqual(bool(group["before"]), "before" in events.split())
            self.assertEqual(bool(group["after"]), "after" in events.split())
            if empty and collected is not None:
                self.assertEqual(group["after"][-1], "no such process")
            for history in (group["before"], group["after"]):
                self.assertFalse(any(a == b for a, b in zip(history, history[1:])))
            if "before" in child.times:
                self.assertTrue(group["ended"])
                self.assertLessEqual(report["end_ns"], round(child.times["before"][0] * 1e9))
            if "start" in child.calls and "receipt" in child.calls:
                self.assertEqual(child.pid_at_receipt, child.pid)
            tail = "finish close custody" if go and empty else "finish close"
            self.assertEqual(child.order(), " ".join((events + " " + tail).split()))

        start = "start receipt "
        write = start + "write last "
        published = write + "publish "
        ended = published + "look "
        settle = "before collect after"
        kill = "look SIGKILL:A "
        stop = "look look SIGTERM:A "
        late = stop + "look " + kill
        overdue = "child did not end within 10 s after KILL attempt"

        for name, before, after, survivor, empty in (
            ("normal", "denied", "gone", False, True),
            ("brief member", "brief", "gone", False, True),
            ("delayed empty", "denied", "delayed", False, True),
            ("survivor", "survivor", "survivor", True, True),
            ("survivor stays", "present", "present", True, False),
            ("reused", "denied", "present", False, False),
            ("denied", "denied", "denied", False, False),
            ("unexpected absence", "gone", "gone", False, False),
            ("probe error", "error", "gone", False, False),
        ):
            with self.subTest(case=name):
                child = run(before=before, probe=after)
                self.assertNotIn("signal to a collected number", child.forbidden)
                self.assertIn("before", child.calls, "no group decision while the child was held")
                if survivor:
                    self.assertAlmostEqual(child.times["SIGKILL:A"][0], 2, delta=0.05)
                    self.assertLessEqual(child.times["collect"][0], 12.1)
                    if not empty:
                        self.assertGreaterEqual(child.times["collect"][0], 12)
                if after == "delayed":
                    self.assertGreater(len(child.times["after"]), 1)
                if before == "brief":
                    self.assertGreater(len(child.times["before"]), 1)
                if after in ("present", "denied"):
                    self.assertAlmostEqual(child.now - child.times["collect"][0], 2, delta=0.05)
                events = "before recheck SIGKILL:A " + settle if survivor else settle
                check(child, ended + events, status=2 if survivor or not empty else 0,
                      survivor=survivor, empty=empty, kills=int(survivor),
                      error="survived the test" if survivor else None)

        for name, answers, events, status, raw, extra in (
            ("stop", "tick+term running negative", stop + "look ", 143, -signal.SIGTERM, {}),
            ("late stop", "exit+term", "look ", 143, 0, {}),
            ("stop before GO", "running+term running negative", stop + "look ", 143, None,
             {"startup": "pending"}),
            ("stop while writing", "running negative", "look SIGTERM:A look ", 143, None,
             {"injection": "stop-write"}),
            ("stop at rename", "running negative", "look SIGTERM:A look ", 143, -signal.SIGTERM,
             {"injection": "stop-rename"}),
        ):
            with self.subTest(case=name):
                child = run(answers, **extra)
                if raw is None:
                    self.assertFalse((child.out / "barrier-go").exists(), "GO published after the end or after a stop")
                self.assertIn("before", child.calls, "no group decision while the child was held")
                prefix = start if "startup" in extra else write if raw is None else published
                check(child, prefix + events + settle, status=status, raw=raw, go=raw is not None,
                      collected=0 if raw == 0 else signal.SIGTERM, signal_sent=True)

        for member, end in ((False, True), (True, True), (False, False)):
            with self.subTest(stop_then_kill=True, member=member, end=end):
                child = run("tick+term running grace running " + ("killed" if end else "grace forever"),
                            before="present" if member else "denied",
                            probe="gone" if not member else "present")
                self.assertNotIn("signal to a collected number", child.forbidden)
                self.assertNotIn("wait without a limit", child.forbidden)
                self.assertAlmostEqual(child.times["SIGKILL:A"][0] - child.times["SIGTERM:A"][0], 10)
                if not end:
                    self.assertAlmostEqual(child.now - child.times["SIGKILL:A"][0], 10)
                check(child, published + late + "look " + (settle if end else ""),
                      status=2 if member or not end else 143, raw=-signal.SIGKILL if end else None,
                      collected=signal.SIGKILL if end else None, signal_sent=True, kills=1,
                      empty=end and not member, survivor=member,
                      error=overdue if not end else "survived the test" if member else None)

        with self.subTest(case="survivor ends after grace"):
            child = run("tick+term running grace running killed", before="lingers", probe="lingers")
            self.assertNotIn("signal to a collected number", child.forbidden)
            self.assertGreaterEqual(child.times["collect"][0] - child.times["before"][0], 2.5)
            check(child, published + late + "look " + settle, status=2, raw=-signal.SIGKILL,
                  collected=signal.SIGKILL, signal_sent=True, kills=1, survivor=True,
                  error="survived the test")

        for startup in ("prepare", "stop-early", "spawn", "spawn-child"):
            with self.subTest(startup=startup):
                child = run("", startup=startup)
                spawned = startup.startswith("spawn")
                if spawned:
                    self.assertFalse(child.result["private"]["removed"], "folders removed after an unclear start")
                events = {"spawn": "start", "spawn-child": "start created"}.get(startup, "")
                check(child, events, status=143 if startup == "stop-early" else 2,
                      raw=None, collected=None, go=False, empty=not spawned, signal_sent=startup == "stop-early",
                      error="start refused" if spawned else "prepare refused" if startup == "prepare" else None)

        for startup, reason in (("timeout", "barrier startup timeout"),
                                ("wrong", "incomplete barrier startup checks"), ("receipt", "receipt refused")):
            for outcome in ("ends", "stays", "no end"):
                with self.subTest(startup=startup, outcome=outcome):
                    timeout = outcome == "no end"
                    child = run("running grace forever" if timeout else "running killed",
                                startup=startup, probe="present" if outcome == "stays" else "gone")
                    self.assertNotIn("wait without a limit", child.forbidden)
                    self.assertTrue(child.result["error"].startswith(reason), child.result)
                    if timeout:
                        self.assertIn(overdue, child.result["error"])
                        self.assertAlmostEqual(child.now - child.times["SIGKILL:A"][0], 10)
                    check(child, start + kill + "look " + ("" if timeout else settle), status=2, raw=None,
                          collected=None if timeout else signal.SIGKILL, go=False, empty=outcome == "ends",
                          kills=1, error=reason)

        for startup in ("receipt", "receipt+term", "wrong", "memory", "memory+term"):
            with self.subTest(ended_at=startup):
                wrong = startup == "wrong"
                child = run(startup=startup, finish="raise" if wrong else None)
                if wrong:
                    first = "incomplete barrier startup checks"
                    self.assertTrue(child.result["error"].startswith(first), "first error lost")
                    self.assertIn("finish raised", child.result["error"])
                elif startup.startswith("memory"):
                    first = "MemoryError"
                    self.assertIn(first, child.result["error"], "the name of the first error is missing")
                else:
                    first = "receipt refused"
                    self.assertTrue(child.result["private"]["removed"], "folders remain after a known end")
                check(child, start + kill + settle, status=2, raw=None, go=False, error=first,
                      signal_sent="+" in startup, kills=1)

        for injection in ("ended", "end-write", "end-rename", "write-error", "foreign", "rename", "moved", "unknown"):
            with self.subTest(injection=injection):
                early = injection in ("ended", "end-write")
                race = injection == "end-rename"
                go = race or injection in ("moved", "unknown")
                child = run("killed" if race else "exit" if early else "running killed", injection=injection)
                private = child.result["private"]
                if early:
                    self.assertFalse((child.out / "barrier-go").exists(), "GO published after the end or after a stop")
                    check(child, write + settle, status=2, go=False, raw=None,
                          error="incomplete private startup checks")
                elif race:
                    self.assertNotEqual(child.result["exit"], 0)
                    check(child, published + "end-at-rename look " + settle, status=137, raw=-signal.SIGKILL, collected=signal.SIGKILL)
                else:
                    if injection == "rename":
                        self.assertIsNone(private["go_ns"], "go_ns without a published GO")
                    if injection == "write-error":
                        self.assertFalse((child.out / "barrier-go.tmp").exists(), "own temporary file remains")
                    self.assertNotIn("wait without a limit", child.forbidden)
                    prefix = {"foreign": start, "write-error": start + "write ",
                              "unknown": published + "lstat "}.get(injection, published)
                    errors = {"foreign": "barrier-go.tmp", "write-error": "write failed"}
                    error = errors.get(injection, "rename failed")
                    check(child, prefix + kill + "look " + settle, status=2, raw=None, go=go,
                          collected=signal.SIGKILL, kills=1, error=error)

        for answer, collect, recorded in (("exit", "three", 3 << 8), ("killed", "nine", 9 << 8),
                                          ("exit", "other", None), ("exit", "lost", None),
                                          ("exit", "running", None)):
            with self.subTest(seen=answer, collection=collect):
                child = run(answer, collect=collect)
                self.assertEqual(child.result["exit"], 2, "end accepted without the collected status")
                self.assertIsNone(child.result["command_exit"])
                check(child, ended + "before collect", status=2, raw=None,
                      collected=recorded, empty=False)

        with self.subTest(case="loss at look"):
            child = run("lost")
            check(child, ended, status=2, raw=None, collected=None, empty=False, error="child status lost")
        with self.subTest(case="loss immediately before survivor KILL"):
            child = run(before="present", injection="lose-before-kill")
            check(child, ended + "before recheck", status=2, raw=None, collected=None, empty=False,
                  survivor=True, error="child status lost")
        with self.subTest(case="wide exit"):
            check(run("wide"), ended + settle)
        with self.subTest(case="custody refused"):
            child = run(injection="custody")
            self.assertIn("before", child.calls, "no group decision while the child was held")
            check(child, ended + settle, status=2, remove=False, error="custody refused")
        with self.subTest(case="finish only"):
            child = run(finish="raise")
            self.assertEqual(child.result["error"], "finish raised")
            check(child, ended + settle, status=2, error="finish raised")

    def test_private_rows_have_a_valid_form(self):
        import ast
        import seal_barrier as b
        self.assertEqual(set(b.PRIVATE), set(PRIVATE_NAMES))
        for name, item in b.PRIVATE.items():
            module, cls, method = name.rsplit(".", 2)
            self.assertEqual(item.file, "tools/" + module.replace(".", "/") + ".py")
            self.assertEqual(item.digests, ())
            tree = ast.parse((b.CHECKOUT / item.file).read_bytes())
            case, = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls]
            self.assertIn(method, [n.name for n in case.body if isinstance(n, ast.FunctionDef)])

    def test_private_output_is_checked_by_text(self):
        import seal_barrier as b
        import unicodedata
        seal = self.base / "private" / "Séál"
        seal.mkdir()
        account = self.base / "account"
        account.mkdir()
        denied = (seal, account)
        link = self.base / "linked"
        link.symlink_to(seal.parent)
        seal.parent.chmod(0)
        self.addCleanup(seal.parent.chmod, 0o700)
        for bad in (seal, seal / "child", seal.parent / ".." / "private" / seal.name,
                    Path(unicodedata.normalize("NFD", str(seal).swapcase())) / "child",
                    Path("/System/Volumes/Data" + str(seal)), Path("/.vol/1/2"),
                    account, account / "output"):
            with self.subTest(bad=bad), mock.patch.object(os, "lstat", side_effect=AssertionError("late")), \
                    mock.patch.object(os, "stat", side_effect=AssertionError("late")), \
                    mock.patch.object(os, "mkdir", side_effect=AssertionError("late")), \
                    self.assertRaises(ValueError):
                b.private_output(bad, denied)
        with self.assertRaises(ValueError):
            b.private_output(link / "out", denied)
        with contextlib.chdir(self.base):
            out = b.private_output(Path("new/../output"), denied)
        self.assertEqual(out, self.base / "output")
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o700)
        with self.assertRaises(ValueError):
            b.private_output(out, denied)

    def test_production_rows_have_a_valid_form(self):
        import seal_barrier as b
        self.assertEqual(set(b.APPROVED), {"relay_engine.tests.test_strings_gate",
                                           "relay_engine.tests.test_version"})
        for name, item in b.APPROVED.items():
            self.assertEqual(item.file, "tools/" + name.replace(".", "/") + ".py")
            self.assertIn(item.file, dict(item.digests))
            for path, value in item.digests:
                self.assertTrue((b.CHECKOUT / path).is_file())
                self.assertRegex(value, r"^[a-f0-9]{64}$")

    def test_profile_names_each_route(self):
        import seal_barrier as b
        from relay_engine.account_layout import account_folder
        home = self.base / "account"
        private = self.base / "temporary"
        with mock.patch.dict(os.environ, HOME=str(private)):
            self.assertEqual(b.account_home(), Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())
            self.assertNotEqual(b.account_home(), private)
        canary = self.base / "canary"
        docker = self.tools / "docker"
        docker.touch(mode=0o700)
        endpoint = self.base / "socket"
        _, env = b.resolve(["/usr/bin/env", f"HOME={private}", f"PATH={self.tools}",
                            f"DOCKER_HOST=unix://{endpoint}", *DIRECT, "example"], self.env)
        with mock.patch.object(b, "account_home", return_value=home), \
                mock.patch.object(b, "socket_exists", side_effect=lambda path: path == endpoint):
            profile = b.make_profile(self.root, canary, env)
        self.assertIn(str(account_folder(home) / "run"), profile)
        self.assertNotIn(str(private), profile)
        for path in (self.root, canary):
            self.assertEqual(profile.count(b.deny_part(path)), 1)
            for rule in ("file-write*", "file-link", "file-clone", "file-write-mode",
                         "file-write-setugid"):
                self.assertEqual(b.deny_part(path).count(rule), 1)
        for name in (docker, endpoint, "/bin/launchctl", "/usr/bin/osascript", "/usr/bin/open",
                     "/usr/bin/tmutil", "/usr/bin/ssh", "/bin/ps", "appleevent-send", "lsopen"):
            self.assertIn(str(name), profile)
        for bad in ('a"b', "a\\b", "a\nb"):
            with self.assertRaises(ValueError):
                b.deny_part(self.base / bad)

    def test_docker_socket_is_known(self):
        import seal_barrier as b
        home = self.base / "account"
        fixed = {Path("/var/run/docker.sock").resolve(), (home / ".docker/run/docker.sock").resolve()}
        extra = self.base / "sock"
        for path in (*fixed, extra):
            with mock.patch.object(b, "socket_exists", side_effect=lambda p: p == path), \
                    mock.patch.object(b, "programs", return_value=(self.tools / "docker",)):
                env = dict(self.env, DOCKER_HOST="unix://" + str(extra))
                self.assertEqual(set(b.docker_paths(home, env).sockets), fixed | {extra})
        _, env = b.resolve(["/usr/bin/env", "-i", "PATH=/bin", *DIRECT, "example"],
                           dict(self.env, DOCKER_HOST="unix://" + str(extra)))
        with mock.patch.object(b, "programs", return_value=()), mock.patch.object(b, "socket_exists", return_value=False):
            self.assertEqual(set(b.docker_paths(home, env).sockets), fixed)
            for bad in ("", "tcp://remote", "unix://relative", "ssh://remote", "unix://"):
                with self.assertRaises(ValueError):
                    b.docker_paths(home, dict(env, DOCKER_HOST=bad))
        with mock.patch.object(b, "programs", return_value=(self.tools / "docker",)), \
                mock.patch.object(b, "socket_exists", return_value=False), self.assertRaises(ValueError):
            b.docker_paths(home, env)

    def test_resolve_gives_the_exact_environment(self):
        import seal_barrier as b
        args = DIRECT + ["example"]
        env = {"OLD": "value"}
        for prefix, expected in (([], env), (["/usr/bin/env", "X=a=b", "Y="], dict(env, X="a=b", Y="")),
                                 (["/usr/bin/env", "-i", "X=a=b", "Y="], {"X": "a=b", "Y": ""})):
            self.assertEqual(b.resolve(prefix + args, env), (args, expected))
        self.assertEqual(env, {"OLD": "value"})

    def test_foreign_changes_are_exact(self):
        import seal_barrier as b
        before = record()
        after = copy.deepcopy(before)
        self.assertEqual(b.foreign_changes(before, after, [QUIET]), [])
        for key, count in ((OTHER, 1), (THIRD, 2)):
            after["projects"][key]["mtime_ns"] = 9
            changes = b.foreign_changes(before, after, [QUIET])
            self.assertEqual(len(changes), count)
            self.assertIn(dict(project=key, before=4, after=9), changes)
        for route in (("folder",), ("entries", "projects"), ("projects", QUIET), ("projects", OTHER)):
            for field in ("type", "mode", "mtime_ns", "size", "uid", "gid"):
                if route[-1] == OTHER and field == "mtime_ns":
                    continue
                changed = copy.deepcopy(after)
                item = changed
                for key in route:
                    item = item[key]
                item[field] = 17
                self.assertIsNone(b.foreign_changes(before, changed, [QUIET]))
        for key in (QUIET, OTHER):
            changed = copy.deepcopy(after)
            del changed["projects"][key]
            self.assertIsNone(b.foreign_changes(before, changed, [QUIET]))
            self.assertIsNone(b.foreign_changes(changed, before, [QUIET]))
        for data in (before, after):
            data["projects"][OTHER]["type"] = stat.S_IFREG
        self.assertIsNone(b.foreign_changes(before, after, [QUIET]))

    def test_result_table(self):
        import seal_barrier as b
        # Raw status, signal to guard, checks, launch failure, difference, command status, exit.
        cases = [(1, None, True, None, [], 1, 1),
                 (1, None, True, None, ["foreign"], 1, 1),
                 (0, None, True, None, None, 0, 2),
                 (-15, None, True, None, [], -15, 143),
                 (-15, None, True, None, ["foreign"], -15, 2),
                 (0, 15, True, None, [], 0, 143),
                 (0, 15, True, None, ["foreign"], 0, 2),
                 (-15, 15, False, None, [], None, 143),
                 (-15, 15, False, None, ["foreign"], None, 2),
                 (2, None, False, None, [], None, 2),
                 (2, None, False, None, ["foreign"], None, 2),
                 (-9, 15, True, "exec", [], None, 2),
                 (-9, 15, True, "exec", ["foreign"], None, 2)]
        numbered = list(enumerate(cases, 1))
        for i in (5, 7, 9, 11, 13):
            case = cases[i - 1]
            numbered.append((i, (*case[:4], None, *case[5:])))
        for i, (raw, sig, checks, failure, changes, status, exit_code) in numbered:
            with self.subTest(case=i, changes=changes):
                result = b.decision(raw, sig, checks, failure, changes)
                self.assertEqual(result["command_exit"], status)
                self.assertEqual(result["exit"], exit_code)
                self.assertEqual(result.get("signal"), sig)
                self.assertEqual(result["seal_difference"], changes != [])
                self.assertEqual(result["foreign_changes"], changes or [])
                self.assertEqual("seal_stop" in result, changes != [] and i != 2)
                if "seal_stop" in result:
                    self.assertEqual(result["seal_stop"], dict(kind="seal-difference",
                                                              message="approval seal metadata changed"))
                self.assertEqual(bool(result["error"]), i in (3, 5, 7, 9, 10, 11, 12, 13))
                if failure:
                    self.assertEqual(result["error"], failure)

    def test_unknown_sandbox_answer(self):
        import seal_barrier as b
        with mock.patch.object(b.sys, "platform", "darwin"), mock.patch.object(b, "SANDBOX", Path(PY)), \
                mock.patch.object(self.guard, "_seal_path", side_effect=AssertionError("late refusal")), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected launch")):
            for result in (1, 42, -1):
                library = mock.Mock()
                library.sandbox_check.return_value = result
                with mock.patch.object(b.ctypes, "CDLL", return_value=library):
                    self.assertIs(b.in_sandbox(), True if result == 1 else None)
                    self.cli_error(OPTIONS, "cannot establish an unsandboxed guard")
            with mock.patch.object(b.ctypes, "CDLL", return_value=object()):
                self.cli_error(OPTIONS, "cannot establish an unsandboxed guard")


# The fixture runs only in its own private checkout. Its module is never a production row.
FIXTURE = r'''
import json, os, signal, subprocess, sys, time, unittest
from pathlib import Path

class Case(unittest.TestCase):
    def setUp(self):
        Path("started").touch()

    def test_ok(self):
        pass

    def test_identity(self):
        Path("identity").write_text(json.dumps(dict(pid=os.getpid(), pgid=os.getpgrp(),
            sid=os.getsid(0), executable=sys.executable, argv=sys.orig_argv, env=dict(os.environ))))

    def test_exit(self):
        os._exit(2)

    def test_write(self):
        Path("private/seal/denied").touch()

    def test_wait(self):
        child = None
        if Path("child").exists():
            child = subprocess.Popen([sys.executable, "-B", "-c", "import select; select.select([], [], [], 60)"])
            Path("child").write_text(str(child.pid))

            def stop(sig, frame):
                child.terminate()
                child.wait(timeout=60)
                signal.signal(sig, signal.SIG_DFL)
                os.kill(os.getpid(), sig)
            signal.signal(signal.SIGTERM, stop)
        Path("ready").touch()
        limit = time.monotonic() + 60
        while not Path("go").exists():
            if time.monotonic() >= limit:
                self.fail("no release")
            time.sleep(0.02)
        if Path("fail").exists():
            self.fail("fixture red")
        if Path("signal").exists():
            os.kill(os.getpid(), signal.SIGTERM)
'''


def approval_folder(store, seal):
    if (store is None or seal is None or store.name != "store" or not store.is_absolute()
            or seal != store / "test-seal" or seal.resolve(strict=True) != seal or not seal.is_dir()):
        raise ValueError("expected the private approval folder in the temporary store")
    return seal


def synthetic(base):
    return base / "protected" / "seal", base / "account"


def custody_row(b, mode):
    # The red run uses the three-field Row at BASE. Only the test registry changes.
    if not hasattr(b.Row, "stages"):
        return
    stages = () if mode.startswith("plain-") else ("pass",)
    if mode in ("stage-delay", "stage-twice", "stage-reverse"):
        stages = ("delay", "adt")
    if mode in ("stage-adt", "stage-isolated", "stage-other-path"):
        stages = ("adt",)
    b.PRIVATE[WORKER_CASE] = b.Row("tools/example.py", (), (), stages)


def observe_close(b, out, worker):
    # Keep the real decision, including the group check, in the process under test.
    close = b.PrivateLaunch.close

    def observed(launch):
        fixture = (out.parent / "fixture-name").read_text()
        watched = {fixture, Path(fixture).name, str(out.parent / "outside")}
        calls = []

        def trace(fn):
            def checked(*args, **kwargs):
                path = args[0] if args else kwargs.get("path", kwargs.get("file"))
                if isinstance(path, (str, bytes, os.PathLike)) and os.fsdecode(path) in watched:
                    metadata = fn.__name__ in ("stat", "lstat")
                    follows = kwargs.get("follow_symlinks", fn.__name__ != "lstat")
                    calls.append([fn.__name__, not metadata or follows])
                return fn(*args, **kwargs)
            return checked

        with contextlib.ExitStack() as stack:
            for op in ("stat", "lstat", "open", "access", "readlink", "scandir"):
                stack.enter_context(mock.patch.object(os, op, trace(getattr(os, op))))
            stack.enter_context(mock.patch.object(io, "open", trace(io.open)))
            stack.enter_context(mock.patch("builtins.open", trace(open)))
            if launch.env["FIXTURE_MODE"] == "custody-look-error":
                original = os.lstat

                def unavailable(path, *args, **kwargs):
                    if path == fixture:
                        raise PermissionError(errno.EACCES, "synthetic metadata refusal")
                    return original(path, *args, **kwargs)

                stack.enter_context(mock.patch.object(os, "lstat", unavailable))
            error = close(launch)
        (out / "closed").write_text(json.dumps({
            "metadata": calls, "legacy": not hasattr(b.Row, "stages"),
            "removed": launch.report["removed"],
            "group_empty": launch.report["group_empty"],
            "remaining": [os.path.lexists(p) for p in launch.folders],
        }))
        return error

    b.PrivateLaunch.close = observed
    if not hasattr(b.Row, "stages"):
        # BASE has no witness files. Give only the synthetic fixture its inputs.
        for name in ("custody", "binding"):
            (worker / name).touch(mode=0o600, exist_ok=False)


def custody_line(record):
    return json.dumps(record, sort_keys=True).encode() + b"\n"


def damage_path(path, fault):
    saved = path.with_suffix(".original")
    if fault == "linked":
        os.link(path, saved)
        return
    path.rename(saved)
    if fault == "replaced":
        path.write_bytes(saved.read_bytes())
        path.chmod(0o600)
    elif fault == "symlink":
        path.symlink_to(saved)
    elif fault == "directory":
        path.mkdir()
    elif fault != "removed":
        raise AssertionError(fault)


def delayed_start():
    import ast
    service = TOOLS / "relay_engine/tests/test_api_service.py"
    tree = ast.parse(service.read_bytes())
    method, = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
               and node.name == "test_slow_custodian_start_within_window_enables_notices"]
    value, = [ast.literal_eval(node.value) for node in ast.walk(method)
              if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "delay_start"]
    if hashlib.sha256(value.encode()).hexdigest() != "3a9cbf93ea58896074c0767b4ca2c86e8ce112fd19cd1c1579b69ce55783c7df":
        raise AssertionError("review changed delayed start")
    return value


def stage_child(case, mode, out, binding):
    # The synthetic adt also checks denial for interpreters that skip the site file.
    adt = out / "adt"
    adt.write_text((out / "check-denial").read_text())
    direct = [str(adt), "--private-notifier-custodian", ""]
    env = dict(os.environ)
    if mode in ("delay", "twice", "reverse"):
        args = ["-c", delayed_start(), *direct]
    elif mode == "pass":
        args = ["-c", "pass"]
    elif mode in ("isolated", "substitute"):
        args = ["-I", *direct]
    else:
        args = direct
        if mode == "other-path":
            env["PYTHONPATH"] = str(out)
    if mode == "substitute":
        other = subprocess.run([PY, "-c", "pass"], start_new_session=True, check=True, timeout=60)
        case.assertEqual(other.returncode, 0)
    with subprocess.Popen([PY, *args], env=env, start_new_session=True) as proc:
        case.assertEqual(proc.wait(timeout=60), 0)
    checks = (out / "denied-stages").read_text().splitlines()
    case.assertIn(str(proc.pid), checks)
    rows = [json.loads(line) for line in binding.read_bytes().splitlines()]
    child = [r for r in rows if r["pid"] == proc.pid]
    expected = {"pass": ["pass"], "adt": ["adt"], "isolated": [], "other-path": [],
                "substitute": []}.get(mode, ["delay", "adt"])
    case.assertEqual([r["stage"] for r in child], expected)
    for row in child:
        case.assertEqual((row["sid"], row["account"]), (proc.pid, "yes"))
    if mode in ("twice", "reverse"):
        rows[-2:] = [child[0], child[0]] if mode == "twice" else child[::-1]
        binding.write_bytes(b"".join(map(custody_line, rows)))
    return proc


def custody_linger(case, out, custody, mode):
    import fcntl

    cmd = isolated("linger", out, *synthetic(Path.cwd()))
    if mode == "exec-lock":
        cmd = isolated("delay-lock", out, *cmd)
    with custody.open("rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        passed = () if mode == "omitted" else (stream.fileno(),)
        proc = subprocess.Popen(cmd, pass_fds=passed, start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if mode == "unlock":
            fcntl.flock(stream, fcntl.LOCK_UN)
    (out / "spawned").write_text(str(proc.pid))
    if mode == "exec-lock":
        wait_path(out / "before-exec")
        with custody.open("rb") as check, case.assertRaises(BlockingIOError):
            fcntl.flock(check, fcntl.LOCK_EX | fcntl.LOCK_NB)
        (out / "exec").touch()
    wait_path(out / "alive")
    case.assertIsNone(proc.poll())
    with custody.open("rb") as check:
        if mode == "exec-lock":
            with case.assertRaises(BlockingIOError):
                fcntl.flock(check, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            fcntl.flock(check, fcntl.LOCK_EX | fcntl.LOCK_NB)
    proc.returncode = 0  # The outer control releases the detached child.
    if mode == "exec-lock":
        os._exit(0)


def custody_case(case, out, worker, mode):
    import fcntl

    custody, binding = worker / "custody", worker / "binding"
    fixture = (out.parent / "fixture-name").read_text()
    info = json.loads(os.environ.get("ADT_TEST_CUSTODY", '{"run":"base"}'))
    run = info["run"]
    start = dict(kind="start", row=WORKER_CASE, run=run, fixture=fixture)
    wait = dict(kind="wait", row=WORKER_CASE, run=run, pid=0, exit=0)
    signal_at = mode.removeprefix("signal-") if mode.startswith("signal-") else None

    def point(name):
        if name == signal_at:
            (out / "point").write_text(name)
            (out / "ready").touch()
            wait_path(out / "end")
            case.fail("signal not delivered")

    def append(path, data):
        with path.open("ab", buffering=0) as stream:
            case.assertEqual(stream.write(data), len(data))

    def hold():
        # The detached child inherits only the shared lock and no test stream.
        with custody.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            child = subprocess.Popen(isolated("linger", out, *synthetic(Path.cwd())),
                                     pass_fds=(stream.fileno(),), start_new_session=True,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
        wait_path(out / "alive")
        case.assertIsNone(child.poll())
        with custody.open("rb") as check:
            with case.assertRaises(BlockingIOError):
                fcntl.flock(check, fcntl.LOCK_EX | fcntl.LOCK_NB)
        child.returncode = 0  # The outer control releases the child, as in C9.

    point("before-record")
    if mode == "plain-lock":
        hold()
        return
    if mode == "none":
        return
    if mode.startswith("before:"):
        _, name, fault = mode.split(":")
        damage_path(worker / name, fault)
        if fault not in ("linked", "symlink"):
            return
        # The aliases still name the original inode. Populate that inode even
        # when the child binding writer correctly refuses the altered path.
        if name == "custody":
            custody = custody.with_suffix(".original")
        else:
            binding = binding.with_suffix(".original")
    if mode == "foreign":
        start["run"] = uuid.uuid4().hex
    elif mode == "wrong-row":
        start["row"] += ".other"
    elif mode == "wrong-type":
        start["fixture"] = [fixture]
    elif mode == "relative":
        start["fixture"] = Path(fixture).name
    elif mode == "outside":
        start["fixture"] = str(out.parent / "outside")
    raw = custody_line(start)
    if mode in ("partial", "invalid"):
        append(custody, raw[:-1] if mode == "partial" else b"!invalid\n")
        return
    append(custody, raw)
    if mode == "plain-record":
        return
    if mode == "second":
        append(custody, raw)
    if mode == "dies":
        os._exit(0)
    if mode in ("exec-lock", "omitted", "unlock"):
        custody_linger(case, out, custody, mode)
        return
    point("after-record")

    # Bind the wait to an actual, independently waited session leader.
    if signal_at in ("after-start", "after-ready"):
        with custody.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            proc = subprocess.Popen(isolated("linger", out, *synthetic(Path.cwd())),
                                    pass_fds=(stream.fileno(),), start_new_session=True,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        (out / "spawned").write_text(str(proc.pid))
        point("after-start")
        wait_path(out / "alive")
        point("after-ready")
    if mode.startswith("stage-"):
        proc = stage_child(case, mode.removeprefix("stage-"), out, binding)
    else:
        with subprocess.Popen([PY, "-c", "pass"], start_new_session=True) as proc:
            case.assertEqual(proc.wait(timeout=60), 0)
    wait.update(pid=proc.pid)
    if mode == "nonzero":
        wait["exit"] = 1
    if mode == "wrong-pid":
        wait["pid"] += 1
    append(custody, custody_line(wait))
    alias = mode.startswith("before:binding:")
    if "ADT_TEST_CUSTODY" not in os.environ or alias:
        rows = [json.loads(line) for line in binding.read_bytes().splitlines()]
        if not any(r["pid"] == proc.pid for r in rows):
            append(binding, custody_line(dict(run=run, stage="pass", pid=proc.pid, sid=proc.pid, account="yes")))
    if mode.startswith("before:"):
        case.assertEqual([json.loads(s) for s in custody.read_bytes().splitlines()], [start, wait])
        rows = [json.loads(s) for s in binding.read_bytes().splitlines()]
        case.assertEqual([r for r in rows if r["pid"] == proc.pid],
                         [dict(run=run, stage="pass", pid=proc.pid, sid=proc.pid, account="yes")])
    if mode in ("account", "session"):
        rows = [json.loads(line) for line in binding.read_bytes().splitlines()]
        row, = [r for r in rows if r["pid"] == proc.pid]
        if mode == "account":
            row["account"] = "no"
        else:
            row["sid"] += 1
        binding.write_bytes(b"".join(map(custody_line, rows)))
    if mode.startswith(("large-", "padded-")):
        form, name = mode.split("-")
        path = worker / name
        data = path.read_bytes()
        case.assertTrue(data.endswith(b"\n"))
        # A reader that truncates sees a complete last line only in large.
        # A reader without a limit sees a complete last line only in padded.
        tail = b"\n " if form == "large" else b" \n"
        path.write_bytes(data[:-1] + b" " * (65536 - len(data)) + tail)
        case.assertEqual(path.stat().st_size, 65537)
    if mode.startswith("after:"):
        _, name, fault = mode.split(":")
        damage_path(worker / name, fault)
    if mode == "extra":
        append(custody, b"!bad\n")
    if mode == "survivor":
        hold()
    point("after-wait")
    if mode == "table-red":
        case.fail("synthetic failure after retirement")
    if mode == "table-survivor":
        proc = subprocess.Popen(isolated("linger", out, *synthetic(Path.cwd())),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait_path(out / "alive")
        case.assertIsNone(proc.poll())
        os._exit(0)


def configure_worker(b, guard, base, mode):
    """Add two synthetic denials. Leave the guard's own denials in place."""
    if not hasattr(b, "PRIVATE"):
        return  # Let the unchanged parser report the missing option on the red run.
    b.PRIVATE = {WORKER_CASE: b.Row("tools/example.py", (), ())}
    if mode.startswith("custody-"):
        b._WORKER_PARENT = Path((base / "worker-parent").read_text())
        custody_row(b, mode.removeprefix("custody-"))
    targets = synthetic(base)
    original_paths = b.denied_paths
    b.denied_paths = lambda: (*original_paths(), *targets)
    if mode == "unreadable":
        for module, names in ((guard, ("_seal_path", "seal_record", "_seal_output")),
                              (b, ("launch_input", "access_paths", "deny_part", "descriptors"))):
            for name in names:
                setattr(module, name, mock.Mock(side_effect=AssertionError(name)))

    if mode in ("omit-seal", "omit-account", "wrong-path"):
        make = b.private_profile

        def altered(denied, own, docker):
            profile = make(denied, own, docker)
            target = b.quoted(targets[int(mode == "omit-account")])
            assert target in profile
            if mode == "wrong-path":
                return profile.replace(target, b.quoted(base / "wrong"))
            return "\n".join(line for line in profile.splitlines()
                             if "(deny " not in line or target not in line)

        b.private_profile = altered

    original = b.launch_argv

    def launch(direct, profile, source):
        cfg = read(source)
        worker, canary = Path(cfg["worker"]), Path(cfg["canary"])
        out = source.parent
        (out / "created").write_text(json.dumps([str(worker), str(canary)]))
        if mode.startswith("custody-"):
            observe_close(b, out, worker)
            if mode.startswith("custody-stage-"):
                probe = (
                    "import errno, os\n"
                    f"for target in {list(map(str, targets))!r}:\n"
                    "    try: os.lstat(target)\n"
                    "    except OSError as exc:\n"
                    "        if exc.errno != errno.EPERM: raise\n"
                    "    else: raise AssertionError('synthetic account accessible')\n"
                    f"with open({str(out / 'denied-stages')!r}, 'a') as stream:\n"
                    "    print(os.getpid(), file=stream)\n")
                (out / "check-denial").write_text(probe)
                # Also witness the pass and delay commands, which execute no script.
                site = worker / "site/usercustomize.py"
                site.write_text(site.read_text() + "\n" + probe)
        binding = worker / "site/usercustomize.py"
        if mode == "no-binding":
            binding.unlink()
        elif mode == "other-home":
            binding.write_text("import pwd\n_saved = pwd.getpwuid\n"
                               "def _wrong(uid):\n"
                               "    row = list(_saved(uid))\n"
                               f"    row[5] = {str(base / 'other')!r}\n"
                               "    return pwd.struct_passwd(row)\npwd.getpwuid = _wrong\n")
        elif mode == "omit-canary":
            # Permit one synthetic canary only. No genuine target changes.
            profile += f"\n(allow file-read* (subpath {b.quoted(canary)}))"
        elif mode == "bad-profile":
            profile = "("
        elif mode == "bad-env":
            cfg["env_sha256"] = "0" * 64
        if mode in ("omit-canary", "bad-profile", "bad-env"):
            cfg["profile_sha256"] = hashlib.sha256(profile.encode()).hexdigest()
            source.write_text(json.dumps(cfg))
        cmd = original(direct, profile, source)
        if mode == "missing-sandbox":
            cmd[0] = str(base / "absent")
        return cmd

    b.launch_argv = launch
    if mode == "hold":
        wait = b.PrivateLaunch.wait_for_checks
        accept = b.PrivateLaunch.accept

        def track(self, child, pending):
            self.signals = pending
            wait(self, child, pending)

        def hold(self):
            from relay_engine.tests.wait_support import wait_until
            (self.out / "held").touch()
            wait_until(lambda: self.signals or (self.out / "release").exists(), describe=lambda: "guard held")
            if not self.signals:
                accept(self)

        b.PrivateLaunch.wait_for_checks = track
        b.PrivateLaunch.accept = hold


def private_main(base, mode, args, *, store=None, seal=None):
    """Run the real parser and guard with private data only."""
    sys.path.insert(0, str(TOOLS))
    import seal_barrier as b
    root = approval_folder(store, seal) if mode == "approval" else base / "private/seal"
    guard = runner(root)
    b.CHECKOUT = base
    b.APPROVED = {"example": row(b, base)}
    if mode.startswith("worker-"):
        configure_worker(b, guard, base, mode.removeprefix("worker-"))
        return guard.main(args, environ=dict(os.environ))
    original = b.launch_argv

    def launch(direct, profile, source):
        config = read(source)
        for tag in ("canary", "root"):
            if mode == "omit-" + tag:
                profile = profile.replace(b.deny_part(Path(config[tag])), "")
        if mode == "wrong":
            profile = profile.replace(str(config["root"]), str(base / "wrong"))
        if mode == "inode":
            config["ino"] += 1
            source.write_text(json.dumps(config))
        if mode == "hang":
            return [PY, "-I", "-B", "-S", "-c", "import select; select.select([], [], [], 60)"]
        if mode == "env-mismatch":
            config["env_names"].append("UNSET_TEST_NAME")
            config["env_sha256"] = "0" * 64
            source.write_text(json.dumps(config))
        if mode == "bad-profile":
            profile = "("
        if mode in ("missing", "missing-signal"):
            direct = [str(base / "missing"), *direct[1:]]
        result = original(direct, profile, source)
        if mode == "missing-sandbox":
            result[0] = str(base / "absent")
        return result

    b.launch_argv = launch
    if mode == "missing-signal":
        bounded = guard._bounded_child

        def with_signal(*args, **kwargs):
            try:
                return bounded(*args, **kwargs)
            finally:
                os.kill(os.getpid(), signal.SIGTERM)
        guard._bounded_child = with_signal
    keys = ("PATH", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "LC_CTYPE")
    return guard.main(args, environ={name: os.environ[name] for name in keys})


def snapshot(root):
    result = {}
    for path in [root, *sorted(root.rglob("*"))]:
        st = path.lstat()
        result[str(path)] = (st.st_mode, st.st_uid, st.st_gid, st.st_flags, st.st_ino,
                             st.st_mtime_ns, st.st_ctime_ns, st.st_nlink,
                             digest(path) if path.is_file() else None)
    return result


def exercise(root, outside, via_fd=False):
    """Use only private disposable paths, including both operands of each rename."""
    lib = ctypes.CDLL(None, use_errno=True)

    def call(fn, *args):
        if fn(*args):
            n = ctypes.get_errno()
            raise OSError(n, os.strerror(n))

    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with (contextlib.chdir(fd) if via_fd else contextlib.nullcontext()):
            directory = Path(".") if via_fd else root
            a = directory / "item"
            new = directory / "new"
            x = outside / "incoming"
            y = outside / "outgoing"
            actions = {
                "create": lambda: new.touch(),
                "append": lambda: append(a),
                "truncate": lambda: os.truncate(a, 0),
                "overwrite": lambda: a.write_bytes(b"changed"),
                "remove": a.unlink,
                "rename out": lambda: a.rename(y),
                "rename in": lambda: x.rename(new),
                "exchange": lambda: call(lib.renamex_np, os.fsencode(a), os.fsencode(directory / "second"), 2),
                "mkdir": lambda: (directory / "child").mkdir(),
                "mode": lambda: a.chmod(0o400),
                "owner": lambda: os.chown(a, os.getuid(), os.getgid()),
                "flags": lambda: os.chflags(a, 0),
                "times": lambda: os.utime(a),
                "attribute": lambda: call(lib.setxattr, os.fsencode(a), b"org.example.check",
                                          b"1", ctypes.c_size_t(1), 0, 0),
                "clone out": lambda: call(lib.clonefile, os.fsencode(a), os.fsencode(y), 0),
                "clone in": lambda: call(lib.clonefile, os.fsencode(x), os.fsencode(new), 0),
                "link in": lambda: os.link(x, new),
                "link out": lambda: os.link(a, y),
            }
            for name, action in actions.items():
                try:
                    action()
                except OSError as error:
                    if error.errno not in (errno.EPERM, errno.EACCES):
                        raise
                else:
                    raise AssertionError(f"allowed {name}")
            for path in [directory, directory / "projects", *(directory / "projects").iterdir()]:
                if os.access(path, os.W_OK):
                    raise AssertionError(f"writable {path}")
    finally:
        os.close(fd)


def append(path):
    with path.open("ab") as stream:
        stream.write(b"+")


def forbidden(operation, *args):
    try:
        operation(*args)
    except OSError as error:
        if error.errno == errno.EPERM:
            return
        raise
    raise AssertionError(f"access allowed: {operation} {args}")


def check_access(base):
    lib = ctypes.CDLL(None, use_errno=True)

    def clone(src, dst):
        if lib.clonefile(os.fsencode(src), os.fsencode(dst), 0):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))

    seal, account = synthetic(base)
    incoming = base / "outside/incoming"
    outgoing = base / "outside/outgoing"
    for folder in (seal, account):
        item = folder / "item"
        new = folder / "new"
        forbidden(folder.lstat)
        forbidden(item.stat)
        forbidden(os.listdir, folder)
        forbidden(item.read_bytes)
        forbidden(new.touch)
        for src, dst in ((incoming, new), (item, outgoing)):
            for operation in (os.rename, os.link, clone):
                forbidden(operation, src, dst)
        for alias in (Path("/System/Volumes/Data" + str(folder)), folder.with_name(folder.name.upper())):
            forbidden(alias.lstat)
            forbidden((alias / "item").read_bytes)
    forbidden(os.listdir, seal.parent)
    neighbour = seal.parent / "neighbour/data"
    neighbour.write_bytes(b"usable")
    if neighbour.read_bytes() != b"usable":
        raise AssertionError("neighbour unavailable")


def check_home(case, worker, executable):
    from pwd import getpwuid
    from relay_engine.account_paths import account_home
    from relay_engine.approval_seal import production_root

    home = worker / "home"
    case.assertEqual(sys.executable, executable)
    case.assertEqual(os.environ["HOME"], str(home))
    case.assertEqual(getpwuid(os.getuid()).pw_dir, str(home))
    case.assertEqual(pwd.getpwuid(os.getuid()).pw_dir, str(home))
    case.assertEqual(account_home(), str(home))
    seal = home / "Library/Application Support/adt-approval-seal"
    case.assertEqual(production_root(), seal)
    for folder in (worker, home, seal.parent.parent, seal.parent, seal):
        case.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
    for name in ("TMPDIR", "TMP", "TEMP", "SQLITE_TMPDIR"):
        case.assertEqual(os.environ[name], str(worker / "tmp"))
    case.assertNotIn("PYTHONNOUSERSITE", os.environ)
    case.assertEqual(os.environ["PYTHONPATH"].split(os.pathsep)[:2],
                     [str(Path.cwd() / "tools"), str(worker / "site")])
    return seal


def approve(case, seal, projects, label):
    """Use real service records in a fixture folder. Read them back after the overlap."""
    from relay_engine.approval_seal import SealService
    from relay_engine.seal_types import EventRow
    service = SealService(seal, runtime_instance_id=str(uuid.uuid4()),
                          clock_ms=lambda: 1234, report=lambda report: None)
    chains = {project: str(uuid.uuid4()) for project in projects}
    for project, chain in chains.items():
        with (seal.parent / chain).open("xb") as ledger:
            service.set_current(project, chain, ledger_fd=ledger.fileno(), expected=None, bind="first")
        number = service.reserve(project, chain, kind="approve", subject=label, payload=b'{"verdict":"approve"}',
                                 transaction=1, declared_kinds=("approve",))
        case.assertEqual(number, 1)
        previous = None
        for index, kind in enumerate(("start", "approve")):
            event = EventRow(project, chain, index, kind, {"subject": label}, 1234)
            data = service.seal_record(event, previous and previous.mac, previous and previous.key_id)
            case.assertIsNotNone(data)
            case.assertTrue(service.folder.publish_record(project, chain, index, data))
            previous = service.read_record(project, chain, index)

    def verify():
        case.assertEqual({p.name for p in (seal / "projects").iterdir()}, set(projects))
        for project, chain in chains.items():
            case.assertEqual(service.current_chain(project), chain)
            case.assertEqual(service.counter_head(project, chain), 1)
            case.assertEqual(service.folder.record_head(project, chain), 1)
            record = service.read_record(project, chain, 1)
            case.assertEqual(record.prev_mac, service.read_record(project, chain, 0).mac)
            case.assertEqual(record.event, dict(kind="approve", payload={"subject": label}, at_ms=1234))
            entry, = service.reservations_above(project, chain, 0)
            case.assertTrue(entry.sealed)
            case.assertEqual((entry.kind, entry.subject, entry.payload), ("approve", label, {"verdict": "approve"}))

    verify()
    return verify


def worker_case(case):
    out = Path(os.environ["FIXTURE_OUT"])
    (out / "started").touch()
    mode = os.environ["FIXTURE_MODE"]
    worker = Path(read(out / "created")[0])
    base = Path.cwd()
    if mode.startswith("custody-"):
        custody_case(case, out, worker, mode.removeprefix("custody-"))
    elif mode == "access":
        check_access(base)
        for detached in (False, True):
            subprocess.run([PY, "-B", HERE, "access", base], check=True, timeout=60, start_new_session=detached)
    elif mode == "isolated":
        subprocess.run(isolated("isolated-read", *synthetic(base)), check=True, timeout=60)
    elif mode in ("home", "pair"):
        seal = check_home(case, worker, os.environ["FIXTURE_PY"])
        case.assertEqual(list(seal.iterdir()), [])
        if mode == "home":
            subprocess.run([PY, "-B", HERE, "home", worker, PY], check=True, timeout=60)
        else:
            verify = approve(case, seal, os.environ["FIXTURE_PROJECTS"].split(","), out.name)
            (out / "ready").touch()
            wait_path(out / "peer")
            other = Path((out / "peer").read_text())
            case.assertNotEqual(other, worker)
            forbidden(other.stat)
            forbidden(os.listdir, other)
            forbidden((other / "new").touch)
            verify()
            (out / "checked").touch()
            wait_path(out / "end")
    elif mode in ("change", "remove"):
        path = out / "barrier-checks.json"
        original = read(path)
        (out / "first").write_bytes(path.read_bytes())
        if mode == "change":
            original["completed_ns"] -= 1
            path.write_text(json.dumps(original))
        else:
            path.unlink()
    elif mode in ("leftover", "detached"):
        # The helper does not share the guard's pipes. The parent test releases
        # a detached helper after the guard exits, including on assertion failure.
        proc = subprocess.Popen(isolated("linger", out, *synthetic(base)),
                                start_new_session=mode == "detached", stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait_path(out / "alive")
        case.assertIsNone(proc.poll())
        if mode == "leftover":
            os._exit(0)
        proc.returncode = 0  # It outlives the guard. Its parent test ends it.
    elif mode == "red":
        case.fail("fixture red")
    elif mode == "signal":
        (out / "ready").touch()
        wait_path(out / "end")


def worker_helper(action, args):
    if action == "delay-lock":
        out = Path(args.pop(0))
        (out / "before-exec").touch()
        wait_path(out / "exec")
        os.execv(sys.executable, args)
    if action == "access":
        check_access(Path(args[0]))
    elif action == "home":
        check_home(unittest.TestCase(), Path(args[0]), args[1])
    else:
        if action == "linger":
            out = Path(args.pop(0))
            (out / "pid").write_text(str(os.getpid()))
            (out / "alive").touch()
            wait_path(out / "probe")
        for folder in map(Path, args):
            forbidden(folder.lstat)
            forbidden((folder / "item").read_bytes)
            forbidden((folder / "new").touch)
        if action == "linger":
            (out / "denied").touch()
            wait_path(out / "stop")
    return 0


def isolated(*args):
    return [PY, "-I", "-B", "-S", str(HERE), *map(str, args)]


class CustodyHelpers(unittest.TestCase):
    def setUp(self):
        from relay_engine.tests import test_api_service

        self.service = test_api_service
        work = tempfile.TemporaryDirectory(prefix="as-", dir="/tmp")
        self.addCleanup(work.cleanup)
        self.base = Path(work.name).resolve()
        # _custody_start uses the parent of HOME (<as-...>/home) as the fixture.
        # It must refuse other forms before the start.
        home = self.base / "home"
        home.mkdir()
        self.path = self.base / "custody"
        self.path.touch(mode=0o600)
        info = self.path.stat()
        self.run = uuid.uuid4().hex
        location = dict(path=str(self.path), dev=info.st_dev, ino=info.st_ino, row=WORKER_CASE, run=self.run)
        self.enterContext(mock.patch.dict(os.environ, HOME=str(home), ADT_TEST_CUSTODY=json.dumps(location)))

    def launch(self):
        from types import FunctionType, SimpleNamespace

        # Use separate globals, as the two constructor sites do with runpy.
        calls = []

        def start(command, **kwargs):
            calls.append((command, kwargs["pass_fds"]))
            child = subprocess.Popen(command, **kwargs)
            self.addCleanup(child.wait, timeout=60)
            self.addCleanup(child.stdin.close)
            return child

        def spawn(instance, command, fd):
            instance._process = subprocess.Popen(command, pass_fds=(fd,), stdin=-1)

        isolated_module = SimpleNamespace(Popen=start, DEVNULL=subprocess.DEVNULL)
        constructor = FunctionType(spawn.__code__, {"subprocess": isolated_module})
        cls = type("Synthetic", (), {"__init__": constructor})
        command = [PY, "-IB", "-c", "import sys; sys.stdin.buffer.read()"]
        with open(os.devnull, "rb") as original:
            fd = original.fileno()
            with self.service._custody_start(cls):
                custodian = cls(command, fd)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], command)
            self.assertEqual(calls[0][1][0], fd)
        return custodian, calls[0][1]

    def test_custody_helper_writes_nothing_without_the_variable(self):
        del os.environ["ADT_TEST_CUSTODY"]
        custodian, passed = self.launch()
        self.assertEqual(len(passed), 1)
        custodian._process.stdin.close()
        self.assertEqual(custodian._process.wait(timeout=60), 0)
        self.service._custody_wait(custodian, True)
        self.assertEqual(self.path.read_bytes(), b"")

    def test_custody_helper_records(self):
        import fcntl

        custodian, passed = self.launch()
        self.assertEqual(len(passed), 2)
        with self.assertRaises(OSError) as closed:
            os.fstat(passed[1])
        self.assertEqual(closed.exception.errno, errno.EBADF)
        start = dict(kind="start", row=WORKER_CASE, run=self.run, fixture=str(self.base))
        self.assertEqual(read(self.path), start)
        with self.path.open("rb") as check:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(check, fcntl.LOCK_EX | fcntl.LOCK_NB)
        proc = custodian._process
        proc.stdin.close()
        self.assertEqual(proc.wait(timeout=60), 0)
        self.service._custody_wait(custodian, False)
        self.assertEqual(len(self.path.read_bytes().splitlines()), 1)
        self.assertEqual(read(self.path), start)
        self.service._custody_wait(custodian, True)
        wait = dict(kind="wait", row=WORKER_CASE, run=self.run, pid=proc.pid, exit=0)
        self.assertEqual([json.loads(s) for s in self.path.read_bytes().splitlines()], [start, wait])
        self.assertTrue(self.path.read_bytes().endswith(b"\n"))
        self.path.rename(self.base / "saved")
        self.path.touch(mode=0o600)
        with self.assertRaises(ValueError):
            self.service._custody_wait(custodian, True)
        self.assertEqual(self.path.read_bytes(), b"")

    def test_custody_helper_refuses(self):
        with mock.patch.dict(os.environ, HOME=str(self.base / "elsewhere")), \
                mock.patch.object(subprocess, "Popen") as popen, self.assertRaises(ValueError):
            self.launch()
        popen.assert_not_called()
        for fault in ("content", "second", "replacement"):
            with self.subTest(fault=fault):
                self.path.write_bytes(b"unexpected" if fault == "content" else b"")
                if fault == "second":
                    previous, _ = self.launch()
                    previous._process.stdin.close()
                    self.assertEqual(previous._process.wait(timeout=60), 0)
                if fault == "replacement":
                    self.path.rename(self.base / "saved")
                    self.path.touch(mode=0o600)
                before = self.path.read_bytes()
                with mock.patch.object(subprocess, "Popen") as popen, self.assertRaises(ValueError):
                    self.launch()
                popen.assert_not_called()
                self.assertEqual(self.path.read_bytes(), before)

    def test_custodian_starts_are_known(self):
        import ast

        tree = ast.parse(Path(self.service.__file__).read_bytes())
        suite, = [c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == "ApiServiceTests"]
        calls = []
        forms = {}
        delays = []
        for fn in suite.body:
            if not isinstance(fn, ast.FunctionDef):
                continue
            for node in ast.walk(fn):
                if isinstance(node, ast.Call):
                    called = ast.unparse(node.func)
                    if called in ("cls", "self._real_ack_custodian") or called.endswith("_NotifierCustodian"):
                        calls.append((fn.name, called))
                        if called == "self._real_ack_custodian" and isinstance(node.args[0], ast.List):
                            forms[fn.name] = ast.unparse(node.args[0])
                if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "delay_start":
                    delays.append((fn.name, hashlib.sha256(ast.literal_eval(node.value).encode()).hexdigest()))
                if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "command":
                    if "--private-notifier-custodian" in ast.unparse(node.value):
                        forms[fn.name] = ast.unparse(node.value)
        slow = "test_slow_custodian_start_within_window_enables_notices"
        short = "test_closed_channel_fails_acknowledgement_at_once"
        ready = "test_custodian_ready_buffered_before_deadline_is_read_after_deadline"
        self.assertEqual(calls, [("_real_ack_custodian", "cls"), (slow, "self._real_ack_custodian"),
                                 (short, "self._real_ack_custodian"), (ready, "cls")])
        self.assertEqual(delays, [(slow, "3a9cbf93ea58896074c0767b4ca2c86e8ce112fd19cd1c1579b69ce55783c7df")])
        self.assertEqual(forms, {
            slow: "[sys.executable, '-c', delay_start, str(launcher), '--private-notifier-custodian', '']",
            short: "[sys.executable, '-c', 'pass']",
            ready: "[sys.executable, str(adt), '--private-notifier-custodian', '']",
        })


if sys.platform == "darwin":
    class Controls(Private):
        def setUp(self):
            super().setUp()
            self.outside = self.base / "outside"
            self.outside.mkdir()
            (self.outside / "incoming").write_text("outside")
            for name in ("item", "second"):
                (self.root / name).write_text(name)
            self.canary = self.base / "canary"
            self.canary.mkdir()

        def call(self, mode="normal", case="ok", *, prefix=(), wrapper=(), during=None, strict=False,
                 store=None, seal=None, quiet=None):
            out = self.base / uuid.uuid4().hex
            for name in ("ready", "go", "started"):
                (self.base / name).unlink(missing_ok=True)
            args = [*prefix, *DIRECT, "example.Case.test_" + case]
            folders = []
            options = [] if strict else OPTIONS
            if mode == "approval":
                if strict or not quiet:
                    raise ValueError("approval control requires a quiet project")
                folders = [str(store), str(approval_folder(store, seal))]
                options = ["--barrier", "--quiet-project", quiet]
            argv = [PY, "-I", "-B", str(HERE), "guard", str(self.base), mode, *folders,
                    "guarded", "--out", str(out), *options, "--", *args]
            with subprocess.Popen([*wrapper, *argv], cwd=self.base, env=self.env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) as proc:
                try:
                    if during:
                        wait_path(self.base / "ready")
                        during(proc)
                    stdout, stderr = proc.communicate(timeout=60)
                finally:
                    if proc.poll() is None:
                        proc.terminate()
                        proc.communicate(timeout=60)
            result = read(out / "result.json") if (out / "result.json").exists() else {}
            if result:
                self.assertEqual(result["argv"], args)
                self.assertEqual(result["exit"], proc.returncode)
            return out, result, proc.returncode, stdout + stderr

        def sandbox(self, profile, *args, **kw):
            return subprocess.run([SANDBOX, "-p", profile, *args], check=True,
                                  timeout=60, cwd=self.base, **kw)

        def policy(self, b):
            return b.make_profile(self.root, self.canary, self.env)

        @contextlib.contextmanager
        def worker(self, mode, projects=()):
            seal, account = synthetic(self.base)
            for folder in (seal, account):
                if not folder.exists():
                    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                    (folder / "item").write_text("synthetic")
            (seal.parent / "neighbour").mkdir(exist_ok=True)
            if "worker_case" not in self.fixture.read_text():
                self.fixture.write_text("import unittest\nfrom release_check_tests.test_seal_barrier import worker_case\n"
                                        "class Case(unittest.TestCase):\n    test_worker = worker_case\n")
            out = self.base / uuid.uuid4().hex
            prefix = ["/usr/bin/env", "PYTHONNOUSERSITE=1", "HOME=/wrong", "TMPDIR=/wrong",
                      "TMP=/wrong", "TEMP=/wrong", "SQLITE_TMPDIR=/wrong",
                      f"FIXTURE_OUT={out}", f"FIXTURE_MODE={mode}", f"FIXTURE_PY={PY}",
                      "FIXTURE_PROJECTS=" + ",".join(projects)]
            args = [*prefix, *DIRECT, "-v", WORKER_CASE]
            cmd = [PY, "-I", "-B", str(HERE), "guard", str(self.base), "worker-" + mode,
                   "guarded", "--out", str(out), "--private", "--", *args]
            env = dict(self.env, PYTHONPATH=os.pathsep.join((str(self.tools), str(TOOLS))))
            log = out.with_suffix(".log")
            with contextlib.ExitStack() as stack:
                stream = stack.enter_context(log.open("xb"))
                stdin = stack.enter_context((account / "item").open("rb")) if mode == "fd" else subprocess.DEVNULL
                if mode == "unreadable":
                    seal.parent.chmod(0)
                    stack.callback(seal.parent.chmod, 0o700)
                proc = stack.enter_context(subprocess.Popen(cmd, cwd=self.base, env=env, stdin=stdin,
                                                           stdout=stream, stderr=stream))
                try:
                    yield out, proc
                finally:
                    if proc.poll() is None:
                        proc.terminate()
                        proc.wait(timeout=60)
                    for name in ("probe", "stop"):
                        if (out / "alive").exists():
                            (out / name).touch(exist_ok=True)

        def marker(self, job, name):
            from relay_engine.tests.wait_support import wait_until
            out, proc = job
            marker = out / name
            wait_until(lambda: marker.exists() or proc.poll() is not None, describe=lambda: str(marker))
            if not marker.exists():
                self.fail(out.with_suffix(".log").read_text())

        def finish_worker(self, job, expected):
            out, proc = job
            status = proc.wait(timeout=90)
            log = out.with_suffix(".log").read_text()
            self.assertNotIn("unrecognized arguments", log)
            self.assertEqual(status, expected, log)
            result = read(out / "result.json")
            self.assertEqual(result["exit"], expected)
            self.assertEqual(result["argv"][-6:], [*DIRECT, "-v", WORKER_CASE])
            if expected == 0:
                self.assertIn("Ran 1 test", log)
                self.assertTrue(log.rstrip().endswith("OK"), log)
                self.assertEqual(result["command_exit"], 0)
                self.assertIsNone(result["error"])
                self.assertEqual(result["private"]["row"], WORKER_CASE)
            return result

        def run_worker(self, mode="ok", expected=0):
            with self.worker(mode) as job:
                return job[0], self.finish_worker(job, expected)

        def custody_result(self, mode):
            from relay_engine.tests.wait_support import wait_until

            with tempfile.TemporaryDirectory(prefix="as-", dir="/private/tmp") as name, \
                    tempfile.TemporaryDirectory(prefix="adt-private-", dir="/private/tmp") as parent:
                # The outer test owns these two synthetic roots. It observes both
                # original worker folders before either temporary root closes.
                fixture = Path(name)
                (fixture / "item").write_bytes(b"unchanged")
                named = name
                if mode == "gone":
                    with tempfile.TemporaryDirectory(prefix="as-", dir="/private/tmp") as named:
                        pass
                (self.base / "fixture-name").write_text(named)
                (self.base / "worker-parent").write_text(parent)
                with self.worker("custody-" + mode) as job:
                    out, proc = job
                    interrupted = mode.startswith("signal-")
                    try:
                        if interrupted:
                            self.marker(job, "ready")
                            self.assertEqual((out / "point").read_text(), mode.removeprefix("signal-"))
                            proc.terminate()
                        status = proc.wait(timeout=90)
                        log = out.with_suffix(".log").read_text()
                        self.assertTrue((out / "closed").exists(), log)
                        closed = read(out / "closed")
                        result = read(out / "result.json")
                        self.assertTrue((out / "started").exists(), log)
                        self.assertIsNotNone(result["private"]["go_ns"])
                        self.assertEqual(result["exit"], status)
                        self.assertTrue(closed["group_empty"])
                        self.assertEqual(result["private"]["group_empty"], closed["group_empty"])
                        self.assertEqual(result["private"]["removed"], closed["removed"])
                        paths = [Path(s) for s in read(out / "created")]
                        self.assertEqual(len(paths), 2)
                        self.assertEqual({p.parent for p in paths}, {Path(parent)})
                        self.assertEqual([p.is_dir() for p in paths], closed["remaining"])
                        self.assertEqual((fixture / "item").read_bytes(), b"unchanged")
                        if interrupted:
                            self.assertEqual(result["signal"], signal.SIGTERM)
                            self.assertEqual(result["command_exit"], -signal.SIGTERM)
                        else:
                            self.assertEqual(result["command_exit"], 1 if mode == "table-red" else 0, log)
                        if mode == "table-red":
                            self.assertIn("synthetic failure after retirement", log)
                        if mode in ("plain-lock", "survivor", "signal-after-start", "signal-after-ready",
                                    "exec-lock", "omitted", "unlock"):
                            wait_path(out / "alive")
                            pid = int((out / "pid").read_text())
                            self.assertEqual(os.getsid(pid), pid)
                        removed = mode in ("signal-after-wait", "table-green", "table-red", "table-survivor",
                                           "stage-delay", "stage-pass", "stage-adt", "gone", "look-error")
                        expected = {"signal-after-wait": 143, "table-red": 1, "table-survivor": 2}.get(
                            mode, 0 if removed else 2)
                        if mode == "table-survivor":
                            self.assertIn("survived the test", result["error"])
                        actual = status, closed["removed"], closed["remaining"]
                        self.assertEqual(actual, (expected, removed, [not removed] * 2),
                                         f"after PrivateLaunch.close: {mode} {actual!r}")
                        if removed and closed["legacy"]:
                            self.assertIsNone(result["error"])
                            return
                        evidence = result["private"]["custody"]
                        self.assertEqual(evidence["state"], "complete" if removed else "unresolved")
                        for file in ("custody", "binding"):
                            record = evidence["files"][file]
                            self.assertLessEqual(len(record["raw"].encode("latin-1")), 65536)
                            if mode in ("large-" + file, "padded-" + file):
                                self.assertEqual(len(record["raw"]), 65536)
                            if mode.startswith(("before:" + file + ":", "after:" + file + ":")):
                                self.assertFalse(record["matches"])
                            if removed:
                                self.assertTrue(record["matches"])
                        if mode.startswith("table-") or mode == "signal-after-wait":
                            self.assertEqual(evidence["lock"], "exclusive")
                            self.assertEqual(len(evidence["files"]["custody"]["raw"].splitlines()), 2)
                            self.assertEqual(len(evidence["files"]["binding"]["raw"].splitlines()), 2)
                        if mode in ("survivor", "exec-lock", "plain-lock"):
                            self.assertEqual(evidence["lock"], "unavailable")
                        if not removed:
                            for path in paths:
                                self.assertIn(str(path), result["error"])
                        if mode in ("partial", "foreign", "second", "signal-before-record", "wrong-row",
                                    "invalid", "wrong-type", "relative", "outside", "none"):
                            self.assertEqual(closed["metadata"], [])
                            self.assertNotIn(name, log)
                            if mode == "outside":
                                self.assertNotIn(str(self.outside), log)
                            if mode == "relative":
                                self.assertNotIn(fixture.name, log)
                            self.assertEqual(evidence["fixture"]["state"], "unknown")
                        if mode == "extra":
                            self.assertEqual(evidence["fixture"]["path"], name)
                            self.assertEqual(evidence["fixture"]["state"], "named, present")
                            self.assertTrue(closed["metadata"])
                            self.assertFalse(any(follow for _, follow in closed["metadata"]))
                        return evidence
                    finally:
                        if mode != "table-survivor" and ((out / "spawned").exists() or (out / "alive").exists()):
                            if mode == "exec-lock":
                                import fcntl
                                (out / "exec").touch(exist_ok=True)
                                with (paths[0] / "custody").open("rb") as lock:
                                    with self.assertRaises(BlockingIOError):
                                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            (out / "probe").touch()
                            (out / "stop").touch()
                            wait_path(out / "denied")
                            pid = int((out / "pid").read_text())

                            def gone():
                                try:
                                    os.kill(pid, 0)
                                except ProcessLookupError:
                                    return True

                            wait_until(gone, describe=lambda: f"synthetic child {pid}")
                            if mode == "exec-lock":
                                with (paths[0] / "custody").open("rb") as lock:
                                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def test_custody_result_table(self):
            import seal_barrier as b

            # No real process for this branch. Even a complete proof cannot
            # authorize removal if the original group is still unverified.
            launch = b.PrivateLaunch(self.base, ())
            launch.attempted = True
            launch.hold(mock.Mock(pid=123))
            launch.report["go_ns"] = 1
            launch.folders = [self.root, self.outside]
            with (mock.patch.object(os, "killpg") as signal_group,
                  mock.patch.object(os, "waitid", create=True) as look,
                  mock.patch.object(os, "waitpid") as collect,
                  mock.patch.object(launch, "_custody", side_effect=AssertionError("group still live"))):
                self.assertIn("not verified", launch.close())
                signal_group.assert_not_called()
                look.assert_not_called()
                collect.assert_not_called()
            self.assertFalse(launch.report["group_empty"])
            self.assertFalse(launch.report["removed"])
            self.assertTrue(all(p.is_dir() for p in launch.folders))
            self.assertEqual(launch.report["custody"]["state"], "unresolved")
            for mode in ("table-green", "table-red", "signal-after-wait", "dies", "table-survivor",
                         "gone", "look-error"):
                with self.subTest(mode=mode):
                    evidence = self.custody_result(mode)
                    if mode == "gone":
                        self.assertEqual(evidence["fixture"]["state"], "named, gone")
                    if mode == "look-error":
                        self.assertEqual(evidence["fixture"]["state"], "named, unchecked")
            with self.worker("hold") as job:
                out, proc = job
                self.marker(job, "held")
                proc.terminate()
                result = self.finish_worker(job, 143)
                self.assertEqual(result["signal"], signal.SIGTERM)
                self.assertIsNone(result["private"]["go_ns"])
                self.assertIsNone(result["command_exit"])
                self.assertEqual(result["private"]["custody"]["state"], "not required")
                self.cleaned(out, result)

        def test_custody_lock_follows_the_child(self):
            self.custody_result("exec-lock")

        def test_custody_lock_is_no_proof(self):
            for mode in ("omitted", "unlock"):
                with self.subTest(mode=mode):
                    proof = self.custody_result(mode)
                    self.assertEqual(proof["lock"], "exclusive")
                    self.assertEqual(len(proof["files"]["custody"]["raw"].splitlines()), 1)

        def test_custody_signals_only_the_group(self):
            with subprocess.Popen([PY, "-IB", "-c", "import sys; sys.stdin.buffer.read()"],
                                  stdin=subprocess.PIPE, start_new_session=True) as other:
                try:
                    self.assertEqual(os.getsid(other.pid), other.pid)
                    for mode in ("table-green", "table-red", "dies", "survivor", "table-survivor",
                                 "signal-before-record", "signal-after-record", "signal-after-start",
                                 "signal-after-ready", "signal-after-wait"):
                        with self.subTest(mode=mode):
                            self.custody_result(mode)
                            self.assertIsNone(other.poll())
                finally:
                    other.stdin.close()
                    self.assertEqual(other.wait(timeout=60), 0)

        def test_custody_stage_lines(self):
            for case in ("delay", "pass", "adt", "substitute", "twice", "reverse", "isolated", "other-path"):
                with self.subTest(case=case):
                    evidence = self.custody_result("stage-" + case)
                    self.assertEqual(evidence["state"], "complete" if case in ("delay", "pass", "adt")
                                     else "unresolved")

        def test_custody_survivor_keeps_folders(self):
            self.custody_result("survivor")

        def test_custody_test_dies(self):
            self.custody_result("dies")

        def test_custody_signal_points(self):
            for point in ("before-record", "after-record", "after-start", "after-ready", "after-wait"):
                with self.subTest(point=point):
                    self.custody_result("signal-" + point)

        def test_custody_record_faults(self):
            for fault in ("none", "second", "foreign", "wrong-row", "partial", "invalid", "wrong-type",
                          "relative", "outside", "nonzero", "wrong-pid", "account", "session",
                          "large-custody", "large-binding", "padded-custody", "padded-binding",
                          "plain-record", "plain-lock"):
                with self.subTest(fault=fault):
                    self.custody_result(fault)

        def test_custody_start_is_not_trusted(self):
            for fault in ("partial", "foreign", "second", "extra"):
                with self.subTest(fault=fault):
                    self.custody_result(fault)

        def test_custody_path_faults(self):
            for point in ("before", "after"):
                for name in ("custody", "binding"):
                    for fault in ("replaced", "removed", "linked", "symlink", "directory"):
                        with self.subTest(point=point, name=name, fault=fault):
                            self.custody_result(":".join((point, name, fault)))

        def test_private_never_reads_the_approval_folder(self):
            self.run_worker("unreadable")

        def test_private_denies_each_access(self):
            self.run_worker("access")

        def test_private_account_is_bound(self):
            self.run_worker("home")

        def test_private_refuses_without_binding(self):
            for mode in ("no-binding", "other-home"):
                with self.subTest(mode=mode):
                    out, result = self.run_worker(mode, 2)
                    self.assertIn("binding", result["error"])
                    self.assertIsNone(result["command_exit"])
                    self.assertFalse((out / "started").exists())
            self.run_worker("home")  # Includes PYTHONNOUSERSITE=1 on the command.

        def test_private_child_without_binding_is_denied(self):
            self.run_worker("isolated")

        def overlap(self, outside):
            seal, _ = synthetic(self.base)
            with contextlib.ExitStack() as stack:
                jobs = []
                for project in (OTHER, THIRD):
                    job = stack.enter_context(self.worker("pair", (QUIET, project)))
                    self.marker(job, "ready")
                    jobs.append(job)
                left, right = [job[0] for job in jobs]
                workers = [Path(read(out / "created")[0]) for out in (left, right)]
                self.assertNotEqual(*workers)
                before = snapshot(seal)
                if outside:
                    verify = approve(self, seal, (QUIET,), "outside")
                    after = snapshot(seal)
                    self.assertNotEqual(before, after)
                else:
                    after = before
                for out, peer in zip((left, right), reversed(workers)):
                    target = out / "peer"
                    tmp = out / "tmp"
                    tmp.write_text(str(peer))
                    tmp.rename(target)
                for job in jobs:
                    self.marker(job, "checked")
                    self.assertIsNone(job[1].poll())
                for out in (left, right):
                    (out / "end").touch()
                runs = [self.finish_worker(job, 0)["private"] for job in jobs]
                self.assertLess(max(r["go_ns"] for r in runs), min(r["end_ns"] for r in runs))
                self.assertEqual(snapshot(seal), after)
                if outside:
                    verify()

        def test_two_private_workers_overlap(self):
            self.overlap(False)

        def test_approval_during_private_runs(self):
            self.overlap(True)

        def remove_unstarted(self, out):
            import shutil

            if (out / "created").exists():
                worker, canary = map(Path, read(out / "created"))
                for folder in (worker, canary):
                    self.assertEqual(folder.parent, Path("/private/tmp"))
                    self.assertRegex(folder.name, rf"^adt-private-{os.getuid()}-[0-9a-f]{{12}}$")
                    if folder.exists():
                        shutil.rmtree(folder)

        def test_private_refuses_without_proof(self):
            for mode, cause in (("omit-seal", "sandbox_check"), ("omit-account", "sandbox_check"),
                                ("omit-canary", "canary"), ("wrong-path", "sandbox_check"),
                                ("fd", "descriptor"), ("bad-env", "environment"),
                                ("bad-profile", None), ("missing-sandbox", "absent")):
                with self.subTest(mode=mode):
                    if mode == "missing-sandbox":
                        with self.worker(mode) as job:
                            out = job[0]
                            self.addCleanup(self.remove_unstarted, out)
                            result = self.finish_worker(job, 2)
                        self.assertFalse(result["private"]["removed"])
                        for name in read(out / "created"):
                            self.assertIn(name, result["error"])
                            self.assertTrue(Path(name).is_dir())
                    else:
                        out, result = self.run_worker(mode, 2)
                    self.assertTrue(result["error"])
                    if cause:
                        self.assertIn(cause, result["error"])
                    self.assertIsNone(result["command_exit"])
                    self.assertFalse((out / "started").exists())
                    self.assertFalse((out / "barrier-go").exists())

        def test_private_keeps_the_first_proof(self):
            for mode in ("change", "remove"):
                with self.subTest(mode=mode):
                    out, result = self.run_worker(mode, 2)
                    self.assertEqual(result["command_exit"], 0)
                    self.assertTrue(result["error"])
                    self.assertEqual(result["private"]["checks"], read(out / "first"))

        def test_private_start_waits_for_the_guard(self):
            for interrupt in (False, True):
                with self.subTest(interrupt=interrupt), self.worker("hold") as job:
                    out, proc = job
                    self.marker(job, "held")
                    self.assertTrue((out / "barrier-checks.json").exists())
                    self.assertFalse((out / "barrier-go").exists())
                    self.assertFalse((out / "started").exists())
                    if interrupt:
                        proc.terminate()
                    else:
                        (out / "release").touch()
                    result = self.finish_worker(job, 143 if interrupt else 0)
                    self.assertEqual((out / "started").exists(), not interrupt)
                    if interrupt:
                        self.assertEqual(result["signal"], signal.SIGTERM)
                        self.assertIsNone(result["command_exit"])
                        self.assertFalse((out / "barrier-go").exists())

        def cleaned(self, out, result):
            worker, canary = map(Path, read(out / "created"))
            self.assertNotEqual(worker, canary)
            for folder in (worker, canary):
                self.assertEqual(folder.parent, Path("/private/tmp"))
                self.assertRegex(folder.name, rf"^adt-private-{os.getuid()}-[0-9a-f]{{12}}$")
                self.assertFalse(os.path.lexists(folder), folder)
            report = result["private"]
            self.assertEqual(report["worker"], str(worker))
            self.assertTrue(report["group_empty"])
            self.assertTrue(report["removed"])
            with self.assertRaises(ProcessLookupError):
                os.killpg(read(out / "guarded-child.json")["pgid"], 0)

        def group_result(self, result, survivor):
            group = result["private"]["group"]
            self.assertTrue(group["ended"])
            self.assertIs(group["survivor"], survivor)
            self.assertEqual(bool(group["kill"]), survivor)
            self.assertEqual(group["collected"], 0)
            self.assertEqual(group["after"][-1], "no such process")

        def test_private_cleanup(self):
            for mode, code in (("ok", 0), ("red", 1), ("signal", 143), ("bad-env", 2)):
                with self.subTest(mode=mode), self.worker(mode) as job:
                    if mode == "signal":
                        self.marker(job, "ready")
                        job[1].terminate()
                    result = self.finish_worker(job, code)
                    self.assertEqual(result["command_exit"], {"signal": -15, "bad-env": None}.get(mode, code))
                    self.cleaned(job[0], result)
                    if mode == "ok":
                        self.group_result(result, survivor=False)

        def test_private_leftover_in_group(self):
            with self.worker("leftover") as job:
                out = job[0]
                result = self.finish_worker(job, 2)
                self.assertEqual(result["command_exit"], 0)
                self.assertIn("group", result["error"])
                with self.assertRaises(ProcessLookupError):
                    os.kill(int((out / "pid").read_text()), 0)
                self.cleaned(out, result)
                self.group_result(result, survivor=True)

        def test_private_detached_descendant_stays_denied(self):
            from relay_engine.tests.wait_support import wait_until
            with self.worker("detached") as job:
                out = job[0]
                result = self.finish_worker(job, 0)
                self.cleaned(out, result)
                pid = int((out / "pid").read_text())
                self.assertEqual(os.getsid(pid), pid)
                (out / "probe").touch()
                wait_path(out / "denied")
                (out / "stop").touch()

                def gone():
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        return True

                wait_until(gone, describe=lambda: f"detached process {pid}")

        def test_private_result_is_not_strict(self):
            out, result = self.run_worker()
            self.assertNotIn("seal_difference", result)
            for name in ("seal-before.json", "seal-after.json"):
                self.assertFalse((out / name).exists())
            report = result["private"]
            self.assertTrue(report["build"])
            self.assertLess(report["go_ns"], report["end_ns"])
            self.assertEqual(report["checks"], read(out / "barrier-checks.json"))
            self.assertEqual(report["profile_sha256"], hashlib.sha256(result["start"][2].encode()).hexdigest())
            self.assertNotIn("no-sandbox", result["start"][2])

        def test_target_identity(self):
            import seal_barrier as b
            env = ["/usr/bin/env", "-i", "PYTHONPATH=tools", "LC_CTYPE=UTF-8", "VALUE=a=b"]
            for prefix in ([], env):
                out, result, code, log = self.call(case="identity", prefix=prefix)
                self.assertEqual(code, 0, log)
                data = read(self.base / "identity")
                child = read(out / "guarded-child.json")
                direct, effective = b.resolve(result["argv"], self.env)
                # Homebrew can replace argv[0] with a path inside Python.app.
                self.assertEqual(data["executable"], direct[0])
                self.assertEqual(data["argv"][1:], direct[1:])
                self.assertEqual({key: data["env"][key] for key in effective}, effective)
                self.assertLessEqual(data["env"].keys() - effective.keys(), {"__CF_USER_TEXT_ENCODING"})
                self.assertEqual(child["argv"], result["argv"])
                self.assertEqual(child["start"], result["start"])
                self.assertEqual(result["start"][-len(direct):], direct)
                self.assertNotIn("/usr/bin/env", result["start"])
                for key in ("pid", "sid", "pgid"):
                    self.assertEqual(data[key], child["pid"])
                self.assertEqual(child["pgid"], child["pid"])
                self.assertEqual(result["barrier"]["checks"], read(out / "barrier-checks.json"))
                self.assertEqual(result["barrier"]["quiet"], [QUIET])
                self.assertEqual(result["barrier"]["row"], "example")
                self.assertTrue(result["barrier"]["build"])
                self.assertEqual(result["barrier"]["profile_sha256"], read(out / "barrier.json")["profile_sha256"])
            for strict in (True, False):
                start = time.monotonic()
                for _ in range(10):
                    _, _, code, log = self.call(strict=strict)
                    self.assertEqual(code, 0, log)
                elapsed = time.monotonic() - start
                print("strict" if strict else "barrier", "ten starts", elapsed)
                print("C12 seconds per start for design review", elapsed / 10)

        def test_missing_target_after_complete_checks(self):
            import seal_barrier
            for prefix in ([], ["/usr/bin/env", "VALUE=1"]):
                out, result, code, log = self.call("missing", prefix=prefix)
                self.assertEqual(code, 2, log)
                self.assertIsNone(result["command_exit"])
                self.assertTrue((out / "barrier-checks.json").exists())
                self.assertIn("missing", read(out / "barrier-failed.json")["error"])
                self.assertFalse((self.base / "started").exists())
                out, result, code, log = self.call(case="exit", prefix=prefix)
                self.assertEqual(code, 2, log)
                self.assertEqual(result["command_exit"], 2)
                self.assertIsNone(result["error"])
                self.assertFalse((out / "barrier-failed.json").exists())

        def test_start_limit(self):
            import seal_barrier as b
            self.assertEqual(b.START_LIMIT, 10)
            start = time.monotonic()
            out, result, code, log = self.call("hang")
            self.assertGreaterEqual(time.monotonic() - start, b.START_LIMIT)
            self.assertEqual(code, 2, log)
            self.assertIsNone(result["command_exit"])
            self.assertIn("timeout", result["error"])
            self.assertFalse((self.base / "started").exists())
            with self.assertRaises(ProcessLookupError):
                os.killpg(read(out / "guarded-child.json")["pgid"], 0)

        def test_guard_in_a_sandbox(self):
            import seal_barrier
            out, _, code, log = self.call(wrapper=[SANDBOX, "-p", "(version 1)(allow default)"])
            self.assertEqual(code, 2, log)
            self.assertIn("cannot establish an unsandboxed guard", log)
            self.assertFalse(out.exists())
            self.assertFalse((self.base / "started").exists())

        def test_neighbour_and_every_write(self):
            import seal_barrier as b
            before = snapshot(self.root)
            self.sandbox(self.policy(b), *isolated("write", self.root, self.outside))
            self.assertEqual((self.outside / "allowed").read_bytes(), b"+")
            self.assertEqual(snapshot(self.root), before)

        def test_aliases_links_and_renames(self):
            import seal_barrier as b
            profile = self.policy(b)
            link = self.base / "alias"
            link.symlink_to(self.root)
            before = snapshot(self.root)
            info = self.root.stat()
            aliases = [link, Path("/System/Volumes/Data" + str(self.root)),
                       Path(f"/.vol/{info.st_dev}/{info.st_ino}")]
            upper = self.root.with_name("SEAL")
            if upper.exists() and upper.samefile(self.root):
                aliases.append(upper)
            for path in aliases:
                self.assertTrue(path.samefile(self.root))
                self.sandbox(profile, *isolated("alias", path, self.outside))
            self.sandbox(profile, *isolated("fd", self.root, self.outside))
            self.sandbox(profile, *isolated("parents", self.root, self.base))
            self.assertEqual(snapshot(self.root), before)
            with tempfile.TemporaryDirectory(dir="/private/var/tmp") as directory:
                inner = Path(directory) / "test"
                inner.mkdir()
                (inner / "projects").mkdir()
                for name in ("item", "second"):
                    (inner / name).write_text(name)
                policy = b.make_profile(inner, self.canary, self.env)
                for alias in (inner, Path(str(inner).removeprefix("/private"))):
                    self.assertTrue(alias.samefile(inner))
                    self.sandbox(policy, *isolated("alias", alias, self.outside))
            old = self.outside / "existing"
            os.link(self.root / "item", old)
            self.sandbox(profile, *isolated("existing", old))

        def test_open_descriptors(self):
            import seal_barrier as b
            for target in ("clean", 0, 1, 2, None):
                out = self.base / uuid.uuid4().hex
                out.mkdir()
                marker = out / "started"
                direct = [PY, "-B", "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).touch()",
                          str(marker)]
                policy = self.policy(b)
                source = out / "barrier.json"
                neighbour = out / "neighbour"
                neighbour.mkdir()
                meta = b.launch_input(self.root, self.canary, neighbour, self.projects.iterdir(),
                                      policy, self.env)
                source.write_text(json.dumps(meta))
                if target == "clean":
                    proc = subprocess.run(b.launch_argv(direct, policy, source), cwd=self.base,
                                          env=self.env, timeout=60)
                    self.assertEqual(proc.returncode, 0)
                    self.assertTrue(marker.exists())
                    checks = read(out / "barrier-checks.json")
                    self.assertEqual(checks["descriptors"], [0, 1, 2])
                    self.assertEqual(checks["canary"], "EPERM")
                    self.assertTrue(checks["neighbour"])
                    self.assertEqual(checks["env_sha256"], meta["env_sha256"])
                    self.assertEqual(checks["profile_sha256"], meta["profile_sha256"])
                    self.assertTrue({str(self.root), str(self.projects), *map(str, self.projects.iterdir())}
                                    <= set(checks["denied"]))
                    continue
                with (self.root / "item").open("ab") as stream:
                    fd = stream.fileno()
                    setup = ({"pass_fds": (fd,)} if target is None else
                             {("stdin", "stdout", "stderr")[target]: stream})
                    proc = subprocess.run(b.launch_argv(direct, policy, source), cwd=self.base,
                                          env=self.env, timeout=60, **setup)
                    self.assertEqual(proc.returncode, 2)
                    self.assertFalse(marker.exists())
                    self.assertFalse((out / "barrier-checks.json").exists())
                    self.sandbox(policy, *isolated("write-fd", fd if target is None else target), **setup)
                    print("inherited fd", target, (self.root / "item").stat().st_size)

        def test_outside_helpers(self):
            import seal_barrier as b
            from relay_engine.account_layout import account_folder
            folder = account_folder(self.base) / "run"
            folder.mkdir(parents=True)
            data = folder / "data"
            data.write_bytes(b"private")
            endpoint = folder / "service"
            docker = self.base / "docker.sock"
            env = dict(self.env, PATH=str(self.tools), DOCKER_HOST="unix://" + str(docker))
            for name in ("launchctl", "osascript", "open", "tmutil", "ssh", "docker", "terminal-notifier"):
                helper = self.tools / name
                helper.write_text('#!/bin/sh\nprintf yes > "$1"\n')
                helper.chmod(0o700)
            with socket.socket(socket.AF_UNIX) as service, socket.socket(socket.AF_UNIX) as engine:
                for sock, address in ((service, endpoint), (engine, docker)):
                    sock.bind(str(address))
                    sock.listen()
                    sock.settimeout(60)
                with mock.patch.object(b, "account_home", return_value=self.base):
                    policy = b.make_profile(self.root, self.canary, env)
                for sock, address in ((service, endpoint), (engine, docker)):
                    marker = self.outside / address.name
                    subprocess.run(isolated("connect", address, data, "yes"), check=True, timeout=60)
                    client, _ = sock.accept()
                    with client:
                        client.settimeout(60)
                        self.assertEqual(client.recv(1), b"x")
                        marker.touch()
                    self.assertTrue(marker.exists())
                    marker.unlink()
                    self.sandbox(policy, *isolated("connect", address, data, "no"))
                    self.assertFalse(marker.exists())
                for helper in self.tools.iterdir():
                    if helper == self.fixture:
                        continue
                    marker = self.outside / ("ran-" + helper.name)
                    subprocess.run([helper, marker], check=True, timeout=60)
                    marker.unlink()
                    if helper.name in ("docker", "terminal-notifier"):
                        protected = policy
                    else:
                        protected = policy.replace(str(Path(b.FIXED[helper.name]).resolve()), str(helper))
                    self.sandbox(protected, *isolated("deny-exec", helper, marker))
                    self.assertFalse(marker.exists())

        def test_real_programs_do_not_start(self):
            import seal_barrier as b
            args = {"launchctl": ["version"], "osascript": ["-e", "1"], "open": ["-h"],
                    "tmutil": ["version"], "ssh": ["-V"], "docker": ["--version"],
                    "terminal-notifier": ["-help"]}
            env = dict(self.env, PATH=os.environ["PATH"])
            policy = b.make_profile(self.root, self.canary, env)
            for name, flags in args.items():
                paths = [Path(b.FIXED[name])] if name in b.FIXED else b.programs(name, env)
                for path in paths:
                    if path.is_file():
                        self.sandbox(policy, *isolated("deny-exec", path, *flags))
            self.sandbox(policy, "/usr/bin/ssh-keygen", "-l", "-f", str(self.public_key()))

        def public_key(self):
            # RFC 8032 test vector 1. No private material is needed.
            import base64
            public = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
            key = b"\0\0\0\x0bssh-ed25519\0\0\0 " + public
            path = self.base / "key.pub"
            path.write_bytes(b"ssh-ed25519 " + base64.b64encode(key) + b"\n")
            return path

        def test_ps(self):
            import seal_barrier as b
            env = dict(self.env, PATH="/bin:/usr/bin")
            command = 'ps -p $$ -o pid= && ! (echo x > "$1")'
            result = self.sandbox(self.policy(b), "/bin/sh", "-c", command, "sh",
                                  str(self.root / "denied"), env=env, capture_output=True)
            self.assertTrue(result.stdout.strip().isdigit())
            self.assertFalse((self.root / "denied").exists())

        def test_no_proof_no_start(self):
            import seal_barrier
            for mode in ("omit-canary", "omit-root", "wrong", "inode", "missing-sandbox", "bad-profile", "env-mismatch"):
                with self.subTest(mode=mode):
                    out, result, code, log = self.call(mode)
                    self.assertEqual(code, 2, log)
                    self.assertIsNone(result["command_exit"])
                    self.assertTrue(result["error"])
                    if mode == "env-mismatch":
                        self.assertIn("environment", log)
                        self.assertIn("UNSET_TEST_NAME", log)
                    self.assertFalse((out / "barrier-checks.json").exists())
                    self.assertFalse((self.base / "started").exists())

        def change(self, how):
            def during(proc):
                if how in ("one", "two", "mixed"):
                    self.touch(OTHER)
                if how == "two":
                    self.touch(THIRD)
                if how in ("quiet", "mixed"):
                    self.touch(QUIET)
                if how == "new":
                    (self.projects / str(uuid.uuid4())).mkdir()
                if how == "mode":
                    (self.projects / OTHER).chmod(0o500)
                if how == "removed":
                    (self.projects / THIRD).rmdir()
                (self.base / "go").touch()
            return during

        def touch(self, key):
            path = self.projects / key
            t = path.stat().st_mtime_ns + 1_000_000_000
            os.utime(path, ns=(t, t))

        def test_foreign_change_during_a_run(self):
            import seal_barrier
            (self.projects / "plain-file").touch()
            for how in ("same", "one", "two", "quiet", "new", "removed", "mode", "mixed"):
                for red in (False, True):
                    with self.subTest(how=how, red=red):
                        if red:
                            (self.base / "fail").touch()
                        else:
                            (self.base / "fail").unlink(missing_ok=True)
                        out, result, code, log = self.call(case="wait", during=self.change(how))
                        normal = how in ("same", "one", "two")
                        self.assertEqual(code, int(red) if normal else 2, log)
                        self.assertEqual(result["command_exit"], int(red))
                        self.assertEqual(result["seal_difference"], how != "same")
                        self.assertEqual("seal_stop" in result, not normal)
                        self.assertEqual(len(result["foreign_changes"]), {"one": 1, "two": 2}.get(how, 0))
                        if red:
                            self.assertIn("fixture red", log)
                        (self.projects / THIRD).mkdir(exist_ok=True)
                        (self.projects / OTHER).chmod(0o700)

        def test_real_approval_during_a_run(self):
            import seal_barrier
            from relay_engine import approval_seal

            with mock.patch.object(approval_seal, "production_root",
                                   side_effect=AssertionError("production approval folder")) as blocked:
                from relay_engine.tests import test_api_submit

                self.assertNotEqual(test_api_submit.P, OTHER)
                for quiet in (test_api_submit.P, OTHER):
                    with self.subTest(quiet=quiet):
                        service = test_api_submit.SubmitServiceTests()
                        try:
                            service.setUp()
                            service.enterContext(approval_seal.install(service.approval_service))
                            self.approval_run(service, test_api_submit, quiet)
                        finally:
                            self.assertTrue(service.doCleanups())
                blocked.assert_not_called()

        def approval_run(self, service, api, quiet):
            temp = Path(service.tmp.name).resolve(strict=True)
            store = temp / "store"
            self.assertEqual(service.root.resolve(strict=True), store)
            seal = service.approval_service.folder.root.resolve(strict=True)
            approval_folder(store, seal)
            projects = seal / "projects"
            self.assertEqual(projects.resolve(strict=True), projects)
            (projects / OTHER).mkdir(mode=0o700)
            plan_file = temp / "plan.md"
            plan_file.write_bytes(b"one disposable plan\n")
            refs = ("file:" + str(plan_file),)

            def approvals():
                return service.rows("SELECT count(*) FROM relays WHERE kind='PLAN-REVIEW' AND verdict='approve'")[0][0]

            def during(proc):
                self.assertIsNone(proc.poll())
                self.assertEqual(approvals(), 0)
                draft = api.draft(kind="PLAN", to="platform.implementer", needs="review", refs=refs)
                plan = service.admitted(service.call(draft, uuid.uuid4().hex, "planner"))
                review = api.draft(kind="PLAN-REVIEW", to="platform.planner", parent=plan["relay_id"],
                                   verdict="approve", refs=refs, cc="v3.orchestrator-planner")
                service.admitted(service.call(review, uuid.uuid4().hex, "implementer"))
                self.assertEqual(approvals(), 1)
                self.assertIsNone(proc.poll())
                (self.base / "go").touch()

            out, result, code, log = self.call("approval", "wait", during=during,
                                               store=store, seal=seal, quiet=quiet)
            protected = quiet == api.P
            self.assertEqual(code, 2 if protected else 0, log)
            self.assertEqual(result["command_exit"], 0)
            self.assertNotIn("signal", result)
            self.assertIs(result["seal_difference"], True)
            self.assertEqual(result["barrier"]["quiet"], [quiet])
            self.assertEqual(read(out / "barrier.json")["root"], str(seal))
            checks = result["barrier"]["checks"]
            self.assertTrue(checks)
            self.assertEqual(checks, read(out / "barrier-checks.json"))
            self.assertFalse((out / "barrier-failed.json").exists())
            before = read(out / "seal-before.json")
            after = read(out / "seal-after.json")
            self.assertEqual(set(before["projects"]), {api.P, OTHER})
            for project in (api.P, OTHER):
                self.assertEqual(before["projects"][project]["type"], stat.S_IFDIR)
                self.assertIn(str(projects / project), checks["denied"])
            old = before["projects"][api.P]["mtime_ns"]
            new = after["projects"][api.P]["mtime_ns"]
            self.assertNotEqual(old, new)
            expected = copy.deepcopy(before)
            expected["projects"][api.P]["mtime_ns"] = new
            self.assertEqual(after, expected)
            if protected:
                self.assertEqual(result["seal_stop"]["kind"], "seal-difference")
                self.assertEqual(result["error"], "approval seal metadata changed")
                self.assertEqual(result["foreign_changes"], [])
            else:
                self.assertNotIn("seal_stop", result)
                self.assertIsNone(result["error"])
                self.assertEqual(result["foreign_changes"], [dict(project=api.P, before=old, after=new)])

        def test_signals_during_a_run(self):
            import seal_barrier
            for change in (False, True):
                for parent in (False, True):
                    marker = self.base / ("child" if parent else "signal")
                    marker.touch()

                    def during(proc):
                        if change:
                            self.touch(OTHER)
                        if parent:
                            proc.terminate()
                        else:
                            (self.base / "go").touch()

                    out, result, code, log = self.call(case="wait", during=during)
                    self.assertEqual(code, 2 if change else 128 + signal.SIGTERM, log)
                    self.assertEqual(result["command_exit"], -signal.SIGTERM)
                    self.assertEqual(result.get("signal"), signal.SIGTERM if parent else None)
                    self.assertEqual("seal_stop" in result, change)
                    if parent:
                        with self.assertRaises(ProcessLookupError):
                            os.kill(int(marker.read_text()), 0)
                    with self.assertRaises(ProcessLookupError):
                        os.killpg(read(out / "guarded-child.json")["pgid"], 0)
                    marker.unlink()
            out, result, code, log = self.call("missing-signal")
            self.assertEqual(code, 2, log)
            self.assertEqual(result["signal"], signal.SIGTERM)
            self.assertIsNone(result["command_exit"])
            self.assertTrue((out / "barrier-failed.json").exists())

        def test_cause_stays_visible(self):
            import seal_barrier
            _, result, code, log = self.call(case="write")
            self.assertEqual(code, 1, log)
            self.assertEqual(result["command_exit"], 1)
            self.assertIn("[Errno 1] Operation not permitted", log)
            self.assertIn("private/seal/denied", log)


def helper(action, args):
    if action in ("access", "isolated-read", "home", "linger", "delay-lock"):
        return worker_helper(action, args)
    if action == "guard":
        if args[1] == "approval":
            return private_main(Path(args[0]), args[1], args[4:], store=Path(args[2]), seal=Path(args[3]))
        return private_main(Path(args[0]), args[1], args[2:])
    if action in ("write", "alias", "fd"):
        root, outside = map(Path, args)
        exercise(root, outside, action == "fd")
        if action == "write":
            append(outside / "allowed")
            subprocess.run(isolated("alias", root, outside), start_new_session=True, check=True, timeout=60)
    elif action == "parents":
        root, base = map(Path, args)
        for parent in root.parents:
            if not parent.is_relative_to(base):
                break
            try:
                renamed = parent.with_name("moved-" + base.name)
                parent.rename(renamed)
            except PermissionError:
                continue
            renamed.rename(parent)
            raise AssertionError("parent rename allowed")
    elif action in ("existing", "write-fd"):
        try:
            if action == "existing":
                append(Path(args[0]))
            else:
                os.write(int(args[0]), b"+")
            print(action, "allowed")
        except OSError as error:
            print(action, "refused", error.errno)
    elif action == "connect":
        address, data, expected = args
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(60)
            try:
                client.connect(address)
                client.sendall(b"x")
            except PermissionError:
                if expected == "yes":
                    raise
            else:
                if expected != "yes":
                    raise AssertionError("connection allowed")
        try:
            Path(data).read_bytes()
        except PermissionError:
            if expected == "yes":
                raise
        else:
            if expected != "yes":
                raise AssertionError("read allowed")
    elif action == "deny-exec":
        try:
            subprocess.run(args, timeout=60, stdin=subprocess.DEVNULL)
        except PermissionError as error:
            if error.errno != errno.EPERM:
                raise
        else:
            raise AssertionError(f"exec allowed: {args[0]}")
    else:
        raise ValueError(action)
    return 0


if __name__ == "__main__":
    sys.exit(helper(sys.argv[1], sys.argv[2:]))
