# tools/adapters/tests/test_relay_monitor.py
import ast
import copy
import concurrent.futures
import contextlib
import dataclasses
import errno
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
from typing import Mapping
from tools.adapters.tests.account_fixture import use_account

HERE = pathlib.Path(__file__).resolve().parent
SCRIPT = HERE.parent / "relay-monitor.py"
WINDOW_FIXTURE = HERE / "window_follow_fixture.py"


def follow_argv(pid=None, start=None, *, session="psess", script=SCRIPT, host="claude-code"):
    base = [sys.executable, str(script)]
    if pid is not None and host == "claude-code":
        base = [sys.executable, str(WINDOW_FIXTURE), str(script), str(pid), start or ""]
    return [*base, "follow", "--host", host, "--session", session]
REPO = HERE.parent.parent.parent
STARTUP_WAIT_SECONDS = 60.0
# Bound a child that ignores the marker failure. The test checks its exit and error text.
STARTUP_LOCK_FAILURE_HANG_GUARD_SECONDS = 60


def load_script():
    spec = importlib.util.spec_from_file_location("relay_monitor", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["relay_monitor"] = module
    spec.loader.exec_module(module)
    return module


INLINE_ROOT_READS_SOURCE = """\
import errno
def _inline_root_call(fn):
    try:
        return m.RootResult("ok", fn())
    except OSError as exc:
        return m.RootResult("failed", detail=errno.errorcode.get(exc.errno, type(exc).__name__), exc=exc)
    except BaseException as exc:
        return m.RootResult("failed", detail=type(exc).__name__, exc=exc)
m.bounded_root_call = _inline_root_call
"""


@contextlib.contextmanager
def inline_root_reads(module):
    original = module.bounded_root_call
    exec(INLINE_ROOT_READS_SOURCE, {"m": module})
    try:
        yield
    finally:
        module.bounded_root_call = original


INLINE_ROOT_READS_CLASSES = frozenset({"PanelFoldTests"})
REAL_ROOT_READS = {
    "PanelFoldTests.test_operator_budget_is_per_root": "per-root budget is the subject",
    "PanelFoldTests.test_failed_thread_start_leaves_no_outstanding_mark": "bounded_root_call thread start is the subject",
}


def root_reads_inline(test_id: str) -> bool:
    return test_id.split(".", 1)[0] in INLINE_ROOT_READS_CLASSES and test_id not in REAL_ROOT_READS


LAUNCHER_SOURCE = """\
import importlib.util, sys
path = sys.argv[1]
sys.argv = sys.argv[1:]
spec = importlib.util.spec_from_file_location("relay_monitor", path)
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)
""" + INLINE_ROOT_READS_SOURCE + "\nraise SystemExit(m.main(sys.argv[1:]))\n"


def inline_script_argv(*args: str) -> list[str]:
    return [sys.executable, "-c", LAUNCHER_SOURCE, str(SCRIPT), *args]


RAW_SCRIPT_LAUNCHES = {
    "PanelFoldTests.test_operator_budget_is_per_root": "per-root budget witness",
    "PanelFoldTests.test_failed_thread_start_leaves_no_outstanding_mark": "real thread-start witness",
}


def script_launch_findings(source: str, classes: frozenset[str], raw: Mapping[str, str]) -> list[str]:
    """Census script launches, resolving local argv/code assignments conservatively."""
    findings = []
    launched = set()
    for cls in ast.parse(source).body:
        if not isinstance(cls, ast.ClassDef) or cls.name not in classes:
            continue
        for fn in cls.body:
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            key = f"{cls.name}.{fn.name}"
            assignments = {}
            for node in ast.walk(fn):
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            assignments.setdefault(target.id, []).append(node.value)
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                    assignments.setdefault(node.target.id, []).append(node.value)

            def values(node, seen=frozenset()):
                if isinstance(node, ast.Name) and node.id in assignments and node.id not in seen:
                    return [value for item in assignments[node.id] for value in values(item, seen | {node.id})]
                return [node]

            def names(node, name):
                return any(isinstance(item, ast.Name) and item.id == name for item in ast.walk(node))

            def inline_argv(node):
                return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "inline_script_argv"

            def script_argv(node):
                if inline_argv(node):
                    return True
                if not isinstance(node, (ast.List, ast.Tuple)):
                    return False
                if names(node, "SCRIPT"):
                    return True
                return any(names(value, "SCRIPT") for item in node.elts for value in values(item))

            def seamed_argv(node):
                if inline_argv(node):
                    return True
                if not isinstance(node, (ast.List, ast.Tuple)):
                    return False
                # Only a Python -c code operand can install a seam in a raw argv.
                for i, item in enumerate(node.elts[:-1]):
                    if isinstance(item, ast.Constant) and item.value == "-c":
                        return all(names(code, "INLINE_ROOT_READS_SOURCE") for code in values(node.elts[i + 1]))
                return False

            for call in ast.walk(fn):
                if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                    continue
                owner = call.func.value
                child = isinstance(owner, ast.Name) and owner.id == "FifoCallersTests" and call.func.attr == "_child"
                subprocess_call = isinstance(owner, ast.Name) and owner.id == "subprocess" and call.func.attr in {"run", "Popen", "check_output"}
                if child:
                    body = call.args[1] if len(call.args) > 1 else None
                    accepted = body is not None and all(names(value, "INLINE_ROOT_READS_SOURCE") for value in values(body))
                elif subprocess_call and call.args:
                    arguments = values(call.args[0])
                    if not any(script_argv(value) for value in arguments):
                        continue
                    accepted = all(seamed_argv(value) for value in arguments)
                else:
                    continue
                launched.add(key)
                if not accepted and key not in raw:
                    findings.append(f"{key}:{call.lineno}")
    findings.extend(f"stale {key}" for key in raw if key not in launched)
    return findings


def ns(**kw):
    """Argument namespace for mode functions (no class-scope lookups)."""
    base = dict(
        host="auto",
        session=None,
        plugin_root=None,
        anchor=None,
        manual=False,
        root=None,
        deadline=5.0,
        since=None,
        notifier="none",
        after=None,
        limit=50,
        token=None,
    )
    base.update(kw)
    return types.SimpleNamespace(**base)


# PL-v3-adapter-timed-tests r2: test headroom above observed save times.
# Calls that take longer than this finite real-time budget still fail.
ROOMY_DEADLINE_S = 30.0

HEADER = (
    "| time | phase | role | dispatch | parent | from | t"
    "o | cc | status | file |\n|---|---|---|---|---|---|--"
    "-|---|---|---|\n"
)


def row(
    n, frm="a.planner", to="orch.orchestrator-planner", cc="—", file=None, status="—"
):
    return (
        f"| 20260912-{n:06d} | SITREP | Pair Planner | d{n} | "
        f"— | {frm} | {to} | {cc} | {status} | "
        f"{file or f'lane/r{n}.md'} "
        f"|\n"
    )


def write_index(path, rows_text):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(HEADER + rows_text, encoding="utf-8")
    os.replace(tmp, path)


def lock_home_census(source: str) -> tuple[list[str], dict[str, list[str]]]:
    """Trace concrete test classes through inherited methods and module helpers.

    Subprocess calls are conservatively treated as possible doorbell launches.
    The returned helper users make the mixin/module-helper coverage reviewable.
    """
    tree = ast.parse(source)
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    functions = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    findings, users = [], {}

    def lineage(name, seen=frozenset()):
        if name in seen:
            return set()
        bases = {ast.unparse(b) for b in classes[name].bases} if name in classes else set()
        return {name} | set().union(*(lineage(b, seen | {name}) for b in bases))

    def methods(name):
        result = {}
        def visit(base, seen):
            if base in seen or base not in classes:
                return
            seen.add(base)
            for node in classes[base].body:
                if isinstance(node, ast.FunctionDef):
                    result.setdefault(node.name, (base + "." + node.name, node))
            for parent in classes[base].bases:
                visit(ast.unparse(parent), seen)
        visit(name, set())
        return result

    for name in classes:
        ancestors = lineage(name)
        if "unittest.TestCase" not in ancestors:
            continue
        available = methods(name)
        pending = list(available.values())
        visited, needs_home = set(), False
        while pending:
            label, fn = pending.pop()
            if label in visited:
                continue
            visited.add(label)
            for node in ast.walk(fn):
                if not isinstance(node, ast.Call):
                    continue
                spelling = ast.unparse(node.func)
                if spelling.endswith(".WindowLock") or spelling in {"WindowLock", "self.spawn", "subprocess.Popen", "subprocess.run", "subprocess.check_output"}:
                    needs_home = True
                    users.setdefault(label, set()).add(name)
                if isinstance(node.func, ast.Name) and node.func.id in functions:
                    pending.append((node.func.id, functions[node.func.id]))
                elif isinstance(node.func, ast.Attribute):
                    owner = node.func.value
                    if isinstance(owner, ast.Name) and owner.id == "self" and node.func.attr in available:
                        pending.append(available[node.func.attr])
                    elif isinstance(owner, ast.Name) and owner.id in classes:
                        target = methods(owner.id).get(node.func.attr)
                        if target:
                            pending.append(target)
        if needs_home and "TmpEnv" not in ancestors:
            findings.append(name)
    return sorted(findings), {k: sorted(v) for k, v in sorted(users.items())}


def seeded_index_binding(monitor, note):
    """Build an explicit binding for direct deliver_once fixtures, not for Stop."""
    if not note.get("seat") or not note.get("root"):
        return None
    return monitor.Binding(note["seat"], note["root"], note.get("anchor"),
                           note.get("binding_gen", 0), note.get("binding_source") or "hook")


def stop_environment(root, seat="b.implementer", anchor=None):
    env = {"ADT_SEAT": seat, "ADT_RELAY_ROOT": str(root)}
    if anchor:
        env["ADT_RELAY_ANCHOR"] = anchor
    return env


class TmpEnv(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = pathlib.Path(self.tmp.name).resolve()
        self.env = mock.patch.dict(
            os.environ,
            {"HOME": str(self.base / "home"), "TMPDIR": str(self.base)},
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.assertTrue(pathlib.Path.home().resolve().is_relative_to(self.base),
                        "test HOME escaped its scratch base")
        pathlib.Path.home().mkdir()
        use_account(self, pathlib.Path.home())
        for k in (
            "ADT_SEAT",
            "ADT_RELAY_ROOT",
            "ADT_RELAY_ANCHOR",
            "ADT_HOST",
            "CLAUDE_CODE_SESSION_ID",
            "CODEX_THREAD_ID",
            "PLUGIN_ROOT",
            "CLAUDE_PROJECT_DIR",
            "CLAUDE_PLUGIN_ROOT",
        ):
            os.environ.pop(k, None)
        self.rm = load_script()
        if root_reads_inline(f"{type(self).__name__}.{self._testMethodName}"):
            self.enterContext(inline_root_reads(self.rm))
        self.root = self.base / "sprint" / ".relays" / "v1"
        (self.root / ".engine" / "seats" / "a.planner").mkdir(parents=True)
        (self.root / "lane").mkdir()
        self.index = self.root / "INDEX.md"


class LockHomeCensusTests(TmpEnv):
    def test_lock_users_run_under_the_scratch_home(self):
        source = pathlib.Path(__file__).read_text()
        findings, users = lock_home_census(source)
        self.assertEqual(findings, [])
        for caller in ("DoorbellExitTests", "WindowDoorbellTests"):
            self.assertIn(caller, users["FollowProcessMixin.spawn"])
        for caller in ("DoorbellExitTests", "ExitRecordTests"):
            self.assertIn(caller, users["FollowProcessMixin.spawn_api_follower"])
        # Retain the actual transitive caller list in the run output.
        print("LOCK_HOME_HELPER_USERS " + json.dumps(users, sort_keys=True))
        outside = source + "\nclass Unisolated(unittest.TestCase):\n    def test_lock(self):\n        self.rm.WindowLock('cx-unsafe')\n"
        self.assertEqual(lock_home_census(outside)[0], ["Unisolated"])
        tree = ast.parse(source)
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "TmpEnv")
        setup = copy.deepcopy(next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "setUp"))
        removed = 0
        for node in ast.walk(setup):
            if isinstance(node, ast.Dict):
                for index in range(len(node.keys) - 1, -1, -1):
                    key = node.keys[index]
                    if isinstance(key, ast.Constant) and key.value == "HOME":
                        del node.keys[index]; del node.values[index]; removed += 1
        self.assertEqual(removed, 1)
        namespace = dict(globals())
        exec(compile(ast.fix_missing_locations(ast.Module(body=[setup], type_ignores=[])), "<without-HOME>", "exec"), namespace)
        probe = TmpEnv()
        try:
            with self.assertRaises(AssertionError):
                namespace["setUp"](probe)
        finally:
            probe.doCleanups()


class RootReadSeamTests(unittest.TestCase):
    def test_inline_reads_answer_as_the_original(self):
        module = load_script()

        def result_tuple(result):
            return result.kind, result.value, result.detail

        def read_error(exc):
            def read():
                raise exc
            return read

        reads = [
            lambda: "value",
            read_error(FileNotFoundError(errno.ENOENT, "fixture")),
            read_error(PermissionError(errno.EACCES, "fixture")),
            read_error(ValueError("fixture")),
        ]
        for read in reads:
            with self.subTest(read=read):
                with module.root_budget(5.0):
                    expected = result_tuple(module.bounded_root_call(read))
                with inline_root_reads(module):
                    actual = result_tuple(module.bounded_root_call(read))
                self.assertEqual(actual, expected)

        # A seam which loses an OSError must fail the same comparison.
        read = reads[1]
        with module.root_budget(5.0):
            expected = result_tuple(module.bounded_root_call(read))

        def wrong_inline(fn):
            try:
                return module.RootResult("ok", fn())
            except OSError:
                return module.RootResult("ok")

        with self.assertRaises(AssertionError):
            self.assertEqual(result_tuple(wrong_inline(read)), expected)

    def test_root_read_sets_name_real_tests(self):
        for entries, tests_only in ((REAL_ROOT_READS, True), (RAW_SCRIPT_LAUNCHES, False)):
            for key, reason in entries.items():
                with self.subTest(key=key):
                    cls, method = key.split(".")
                    self.assertIn(cls, INLINE_ROOT_READS_CLASSES)
                    self.assertTrue(callable(getattr(globals()[cls], method)))
                    if tests_only:
                        self.assertTrue(method.startswith("test_"))
                    self.assertTrue(reason.strip())
        self.assertTrue(root_reads_inline("PanelFoldTests.test_healthy_drain_scan_clears_index_reason"))
        self.assertFalse(root_reads_inline("PanelFoldTests.test_operator_budget_is_per_root"))
        self.assertFalse(root_reads_inline("DrainTests.test_total_deadline_holds_with_lock_held_and_with_index_missing"))

    def test_every_script_launch_goes_through_the_seam(self):
        fixtures = (
            ("class PanelFoldTests:\n def probe(self):\n  subprocess.run([sys.executable, str(SCRIPT), 'operator'])\n", {}, ["PanelFoldTests.probe:3"]),
            ("class PanelFoldTests:\n def probe(self):\n  subprocess.run(inline_script_argv('operator'))\n", {}, []),
            ("class PanelFoldTests:\n def probe(self):\n  FifoCallersTests._child(self, 'pass')\n", {}, ["PanelFoldTests.probe:3"]),
            ("class PanelFoldTests:\n def probe(self):\n  pass\n", {"PanelFoldTests.probe": "fixture"}, ["stale PanelFoldTests.probe"]),
        )
        for source, raw, expected in fixtures:
            with self.subTest(source=source):
                self.assertEqual(script_launch_findings(source, INLINE_ROOT_READS_CLASSES, raw), expected)
        self.assertEqual(script_launch_findings(pathlib.Path(__file__).read_text(), INLINE_ROOT_READS_CLASSES, RAW_SCRIPT_LAUNCHES), [])


class SessionIdentityTests(TmpEnv):
    def test_invalid_storage_ids_are_rejected_before_filesystem_access(self):
        invalid = (
            "../../escaped-note",
            "",
            "../x",
            "a/b",
            "a\\b",
            "a..b",
            "a b",
            "$(x)",
            "é",
            "x" * 129,
            None,
            42,
        )
        for session in invalid:
            for constructor in (self.rm.NoteStore,):
                with self.subTest(session=session, store=constructor.__name__):
                    with self.assertRaisesRegex(ValueError, "invalid-session-id"):
                        constructor(session)
        self.assertFalse((self.base / "adt-relay-monitor").exists())
        for key in ("a..b", "a b", "$(x)", "é", "", None, 42):
            with self.subTest(window_key=key):
                with self.assertRaisesRegex(ValueError, "invalid-window-key"):
                    self.rm.WindowLock(key, home=self.base / "home")

    def test_normal_session_ids_store_inside_note_directory(self):
        for session in (
            "sess-1",
            "019c6e27-e55b-73d1-87d8-4e01f1f75043",
            "thread_A.1",
            "x" * 128,
        ):
            with self.subTest(session=session):
                store = self.rm.NoteStore(session)
                store.update(lambda note: note.update({"seat": "a.planner"}))
                self.assertEqual(
                    store.path.resolve().parent,
                    (self.base / "adt-relay-monitor").resolve(),
                )
                self.assertEqual(store.load()["seat"], "a.planner")

    def invalid_entry(self, mode, session, source):
        with tempfile.TemporaryDirectory(dir=self.base) as scratch:
            scratch = pathlib.Path(scratch)
            tmpdir = scratch / "one" / "two"
            tmpdir.mkdir(parents=True)
            before = set(scratch.rglob("*"))
            env = dict(os.environ, TMPDIR=str(tmpdir))
            cmd = [sys.executable, str(SCRIPT), mode, "--host", "codex"]
            payload = {
                "hook_event_name": "PostToolUse",
                "tool_input": {"command": "tools/relay submit d.md | head"},
                "tool_response": {"stdout": ""},
            }
            if source == "payload":
                payload["session_id"] = session
                env["CLAUDE_CODE_SESSION_ID"] = "valid-fallback"
            elif source == "flag":
                cmd.extend(["--session", session])
                env["CLAUDE_CODE_SESSION_ID"] = "valid-fallback"
            else:
                env[source] = session
            try:
                result = subprocess.run(
                    cmd,
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )
            except subprocess.TimeoutExpired:
                self.fail("invalid session entry did not refuse to start")
            self.assertEqual(set(scratch.rglob("*")), before)
            return result

    def test_invalid_hook_sessions_exit_zero_without_writes(self):
        for mode in ("drain", "session-start", "session-end"):
            for session in ("../../escaped-note", ""):
                for source in (
                    "payload",
                    "flag",
                    "CLAUDE_CODE_SESSION_ID",
                    "CODEX_THREAD_ID",
                ):
                    with self.subTest(mode=mode, session=session, source=source):
                        result = self.invalid_entry(mode, session, source)
                        self.assertEqual(result.returncode, 0, result.stderr)


    def test_invalid_cli_sessions_report_reason_and_refuse(self):
        for mode in ("status", "follow"):
            for session in ("../../escaped-note", ""):
                for source in (
                    "flag",
                    "CLAUDE_CODE_SESSION_ID",
                    "CODEX_THREAD_ID",
                ):
                    with self.subTest(mode=mode, session=session, source=source):
                        result = self.invalid_entry(mode, session, source)
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertIn("invalid-session-id", result.stderr)


class NoteStoreTests(TmpEnv):
    def test_strict_note_read_distinguishes_absence_damage_and_io_failure(self):
        reader = getattr(self.rm, "doorbell_note", None)
        self.assertIsNotNone(reader, "the monitor must use the strict note reader")
        store = self.rm.NoteStore("sess-1")
        path = store.path
        self.assertIsInstance(reader.read_note(path), reader.Missing)
        for data in (b"", b"{", b"\xff", b"null", b"[]", b'{"u3":1,"u3":2}', b'{"n":NaN}'):
            with self.subTest(data=data):
                path.write_bytes(data)
                self.assertIsInstance(reader.read_note(path), reader.Malformed)
                self.assertEqual(path.read_bytes(), data)

        path.write_bytes(b'{"seat":"a.planner"}')
        self.assertEqual(reader.read_note(path), {"seat": "a.planner"})
        with mock.patch.object(os, "open", side_effect=PermissionError(errno.EACCES, "denied")):
            self.assertIsInstance(reader.read_note(path), reader.Unreadable)
        # ENOENT after a successful open is not a fresh window.
        with mock.patch.object(os, "fstat", side_effect=FileNotFoundError(errno.ENOENT, "late")):
            self.assertIsInstance(reader.read_note(path), reader.Unreadable)
        with mock.patch.object(reader, "read_note", return_value=reader.Unreadable(PermissionError())):
            with self.assertRaises(PermissionError):
                store.update(lambda note: note.update(host="codex"))
        self.assertEqual(path.read_bytes(), b'{"seat":"a.planner"}')

    def test_unrelated_update_preserves_u3_and_the_original_wait_time(self):
        store = self.rm.NoteStore("sess-1")
        identity = dict(window_key="cx-sess-1", session_id="seat-session", generation=7, instance="first")
        wait = dict(identity, at_ms=123)
        for state in ("reserved", "printed", "suppressed"):
            with self.subTest(state=state):
                entry = dict(identity, state=state)
                store.update(lambda n: n.update(u3=entry, last_wait=wait))
                store.update(lambda n: n.update(reason_detail="unrelated"))
                saved = self.rm.NoteStore("sess-1").load()
                self.assertEqual(saved.get("u3"), entry)
                self.assertEqual(saved.get("last_wait"), wait)
                self.assertEqual(saved["reason_detail"], "unrelated")
                self.assertEqual(self.rm.doorbell_note.read_note(store.path)["last_wait"]["at_ms"], 123)

    def test_note_dir_is_private_and_under_tmpdir(self):
        d = self.rm.note_dir()
        self.assertEqual(d, self.base / "adt-relay-monitor")
        self.assertEqual(oct(d.stat().st_mode & 0o777), "0o700")

    def test_load_returns_defaults_when_absent(self):
        note = self.rm.NoteStore("sess-1").load()
        self.assertEqual(
            (note["binding_gen"], note["phase"], note["progress"], note["frame"]),
            (0, "not-started", {}, None),
        )

    def test_save_is_atomic_and_private(self):
        store = self.rm.NoteStore("sess-1")
        with store.state_lock():
            note = store.load()
            note["seat"] = "a.planner"
            store.save(note)
        self.assertEqual(oct(store.path.stat().st_mode & 0o777), "0o600")
        self.assertEqual(json.loads(store.path.read_text())["seat"], "a.planner")
        self.assertEqual(
            [p.name for p in store.path.parent.iterdir() if p.name.endswith(".tmp")], []
        )

    def test_update_is_read_modify_write_under_lock(self):
        store = self.rm.NoteStore("sess-1")
        store.update(lambda n: n.__setitem__("seat", "a.planner"))
        store.update(lambda n: n.__setitem__("root", "/r"))
        note = store.load()
        self.assertEqual((note["seat"], note["root"]), ("a.planner", "/r"))

    def test_observer_reports_one_event_per_acquisition(self):
        store = self.rm.NoteStore("sess-1")
        seen = []
        store.observer = lambda ev: seen.append(ev)
        with store.state_lock():
            pass
        self.assertEqual(seen, ["lock-attempt"])  # uncontended: one event
        holder = self.rm.NoteStore("sess-1")
        seen.clear()
        with holder.state_lock():
            with self.assertRaises(self.rm.LockTimeout):
                with store.state_lock(
                    timeout=0.15
                ):  # contended: several 10 ms retries, still one event
                    pass
        self.assertEqual(seen, ["lock-attempt"])

    def test_state_lock_is_bounded(self):
        store = self.rm.NoteStore("sess-1")
        other = self.rm.NoteStore("sess-1")
        with store.state_lock():
            t0 = time.monotonic()
            with self.assertRaises(self.rm.LockTimeout):
                with other.state_lock(timeout=0.2):
                    pass
            self.assertLess(time.monotonic() - t0, 1.0)

    def test_session_sources_in_order(self):
        rm = self.rm
        with mock.patch.dict(
            os.environ, {"CLAUDE_CODE_SESSION_ID": "c", "CODEX_THREAD_ID": "x"}
        ):
            self.assertEqual(rm.resolve_session(ns(session="flag")), "flag")
            self.assertEqual(rm.resolve_session(ns()), "c")
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "x"}):
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
            self.assertEqual(rm.resolve_session(ns()), "x")
        self.assertIsNone(rm.resolve_session(ns()))


class WindowLockTests(TmpEnv):
    def test_probe_out_of_range_pid_reads_dead(self):
        for pid in (2**31, 2**63, -(2**63)-1):
            with self.subTest(pid=pid):
                self.assertEqual(self.rm.process_probe(pid), "dead")

    def test_probe_eperm_reads_alive(self):
        probe_os = types.SimpleNamespace(
            kill=mock.Mock(side_effect=PermissionError(errno.EPERM, "denied"))
        )
        with mock.patch.object(self.rm, "os", probe_os):
            self.assertEqual(self.rm.process_probe(os.getpid()), "alive")

    def test_window_lock_second_acquire_fails_and_holder_is_readable(self):
        a = self.rm.WindowLock("w-s", home=self.base / "home")
        b = self.rm.WindowLock("w-s", home=self.base / "home")
        self.assertTrue(a.acquire())
        a.stamp("inst-a")
        self.assertFalse(b.acquire())
        self.assertEqual(b.holder_instance(), "inst-a")
        a.release()
        self.assertTrue(b.acquire())
        b.release()

    @contextlib.contextmanager
    def linux_start_fixture(self, pid, *, ticks, clock, boot_id):
        # Exercise the real kernel readers against controlled /proc bytes on either host.
        w = self.rm.window
        isdir = os.path.isdir

        def read(path, *args, **kwargs):
            if path == f"/proc/{pid}/stat":
                if ticks is None:
                    raise PermissionError(path)
                fields = ["S"] + ["0"] * 18 + [str(ticks)]
                return io.StringIO(f"{pid} (test (follower)) " + " ".join(fields))
            if path == "/proc/stat":
                return io.StringIO(f"cpu 0 0 0 0\nbtime {clock[0]}\n")
            if path == "/proc/sys/kernel/random/boot_id":
                if boot_id is None:
                    raise FileNotFoundError(path)
                return io.StringIO(boot_id + "\n")
            raise AssertionError(f"unexpected kernel read: {path}")

        with (
            mock.patch.object(w.os.path, "isdir", side_effect=lambda p: p == "/proc/self" or isdir(p)),
            mock.patch.object(w, "open", side_effect=read, create=True),
            mock.patch.object(w.os, "sysconf", return_value=100),
        ):
            yield

    def test_clock_move_keeps_follower_armed(self):
        rm = self.rm
        pid = os.getpid()
        boot_id = "1085065a-8cfd-4cb7-8527-38e8fa759cfd"
        clock = [1700000000]
        store = rm.NoteStore("clock-test")
        key = rm.session_window_key(store.session)
        lock = rm.WindowLock(key, home=self.base / "home")
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        with self.linux_start_fixture(pid, ticks=12345, clock=clock, boot_id=boot_id):
            stamp = dict(instance="clock-test", pid=pid, start_time=rm.process_start_time(pid),
                         start_id=f"linux:{boot_id}:12345")
            # A wire-format fixture so the base can exercise its real stamp reader.
            lock._path.write_text(json.dumps(stamp))
            store.update(lambda n: n.update(window=key, leader={**stamp, "doorbell_armed": True},
                                           root="/fixture", progress={"/fixture": {"file": "lane/r1.md"}}))
            clock[0] += 7
            self.assertEqual(rm.readiness(store)[0], "armed")

    def test_reused_pid_is_dead_even_with_equal_legacy_start_time(self):
        rm = self.rm
        pid = os.getpid()
        boot_id = "1085065a-8cfd-4cb7-8527-38e8fa759cfd"
        with self.linux_start_fixture(pid, ticks=12346, clock=[1700000000], boot_id=boot_id):
            record = dict(pid=pid, start_time=rm.process_start_time(pid),
                          start_id=f"linux:{boot_id}:12345")
            self.assertEqual(rm.process_liveness(record), "dead")

    def test_missing_observed_identity_does_not_fall_back_to_legacy_start(self):
        rm = self.rm
        pid = os.getpid()
        with self.linux_start_fixture(pid, ticks=12345, clock=[1700000007], boot_id=None):
            record = dict(pid=pid, start_time="1970-01-01 00:00:00",
                          start_id="linux:1085065a-8cfd-4cb7-8527-38e8fa759cfd:12345")
            self.assertEqual(rm.process_liveness(record), "alive")

    def test_darwin_unparseable_start_keeps_probe(self):
        rm = self.rm
        record = dict(pid=23, start_id="darwin:1700000000.000000", start_time="unknown")
        with (
            mock.patch.object(sys, "platform", "darwin"),
            mock.patch.object(rm, "process_probe", return_value=rm.PROC_ALIVE),
            mock.patch.object(rm.window, "process_start_id", return_value=None),
            mock.patch.object(rm.window, "ps_process_table",
                              return_value=(1, "claude", "Tue Nov 14 22:13:20 2023")) as ps,
        ):
            self.assertEqual(rm.process_liveness(record), rm.PROC_ALIVE)
            ps.assert_called_once()

    def test_dead_pid_probe_wins_even_with_equal_start_identity(self):
        rm = self.rm
        pid = os.getpid()
        boot_id = "1085065a-8cfd-4cb7-8527-38e8fa759cfd"
        with (
            self.linux_start_fixture(pid, ticks=12345, clock=[1700000000], boot_id=boot_id),
            mock.patch.object(rm, "process_probe", return_value="dead"),
        ):
            record = dict(pid=pid, start_time=rm.process_start_time(pid),
                          start_id=f"linux:{boot_id}:12345")
            self.assertEqual(rm.process_liveness(record), "dead")

    def test_followup_malformed_id_uses_equal_legacy_time(self):
        rm = self.rm
        for value in (None, 42, ""):
            with (
                self.subTest(value=value),
                mock.patch.object(rm, "process_probe", return_value="alive"),
                mock.patch.object(rm.window, "process_start_id", return_value="darwin:1700000000.000000"),
                mock.patch.object(rm, "process_start_time", return_value="Tue Nov 14 22:13:20 2023"),
            ):
                record = dict(pid=23, start_id=value, start_time="Tue Nov 14 22:13:20 2023")
                self.assertEqual(rm.process_liveness(record), "alive")

    def test_followup_malformed_id_unequal_legacy_time(self):
        rm = self.rm
        for value in (None, 42, ""):
            with (
                self.subTest(value=value),
                mock.patch.object(rm, "process_probe", return_value="alive"),
                mock.patch.object(rm.window, "process_start_id", return_value="darwin:1700000000.000000"),
                mock.patch.object(rm, "process_start_time", return_value="Tue Nov 14 22:13:22 2023"),
            ):
                record = dict(pid=23, start_id=value, start_time="Tue Nov 14 22:13:20 2023")
                self.assertEqual(rm.process_liveness(record), "dead")

    def _followup_darwin_liveness(self, start):
        rm = self.rm
        w = rm.window
        row = (1, "monitor", start) if start else None
        isdir = os.path.isdir
        with (
            mock.patch.object(w.os.path, "isdir", side_effect=lambda p: p != "/proc/self" and isdir(p)),
            mock.patch.object(w, "_darwin_start", return_value=None),
            mock.patch.object(rm.sys, "platform", "darwin"),
            mock.patch.object(w, "ps_process_table", return_value=row),
            mock.patch.object(rm, "process_probe", return_value="alive"),
        ):
            record = dict(pid=23, start_id="darwin:1700000000.000000", start_time="Tue Nov 14 22:13:20 2023")
            return rm.process_liveness(record, timeout=0.25)

    def test_followup_darwin_ps_mismatch(self):
        self.assertEqual(self._followup_darwin_liveness("Tue Nov 14 22:14:00 2023"), "dead")

    def test_followup_darwin_ps_boundary(self):
        self.assertEqual(self._followup_darwin_liveness("Tue Nov 14 22:13:21 2023"), "alive")
        self.assertEqual(self._followup_darwin_liveness("Tue Nov 14 22:13:22 2023"), "dead")

    def test_followup_darwin_ps_controls(self):
        for start in ("Tue Nov 14 22:13:20 2023", None, "unparseable"):
            with self.subTest(start=start):
                self.assertEqual(self._followup_darwin_liveness(start), "alive")

    def _followup_linux_liveness(self, ticks, boot_id):
        rm = self.rm
        pid = os.getpid()
        record = dict(pid=pid, start_id="linux:1085065a-8cfd-4cb7-8527-38e8fa759cfd:12345",
                      start_time="Tue Nov 14 22:13:20 2023")
        with (
            self.linux_start_fixture(pid, ticks=ticks, clock=[1700000007], boot_id=boot_id),
            mock.patch.object(rm, "process_probe", return_value="alive"),
            mock.patch.object(rm, "process_start_time", side_effect=AssertionError("Linux identity used legacy time")),
        ):
            return rm.process_liveness(record)

    def test_followup_linux_partial_ticks_mismatch(self):
        self.assertEqual(self._followup_linux_liveness(12346, None), "dead")

    def test_followup_linux_partial_controls(self):
        self.assertEqual(self._followup_linux_liveness(None, None), "alive")
        self.assertEqual(self._followup_linux_liveness(12345, None), "alive")
        self.assertEqual(self._followup_linux_liveness(12345, "1085065a-8cfd-4cb7-8527-38e8fa759cfe"), "dead")

    def test_followup_linux_known_boot_unreadable_stat_uses_probe(self):
        self.assertEqual(
            self._followup_linux_liveness(None, "1085065a-8cfd-4cb7-8527-38e8fa759cfd"),
            "alive",
        )

    def test_followup_readiness_rejects_reused_pid(self):
        rm = self.rm
        store = rm.NoteStore("reused-pid")
        key = rm.session_window_key(store.session)
        lock = rm.WindowLock(key, home=self.base / "home")
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        stamp = dict(instance="prior", pid=os.getpid(), start_id="darwin:1700000000.000000")
        lock._path.write_text(json.dumps(stamp))
        store.update(lambda n: n.update(window=key, leader=stamp, phase="following",
                                       root="/fixture", progress={"/fixture": {"file": "lane/r1.md"}}))
        with (
            mock.patch.object(rm.window, "process_start_id", return_value="darwin:1700000001.000000"),
            mock.patch.object(rm, "process_probe", return_value="alive"),
        ):
            self.assertEqual(rm.readiness(store)[0], "not-started")

    def test_leader_record_matches_live_process(self):
        rec = self.rm.leader_record()
        self.assertEqual(rec["pid"], os.getpid())
        self.assertEqual(self.rm.process_liveness(rec), "alive")
        start_id = rec.get("start_id")
        if sys.platform == "darwin":
            self.assertRegex(start_id or "", r"^darwin:[0-9]+\.[0-9]{6}$")
        elif sys.platform.startswith("linux"):
            self.assertRegex(start_id or "", r"^linux:[0-9a-f-]+:[0-9]+$")
        wrong_time = {**rec, "start_time": "1970-01-01 00:00:00"}
        if start_id is not None:
            self.assertEqual(self.rm.process_liveness(wrong_time), "alive")
        wrong_time.pop("start_id", None)
        self.assertEqual(self.rm.process_liveness(wrong_time), "dead")
        self.assertEqual(self.rm.process_liveness({**rec, "pid": 2**22 - 1}), "dead")
        for pid in (0, -1, True, "invalid"):
            with self.subTest(pid=pid):
                self.assertEqual(self.rm.process_liveness({"pid": pid}), "dead")

    def test_probe_classifies_by_errno(self):
        for error, expected in (
            (None, "alive"),
            (errno.EPERM, "alive"),
            (errno.ESRCH, "dead"),
            (errno.EINVAL, "unknown"),
        ):
            with self.subTest(error=error):
                side_effect = None if error is None else OSError(error, "probe failed")
                with mock.patch.object(self.rm.os, "kill", side_effect=side_effect):
                    self.assertEqual(self.rm.process_probe(os.getpid()), expected)

    def test_absent_process_reads_dead(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait(timeout=STARTUP_WAIT_SECONDS)
        self.assertEqual(self.rm.process_liveness({"pid": child.pid}), "dead")

    def test_start_time_evidence(self):
        for recorded, observed, expected in (
            (None, "A", "alive"),
            ("A", None, "alive"),
            (None, None, "alive"),
            ("A", "A", "alive"),
            ("A", "B", "dead"),
        ):
            with self.subTest(recorded=recorded, observed=observed):
                with (
                    mock.patch.object(self.rm, "process_probe", return_value="alive"),
                    mock.patch.object(
                        self.rm, "process_start_time", return_value=observed
                    ),
                ):
                    self.assertEqual(
                        self.rm.process_liveness(
                            {"pid": os.getpid(), "start_time": recorded}
                        ),
                        expected,
                    )
        with (
            mock.patch.object(
                self.rm.os, "kill", side_effect=OSError(errno.EPERM, "refused")
            ),
            mock.patch.object(self.rm, "process_start_time", return_value="B"),
        ):
            self.assertEqual(
                self.rm.process_liveness({"pid": os.getpid(), "start_time": "A"}),
                "dead",
            )

    def test_unknown_propagates_through_liveness(self):
        with mock.patch.object(self.rm, "process_start_time", return_value=None):
            for error, expected in ((errno.EINVAL, "unknown"), (errno.ESRCH, "dead")):
                with self.subTest(error=error):
                    with mock.patch.object(
                        self.rm.os, "kill", side_effect=OSError(error, "probe failed")
                    ):
                        self.assertEqual(
                            self.rm.process_liveness(
                                {"pid": os.getpid(), "start_time": "A"}
                            ),
                            expected,
                        )


class SinkTests(TmpEnv):
    def test_fd_sink_is_nonblocking_and_waits_bounded(self):
        r, w = os.pipe()
        sink = self.rm.FdSink(w)
        total = 0
        while True:
            n = sink.write(b"x" * 65536)
            if n == 0:
                break
            total += n
        self.assertGreater(total, 0)
        t0 = time.monotonic()
        self.assertFalse(sink.wait_writable(0.1))
        self.assertLess(time.monotonic() - t0, 0.5)
        os.read(r, total)
        self.assertTrue(sink.wait_writable(0.5))
        os.close(r)
        os.close(w)


class HostTableTests(TmpEnv):
    def decide(self, flag="auto", env=None, payload=None):
        return self.rm.decide_host(ns(host=flag), payload, env or {})

    def test_row1_flag_and_env_override_win(self):
        self.assertEqual(
            self.decide(
                flag="codex",
                env={"CLAUDE_PLUGIN_ROOT": "/p"},
                payload={"prompt_id": "x"},
            ),
            "codex",
        )
        self.assertEqual(
            self.decide(env={"ADT_HOST": "claude-code", "PLUGIN_ROOT": "/x"}),
            "claude-code",
        )

    def test_row2_environment_evidence(self):
        fresh = {
            "cwd": "/w",
            "hook_event_name": "SessionStart",
            "model": "m",
            "permission_mode": "default",
            "session_id": "s",
            "source": "startup",
            "transcript_path": None,
        }
        self.assertEqual(self.decide(env={"PLUGIN_ROOT": "/x"}, payload=fresh), "codex")
        self.assertEqual(
            self.decide(env={"CLAUDE_PLUGIN_ROOT": "/plug"}, payload=fresh),
            "claude-code",
        )  # the measured Claude plugin-hook environment (hook-env capture, v2.0.26)
        self.assertEqual(
            self.decide(env={"CLAUDE_PROJECT_DIR": "/p"}, payload=fresh), "host-unknown"
        )  # documented but absent in the capture: not consulted
        self.assertEqual(
            self.decide(env={"CLAUDE_PLUGIN_ROOT": ""}, payload=fresh), "host-unknown"
        )  # empty is unset (the monitor process sees it empty)
        self.assertEqual(
            self.decide(
                env={
                    "PLUGIN_ROOT": "/x",
                    "CLAUDE_PLUGIN_ROOT": "/x",
                    "PLUGIN_DATA": "/d",
                    "CLAUDE_PLUGIN_DATA": "/d",
                },
                payload=fresh,
            ),
            "codex",
            # the exact pinned Codex plugin-route export set (discovery.rs:265-270)
            # decides
            # codex
        )
        self.assertEqual(
            self.decide(env={"CLAUDE_PLUGIN_ROOT": "/plug"}, payload={"turn_id": "t"}),
            "host-ambiguous",
            # Claude environment against Codex payload evidence: the reverse-direction
            # conflict
        )

    def test_row3_payload_evidence(self):
        self.assertEqual(
            self.decide(payload={"turn_id": "t", "session_id": "s"}), "codex"
        )
        self.assertEqual(self.decide(payload={"prompt_id": "p"}), "claude-code")
        self.assertEqual(
            self.decide(payload={"effort": {"level": "high"}}), "claude-code"
        )

    def test_ambiguity_and_unknown(self):
        self.assertEqual(
            self.decide(payload={"turn_id": "t", "prompt_id": "p"}), "host-ambiguous"
        )
        self.assertEqual(
            self.decide(env={"PLUGIN_ROOT": "/x"}, payload={"prompt_id": "p"}),
            "host-ambiguous",
        )
        fresh = {
            "cwd": "/w",
            "hook_event_name": "SessionStart",
            "model": "m",
            "permission_mode": "default",
            "session_id": "s",
            "source": "startup",
            "transcript_path": None,
        }
        self.assertEqual(self.decide(payload=fresh), "host-unknown")
        self.assertEqual(
            self.decide(
                env={"CLAUDECODE": "1"},
                payload={"hook_event_name": "SessionStart", "session_id": "s"},
            ),
            "host-unknown",
        )
        self.assertEqual(
            self.decide(env={"ADT_HOST": "codex", "CLAUDECODE": "1"}, payload=fresh),
            "codex",
        )


class IndexReaderTests(TmpEnv):
    def test_missing_and_malformed_header(self):
        self.assertEqual(self.rm.read_index(self.index).error, "index-missing")
        self.index.write_text("| a | b |\n|---|---|\n")
        self.assertEqual(self.rm.read_index(self.index).error, "index-malformed")

    def test_rows_parse_with_positions_and_unescaping(self):
        write_index(self.index, row(1, to=r"x\|y.planner") + row(2))
        snap = self.rm.read_index(self.index)
        self.assertIsNone(snap.error)
        self.assertEqual([r.position for r in snap.rows], [1, 2])
        self.assertEqual(snap.rows[0].cells["to"], "x|y.planner")
        self.assertIsNone(snap.rows[1].cells["cc"])
        self.assertEqual(self.rm.unescape_cell(r"a\\b"), r"a\b")

    def test_partial_trailing_row_is_ignored_and_flagged(self):
        self.index.write_text(HEADER + row(1) + "| 20260912-000002 | SITREP | Pair")
        snap = self.rm.read_index(self.index)
        self.assertEqual(len(snap.rows), 1)
        self.assertTrue(snap.partial_tail)
        self.assertIsNone(snap.error)

    def test_malformed_complete_row_and_duplicate_file_halt(self):
        write_index(self.index, row(1) + "| only | three | cells |\n" + row(3))
        snap = self.rm.read_index(self.index)
        self.assertEqual(snap.error, "index-malformed-row:2")
        self.assertEqual(len(snap.rows), 1)
        write_index(
            self.index,
            row(1, file="lane/same.md") + row(2, file="lane/same.md") + row(3),
        )
        snap = self.rm.read_index(self.index)
        self.assertEqual(snap.error, "duplicate-file-cell:2")
        self.assertEqual(len(snap.rows), 1)

    def test_line_grammar(self):
        write_index(self.index, row(1, to="B.Implementer, c.planner"))
        line = self.rm.row_to_line(
            self.rm.read_index(self.index).rows[0], "docs/x/.relays/v1"
        )
        self.assertTrue(line.endswith("\n"))
        obj = json.loads(line)
        self.assertEqual(list(obj), sorted(obj))
        self.assertEqual(obj["root"], "docs/x/.relays/v1")
        self.assertIsNone(obj["cc"])
        self.assertIsNone(obj["parent"])
        self.assertEqual(obj["file"], "lane/r1.md")
        self.assertNotIn(": ", line)

    def test_seat_matching_and_locate(self):
        write_index(
            self.index,
            row(
                1,
                frm="A.Planner",
                to="B.Implementer, c.planner",
                cc="ORCH.orchestrator-reviewer",
            )
            + row(2),
        )
        snap = self.rm.read_index(self.index)
        r = snap.rows[0]
        self.assertTrue(self.rm.names_seat(r, "c.planner"))
        self.assertTrue(self.rm.names_seat(r, "orch.orchestrator-reviewer"))
        self.assertFalse(self.rm.names_seat(r, "a.planner"))
        self.assertTrue(self.rm.is_own(r, "a.planner"))
        self.assertEqual(self.rm.locate(snap, self.rm.SENTINEL), -1)
        self.assertEqual(self.rm.locate(snap, {"file": "lane/r2.md", "position": 2}), 1)
        self.assertIsNone(self.rm.locate(snap, {"file": "lane/gone.md", "position": 9}))


class StallingSink:
    """
    Accepts `accept_first` bytes of the first write, then returns 0 until `released`.
    """

    def __init__(self, accept_first):
        self.buf = bytearray()
        self.accept_first = accept_first
        self.calls = 0
        self.released = False

    def write(self, data):
        self.calls += 1
        if self.calls == 1 and self.accept_first:
            self.buf += data[: self.accept_first]
            return self.accept_first
        if not self.released:
            return 0
        self.buf += data
        return len(data)

    def wait_writable(self, timeout):
        time.sleep(min(timeout, 0.01))
        return self.released

    def flush(self):
        pass


class GateSink:
    """
    Signals `entered` when a consumer is inside its locked write, then blocks until
    `release` is set.
    """

    def __init__(self):
        self.buf = bytearray()
        self.entered = threading.Event()
        self.release = threading.Event()

    def write(self, data):
        self.entered.set()
        if not self.release.wait(60.0):
            raise AssertionError('GateSink.write: release.wait returned False')
        self.buf += data
        return len(data)

    def wait_writable(self, timeout):
        return True

    def flush(self):
        pass


class FollowProcessMixin:
    """
    Helpers for real-subprocess follower witnesses.
    """

    def spawn(self, seat="b.implementer", extra_env=None, anchor=None, *,
              window_pid=None, window_start=None, session="psess"):
        env = dict(
            os.environ,
            ADT_SEAT=seat,
            ADT_RELAY_ROOT=str(self.root),
            **(extra_env or {}),
        )
        if anchor:
            env["ADT_RELAY_ANCHOR"] = anchor
        p = subprocess.Popen(
            follow_argv(window_pid, window_start, session=session),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self.addCleanup(
            lambda: (p.kill(), p.wait(timeout=10), p.stdout.close(), p.stderr.close())
        )
        return p

    def connect_api_fixture(self, pid, session="psess", *, window_start=None,
                            host="claude-code", ready_path="fixture-ready"):
        import window_record
        from .window_follow_fixture import fixed_window

        key = "cx-" + session if host == "codex" else fixed_window(self.rm.window, pid, window_start).key
        window_record.write(window_record.WindowRecord(
            window_key=key, host=host, host_session_id=session,
            seat_id="seat", seat_address="b.implementer", project_id="project",
            key_path="fixture-key", session_id="api-session", generation=1,
            ready_path=ready_path, connected=True, written_at_ms=1,
        ), home=pathlib.Path.home())

    def spawn_api_follower(self, pid, *, wait=True, release_row=None, ack_marker=None,
                           steady_marker=None, connected=True, claims_path=None,
                           skip_armed=False, accept_bytes=None, wait_fault=None,
                           session="psess", first_wait_completed=None, resume_fault=None,
                           unavailable_socket=None, full_pipe=False, fallback_marker=None,
                           extra_env=None, resume_trace=None, interrupt_u3=None,
                           host="claude-code", actual_ready=None, thread=None,
                           wait_gate=None, fill_stdout=None, two_replies=None,
                           hold_arrival=None, hold_startup=None, trace_locks=None,
                           stall_after_first=None, refuse_on_resume=None, fill_stderr=None):
        window_start = utc_lstart(pid)
        env = {**os.environ, **(extra_env or {})}
        if host == "codex":
            env["CODEX_THREAD_ID"] = thread or session
        barriers = {name: str(path) for name, path in dict(
            wait_gate=wait_gate, fill_stdout=fill_stdout, two_replies=two_replies,
            hold_arrival=hold_arrival, hold_startup=hold_startup, trace_locks=trace_locks,
            stall_after_first=stall_after_first, refuse_on_resume=refuse_on_resume, fill_stderr=fill_stderr,
        ).items() if path is not None}
        if hold_startup:
            env["ADT_TEST_STARTUP_DELAY"] = "120"
        if connected:
            self.connect_api_fixture(pid, session, window_start=window_start, host=host,
                                     ready_path=str(actual_ready) if actual_ready else "fixture-ready")
        if accept_bytes is not None:
            env["ADT_TEST_SINK_ACCEPT"] = str(accept_bytes)
        with tempfile.NamedTemporaryFile(dir=self.base) as unique:
            marker = pathlib.Path(unique.name)
        # Run the real CLI, its early and runtime handlers, and the real window
        # record and lock code. Only the keyed engine transport is a stand-in.
        code = f'''
import json, os, runpy, subprocess, sys, time
from pathlib import Path
sys.path[:0] = [{str(SCRIPT.parent)!r}, {str(SCRIPT.parent.parent)!r}]
from relay_engine import api_client

# Optional barriers are local to this child. Do not change the transport for other tests.
options = {barriers!r}
if options:
    import fcntl
    from relay_engine.tests.wait_support import wait_until

    def barrier(name):
        path = Path(options[name])
        path.with_suffix(".entered").touch()
        wait_until(path.exists, describe=lambda: "child waiting for " + str(path), ceiling=120)

    def unavailable(deadline):
        if "stall_after_first" in options:
            time.sleep(max(0, deadline - time.monotonic()))
        raise api_client.EndpointUnavailable("unknown")

    if "hold_startup" in options:
        original_sleep = time.sleep

        def startup(delay):
            if delay == float(os.environ["ADT_TEST_STARTUP_DELAY"]):
                barrier("hold_startup")
            else:
                original_sleep(delay)

        time.sleep = startup
    if "trace_locks" in options:
        lock = fcntl.flock

        def traced_lock(fd, op):
            inode = os.fstat(fd).st_ino
            result = "ok"
            try:
                return lock(fd, op)
            except OSError as error:
                result = type(error).__name__
                raise
            finally:
                with open(options["trace_locks"], "a") as trace:
                    print(json.dumps([inode, op, result]), file=trace)

        fcntl.flock = traced_lock
    if "hold_arrival" in options:
        write_bytes = os.write

        def hold_write(fd, data):
            if fd == 1 and data.startswith(b"relay: fixture-row "):
                barrier("hold_arrival")
            return write_bytes(fd, data)

        os.write = hold_write

    def fill(fd, marker):
        blocking = os.get_blocking(fd)
        os.set_blocking(fd, False)
        try:
            for block in (b"x" * 4096, b"x"):
                try:
                    while True:
                        os.write(fd, block)
                except BlockingIOError:
                    pass
        finally:
            os.set_blocking(fd, blocking)
        Path(marker).touch()

    def before_reply(number):
        if number == 2 and "fill_stdout" in options:
            fill(1, options["fill_stdout"])
        if number == 2 and "fill_stderr" in options:
            fill(2, options["fill_stderr"])
        if number >= 2 and "wait_gate" in options:
            barrier("wait_gate")
        if number == 4 and "two_replies" in options:
            Path(options["two_replies"]).touch()

shared = {str(claims_path) if claims_path else ""!r}
fault = {wait_fault!r}
attempted_fault = False
resume_fault = {resume_fault!r}
resume_trace = {str(resume_trace) if resume_trace else ""!r}
fallback = {str(fallback_marker) if fallback_marker else ""!r}
if fallback:
    import window
    kernel_start = window._kernel_start_epoch
    started = time.strftime(window.LSTART, time.gmtime(kernel_start(os.getpid()) or time.time()))
    window._kernel_start_epoch = lambda pid: None if pid == os.getpid() else kernel_start(pid)
    ps = Path(fallback + "-ps")
    ps.write_text("#!/bin/sh\\nprintf '%s\\\\n' " + repr(f"{{os.getppid()}} {{started}} python3") + "\\n")
    ps.chmod(0o700)
    run = subprocess.run

    def trace_ps(args, **kwargs):
        if args[0] != "ps" or args[-1] != str(os.getpid()):
            return run(args, **kwargs)
        result = run([str(ps), *args[1:]], **kwargs)
        if result.returncode == 0:
            Path(fallback).write_text(result.stdout)
        return result

    window.subprocess.run = trace_ps

def change_state(apply):
    path = Path(shared)
    state = json.loads(path.read_text())
    result = apply(state)
    tmp = path.with_name(path.name + ".next")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, path)
    return result

class Client:
    waits = 0
    reconnect = False

    def call(self, operation, args, **kwargs):
        global attempted_fault
        if Client.reconnect:
            if operation == "session.resume":
                if "refuse_on_resume" in options:
                    barrier("refuse_on_resume")
                    return api_client.ApiErrorValue("E_API", "refused", {{"kind": "session_replaced"}}, "retry")
                barrier("stall_after_first")
            if "stall_after_first" in options:
                unavailable(kwargs["deadline"])
        if operation == "session.doorbell-state" and shared and args["state"] == "armed":
            def arm(state):
                instance = args["instance_id"]
                state["trace"].append(["armed", instance])
                if not {skip_armed!r} and state["current"] != instance:
                    state["current"] = instance
                    state["claims"] = {{row: claim for row, claim in state["claims"].items()
                                      if claim[:2] != ["api-session", "doorbell"]
                                      or claim[2] == instance}}
                return {{}}
            return change_state(arm)
        if operation == "session.resume" and resume_trace:
            seats = {{"fixture-id": "b.implementer"}}
            Path(resume_trace).write_text(json.dumps([seats.get(args["key_id"]), args["session_id"]]))
        if operation == "session.resume" and resume_fault and not attempted_fault:
            attempted_fault = True
            Path({str(marker)!r}).touch()
            return api_client.ApiErrorValue("E_API", "refused", {{"kind": resume_fault}}, "retry")
        if operation == "session.resume":
            return {{"session_id": args["session_id"], "generation": "1",
                    "seat_id": "seat", "project_id": "project"}}
        if operation == "delivery.wait":
            if {full_pipe!r}:
                for chunk in (b"x" * 4096, b"x"):
                    try:
                        while True:
                            os.write(sys.stdout.fileno(), chunk)
                    except BlockingIOError:
                        pass
                Path({str(marker)!r}).touch()
                return api_client.ApiErrorValue("E_API", "refused", {{"kind": "session_replaced"}}, "retry")
            self.waits += 1
            if self.waits == 2 and ("stall_after_first" in options or "refuse_on_resume" in options):
                Client.reconnect = True
                unavailable(kwargs["deadline"])
            if options:
                before_reply(self.waits)
            completed = {str(first_wait_completed) if first_wait_completed else ""!r}
            if completed and self.waits == 2:
                Path(completed).touch()
            if fault and fault != "claim_not_held" and not attempted_fault:
                attempted_fault = True
                Path({str(marker)!r}).touch()
                if fault == "endpoint_mismatch":
                    raise api_client.EndpointUnavailable(fault)
                if fault == "ready_file_invalid":
                    raise api_client.LocalRefusal(fault)
                return api_client.ApiErrorValue("E_API", "refused", {{"kind": fault}}, "retry")
            steady = {str(steady_marker) if steady_marker else ""!r}
            if steady and self.waits == 1:
                def reject_spawn(event, args):
                    if event == "subprocess.Popen":
                        raise AssertionError("steady follower spawned a subprocess")
                sys.addaudithook(reject_spawn)
            if steady and self.waits == 12:
                Path(steady).touch()
            Path({str(marker)!r}).touch()
            time.sleep(0.01)
            gate = {str(release_row) if release_row else ""!r}
            rows = []
            ack = {str(ack_marker) if ack_marker else ""!r}
            if gate and Path(gate).exists() and not (ack and Path(ack).exists()):
                rows = [{{"relay_id": "fixture-row", "sender": "operator",
                          "subject": "transport test", "reoffer": "false"}}]
            if shared:
                def offer(state):
                    instance = args["instance_id"]
                    if ["wait", instance] not in state["trace"]:
                        state["trace"].append(["wait", instance])
                    return not state["marks"]
                if not change_state(offer):
                    rows = []
            return {{"rows": rows, "more": "0", "newest_handle": "0", "held": "0"}}
        if operation == "delivery.claim":
            if shared:
                def claim(state):
                    row = args["relay_id"]
                    holder = ["api-session", args["holder_kind"], args["holder_id"]]
                    if row in state["claims"] and state["claims"][row] != holder:
                        state["trace"].append(["claim_held", args["holder_id"]])
                        return api_client.ApiErrorValue("E_API_CONFLICT", "conflict",
                                                        {{"kind": "claim_held"}}, "retry")
                    state["claims"][row] = holder
                    return {{"claimed": "true"}}
                return change_state(claim)
            return {{"claimed": "true"}}
        if operation == "delivery.acknowledge":
            if fault == "claim_not_held" and not attempted_fault:
                attempted_fault = True
                return api_client.ApiErrorValue("E_API_CONFLICT", "conflict", {{"kind": fault}}, "retry")
            if shared:
                def mark(state):
                    row = args["relay_id"]
                    claim = state["claims"].get(row)
                    if not claim or claim[2] != args["holder_id"]:
                        return api_client.ApiErrorValue("E_API_CONFLICT", "conflict",
                                                        {{"kind": "claim_not_held"}}, "retry")
                    state["marks"].append(row)
                    return {{"outcome": "first"}}
                return change_state(mark)
            ack = {str(ack_marker) if ack_marker else ""!r}
            if ack:
                Path(ack).touch()
            return {{"outcome": "first"}}
        if operation not in ("session.doorbell-state", "session.end"):
            raise AssertionError(operation)
        return {{}}

    def close(self):
        pass

def key_for_path(path):
    key_id = "fixture-id" if not resume_trace or path == "fixture-key" else "other-key-id"
    return api_client.SeatKey(key_id, "fixture-secret")

api_client.read_key_file = key_for_path
missing_socket = {str(unavailable_socket) if unavailable_socket else ""!r}
if missing_socket:
    api_client.read_ready_record = lambda path: (api_client.ReadyFile(
        path, missing_socket, "fixture-store", "fixture-build", api_client._registry_and_digest()[1], 1), "1" * 64)
elif {bool(actual_ready)!r}:
    checked_read = api_client.read_ready_record
    mismatches = 0

    def traced_read(path):
        global mismatches
        value, digest = checked_read(path)
        if value.schema_digest != api_client._registry_and_digest()[1]:
            mismatches += 1
            if mismatches == 3:
                Path(path).with_name("third-mismatch").touch()
        return value, digest

    api_client.read_ready_record = traced_read
else:
    api_client.read_ready_record = lambda path: (object(), "1" * 64)
    api_client.ApiClient.open = lambda *args, **kwargs: Client()
interrupt = {interrupt_u3!r}
if interrupt:
    write = os.write
    stdout = sys.stdout.fileno()

    def at_u3(fd, data):
        if fd != stdout or data != b"relay-monitor: armed for b.implementer\\n":
            return write(fd, data)
        if interrupt == "before":
            os._exit(81)
        count = write(fd, data)
        os._exit(82 if count == len(data) else 83)

    os.write = at_u3
sys.argv = {follow_argv(pid, window_start, session=session, host=host)[1:]!r}
runpy.run_path(sys.argv[0], run_name="__main__")
'''
        proc = subprocess.Popen(
            [sys.executable, "-c", code], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.addCleanup(
            lambda: (proc.kill(), proc.wait(timeout=10), proc.stdout.close(), proc.stderr.close())
        )
        if wait:
            end = time.monotonic() + STARTUP_WAIT_SECONDS
            while not marker.exists() and proc.poll() is None and time.monotonic() < end:
                time.sleep(0.01)
            if not marker.exists():
                error = proc.stderr.read() if proc.poll() is not None else b""
                self.fail(f"delivery.wait not reached; exit={proc.poll()}, stderr={error!r}")
        return proc

    def wait_note(self, pred, timeout=STARTUP_WAIT_SECONDS, *, session="psess"):
        store, end = self.rm.NoteStore(session), time.monotonic() + timeout
        while time.monotonic() < end:
            note = store.load()
            if pred(note):
                return note
            time.sleep(0.05)
        self.fail(
            "note condition not observed: "
            + json.dumps(store.load(), default=str)[:300]
        )

    def wait_for_own_leader(self, proc, *, session="psess"):
        return self.wait_note(
            lambda note: (note.get("leader") or {}).get("pid") == proc.pid, session=session
        )

    def wait_for_armed(self, proc, *, session="psess"):
        # The subprocess marker records entry to delivery.wait, before the reply.
        return self.wait_note(
            lambda note: (note.get("leader") or {}).get("pid") == proc.pid
            and note["leader"].get("doorbell_armed") is True, session=session
        )

    def bound(self, note):
        return (
            note.get("phase") in ("following", "waiting-for-binding")
            and note.get("leader")
            and str(self.root) in note.get("progress", {})
        )

    def read_lines(self, proc, count, timeout=STARTUP_WAIT_SECONDS):
        out, end = [], time.monotonic() + timeout
        fd = proc.stdout.fileno()
        os.set_blocking(fd, False)
        buf = b""
        while len(out) < count and time.monotonic() < end:
            r, _, _ = select.select([fd], [], [], 0.2)
            if r:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    out.append(json.loads(line))
        return out


def host_proc_start(pid):
    """Use field 22 from Linux procfs, or the UTC lstart string on macOS."""
    if sys.platform.startswith("linux"):
        stat = pathlib.Path(f"/proc/{pid}/stat").read_text()
        return stat.rsplit(")", 1)[1].split()[19]
    return utc_lstart(pid)


def utc_lstart(pid):
    """A live process's start time in `ps`'s TZ=UTC lstart format (the window test seam's format), read the
    way the doorbell reads it: from the kernel, so the tests run where no `ps` is installed (G-A1 linux leg)."""
    if str(HERE.parent) not in sys.path:
        sys.path.insert(0, str(HERE.parent))
    import window  # the module relay-monitor.py imports, beside it

    start = window.process_start(pid)
    if start is None:
        raise AssertionError(f"no start time for live pid {pid}")
    return start


def bounded(fn, timeout=STARTUP_WAIT_SECONDS):
    """Run `fn` in a thread and fail fast if it blocks (fold T3: a blocking-lock regression fails in seconds)."""
    box = {}

    def run():
        try:
            box["value"] = fn()
        except BaseException as exc:  # re-raised in the caller
            box["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise AssertionError(f"blocked for more than {timeout} s")
    if "error" in box:
        raise box["error"]
    return box.get("value")


class WindowDoorbellTests(FollowProcessMixin, TmpEnv):
    """One doorbell per window (DD-v3-adapter § 4.2, A4; plan Task 2)."""

    def window_key(self, pid=None):
        from .window_follow_fixture import fixed_window

        return fixed_window(self.rm.window, pid or os.getpid()).key

    def other_window(self):
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait()))
        return sleeper.pid

    def test_second_doorbell_in_window_exits_silently(self):
        first = self.spawn_api_follower(os.getpid())
        self.wait_note(lambda n: n.get("leader") and n.get("window") == self.window_key())
        second = self.spawn_api_follower(os.getpid(), wait=False)
        second.wait(timeout=STARTUP_WAIT_SECONDS)
        self.assertEqual(second.returncode, 0)
        self.assertEqual(second.stdout.read(), b"")
        self.assertEqual(second.stderr.read(), b"")
        self.assertIsNone(first.poll())

    def test_no_standby_records_are_written(self):
        self.spawn_api_follower(os.getpid())
        self.wait_note(lambda n: n.get("leader"))
        second = self.spawn_api_follower(os.getpid(), wait=False)
        second.wait(timeout=STARTUP_WAIT_SECONDS)
        self.assertNotIn("standbys", self.rm.NoteStore("psess").load())

    def test_lock_released_on_exit_admits_next(self):
        first = self.spawn_api_follower(os.getpid())
        old = self.wait_note(lambda n: n.get("leader"))["leader"]["instance"]
        first.kill()
        first.wait(timeout=10.0)
        nxt = self.spawn_api_follower(os.getpid())
        self.wait_note(lambda n: n.get("leader") and n["leader"]["instance"] != old)
        self.assertIsNone(nxt.poll())

    def test_status_reports_window_holder(self):
        proc = self.spawn_api_follower(os.getpid())
        self.assertTrue(self.wait_for_armed(proc).get("window"))
        state, note = bounded(lambda: self.rm.readiness(self.rm.NoteStore("psess")))
        self.assertEqual(state, "armed")
        line = bounded(lambda: self.rm.status_line(self.rm.NoteStore("psess"), None)).splitlines()[0]
        self.assertTrue(line.startswith("relay-monitor: armed "), line)
        self.assertIn(" window=%s " % self.window_key(), line + " ")
        output = io.StringIO()
        with (mock.patch.object(self.rm, "read_payload", return_value={"source": "startup"}),
              contextlib.redirect_stdout(output)):
            self.assertEqual(self.rm.session_start(ns(session="psess", host="claude-code")), 0)
        context = json.loads(output.getvalue())["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(context.splitlines()[0].startswith("relay-monitor: armed "), context)

    def test_readiness_never_takes_the_window_lock(self):
        # fold F2: a probe that takes the lock, even briefly, makes a doorbell starting then exit silently
        proc = self.spawn_api_follower(os.getpid())
        self.wait_for_armed(proc)

        def refuse(_lock):
            raise AssertionError("readiness took the window lock")

        with mock.patch.object(self.rm.WindowLock, "acquire", refuse):
            state, note = bounded(lambda: self.rm.readiness(self.rm.NoteStore("psess")))
        self.assertEqual(state, "armed")
        self.assertEqual(note["window"], self.window_key())

    def test_doorbell_started_during_a_probe_keeps_running(self):
        # fold F2, C's p9 shape: start a doorbell while a readiness probe runs; the no-probe control first
        win = self.other_window()
        store = self.rm.NoteStore("psess")
        store.update(lambda n: n.update(window=self.window_key(win)))
        started = []

        def start_doorbell():
            started.append(self.spawn_api_follower(win))

        start_doorbell()  # control: no probe running
        self.assertIsNone(started[0].poll())
        started[0].kill()
        started[0].wait(timeout=10)
        bounded(lambda: self.rm.readiness(store, _between=start_doorbell), timeout=60)
        self.wait_for_own_leader(started[-1])
        self.assertIsNone(started[1].poll(), "the doorbell started during the probe exited")

    def test_real_window_path_uses_the_host_record(self):
        # fold T2: no ADT_WINDOW_* seam; HOME holds a sessions record for this test process, the doorbell's parent
        home = self.base / "home"
        sessions = home / ".claude" / "sessions"
        sessions.mkdir(parents=True)
        start = host_proc_start(os.getpid())
        (sessions / f"{os.getpid()}.json").write_text(json.dumps({"pid": os.getpid(), "procStart": start}))
        write_index(self.index, row(1, to="b.implementer"))
        self.spawn(extra_env={"HOME": str(home)})
        note = self.wait_note(lambda n: n.get("leader") and n.get("window"))
        self.assertEqual(note["window"], self.window_key())

    def test_different_windows_both_run(self):
        a = self.spawn_api_follower(os.getpid())
        self.wait_note(lambda n: n.get("leader"))
        b = self.spawn_api_follower(self.other_window(), session="other-window")
        self.wait_for_own_leader(b, session="other-window")
        self.assertIsNone(a.poll())
        self.assertIsNone(b.poll())


def script_digest8():
    import hashlib

    return hashlib.sha256(SCRIPT.read_bytes()).hexdigest()[:8]


def kit_version():
    text = (REPO / "tools" / "relay_engine" / "version.py").read_text()
    return re.search(r'^KIT_VERSION = "([^"]+)"', text, re.M).group(1)


class BoundedStatusTests(TmpEnv):
    """`status` and SessionStart fit the locked 2 s on a wedged engine and name the doorbell (DD § 4.4, A6; Task 4)."""

    def setUp(self):
        super().setUp()
        self.store = self.rm.NoteStore("sess")
        self.store.update(lambda n: n.update(root=str(self.root)))
        self.wedged = self.base / "wedged-plugin"
        (self.wedged / "tools").mkdir(parents=True)
        (self.wedged / "tools" / "relay").write_text("import time\ntime.sleep(30)\n")

    def timed(self, argv, stdin=""):
        start = time.monotonic()
        proc = subprocess.run([sys.executable, str(SCRIPT), *argv], input=stdin, capture_output=True, text=True,
                              env=dict(os.environ), timeout=60)
        return time.monotonic() - start, proc

    def no_answer_remedy(self, plugin_root, *, child):
        # DD-v3-adapter erratum 2: the remedy names the program run_relay starts, quoted so it pastes as a command
        # On macOS the child can report the Cellar path for the parent's Homebrew alias.
        executable = sys.executable
        if child:
            executable = subprocess.check_output(
                [sys.executable, "-c", "import sys; print(sys.executable)"], text=True, timeout=60
            ).rstrip("\n")
        command = shlex.join([executable, str(pathlib.Path(plugin_root) / "tools" / "relay"), "status", "--root", str(self.root)])
        return f"remedy: the engine check did not answer within 1.0 s; run {command} to see the daemon's state"

    def assert_no_answer(self, text, plugin_root, *, child=True):
        first = text.splitlines()[0] + " "
        self.assertIn(" daemon=- ", first)
        self.assertIn(" engine=no-answer ", first)
        self.assertNotIn("engine=wedged", text)
        self.assertIn(self.no_answer_remedy(plugin_root, child=child), text.splitlines())

    def test_status_returns_within_two_seconds_on_wedged_engine(self):
        elapsed, proc = self.timed(["status", "--session", "sess", "--plugin-root", str(self.wedged)])
        self.assertLess(elapsed, 2.0, proc.stdout)
        self.assert_no_answer(proc.stdout, self.wedged)

    def test_session_start_is_bounded_too(self):
        payload = json.dumps({"session_id": "sess", "hook_event_name": "SessionStart", "source": "startup"})
        elapsed, proc = self.timed(
            ["session-start", "--host", "claude-code", "--plugin-root", str(self.wedged)], stdin=payload
        )
        self.assertLess(elapsed, 2.0, proc.stdout)
        self.assert_no_answer(json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"], self.wedged)

    def test_status_names_own_version(self):
        # fold T1: the cell comes from the leader record, not from the status process's own file
        leader = dict(self.rm.leader_record(None), doorbell={"kit": "7.7.7", "sha": "abcdef12"})
        self.store.update(lambda n: n.update(leader=leader))
        line = self.rm.status_line(self.store, None).splitlines()[0] + " "
        self.assertIn(" doorbell=7.7.7@abcdef12 ", line)
        self.assertNotIn(script_digest8(), line)

    def fake_plugin(self, name, relay_source):
        root = self.base / name
        (root / "tools").mkdir(parents=True)
        (root / "tools" / "relay").write_text(relay_source)
        return root

    def test_status_bounded_when_engine_status_hangs(self):
        # fold F3, T's c2 stub: `version` answers at once and `status` hangs
        stub = self.fake_plugin("status-wedge", (
            "import json, sys, time\n"
            "if sys.argv[1] == 'version':\n"
            "    print(json.dumps({'kit': '9.9.9', 'fingerprint': 'f' * 16}))\n"
            "    sys.exit(0)\n"
            "time.sleep(30)\n"))
        elapsed, proc = self.timed(["status", "--session", "sess", "--plugin-root", str(stub)])
        self.assertLess(elapsed, 2.0, proc.stdout)
        self.assert_no_answer(proc.stdout, stub)

    def test_status_bounded_while_state_lock_held(self):
        # fold F3: another process holding the note's state lock must not hold status past 2 s
        with self.store.state_lock():
            elapsed, proc = self.timed(["status", "--session", "sess", "--plugin-root", str(self.wedged)])
        self.assertLess(elapsed, 2.0, proc.stdout + proc.stderr)
        self.assertTrue(proc.stdout.startswith("relay-monitor: "), proc.stdout + proc.stderr)

    def _virtual_status(self, mode: str, *, engine: str = "wedged") -> dict:
        # Keep the actual status path; only its blocking operations advance this clock.
        code = '''import contextlib, hashlib, importlib.util, io, json, pathlib, sys, time, subprocess
script, mode, plugin, engine = sys.argv[1:]
spec = importlib.util.spec_from_file_location("virtual_monitor", script)
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)
identity = {"script": str(pathlib.Path(script).resolve()),
            "script_sha256": hashlib.sha256(pathlib.Path(script).read_bytes()).hexdigest(),
            "window": str(pathlib.Path(m.window.__file__).resolve()),
            "window_sha256": hashlib.sha256(pathlib.Path(m.window.__file__).read_bytes()).hexdigest()}
now, waits, cache_writes = [1024.0], [], []
class Clock:
    def monotonic(self):
        return now[0]
    def sleep(self, seconds):
        now[0] += seconds
    def __getattr__(self, name):
        return getattr(time, name)
class Process:
    def run(self, argv, **kwargs):
        timeout = kwargs["timeout"]
        waits.append(["run", argv[2], timeout])
        if engine == "late-answer" and argv[2] == "version":
            now[0] += timeout - 0.01
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"kit": "2.9.7", "fingerprint": "0" * 64}), stderr="")
        now[0] += timeout
        raise subprocess.TimeoutExpired(argv, timeout)
    def __getattr__(self, name):
        return getattr(subprocess, name)
class Window:
    def process_start(self, pid, timeout):
        waits.append(["ps", timeout])
        now[0] += timeout
        return None
    def __getattr__(self, name):
        return getattr(real_window, name)
real_window = m.window
if engine == "late-answer":
    real_update = m.NoteStore.update
    def record_update(self, fn, *args, **kwargs):
        note = self.load()
        note.pop("identity_cache", None)
        try:
            fn(note)
        except Exception:
            pass
        else:
            if "identity_cache" in note:
                cache_writes.append(note["identity_cache"])
        return real_update(self, fn, *args, **kwargs)
    m.NoteStore.update = record_update
    # Find no connected window promptly, then stall the retained legacy root diagnostic.
    root_call = m.bounded_root_call
    first = True
    def with_fast_window(fn, *args, **kwargs):
        global first
        if first:
            first = False
            return m.RootResult("ok", None)
        return root_call(fn, *args, **kwargs)
    m.bounded_root_call = with_fast_window
    # Install after exec_module: bounded_root_call keeps its real _root_gate lock.
    real_threading = m.threading
    class RootEvent:
        def wait(self, seconds):
            waits.append(["root", seconds])
            now[0] += seconds
            return False
        def is_set(self):
            return False
        def set(self):
            pass
    class RootThread:
        def __init__(self, *args, **kwargs):
            pass
        def start(self):
            pass
    class Threading:
        def Event(self):
            return RootEvent()
        def Thread(self, *args, **kwargs):
            return RootThread(*args, **kwargs)
        def __getattr__(self, name):
            return getattr(real_threading, name)
    m.threading = Threading()
m.time, m.subprocess, m.window = Clock(), Process(), Window()
argv = (["status", "--session", "sess"] if mode == "status" else
        ["session-start", "--host", "claude-code"])
output = io.StringIO()
with contextlib.redirect_stdout(output):
    exit_code = m.main([*argv, "--plugin-root", plugin])
print(json.dumps({"elapsed": now[0] - 1024.0, "waits": waits, "cache_writes": cache_writes,
                  "output": output.getvalue(), "exit": exit_code, "identity": identity}))
'''
        payload = json.dumps({"session_id": "sess", "hook_event_name": "SessionStart", "source": "startup"})
        lock = self.rm.WindowLock(self.rm.session_window_key("sess"), home=self.base / "home")
        self.assertTrue(lock.acquire())
        try:
            self.assertTrue(lock.stamp("virtual-status-parent", os.getpid(), None))
            with self.store.state_lock():
                proc = subprocess.run(
                    [sys.executable, "-c", code, str(SCRIPT), mode, str(self.wedged), engine],
                    input=payload if mode == "session-start" else "", capture_output=True,
                    text=True, env=dict(os.environ), timeout=60,
                )
        finally:
            lock.release()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(proc.stdout.splitlines()), 1, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def test_combined_worst_case_fits_status_budget(self):
        # Reverting G2, restarting the deadline or unbounded waits must exceed 1.33 virtual seconds.
        for mode in ("status", "session-start"):
            with self.subTest(mode=mode):
                record = self._virtual_status(mode)
                print("STATUS_BUDGET_PROBE " + json.dumps({
                    "mode": mode, "elapsed": record["elapsed"], "waits": record["waits"],
                }))
                self.assertEqual(record["identity"]["script"], str(pathlib.Path(SCRIPT).resolve()), "script_identity")
                self.assertTrue(any(w[0] == "ps" for w in record["waits"]), "ps_reached")
                self.assertLessEqual(record["elapsed"], 1.33, "elapsed_bound")
                versions = [w for w in record["waits"] if w[:2] == ["run", "version"]]
                self.assertEqual(len(versions), 1, "version_wait")
                self.assertLessEqual(versions[0][2], 1.0, "version_wait")
                self.assertFalse(any(w[:2] == ["run", "status"] for w in record["waits"]), "version_wait")
                self.assertIn(["ps", 0.25], record["waits"], "ps_wait")
                self.assertEqual(self.rm.STATUS_BUDGET, 1.3, "constants")
                self.assertEqual(self.rm.LOCK_STEP, 0.01, "constants")
                text = (record["output"] if mode == "status" else
                        json.loads(record["output"])["hookSpecificOutput"]["additionalContext"])
                self.assertIn("engine=no-answer", text)
                self.assertNotIn("engine=wedged", text)
                self.assert_no_answer(text, self.wedged)
                self.assertEqual(record["exit"], 0)

    def test_root_reads_stay_inside_the_status_deadline(self):
        # A late identity answer followed by a stalled root read shares one deadline.
        for mode in ("status", "session-start"):
            with self.subTest(mode=mode):
                record = self._virtual_status(mode, engine="late-answer")
                print("ROOT_CAP_PROBE " + json.dumps({
                    "mode": mode, "elapsed": record["elapsed"], "waits": record["waits"],
                }))
                self.assertEqual(record["identity"]["script"], str(pathlib.Path(SCRIPT).resolve()), "script_identity")
                self.assertTrue(any(w[0] == "root" for w in record["waits"]), "root_reached")
                self.assertLessEqual(record["elapsed"], 1.33, "elapsed_bound")
                versions = [w for w in record["waits"] if w[:2] == ["run", "version"]]
                self.assertEqual(len(versions), 1, "version_wait")
                self.assertLessEqual(versions[0][2], 1.0, "version_wait")
                self.assertFalse(any(w[:2] == ["run", "status"] for w in record["waits"]), "version_wait")
                text = (record["output"] if mode == "status" else
                        json.loads(record["output"])["hookSpecificOutput"]["additionalContext"])
                self.assertEqual(record["exit"], 0, "exit")
                self.assertNotIn("engine=wedged", text, "exit")

    def test_unchecked_identity_is_not_cached(self):
        # Reusing an unchecked identity would hide a recovered root for the cache TTL.
        for mode in ("status", "session-start"):
            with self.subTest(mode=mode):
                record = self._virtual_status(mode, engine="late-answer")
                text = (record["output"] if mode == "status" else
                        json.loads(record["output"])["hookSpecificOutput"]["additionalContext"])
                first_line = text.splitlines()[0]
                self.assertIn(" daemon=- ", first_line, "daemon_unchecked")
                self.assertNotIn("engine=no-answer", first_line, "daemon_unchecked")
                if mode == "status":
                    self.assertEqual(record["cache_writes"], [])
                else:
                    self.assertTrue(record["cache_writes"], "cache_write_seen")
                    self.assertTrue(all(value is None for value in record["cache_writes"]), "no_cache")

    def test_session_start_bounded_while_state_lock_held(self):
        payload = json.dumps({"session_id": "sess", "hook_event_name": "SessionStart", "source": "startup"})
        with self.store.state_lock():
            elapsed, proc = self.timed(
                ["session-start", "--host", "claude-code", "--plugin-root", str(self.wedged)], stdin=payload)
        self.assertLess(elapsed, 2.0, proc.stdout + proc.stderr)
        self.assertIn("relay-monitor: ", json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"])

    def test_status_bounded_with_hung_ps(self):
        # fold F3: a hung `ps` (process start time) shares the 2 s deadline
        bindir = self.base / "bin"
        bindir.mkdir()
        (bindir / "ps").write_text("#!/bin/sh\nsleep 30\n")
        (bindir / "ps").chmod(0o755)
        leader = {"pid": os.getpid(), "start_time": "Tue Nov  3 09:00:00 2026", "instance": "i-1",
                  "identity": None, "doorbell": {"kit": "1", "sha": "1"}}
        self.store.update(lambda n: n.update(leader=leader, window="cc-1-1"))
        lock = self.rm.WindowLock("cc-1-1", home=self.base / "home")
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        lock.stamp("i-1")
        start = time.monotonic()
        proc = subprocess.run([sys.executable, str(SCRIPT), "status", "--session", "sess", "--plugin-root", str(self.wedged)],
                              capture_output=True, text=True, timeout=60,
                              env=dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}"))
        self.assertLess(time.monotonic() - start, 2.0, proc.stdout + proc.stderr)

    def test_identity_cache_keyed_by_plugin_root_and_never_no_answer(self):
        # fold F3/M3: another plugin root is its own cache entry; a no-answer result is never reused (erratum 2)
        calls, answers = [], {"a": "ok", "b": "ok"}

        def relay(plugin_root, *argv, **kw):
            calls.append((plugin_root, argv[0]))
            if answers[plugin_root] == "no-answer":
                return {"code": "E-NO-ANSWER", "detail": "x"}, 124
            if argv[0] == "version":
                return {"kit": "9", "fingerprint": "f" * 16}, 0
            return {"daemon": {"identity": {"kit": "9", "fp": "f" * 16}}}, 0

        with mock.patch.object(self.rm, "run_relay", relay):
            self.rm.status_line(self.store, "a")
            self.rm.status_line(self.store, "b")
            self.assertEqual([c for c in calls if c[1] == "version"], [("a", "version"), ("b", "version")])
            answers["a"] = "no-answer"
            self.store.update(lambda n: n.pop("identity_cache", None))
            self.assertIn("engine=no-answer", self.rm.status_line(self.store, "a"))
            answers["a"] = "ok"
            self.assertNotIn("engine=no-answer", self.rm.status_line(self.store, "a"))

    def test_no_answer_when_no_time_is_left(self):
        # erratum 2 paths 2 and 4: the share is spent before `relay status` can start, so none is started
        self.assertTrue((self.root / ".engine").is_dir())  # else check_identity stops at hand-root first
        with self.subTest("path-2"):
            calls = []

            def spends_the_share(plugin_root, *argv, timeout=10.0):
                calls.append(argv[0])
                if argv[0] == "version":
                    time.sleep(timeout)  # answers, but only once its whole share has gone
                    return {"kit": "9", "fingerprint": "f" * 16}, 0
                return {"daemon": {"identity": {"kit": "9", "fp": "f" * 16}}}, 0

            with mock.patch.object(self.rm, "run_relay", spends_the_share):
                ident, client, _ = self.rm.check_identity(None, str(self.root), budget=0.2)
            self.assertEqual(ident, "no-answer")
            self.assertEqual(client, {"kit": "9", "fp": "f" * 16})
            self.assertEqual(calls, ["version"])
        with self.subTest("path-4"):
            calls = []
            with mock.patch.object(self.rm, "run_relay", lambda *a, **k: calls.append(a) or ({}, 1)):
                text = self.rm.status_line(self.store, str(self.wedged), end=time.monotonic() - 1)
            self.assertEqual(calls, [])
            self.assert_no_answer(text, self.wedged, child=False)

    def test_identity_cache_reused_within_60s(self):
        calls, clock = [], [1000.0]

        def relay(plugin_root, *argv, **kw):
            calls.append(argv[0])
            if argv[0] == "version":
                return {"kit": "9", "fingerprint": "f" * 16}, 0
            return {"daemon": {"identity": {"kit": "9", "fp": "f" * 16}}}, 0

        fake_time = types.SimpleNamespace(**{**vars(time), "time": lambda: clock[0]})
        with mock.patch.object(self.rm, "run_relay", relay), mock.patch.object(self.rm, "time", fake_time):
            self.rm.status_line(self.store, None)
            clock[0] += 1
            self.rm.status_line(self.store, None)
            self.assertEqual(calls.count("version"), 1)
            clock[0] += 61  # negative control: the cache has expired
            self.rm.status_line(self.store, None)
            self.assertEqual(calls.count("version"), 2)

    def test_own_identity_without_plugin_root(self):
        for root in (None, ""):
            with self.subTest(plugin_root=root):
                self.assertEqual(self.rm.own_identity(root), {"kit": kit_version(), "sha": script_digest8()})


class DoorbellExitTests(FollowProcessMixin, TmpEnv):
    """The doorbell's own exits in stage A: window gone, terminated; nothing else (DD § 4.2, A5; plan Task 3)."""

    def setUp(self):
        source_only = {
            "test_handlers_ready_follows_early_handler_registration",
            "test_handlers_ready_order_check_rejects_bad_variants",
            "test_startup_lock_ready_follows_acquisition_and_release_handoff",
            "test_source_order_checks_do_not_load_monitor",
        }
        if self._testMethodName not in source_only:
            super().setUp()

    def sleeper(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait()))
        return p

    def finish(self, proc, timeout=60):
        proc.wait(timeout=timeout)
        return proc.returncode, proc.stdout.read().splitlines(), proc.stderr.read()

    def startup_process(self, hold):
        ready = self.base / "handlers-ready"
        lock_ready = self.base / "startup-lock-ready"
        self.assertFalse(ready.exists(), "early readiness marker must be fresh")
        self.assertFalse(lock_ready.exists(), "acquired-lock readiness marker must be fresh")
        from .window_follow_fixture import fixed_window

        key = fixed_window(self.rm.window, os.getpid()).key
        lock = self.rm.WindowLock(key, home=self.base / "home")._path
        started = time.monotonic()
        extra = dict(ADT_TEST_HANDLERS_READY=str(ready), **{hold: "2.0"})
        if hold == "ADT_TEST_STARTUP_DELAY":
            extra["ADT_TEST_STARTUP_LOCK_READY"] = str(lock_ready)
        proc = self.spawn(window_pid=os.getpid(), extra_env=extra)
        self.wait_startup_state(proc, ready.exists, "handlers-ready file", missing_at=lock.exists)
        return proc, lock, started

    def wait_startup_state(self, proc, predicate, state, missing_at=lambda: False):
        end = time.monotonic() + 60
        while time.monotonic() < end:
            if predicate():
                return
            if proc.poll() is not None:
                self.fail(f"startup state not observed: {state}; child exited {proc.returncode}")
            if missing_at():
                self.fail(f"startup state not observed: {state}; child reached window lock first")
            time.sleep(0.005)  # bounded observation, never a delay choosing the signal phase
        self.fail(f"startup state not observed: {state}")

    def signal_startup(self, proc, started, phase):
        proc.send_signal(signal.SIGTERM)
        signalled = time.monotonic()
        print(f"A2_PHASE {phase} spawn={started:.9f} signal={signalled:.9f} hold=2.0", file=sys.stderr)
        self.assertLess(signalled, started + 2.0,
                        f"startup phase missed: {phase}; spawn={started}, signal={signalled}, hold=2.0")
        rc, lines, err = self.finish(proc)
        self.assertEqual(rc, 0, err)
        self.assertEqual([line for line in lines if line.startswith(b"relay-monitor: stopped:")],
                         [b"relay-monitor: stopped: terminated"])
        self.assertIsNone(self.rm.NoteStore("psess").load().get("leader"))

    def early_handlers_layout(self, tree):
        guard_test = ast.parse('__name__ == "__main__" and _sys.argv[1:2] == ["follow"]').body[0].value
        guards = [node for node in tree.body if isinstance(node, ast.If)
                  and ast.dump(node.test) == ast.dump(guard_test)]
        self.assertEqual(len(guards), 1, "one main/follow early-handler guard required")
        guard = guards[0]
        loops = [node for node in guard.body if isinstance(node, ast.For)
                 and isinstance(node.iter, ast.Tuple)
                 and {ast.unparse(item) for item in node.iter.elts}
                 == {"_signal.SIGTERM", "_signal.SIGHUP", "_signal.SIGINT"}]
        self.assertEqual(len(loops), 1, "all three early stop signals must be registered")
        loop = loops[0]
        self.assertTrue(any(isinstance(node, ast.Call) and ast.unparse(node.func) == "_signal.signal"
                            and node.args and ast.unparse(node.args[0]) == ast.unparse(loop.target)
                            for node in ast.walk(loop)), "early loop must register its signals")
        ready = [node for node in guard.body if isinstance(node, ast.If)
                 and any(isinstance(part, ast.Constant) and part.value == "ADT_TEST_HANDLERS_READY"
                         for part in ast.walk(node.test))]
        self.assertEqual(len(ready), 1, "readiness publication must be in main/follow guard")
        publication = ready[0]
        self.assertTrue(any(isinstance(node, ast.Call) and ast.unparse(node.func) == "_os.open"
                            for node in ast.walk(publication)), "readiness must publish its file")
        first, last = guard.body.index(loop), guard.body.index(publication)
        self.assertLess(first, last, "readiness must follow early signal registration")
        self.assertFalse(any(isinstance(node, (ast.Import, ast.ImportFrom))
                             for statement in guard.body[first + 1:last]
                             for node in ast.walk(statement)), "no intervening import before readiness")
        delays = [node for node in tree.body if isinstance(node, ast.If)
                  and any(isinstance(part, ast.Constant) and part.value == "ADT_TEST_IMPORT_DELAY"
                          for part in ast.walk(node.test))]
        self.assertEqual(len(delays), 1, "existing import-delay boundary required")
        self.assertLess(tree.body.index(guard), tree.body.index(delays[0]),
                        "readiness must precede the import hold")
        return guard, loop, publication

    def assert_window_free(self):
        key = self.rm.NoteStore("psess").load()["window"]
        lock = self.rm.WindowLock(key, home=self.base / "home")
        self.assertTrue(lock.acquire())
        lock.release()

    def test_unbound_doorbell_does_not_rewrite_note_each_poll(self):
        class StopLoop(Exception):
            pass

        saves, marks = [], []
        real_save = self.rm.NoteStore.save

        def counting_save(store, note):
            saves.append(1)
            return real_save(store, note)

        def sleep(_seconds):
            marks.append(len(saves))
            if len(marks) > 5:
                raise StopLoop()

        with (
            mock.patch.object(self.rm, "follow_window", return_value=None),
            mock.patch.object(self.rm.NoteStore, "save", counting_save),
            mock.patch.object(self.rm, "_follow_wait", sleep),
        ):
            with self.assertRaises(StopLoop):
                self.rm.follow(ns(session="unbound-sess", host="claude-code"))
        self.assertLessEqual(marks[5] - marks[0], 1, marks)

    def test_unbound_doorbell_still_exits_when_window_goes(self):
        win = self.sleeper()
        env = {k: v for k, v in os.environ.items() if k not in ("ADT_SEAT", "ADT_RELAY_ROOT")}
        proc = subprocess.Popen(
            follow_argv(win.pid),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait(), proc.stdout.close(), proc.stderr.close()))
        self.wait_note(lambda n: n.get("leader") and n.get("phase") == "waiting-for-binding")
        win.kill()
        win.wait()
        rc, lines, _ = self.finish(proc)
        self.assertEqual((rc, lines[-1:]), (0, [b"relay-monitor: stopped: window gone"]))
        self.assert_window_free()

    def test_window_gone_exits_with_one_line(self):
        win = self.sleeper()
        proc = self.spawn_api_follower(win.pid)
        win.kill()
        win.wait()
        rc, lines, _ = self.finish(proc)
        self.assertEqual(rc, 0)
        self.assertEqual(lines[-1:], [b"relay-monitor: stopped: window gone"])
        self.assertEqual(sum(1 for l in lines if l.startswith(b"relay-monitor: stopped:")), 1)
        self.assert_window_free()

    def test_pid_reuse_is_not_alive(self):
        write_index(self.index, row(1, to="b.implementer"))
        proc = self.spawn(window_pid=os.getpid(), window_start="Tue Nov  3 09:00:00 2026")
        rc, lines, _ = self.finish(proc)
        self.assertEqual((rc, lines[-1:]), (0, [b"relay-monitor: stopped: window gone"]))

    def test_unconnected_window_never_rings_even_with_legacy_env_and_index(self):
        write_index(self.index, row(1, to="b.implementer"))
        proc = self.spawn(window_pid=os.getpid())
        self.wait_note(lambda n: n.get("leader"))
        self.assertIsNone(proc.poll(), "unconnected doorbell must keep its lifetime lock")
        self.assertFalse(select.select([proc.stdout], [], [], 0.1)[0],
                         "unconnected doorbell must not ring from INDEX")
        proc.terminate()
        rc, lines, err = self.finish(proc)
        self.assertEqual(rc, 0, err)
        self.assertEqual(lines, [b"relay-monitor: stopped: terminated"])
        self.assert_window_free()

    def test_sigterm_cleans_up(self):
        for signum in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=signum):
                proc = self.spawn_api_follower(os.getpid())
                proc.send_signal(signum)
                rc, lines, _ = self.finish(proc)
                self.assertEqual((rc, lines[-1:]), (0, [b"relay-monitor: stopped: terminated"]))
                note = self.rm.NoteStore("psess").load()
                self.assertIsNone(note["leader"])
                self.assertEqual(note["exit"]["reason"], "terminated")
                self.assert_window_free()

    def test_session_lock_release_tolerates_already_closed_descriptor(self):
        lock = self.rm.SessionLock("psess")
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        os.close(lock._fd)
        lock.release()
        self.assertIsNone(lock._fd)

    def test_stop_delay_is_inert_unless_set(self):
        trace = io.StringIO()
        with (mock.patch.dict(os.environ, clear=True),
              mock.patch.object(self.rm.time, "sleep") as sleep,
              contextlib.redirect_stderr(trace)):
            self.rm._test_stop_delay()
            sleep.assert_not_called()
            self.assertEqual(trace.getvalue(), "")
            os.environ["ADT_TEST_STOP_DELAY"] = "2"
            self.rm._test_stop_delay()
            sleep.assert_called_once_with(2.0)
            self.assertEqual(trace.getvalue(), "relay-monitor: ADT_TEST_STOP_DELAY\n")

    def test_stop_then_start_survives_a_slow_shutdown(self):
        stop_delay = STARTUP_WAIT_SECONDS + 2
        first = self.spawn_api_follower(os.getpid(), extra_env={"ADT_TEST_STOP_DELAY": str(stop_delay)})
        self.wait_for_own_leader(first)
        first.send_signal(signal.SIGTERM)
        marker = b"relay-monitor: ADT_TEST_STOP_DELAY\n"
        deadline = time.monotonic() + STARTUP_WAIT_SECONDS
        stderr = bytearray()
        while marker not in stderr:
            ready, _, _ = select.select([first.stderr], [], [], max(0, deadline - time.monotonic()))
            if not ready or time.monotonic() >= deadline:
                break
            block = os.read(first.stderr.fileno(), 4096)
            if not block:
                break
            stderr.extend(block)
        self.assertIn(marker, stderr, "first doorbell never entered the stop delay")
        second = self.spawn_api_follower(os.getpid())
        self.wait_for_own_leader(second)
        self.assertIsNone(first.poll(), "replacement became leader only after the first exited")
        rc, lines, _ = self.finish(first, timeout=stop_delay + STARTUP_WAIT_SECONDS)
        self.assertEqual((rc, lines[-1:]), (0, [b"relay-monitor: stopped: terminated"]))
        time.sleep(3.0)  # survival interval after the predecessor exits, not a startup allowance
        self.assertIsNone(second.poll(), "replacement exited after taking over during shutdown")
        note = self.rm.NoteStore("psess").load()
        self.assertEqual((note.get("leader") or {}).get("pid"), second.pid)
        note = self.wait_for_armed(second)
        self.assertIsNone(note.get("exit"))

    def test_stop_then_start_hands_the_window_over(self):
        # final review I1: a host that stops a doorbell and starts another in the same window at once
        # (Codex `monitor stop` then `monitor start`; a Monitor-tool restart) must end with one live doorbell
        first = self.spawn_api_follower(os.getpid())
        first.send_signal(signal.SIGTERM)
        time.sleep(0.2)
        second = self.spawn_api_follower(os.getpid())
        rc, lines, _ = self.finish(first)
        self.assertEqual((rc, lines[-1:]), (0, [b"relay-monitor: stopped: terminated"]))
        time.sleep(3.0)  # past POLL_NOTE: the old doorbell has acted on its stop
        self.assertIsNone(second.poll(), "the replacement doorbell exited: the window has no doorbell")
        note = self.rm.NoteStore("psess").load()
        self.assertEqual((note.get("leader") or {}).get("pid"), second.pid)  # the old exit did not clear it
        note = self.wait_for_armed(second)
        self.assertIsNone(note.get("exit"))

    def test_sigint_stops_like_sigterm(self):
        proc = self.spawn_api_follower(os.getpid())
        proc.send_signal(signal.SIGINT)
        rc, lines, err = self.finish(proc)
        self.assertEqual((rc, lines[-1:]), (0, [b"relay-monitor: stopped: terminated"]), err)
        self.assertIsNone(self.rm.NoteStore("psess").load()["leader"])

    def test_sigterm_during_startup_prints_one_line(self):
        # Missing early handlers must not be masked by the later runtime handlers.
        write_index(self.index, row(1, to="b.implementer"))
        proc, lock, started = self.startup_process("ADT_TEST_IMPORT_DELAY")
        self.assertFalse(lock.exists(), "primary startup stop reached the window lock")
        self.signal_startup(proc, started, "primary-import-hold")

    def test_sigterm_inside_the_startup_gap_stops_cleanly(self):
        # fold 2 G1: a stop after the lock is taken and before the first stamp freed the lock, and the
        # stamp then wrote through a closed descriptor (TypeError, rc 1, no stopped: line)
        write_index(self.index, row(1, to="b.implementer"))
        proc, lock, started = self.startup_process("ADT_TEST_STARTUP_DELAY")
        lock_ready = self.base / "startup-lock-ready"

        def held_empty_lock():
            return lock_ready.exists() and lock.exists() and not lock.read_bytes()

        self.wait_startup_state(proc, held_empty_lock, "held, unstamped window lock")
        self.assertIsNone(proc.poll(), "acquired-lock marker outlived the startup child")
        self.signal_startup(proc, started, "held-empty-lock")
        import fcntl
        with lock.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                self.assertEqual(stream.read(), b"", "completed startup child left a stamp")
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def test_startup_gap_probes_release_only_after_completion(self):
        import fcntl
        captured, probes = {}, []
        startup, real_flock = self.startup_process, fcntl.flock

        def capture_startup(hold):
            proc, lock, started = startup(hold)
            captured.update(proc=proc, lock=lock)
            return proc, lock, started

        def track_probe(fd, operation):
            if captured and operation == fcntl.LOCK_EX | fcntl.LOCK_NB:
                fileno = fd.fileno() if hasattr(fd, "fileno") else fd
                observed, expected = os.fstat(fileno), captured["lock"].stat()
                if (observed.st_dev, observed.st_ino) == (expected.st_dev, expected.st_ino):
                    self.assertIsNotNone(captured["proc"].poll(), "gap release probe ran before child completion")
                    probes.append(fd)
            return real_flock(fd, operation)

        with mock.patch.object(self, "startup_process", capture_startup), \
             mock.patch.object(fcntl, "flock", track_probe):
            self.test_sigterm_inside_the_startup_gap_stops_cleanly()
        self.assertEqual(len(probes), 1, "gap success must probe release on its exact lock after completion")

    def test_sigterm_before_the_imports_finish_stops_cleanly(self):
        # fold 2 G4: the stop handlers are installed before the module's imports, so a stop while they load
        # still ends with one stopped: line and exit 0, not -15
        write_index(self.index, row(1, to="b.implementer"))
        proc, lock, started = self.startup_process("ADT_TEST_IMPORT_DELAY")
        self.assertFalse(lock.exists(), "pre-import stop reached runtime state")
        self.signal_startup(proc, started, "before-imports-finish")

    def test_handlers_ready_seam_is_inert_unless_set(self):
        ready = self.base / "handlers-ready"
        with mock.patch.dict(os.environ):
            os.environ.pop("ADT_TEST_HANDLERS_READY", None)
            proc = self.spawn_api_follower(os.getpid())
        proc.send_signal(signal.SIGTERM)
        rc, lines, err = self.finish(proc)
        self.assertEqual((rc, lines[-1:]), (0, [b"relay-monitor: stopped: terminated"]), err)
        self.assertFalse(ready.exists(), "unset readiness instrumentation wrote a file")
        self.assertIsNone(self.rm.NoteStore("psess").load().get("leader"))
        ready.write_text("existing marker")
        proc = self.spawn(window_pid=os.getpid(), extra_env=dict(ADT_TEST_HANDLERS_READY=str(ready)))
        try:
            rc, _, err = self.finish(proc, timeout=STARTUP_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            self.fail("existing readiness marker was ignored instead of reporting FileExistsError")
        self.assertNotEqual(rc, 0)
        self.assertIn(b"FileExistsError", err)
        self.assertEqual(ready.read_text(), "existing marker")

    def test_handlers_ready_follows_early_handler_registration(self):
        self.early_handlers_layout(ast.parse(SCRIPT.read_text()))

    def test_handlers_ready_order_check_rejects_bad_variants(self):
        source = ast.parse(SCRIPT.read_text())
        self.early_handlers_layout(source)  # a broken candidate cannot validate its own negative fixtures
        for name in ("missing-registrations", "publication-first"):
            with self.subTest(variant=name):
                variant = copy.deepcopy(source)
                guard, loop, ready = self.early_handlers_layout(variant)
                guard.body.remove(loop if name == "missing-registrations" else ready)
                if name == "publication-first":
                    guard.body.insert(0, ready)
                # Round-trip to independently establish that rejection is not a syntax failure.
                parsed = ast.parse(ast.unparse(variant))
                with self.assertRaisesRegex(AssertionError, "early stop signals|readiness must follow"):
                    self.early_handlers_layout(parsed)

    def test_startup_lock_ready_seam_is_inert_unless_set(self):
        ready = self.base / "startup-lock-ready"
        with mock.patch.dict(os.environ):
            os.environ.pop("ADT_TEST_STARTUP_LOCK_READY", None)
            proc = self.spawn_api_follower(os.getpid())
        proc.send_signal(signal.SIGTERM)
        rc, lines, err = self.finish(proc)
        self.assertEqual((rc, lines[-1:]), (0, [b"relay-monitor: stopped: terminated"]), err)
        self.assertFalse(ready.exists(), "unset acquired-lock instrumentation wrote a marker")

        # Each failure gets fresh runtime storage, so earlier notes/stamps cannot satisfy cleanup.
        for case in ("existing", "missing-parent"):
            with self.subTest(case=case):
                runtime = self.base / case
                runtime.mkdir()
                marker = runtime / ("ready" if case == "existing" else "missing/ready")
                if case == "existing":
                    marker.write_text("existing marker")
                proc = self.spawn(window_pid=os.getpid(), extra_env=dict(TMPDIR=str(runtime),
                                                ADT_TEST_STARTUP_LOCK_READY=str(marker)))
                try:
                    rc, _, err = self.finish(proc, timeout=STARTUP_LOCK_FAILURE_HANG_GUARD_SECONDS)
                except subprocess.TimeoutExpired:
                    self.fail(f"{case} startup-lock marker creation was ignored")
                self.assertNotEqual(rc, 0, "startup-lock marker creation failure was hidden")
                self.assertIn(b"Traceback", err)
                self.assertIn(b"FileExistsError" if case == "existing" else b"FileNotFoundError", err)
                self.assertEqual(marker.read_text() if case == "existing" else marker.exists(),
                                 "existing marker" if case == "existing" else False)
                with mock.patch.dict(os.environ, {"TMPDIR": str(runtime)}):
                    self.assertIsNone(self.rm.NoteStore("psess").load().get("leader"))
                locks = list((self.base / "home" / ".adt" / "windows").glob("*.lock"))
                self.assertEqual(len(locks), 1, "failure did not reach acquired/pre-stamp point")
                import fcntl
                with locks[0].open("rb") as stream:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    try:
                        self.assertEqual(stream.read(), b"", "failed marker allowed a first stamp")
                    finally:
                        fcntl.flock(stream, fcntl.LOCK_UN)

    def startup_lock_layout(self, tree):
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_follow"]
        self.assertEqual(len(functions), 1, "one follow implementation required")
        body = functions[0].body
        acquisition = [node for node in body if isinstance(node, ast.If)
                       and ast.unparse(node.test) == "not leader.acquire()"]
        handoff = [node for node in body if isinstance(node, ast.Assign)
                   and ast.unparse(node) == "_STOP_RELEASE[:] = [leader]"]
        marker = [node for node in body if isinstance(node, ast.If)
                  and any(isinstance(part, ast.Constant) and part.value == "ADT_TEST_STARTUP_LOCK_READY"
                          for part in ast.walk(node.test))]
        hold = [node for node in body if isinstance(node, ast.If) and ast.unparse(node.test) == "TEST_STARTUP_DELAY"]
        stamps = [node for node in body if any(isinstance(part, ast.Call)
                  and ast.unparse(part.func) == "leader.stamp" for part in ast.walk(node))]
        self.assertEqual(len(acquisition), 1, "successful acquisition guard required")
        self.assertTrue(any(isinstance(node, ast.Return) for node in acquisition[0].body),
                        "failed acquisition must return before publication")
        self.assertEqual(len(handoff), 1, "release handoff required")
        self.assertEqual(len(marker), 1, "one child-owned startup-lock readiness publication required")
        self.assertEqual(len(hold), 1, "existing startup hold required")
        self.assertTrue(stamps, "first stamp required")
        self.assertLess(body.index(acquisition[0]), body.index(marker[0]), "readiness must follow successful acquire")
        self.assertLess(body.index(handoff[0]), body.index(marker[0]), "readiness must follow release handoff")
        self.assertLess(body.index(marker[0]), body.index(hold[0]), "readiness must precede startup hold")
        self.assertLess(body.index(marker[0]), body.index(stamps[0]), "readiness must precede first stamp")
        calls = [node for node in ast.walk(marker[0]) if isinstance(node, ast.Call)]
        self.assertTrue(any(ast.unparse(node.func) == "os.open" and len(node.args) == 3
                            and ast.unparse(node.args[1]) == "os.O_CREAT | os.O_EXCL | os.O_WRONLY"
                            and isinstance(node.args[2], ast.Constant) and node.args[2].value == 0o600
                            for node in calls), "startup-lock marker must be exclusive0600")
        self.assertTrue(any(ast.unparse(node.func) == "os.close" for node in calls),
                        "startup-lock publication must close its marker descriptor")
        return functions[0], acquisition[0], handoff[0], marker[0]

    def test_startup_lock_ready_follows_acquisition_and_release_handoff(self):
        source = ast.parse(SCRIPT.read_text())
        self.startup_lock_layout(source)
        for target in ("acquisition", "handoff"):
            with self.subTest(before=target):
                variant = copy.deepcopy(source)
                follow, acquire, handoff, marker = self.startup_lock_layout(variant)
                follow.body.remove(marker)
                follow.body.insert(follow.body.index(acquire if target == "acquisition" else handoff), marker)
                parsed = ast.parse(ast.unparse(variant))
                with self.assertRaisesRegex(AssertionError, "readiness must follow"):
                    self.startup_lock_layout(parsed)

    def test_source_order_checks_do_not_load_monitor(self):
        names = ("test_handlers_ready_follows_early_handler_registration",
                 "test_handlers_ready_order_check_rejects_bad_variants",
                 "test_startup_lock_ready_follows_acquisition_and_release_handoff")
        suite = unittest.TestSuite(type(self)(name) for name in names)
        output = io.StringIO()
        refusal = AssertionError("source-only isolation: monitor load/exec forbidden")
        loader_type = importlib.machinery.SourceFileLoader
        real_execute = loader_type.exec_module
        execute = mock.Mock(side_effect=refusal)

        def guarded_execute(loader, module):
            if pathlib.Path(loader.path).resolve() == SCRIPT.resolve():
                return execute(loader, module)
            return real_execute(loader, module)

        with mock.patch(__name__ + ".load_script", side_effect=refusal) as load, \
             mock.patch.object(loader_type, "exec_module", guarded_execute):
            # Calibrate the installed guard without executing monitor code, then count only
            # execution attempts from the actual source-order methods and their setup.
            with self.assertRaisesRegex(AssertionError, "monitor load/exec forbidden"):
                loader_type("refused_monitor", str(SCRIPT)).exec_module(types.ModuleType("refused_monitor"))
            execute.assert_called_once()
            execute.reset_mock()
            result = unittest.TextTestRunner(stream=output, verbosity=2).run(suite)
        self.assertEqual((load.call_count, execute.call_count), (0, 0),
                         "source-only isolation guard caught monitor execution:\n" + output.getvalue())
        self.assertFalse(result.errors, "source-only isolation guard caught setup/import execution:\n" + output.getvalue())
        self.assertTrue(result.wasSuccessful(), "source-only AST assertions failed:\n" + output.getvalue())
        self.assertEqual((result.testsRun, len(result.skipped), load.call_count, execute.call_count), (3, 0, 0, 0))
        print("A2_SOURCE_ONLY monitor load/exec refused; three actual source-order methods completed", file=sys.stderr)

    def test_startup_lock_observation_does_not_compete_for_lock(self):
        # Execute the actual nested parent observer, with actual WindowLock acquisition paused
        # after open. A legacy observer is held at its flock until the worker attempts acquire.
        import fcntl
        tree = ast.parse(pathlib.Path(__file__).read_text())
        cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "DoorbellExitTests")
        method = next(node for node in cls.body if isinstance(node, ast.FunctionDef)
                      and node.name == "test_sigterm_inside_the_startup_gap_stops_cleanly")
        observers = [node for node in method.body if isinstance(node, ast.FunctionDef) and node.name == "held_empty_lock"]
        self.assertEqual(len(observers), 1, "actual parent observer required for interference control")
        leader = self.rm.WindowLock("observer-interleaving", home=self.base / "home")
        marker = self.base / "worker-acquired"
        scope = {"lock": leader._path, "lock_ready": marker}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[copy.deepcopy(observers[0])], type_ignores=[])),
                     "actual-parent-observer", "exec"), scope)
        observer = scope["held_empty_lock"]
        opened, allow_acquire, attempted, release = (threading.Event() for _ in range(4))
        result = {}
        real_open, real_flock = os.open, fcntl.flock
        parent = threading.current_thread()

        def gated_open(path, *args, **kwargs):
            fd = real_open(path, *args, **kwargs)
            if threading.current_thread() is not parent and pathlib.Path(path) == leader._path:
                opened.set()
                if not allow_acquire.wait(60):
                    os.close(fd)
                    raise RuntimeError("observer control acquire gate timed out")
            return fd

        def observed_flock(fd, operation):
            value = real_flock(fd, operation)
            if threading.current_thread() is parent and operation == fcntl.LOCK_EX | fcntl.LOCK_NB:
                allow_acquire.set()
                if not attempted.wait(60):
                    real_flock(fd, fcntl.LOCK_UN)
                    raise RuntimeError("observer control worker did not attempt acquisition")
            return value

        def worker():
            try:
                result["acquired"] = leader.acquire()
                if result["acquired"]:
                    fd = real_open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    os.close(fd)
                attempted.set()
                if result["acquired"] and not release.wait(60):
                    raise RuntimeError("observer control release gate timed out")
            except BaseException as error:
                result["error"] = repr(error)
                attempted.set()
            finally:
                leader.release()

        thread = threading.Thread(target=worker)
        with mock.patch.object(self.rm, "os", types.SimpleNamespace(**{**vars(os), "open": gated_open})), \
             mock.patch.object(fcntl, "flock", observed_flock):
            thread.start()
            try:
                self.assertTrue(opened.wait(60), "worker did not open the lock")
                self.assertFalse(observer(), "observer accepted unpublished readiness")
                allow_acquire.set()
                self.assertTrue(attempted.wait(60), "worker did not attempt acquisition")
                self.assertNotIn("error", result)
                self.assertIs(result.get("acquired"), True, "parent observer interfered with actual acquisition")
                self.assertTrue(observer(), "observer missed child-owned acquired readiness")
            finally:
                allow_acquire.set()
                release.set()
                thread.join(timeout=STARTUP_WAIT_SECONDS)
                self.assertFalse(thread.is_alive(), "owned observer-control worker leaked")

    def test_stamp_after_release_writes_nothing(self):
        lock = self.rm.WindowLock("w-gap", home=self.base / "home")
        self.assertTrue(lock.acquire())
        lock.release()
        lock.stamp("late", os.getpid(), "x")  # the stop handler released it first: no write, no error
        self.assertIsNone(lock.holder())

    def test_leader_record_engine_call_has_the_identity_budget(self):
        seen = []

        def relay(plugin_root, *argv, timeout=60.0):
            seen.append((argv, timeout))
            return {}, 1

        with mock.patch.object(self.rm, "run_relay", relay):
            self.rm.leader_record(None)
        self.assertEqual([a for a, _ in seen], [("version",)])
        self.assertLessEqual(seen[0][1], self.rm.IDENTITY_BUDGET)


class IdleCostTests(FollowProcessMixin, TmpEnv):
    def test_idle_bound_doorbell_spawns_nothing_per_poll(self):
        marker = self.base / "steady"
        proc = self.spawn_api_follower(os.getpid(), steady_marker=marker)
        end = time.monotonic() + 60
        while not marker.exists() and proc.poll() is None and time.monotonic() < end:
            time.sleep(0.01)
        error = proc.stderr.read() if proc.poll() is not None else b""
        self.assertTrue(marker.exists(), error)
        self.assertIsNone(proc.poll())


class ReaderCheckTests(TmpEnv):
    def test_real_pipes(self):
        self.assertTrue(hasattr(self.rm, "reader_closed"), "reader_closed is missing")
        check = self.rm.reader_closed
        with tempfile.TemporaryFile() as regular:
            self.assertFalse(check(regular.fileno()))
        self.assertFalse(check(-1))
        reader, writer = os.pipe()
        with os.fdopen(writer, "wb") as stream, os.fdopen(reader, "rb") as first:
            with os.fdopen(os.dup(reader), "rb"):
                self.assertFalse(check(stream.fileno()))
                first.close()
                self.assertFalse(check(writer))
                os.set_blocking(writer, False)
                for block in (b"x" * 4096, b"x"):
                    with self.assertRaises(BlockingIOError):
                        while True:
                            os.write(writer, block)
                self.assertFalse(check(writer))
            self.assertTrue(check(writer))

    def test_made_up_masks(self):
        self.assertTrue(hasattr(self.rm, "reader_closed"), "reader_closed is missing")
        reader, writer = os.pipe()
        with os.fdopen(reader, "rb"), os.fdopen(writer, "wb"), mock.patch.object(select, "poll") as poll:
            for system, proof in (("linux", select.POLLERR), ("darwin", select.POLLHUP), ("other", 0)):
                with mock.patch.object(sys, "platform", system):
                    for mask in (0, select.POLLOUT, select.POLLERR, select.POLLHUP, select.POLLNVAL,
                                 select.POLLERR | select.POLLOUT, select.POLLHUP | select.POLLERR):
                        with self.subTest(system=system, mask=mask):
                            probe = poll.return_value = mock.Mock()
                            probe.poll.return_value = [(writer, mask)] if mask else []
                            self.assertEqual(self.rm.reader_closed(writer), bool(mask & proof))
                            if proof:
                                probe.register.assert_called_once_with(writer, select.POLLOUT)
                                probe.poll.assert_called_once_with(0)
                    poll.return_value.poll.side_effect = OSError("poll failed")
                    self.assertFalse(self.rm.reader_closed(writer))


def await_child(proc, condition, state):
    from relay_engine.tests.wait_support import wait_until

    def observe():
        if proc.poll() is not None:
            raise AssertionError((proc.returncode, state(), proc.stderr.read()))
        return condition()

    wait_until(observe, describe=state)


def reader_exit(proc, store):
    from relay_engine.tests.wait_support import wait_until

    started = time.monotonic()
    proc.stdout.close()
    try:
        wait_until(lambda: proc.poll() is not None, describe=lambda: repr(store.load()))
    finally:
        print("reader exit observation", proc.pid, proc.poll(), time.monotonic() - started)


class CodexReaderExitTests(FollowProcessMixin, TmpEnv):
    def _start(self, **options):
        return self.spawn_api_follower(os.getpid(), host="codex", **options)

    def _released(self, child, code=1):
        self.assertEqual(child.returncode, code)
        for lock in (self.rm.SessionLock("psess"), self.rm.WindowLock("cx-psess")):
            try:
                self.assertTrue(lock.acquire(), lock._path)
            finally:
                lock.release()

    def test_closed_reader_ends_without_a_relay(self):
        store = self.rm.NoteStore("psess")
        for suppressed in (False, True):
            with self.subTest(suppressed=suppressed):
                if suppressed:
                    store.update(lambda note: note.update(u3={"state": "suppressed"}))
                marker = self.base / f"second-{suppressed}"
                child = self._start(first_wait_completed=marker)
                try:
                    await_child(child, marker.exists, store.load)
                    before = store.load()
                    self.assertTrue(before["leader"]["doorbell_armed"])
                    self.assertEqual(before["u3"]["state"], "suppressed" if suppressed else "printed")
                    if not suppressed:
                        self.assertEqual(child.stdout.readline(), b"relay-monitor: armed for b.implementer\n")
                    os.set_blocking(child.stdout.fileno(), False)
                    self.assertIsNone(child.stdout.read(1))
                    reader_exit(child, store)
                    self._released(child)
                    self.assertEqual(child.stderr.read(), b"")
                    entry = store.load()["exit"]
                    self.assertEqual({k: v for k, v in entry.items() if k != "at"}, dict(
                        reason="transport-failed", detail="output reader closed", window_key="cx-psess",
                        instance=before["leader"]["instance"], session_id="api-session", generation=1))
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.wait(timeout=60)

    def _exit_from_gate(self, child, gate, store):
        from relay_engine.tests.wait_support import wait_until

        child.stdout.close()
        started = time.monotonic()
        gate.touch()
        try:
            wait_until(lambda: child.poll() is not None, describe=lambda: (gate.name, store.load()))
        finally:
            print("reader exit observation", child.pid, child.poll(), time.monotonic() - started)
            if child.poll() is None:
                child.kill()
                child.wait(timeout=60)
        self._released(child)

    def test_closed_reader_during_a_failed_reconnect(self):
        store = self.rm.NoteStore("psess")
        for mode, busy in (("stall_after_first", False), ("refuse_on_resume", False),
                           ("refuse_on_resume", True)):
            with self.subTest(mode=mode, busy=busy):
                gate = self.base / f"{mode}-{busy}"
                child = self._start(**{mode: gate})
                await_child(child, gate.with_suffix(".entered").exists, store.load)
                instance = store.load()["leader"]["instance"]
                with store.state_lock() if busy else contextlib.nullcontext():
                    self._exit_from_gate(child, gate, store)
                if mode == "refuse_on_resume" and not busy:
                    entry = store.load()["exit"]
                    self.assertEqual((entry["instance"], entry["reason"]), (instance, "replaced"))
                    self.assertTrue(self.rm.doorbell_note.bound(entry))

    def test_replay_worker_ends_after_cancel(self):
        import pending_ends
        from relay_engine.tests.wait_support import wait_until

        entered = threading.Event()
        clock = mock.Mock(wraps=time)
        now = 100.0
        clock.monotonic.side_effect = lambda: now
        scans = []
        worker = pending_ends.ReplayWorker(client_factory=mock.Mock(), home=self.base, clock=clock)

        def scan(*, home, deadline, clock):
            nonlocal now
            scans.append((now, deadline))
            if len(scans) == 1:
                entered.set()
                if not worker._stop.wait(timeout=60):
                    scans.append("cancel did not reach the running pass")
            now = deadline
            raise TimeoutError

        with mock.patch.object(pending_ends, "_scan", scan):
            worker.start()
            try:
                wait_until(entered.is_set, describe=lambda: scans)
                start = now
            finally:
                worker.cancel()
        self.assertFalse(worker._thread.is_alive(), scans)
        self.assertEqual(scans, [(100, 110), (110, 111)])
        self.assertLessEqual(now - start, 11, scans)

    def test_exit_never_waits_for_diagnostics(self):
        store = self.rm.NoteStore("psess")
        for full in (True, False):
            for busy in (False, True):
                gate = self.base / f"diagnostics-{full}-{busy}"
                marker = gate.with_suffix(".full")
                child = self._start(wait_gate=gate, fill_stderr=marker if full else None)
                await_child(child, gate.with_suffix(".entered").exists, store.load)
                if full:
                    self.assertTrue(marker.exists())
                else:
                    child.stderr.close()
                with store.state_lock() if busy else contextlib.nullcontext():
                    self._exit_from_gate(child, gate, store)
                if full:
                    # Do not make space for a diagnostic before both locks are free.
                    data = child.stderr.read()
                    self.assertTrue(data)
                    self.assertEqual(data.strip(b"x"), b"")

    def test_successor_note_stays(self):
        store = self.rm.NoteStore("psess")
        gate = self.base / "successor"
        child = self._start(wait_gate=gate)
        await_child(child, gate.with_suffix(".entered").exists, store.load)
        store.update(lambda note: note["leader"].update(instance="successor"))
        before = store.path.read_bytes()
        self._exit_from_gate(child, gate, store)
        self.assertEqual(store.path.read_bytes(), before)
        self.assertEqual(child.stderr.read(), b"")

    def test_closed_reader_before_a_session(self):
        child = self._start(connected=False, wait=False)
        store = self.rm.NoteStore("psess")
        await_child(child, lambda: (store.load().get("leader") or {}).get("pid") == child.pid, store.load)
        self.assertEqual(store.load()["phase"], "waiting-for-binding")
        reader_exit(child, store)
        self._released(child)
        self.assertEqual(child.stderr.read(), b"")
        entry = store.load()["exit"]
        self.assertEqual((entry["reason"], entry["detail"]), ("transport-failed", "output reader closed"))
        self.assertTrue({"window_key", "session_id", "generation"}.isdisjoint(entry))

    def test_slow_reader_keeps_the_follower(self):
        for full in (True, False):
            with self.subTest(full=full):
                gate = self.base / f"gate-{full}"
                replies = self.base / f"replies-{full}"
                filled = self.base / "filled"
                child = self._start(wait_gate=gate, fill_stdout=filled if full else None, two_replies=replies)
                state = self.rm.NoteStore("psess").load
                await_child(child, gate.with_suffix(".entered").exists, state)
                self.assertTrue(state()["leader"]["doorbell_armed"])
                if full:
                    self.assertTrue(filled.exists())
                gate.touch()
                await_child(child, replies.exists, state)
                self.assertIsNone(child.poll())
                child.terminate()
                child.wait(timeout=60)
                self._released(child, 0)

    def test_reader_closes_between_check_and_write(self):
        claims = self.base / "claims"
        offer, gate = self.base / "offer", self.base / "arrival"
        claims.write_text(json.dumps(dict(trace=[], claims={}, marks=[], current=None)))

        def state():
            return json.loads(claims.read_text())

        child = self._start(claims_path=claims, release_row=offer, hold_arrival=gate)
        self.wait_for_armed(child)
        offer.touch()
        await_child(child, gate.with_suffix(".entered").exists, state)
        first = state()
        self.assertEqual(first["claims"], {"fixture-row": ["api-session", "doorbell", first["current"]]})
        child.stdout.close()
        gate.touch()
        child.wait(timeout=60)
        self._released(child)
        entry = self.rm.NoteStore("psess").load()["exit"]
        self.assertEqual(entry["reason"], "transport-failed")
        self.assertIn("Broken pipe", entry["detail"])
        self.assertEqual(state()["marks"], [])
        successor = self._start(claims_path=claims, release_row=offer, connected=False)
        await_child(successor, lambda: state()["marks"], state)
        successor.terminate()
        out, err = successor.communicate(timeout=60)
        self.assertEqual(successor.returncode, 0, err)
        self.assertEqual(out.count(b"adt read fixture-row"), 1)
        self.assertNotEqual(state()["current"], first["current"])
        self.assertEqual(state()["claims"]["fixture-row"][2], state()["current"])
        self.assertEqual(state()["marks"], ["fixture-row"])

    def test_signal_wins_over_closed_reader(self):
        gate = self.base / "second"
        child = self._start(wait_gate=gate)
        state = self.rm.NoteStore("psess").load
        await_child(child, gate.with_suffix(".entered").exists, state)
        stamp = self.rm.WindowLock("cx-psess")._path
        self.assertTrue(stamp.read_bytes())
        child.terminate()
        await_child(child, lambda: not stamp.read_bytes(), state)
        child.stdout.close()
        gate.touch()
        child.wait(timeout=60)
        self._released(child, 0)
        self.assertEqual(state()["exit"]["reason"], "terminated")


class ReleaseBudgetTests(FollowProcessMixin, TmpEnv):
    def test_reader_exit_within_the_budget(self):
        for route, calls, limit in (
            ("healthy", [("wait", 6), ("worker", 11)], 19),
            ("unavailable", [("open", 5), ("resume", 5), ("worker", 11)], 23),
            ("refused", [("open", 5), ("resume", 5), ("off", 5), ("worker", 11), ("refusal", 0.1)], 28.1),
        ):
            with self.subTest(route=route):
                self._budget(route, calls + [("record", 2), ("window", 0), ("session", 0)], limit)

    def _budget(self, route, expected, limit):
        import pending_ends
        from relay_engine import api_client as api

        m = self.rm
        self.connect_api_fixture(os.getpid(), session=route, host="codex")
        trace = []
        now = 100.0
        start = None
        waits = opens = 0
        reader, writer = os.pipe()
        clock = mock.Mock(wraps=time)
        clock.monotonic.side_effect = lambda: now

        def debit(name, duration):
            nonlocal now
            trace.append((name, round(duration, 6), now))
            now += duration
            if len(trace) > len(expected) + 2 and name in ("wait", "open", "pause"):
                self.fail(f"no release within step limit: {trace}")

        def close_reader():
            nonlocal start
            if start is None:
                start = now
                pipe.close()

        def pause(delay):
            nonlocal now
            if start is None:
                now += delay
            else:
                debit("pause", delay)

        class Client:
            def call(client, op, args, *, deadline):
                nonlocal waits
                if op == "session.resume":
                    if start is not None:
                        debit("resume", deadline - now)
                        if route == "refused":
                            return api.ApiErrorValue("E_API", "refused", {"kind": "session_replaced"}, "retry")
                        raise api.EndpointUnavailable("unknown")
                    return dict(session_id="api-session", generation="1", seat_id="seat", project_id="project")
                if op == "session.doorbell-state":
                    if args["state"] == "off":
                        debit("off", deadline - now)
                    return {}
                self.assertEqual(op, "delivery.wait")
                waits += 1
                if waits > 1:
                    if route != "healthy":
                        raise api.EndpointUnavailable("unknown")
                    close_reader()
                    debit("wait", deadline - now)
                return ApiDoorbellTests.answer(bound="0", held="0")

            def close(client):
                pass

        def open_client(ready, *, deadline):
            nonlocal opens
            opens += 1
            if opens > 1:
                close_reader()
                debit("open", deadline - now)
            return Client()

        real_update = m.NoteStore.update_owner

        def update(store, instance, fn, *, timeout=m.WRITE_BUDGET):
            if start is None:
                return real_update(store, instance, fn, timeout=timeout)
            debit({"set_refusal": "refusal", "finish": "record"}.get(fn.__name__, fn.__name__), timeout)
            raise m.LockTimeout()

        def observe_release(name, release):
            def observed(lock):
                held = lock._fd is not None
                release(lock)
                if held:
                    debit(name, 0)
            return observed

        # _ApiDoorbell captures its default clock at import. Inject the same clock here.
        loop = m._ApiDoorbell
        worker = mock.Mock()
        worker.cancel.side_effect = lambda: debit("worker", 11)
        with (
            os.fdopen(reader, "rb") as pipe, os.fdopen(writer, "w") as output,
            contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()),
            mock.patch.object(m, "time", clock),
            mock.patch.object(m, "_follow_wait", side_effect=pause),
            mock.patch.object(m, "_ApiDoorbell", lambda *a, **kw: loop(*a, now=clock.monotonic, **kw)),
            mock.patch.object(m.NoteStore, "update_owner", update),
            mock.patch.object(m.WindowLock, "release", observe_release("window", m.WindowLock.release)),
            mock.patch.object(m.SessionLock, "release", observe_release("session", m.SessionLock.release)),
            mock.patch.object(pending_ends, "ReplayWorker", return_value=worker),
            mock.patch.object(api, "read_key_file", return_value=api.SeatKey("fixture", "secret")),
            mock.patch.object(api, "read_ready_record", return_value=(object(), "1" * 64)),
            mock.patch.object(api.ApiClient, "open", side_effect=open_client),
        ):
            result = m.follow(ns(host="codex", session=route))
        self.assertEqual(result, 1, trace)
        self.assertEqual([(step, cap) for step, cap, tick in trace], expected, trace)
        self.assertLessEqual(now - start, limit + 1, trace)


class ApiFollowerProcessTests(FollowProcessMixin, TmpEnv):
    def setUp(self):
        super().setUp()
        self.store = self.rm.NoteStore("psess")

    def _await(self, proc, condition, assertion, timeout=60):
        end = time.monotonic() + timeout
        while time.monotonic() < end and proc.poll() is None:
            if condition():
                return
            time.sleep(0.03)
        self.fail(assertion)

    ARMED = b"relay-monitor: armed for b.implementer\n"

    def ring_after_start(self):
        gate = self.base / "offer"
        ack = self.base / "ack"
        gate.touch()
        ack.unlink(missing_ok=True)
        proc = self.spawn_api_follower(os.getpid(), connected=False, release_row=gate, ack_marker=ack)
        self._await(proc, ack.exists, "first answer was not acknowledged")
        self.wait_for_armed(proc)
        proc.terminate()
        output, error = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, error)
        arrival = "relay: fixture-row from operator: transport test — read it with adt read fixture-row\n".encode()
        tail = arrival + b"relay-monitor: stopped: terminated\n"
        self.assertTrue(output.endswith(tail), output)
        return output[:-len(tail)]

    def check_interruption(self, point, code, expected):
        proc = self.spawn_api_follower(os.getpid(), interrupt_u3=point)
        output, error = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, code, error)
        self.assertEqual(output, expected)
        note = self.store.load()
        reserved = dict(window_key=note["window"], session_id="api-session", generation=1,
                        instance=note["leader"]["instance"], state="reserved")
        self.assertEqual(note["u3"], reserved)
        for i in range(3):
            self.store.update(lambda n: n.update(reason_detail=str(i)))
            self.assertEqual(self.ring_after_start(), b"")
            self.assertEqual(self.store.load()["u3"], reserved)

    def test_stop_before_u3_leaves_only_the_reservation(self):
        self.check_interruption("before", 81, b"")

    def test_stop_after_u3_leaves_one_frame_and_the_reservation(self):
        self.check_interruption("after", 82, self.ARMED)

    def test_first_answer_orders_u3_before_arrival_and_restart_depends_on_the_entry(self):
        self.connect_api_fixture(os.getpid())
        self.assertEqual(self.ring_after_start(), self.ARMED)
        entry = self.store.load()["u3"]
        self.assertEqual(entry["state"], "printed")
        self.assertEqual(self.ring_after_start(), b"")
        self.assertEqual(self.store.load()["u3"], entry)
        self.store.update(lambda n: n.pop("u3"))
        self.assertEqual(self.ring_after_start(), self.ARMED)
        self.store.path.unlink()
        self.assertEqual(self.ring_after_start(), self.ARMED)

    def test_suppressed_session_still_rings_first_and_later_arrivals(self):
        self.store.path.write_bytes(b"{")
        gate = self.base / "offer"
        ack = self.base / "ack"
        gate.touch()
        proc = self.spawn_api_follower(os.getpid(), release_row=gate, ack_marker=ack)
        self._await(proc, ack.exists, "first arrival missing")
        self.assertEqual(self.store.load()["u3"]["state"], "suppressed")
        ack.unlink()
        self._await(proc, ack.exists, "later arrival missing")
        proc.terminate()
        output, error = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, error)
        self.assertEqual(output.count(b"relay: fixture-row from operator:"), 2)
        self.assertNotIn(b"armed for ", output)

    def test_malformed_startup_suppresses_only_the_attached_session_across_restart(self):
        self.store.path.write_bytes(b"{")
        proc = self.spawn_api_follower(os.getpid())
        first = self.store.load()
        expected = dict(state="suppressed", window_key=first["window"], session_id="api-session",
                        generation=1, instance=first["leader"]["instance"])
        self.assertEqual(first.get("u3"), expected)
        self.store.update(lambda n: n.update(reason_detail="unrelated"))
        proc.terminate()
        _, error = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, error)

        successor = self.spawn_api_follower(os.getpid())
        restarted = self.wait_for_own_leader(successor)
        self.assertNotEqual(restarted["leader"]["instance"], expected["instance"])
        self.assertEqual(restarted.get("u3"), expected)

    def test_malformed_startup_before_connect_suppresses_first_attachment(self):
        self.store.path.write_bytes(b"[]")
        proc = self.spawn_api_follower(os.getpid(), wait=False, connected=False)
        waiting = self.wait_for_own_leader(proc)
        self.assertEqual(waiting.get("u3"), {"state": "suppressed"})
        self.assertNotIn("last_wait", waiting)
        self.store.update(lambda n: n.update(reason_detail="unrelated"))
        self.connect_api_fixture(os.getpid())
        attached = self.wait_note(lambda n: (n.get("u3") or {}).get("session_id") == "api-session")
        self.assertEqual(attached["u3"], dict(state="suppressed", window_key=waiting["window"],
                                               session_id="api-session", generation=1,
                                               instance=waiting["leader"]["instance"]))

    def test_absent_startup_has_no_suppression(self):
        self.assertFalse(self.store.path.exists())
        proc = self.spawn_api_follower(os.getpid())
        note = self.wait_for_own_leader(proc)
        self.assertNotEqual((note.get("u3") or {}).get("state"), "suppressed")

    def test_connected_follower_stays_armed_after_first_empty_wait(self):
        state_path = self.base / "empty-wait-state"
        completed = self.base / "first-wait-completed"
        state_path.write_text(json.dumps({"current": None, "claims": {},
                                          "marks": [], "trace": []}))
        proc = self.spawn_api_follower(os.getpid(), claims_path=state_path,
                                       first_wait_completed=completed)
        self._await(proc, completed.exists, "follower did not complete its first wait")
        state = json.loads(state_path.read_text())
        instance = self.wait_for_armed(proc)["leader"]["instance"]
        self.assertEqual(state["current"], instance)
        self.assertEqual(state["trace"], [["armed", instance], ["wait", instance]])
        self.assertEqual(state["claims"], {})
        self.assertEqual(state["marks"], [])
        os.set_blocking(proc.stdout.fileno(), False)
        self.assertEqual(os.read(proc.stdout.fileno(), 4096), self.ARMED)
        self.assertFalse(select.select([proc.stdout], [], [], 0)[0])

    def test_unconnected_window_rings_nothing_and_says_so(self):
        gate = self.base / "after-connect"
        ack = self.base / "connect-ack"
        proc = self.spawn_api_follower(os.getpid(), wait=False, connected=False,
                                       release_row=gate, ack_marker=ack)
        self.wait_note(lambda n: (n.get("leader") or {}).get("pid") == proc.pid)
        self.assertIsNone(proc.poll(), "doorbell exited before the window connected")
        self.assertFalse(select.select([proc.stdout], [], [], 0.1)[0])
        status = self.rm.status_line(self.store, None, host="claude-code")
        self.assertIn(self.rm.NOT_CONNECTED, status.splitlines())
        self.assertIn("binding=none", status)
        self.connect_api_fixture(os.getpid())
        gate.touch()
        self._await(proc, ack.exists, "same process did not ring and acknowledge after connect")
        proc.terminate()
        output, error = proc.communicate(timeout=8)
        self.assertEqual(proc.returncode, 0, error)
        self.assertEqual(output.count(b"relay: fixture-row from operator:"), 1)

    def test_follow_binds_from_window_record(self):
        self.store.update(lambda note: note.update(seat="legacy.planner", root=str(self.root)))
        resume_trace = self.base / "follower-resume.json"
        proc = self.spawn_api_follower(os.getpid(), resume_trace=resume_trace, extra_env={
            "ADT_SEAT": "env.planner", "ADT_RELAY_ROOT": str(self.root),
        })
        self.assertIsNone(proc.poll())
        self.assertEqual(json.loads(resume_trace.read_text()), ["b.implementer", "api-session"])
        self.wait_for_armed(proc)
        status = self.rm.status_line(self.store, None, host="claude-code")
        self.assertIn("relay-monitor: armed ", status)
        self.assertNotIn("armed for ", status)
        self.assertIn("seat=b.implementer", status)
        self.assertIn("binding=window", status)
        self.assertNotIn("legacy.planner", status)
        self.assertNotIn("env.planner", status)

    def test_retry_reasons_are_visible_and_clear_on_good_answer(self):
        for cause in ("endpoint_mismatch", "ready_file_invalid", "key_rejected",
                      "runtime_not_ready", "project_not_served", "handler_fault", "claim_not_held"):
            with self.subTest(cause=cause):
                gate = self.base / (cause + "-row")
                ack = self.base / (cause + "-ack")
                gate.touch()
                proc = self.spawn_api_follower(os.getpid(), release_row=gate,
                                               ack_marker=ack,
                                               wait_fault=None if cause == "handler_fault" else cause,
                                               resume_fault=cause if cause == "handler_fault" else None)
                try:
                    self.assertFalse(ack.exists(), "retry skipped its backoff")
                    status = self.rm.status_line(self.rm.NoteStore("psess"), None)
                    # The marker precedes the return from delivery.wait.
                    end = time.monotonic() + 1.5
                    while cause not in status and time.monotonic() < end:
                        time.sleep(0.03)
                        status = self.rm.status_line(self.rm.NoteStore("psess"), None)
                    self.assertIn(cause, status, "delivery retry cause is missing from status")
                    self.assertFalse(status.startswith("relay-monitor: armed "), status)
                    self.assertIsNone(proc.poll())
                    self.assertFalse(ack.exists(), "retry skipped its backoff")
                    self._await(proc, ack.exists, "a good answer after backoff was not served")
                    self.wait_note(lambda n: n.get("delivery_retry") is None)
                    self.assertNotIn(cause, self.rm.status_line(self.rm.NoteStore("psess"), None))
                finally:
                    proc.terminate()
                    proc.communicate(timeout=8)

    def test_unavailable_service_keeps_live_follower_and_reports_retry(self):
        socket_path = self.base / "offline.sock"
        proc = self.spawn_api_follower(os.getpid(), wait=False, unavailable_socket=socket_path)
        store = self.rm.NoteStore("psess")
        self.wait_note(lambda n: n.get("delivery_retry") == "not_performed")
        status = self.rm.status_line(store, None).splitlines()[0]
        self.assertTrue(status.startswith("relay-monitor: waiting-for-binding "), status)
        self.assertIn(" delivery-retry=not_performed", status)
        self.assertIsNone(proc.poll())

    def test_replaced_follower_preserves_its_exit_with_full_pipe(self):
        proc = self.spawn_api_follower(os.getpid(), full_pipe=True)
        # No drain until termination. A full sink must not hold the owner in its write.
        note = self.wait_note(lambda n: (n.get("exit") or {}).get("reason") == "replaced")
        self.assertIsNone(proc.poll())
        self.assertEqual(note["leader"]["pid"], proc.pid)
        self.assertFalse(note["leader"]["doorbell_armed"])
        self.assertEqual(note["exit"]["instance"], note["leader"]["instance"])
        self.assertEqual(note["exit"]["window_key"], note["window"])
        self.assertEqual((note["exit"]["session_id"], note["exit"]["generation"]), ("api-session", 1))
        refusal = note["exit"]
        proc.terminate()
        code = proc.wait(timeout=60)
        output, error = proc.communicate()
        self.assertTrue(output and set(output) == {ord("x")}, output[-100:])
        self.assertEqual(code, 0, error)
        note = self.rm.NoteStore("psess").load()
        self.assertIsNone(note.get("leader"))
        self.assertEqual(note["exit"]["reason"], "replaced")
        self.assertEqual(note["exit"], refusal)

    def test_doorbell_starts_when_kernel_start_time_refused(self):
        marker = self.base / "follower-ps"
        proc = self.spawn_api_follower(os.getpid(), fallback_marker=marker)
        note = self.wait_note(lambda n: (n.get("leader") or {}).get("pid") == proc.pid)
        self.assertTrue(marker.is_file(), "follower never took the ps fallback")
        observed = " ".join(marker.read_text().split()[1:6])
        window = self.rm.window
        self.assertEqual(window.lstart_epoch(note["leader"]["start_time"]),
                         window.lstart_epoch(observed))
        self.assertIsNone(proc.poll())

    def _replacement_after_stop(self, signum, *, skip_armed, root):
        from .window_follow_fixture import fixed_window

        shared, gate = root / "claims", root / "row"
        shared.write_text(json.dumps({
            "current": None, "claims": {
                "other-kind": ["api-session", "list", "someone"],
                "other-session": ["different-session", "doorbell", "someone"],
            }, "marks": [], "trace": [],
        }))
        read = lambda: json.loads(shared.read_text())
        # Reserve U3 for this session so the arrival gets all seven sink bytes.
        key = fixed_window(self.rm.window, os.getpid(), utc_lstart(os.getpid())).key
        self.store.update(lambda n: n.update(u3=dict(
            window_key=key, session_id="api-session", generation=1,
            instance="prior-owner", state="reserved")))
        gate.touch()
        first = self.spawn_api_follower(os.getpid(), release_row=gate, claims_path=shared,
                                        accept_bytes=7)
        self._await(first, lambda: "fixture-row" in read()["claims"],
                    "first process did not take the delivery claim")
        self.assertTrue(select.select([first.stdout], [], [], 60)[0],
                        "the first output turn never entered its partial write")
        first.send_signal(signum)
        output, error = first.communicate(timeout=60)
        self.assertEqual(read()["marks"], [], "a partial arrival was acknowledged")
        old = read()["claims"]["fixture-row"][2]
        second = self.spawn_api_follower(os.getpid(), release_row=gate, claims_path=shared,
                                         skip_armed=skip_armed)
        try:
            terminal = lambda: read()["marks"] or any(
                event[0] == "claim_held" for event in read()["trace"])
            self._await(second, terminal, "the replacement did not attempt delivery")
        finally:
            second.terminate()
            new_output, new_error = second.communicate(timeout=8)
        state = read()
        self.assertEqual(second.returncode, 0, new_error)
        self.assertEqual(state["claims"]["other-kind"], ["api-session", "list", "someone"])
        self.assertEqual(state["claims"]["other-session"], ["different-session", "doorbell", "someone"])
        for instance in (old, next(value for op, value in state["trace"]
                                   if op == "armed" and value != old)):
            self.assertLess(state["trace"].index(["armed", instance]),
                            state["trace"].index(["wait", instance]))
        if skip_armed:
            self.assertEqual(state["marks"], [], "suppressed armed must leave the old claim held")
            self.assertEqual(state["claims"]["fixture-row"][2], old)
        return state["marks"], output, new_output, error

    def test_sigterm_replacement_releases_only_other_doorbell_claims(self):
        self._assert_replacement_release(signal.SIGTERM)

    def test_sigkill_replacement_releases_only_other_doorbell_claims(self):
        self._assert_replacement_release(signal.SIGKILL)

    def _assert_replacement_release(self, signum):
        for skip in (False, True):
            with self.subTest(skip_armed=skip):
                root = pathlib.Path(tempfile.mkdtemp(dir=self.base))
                marks, _, output, _ = self._replacement_after_stop(signum, skip_armed=skip, root=root)

                def ring_assertion():
                    self.assertEqual(marks, ["fixture-row"], "replacement lost the claimed row")
                    self.assertEqual(output.count(b"relay: fixture-row from operator:"), 1)

                if skip:
                    with self.assertRaisesRegex(AssertionError, "replacement lost the claimed row"):
                        ring_assertion()
                else:
                    ring_assertion()

    def test_sigterm_separates_stop_line_after_partial_arrival_without_ack(self):
        root = pathlib.Path(tempfile.mkdtemp(dir=self.base))
        _, output, _, error = self._replacement_after_stop(signal.SIGTERM, skip_armed=False, root=root)
        self.assertEqual(output.splitlines(), [b"relay: ", b"relay-monitor: stopped: terminated"], error)

    def test_closed_stdout_records_transport_failure_and_releases_lock(self):
        gate = self.base / "offer-row"
        acknowledged = self.base / "acknowledged"
        proc = self.spawn_api_follower(os.getpid(), release_row=gate, ack_marker=acknowledged)
        # Close only after U3. The failed write must belong to the arrival.
        self.wait_note(lambda n: (n.get("u3") or {}).get("state") == "printed")
        proc.stdout.close()
        gate.touch()
        proc.wait(timeout=STARTUP_WAIT_SECONDS)
        after = self.rm.NoteStore("psess").load()
        self.assertEqual(proc.returncode, 1, proc.stderr.read())
        self.assertEqual(after["phase"], "unavailable")
        self.assertEqual(after["exit"]["reason"], "transport-failed")
        self.assertIn("Broken pipe", after["exit"]["detail"])
        self.assertIsNone(after["leader"])
        self.assertFalse(acknowledged.exists(), "a failed write was acknowledged")
        probe = self.rm.WindowLock(after["window"], home=self.base / "home")
        self.addCleanup(probe.release)
        self.assertTrue(probe.acquire())

    def _assert_tail_readiness_armed(self):
        rm = self.rm
        w = rm.window
        samples = {}

        def capture(owner, name, label, stack, pick=lambda value: value):
            original = getattr(owner, name)

            def wrapped(*args, **kwargs):
                value = original(*args, **kwargs)
                samples.setdefault(label, []).append(pick(value))
                return value

            stack.enter_context(mock.patch.object(owner, name, wrapped))

        @contextlib.contextmanager
        def read_proc_stat(*args, **kwargs):
            with open(*args, **kwargs) as handle:
                def lines():
                    for line in handle:
                        if line.startswith("btime "):
                            samples.setdefault("observed_btime", []).append(line.strip())
                        yield line
                yield lines()

        def record_open(path, *args, **kwargs):
            if path == "/proc/stat":
                return read_proc_stat(path, *args, **kwargs)
            return open(path, *args, **kwargs)

        load = rm.NoteStore.load
        note_reads = 0

        def capture_note(store):
            nonlocal note_reads
            value = load(store)
            note_reads += 1
            sample = {"window": value.get("window"), "leader": value.get("leader")}
            if note_reads == 1:
                samples["note_read_1_window_key"] = sample
            elif note_reads == 2:
                samples["note_read_2_state"] = sample
            else:
                samples.setdefault("reread", []).append(sample)
            return value

        with contextlib.ExitStack() as stack:
            capture(rm.WindowLock, "holder", "stamp", stack)
            stack.enter_context(mock.patch.object(rm.NoteStore, "load", capture_note))
            capture(rm, "process_probe", "pid_probe", stack)
            capture(rm, "process_start_time", "observed_start_time", stack)
            capture(w, "process_start_id", "observed_start_id", stack)
            capture(w, "_linux_start_ticks", "observed_ticks", stack)
            stack.enter_context(mock.patch.object(w, "open", record_open, create=True))
            actual, note = rm.readiness(rm.NoteStore("psess"))

        if actual != "armed":
            stamp = (samples.get("stamp") or [None])[-1] or {}
            leader = note.get("leader") or {}
            process = stamp if stamp.get("pid") is not None else (
                leader if stamp and leader.get("instance") == stamp.get("instance") else {}
            )
            diagnostic = {
                **samples,
                "phase": note.get("phase"),
                "pid": process.get("pid"),
                "recorded_start_time": process.get("start_time"),
                "recorded_start_id": process.get("start_id"),
                "stamp_time_btime": "unavailable",
                "stamp_time_raw_ticks": "unavailable",
            }
            for label in ("observed_start_time", "observed_start_id", "observed_btime", "observed_ticks"):
                diagnostic.setdefault(label, "not read")
            self.assertEqual(actual, "armed", "readiness inputs: " + json.dumps(diagnostic, sort_keys=True))

    def test_followup_tail_diagnostic_labels_decision_reads(self):
        rm = self.rm
        first = {"window": "sess-psess", "leader": {"instance": "first"}}
        second = {"window": "sess-other", "leader": {"instance": "second"}, "phase": "following"}
        sequence = mock.Mock()
        sequence.read.side_effect = [first, second]
        sequence.holder.return_value = None
        with (
            mock.patch.object(rm.NoteStore, "load", sequence.read),
            mock.patch.object(rm.WindowLock, "holder", sequence.holder),
            self.assertRaises(AssertionError) as failure,
        ):
            self._assert_tail_readiness_armed()
        self.assertEqual([call[0] for call in sequence.mock_calls], ["read", "holder", "read"])
        msg = str(failure.exception)
        payload = json.loads(msg.split("readiness inputs: ", 1)[1])
        self.assertIn("note_read_1_window_key", payload)
        self.assertIn("note_read_2_state", payload)
        self.assertEqual(payload["note_read_1_window_key"],
                         {"window": "sess-psess", "leader": {"instance": "first"}})
        self.assertEqual(payload["note_read_2_state"],
                         {"window": "sess-other", "leader": {"instance": "second"}})
        self.assertNotIn("reread", payload)  # the two decision-time reads are not later samples

    def test_followup_tail_diagnostic_labels_extra_read_as_reread(self):
        rm = self.rm
        first = {"window": "sess-psess", "leader": {"instance": "first"}}
        second = {"window": "sess-psess", "leader": {"instance": "second"}, "phase": "following"}
        extra = {"window": "sess-extra", "leader": {"instance": "extra"}}

        def probe_with_extra_read(*_args):
            # This probe runs inside real readiness, after it has loaded the decision note.
            rm.NoteStore("psess").load()
            return rm.PROC_DEAD

        with (
            mock.patch.object(rm.NoteStore, "load", side_effect=[first, second, extra]) as reads,
            mock.patch.object(rm.WindowLock, "holder", return_value={"pid": 123, "instance": "second"}),
            mock.patch.object(rm, "process_liveness", side_effect=probe_with_extra_read) as probe,
            self.assertRaises(AssertionError) as failure,
        ):
            self._assert_tail_readiness_armed()
        probe.assert_called_once()
        self.assertEqual(reads.call_count, 3)
        payload = json.loads(str(failure.exception).split("readiness inputs: ", 1)[1])
        self.assertEqual(payload["note_read_1_window_key"], first)
        self.assertEqual(payload["note_read_2_state"], {"window": second["window"], "leader": second["leader"]})
        self.assertEqual(payload["reread"], [extra])


class HookCompatibilityTests(TmpEnv):
    def setUp(self):
        super().setUp()
        self.store = self.rm.NoteStore("sess")

    def test_hook_deep_json_exits_zero(self):
        # Inject the decoder failure: actual depth thresholds vary by interpreter.
        for mode in ("drain", "session-start", "session-end"):
            with self.subTest(mode=mode):
                output, errors = io.StringIO(), io.StringIO()
                with (
                    mock.patch.object(self.rm.json, "load", side_effect=RecursionError("injected payload recursion")),
                    mock.patch("sys.stdin", io.StringIO("{}")),
                    mock.patch("sys.stdout", output),
                    mock.patch("sys.stderr", errors),
                ):
                    self.assertEqual(self.rm.main([mode, "--host", "codex"]), 0)
                if mode == "session-end":
                    self.assertEqual(output.getvalue(), "")
                elif mode == "drain":
                    self.assertEqual(json.loads(output.getvalue()), {})
                else:
                    self.assertEqual(json.loads(output.getvalue()), {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "relay-monitor: no-session-identity"}})
                self.assertNotIn("Traceback", errors.getvalue())
                self.assertFalse(self.store.path.exists())


def matching_ready(api, path):
    return api.ReadyFile(str(path), "/scratch/api", "store", "build", api._registry_and_digest()[1], 1)


class DrainTests(TmpEnv):

    def test_stop_drain_matrix(self):
        from window_record import WindowRecord, write

        rm, home = self.rm, pathlib.Path.home()
        api = rm._session_api()
        ready = str(home / "matrix.ready")
        key = str(home / "matrix.key")
        connected = WindowRecord("cx-sess", "codex", "sess", "seat-a", "lane.implementer", "p",
                                 key, "api-session", 1, ready, True, 1)
        rows = [{"relay_id": "row-1", "sender": None, "subject": "A"},
                {"relay_id": "row-2", "sender": "lane.planner", "subject": "B"}]
        # Old INDEX rows, an anchor and exported seat/root are deliberately present
        # in every case and cannot turn an unconnected Stop into a reader.
        write_index(self.index, row(1, to="old.implementer"))
        cases = (
            ("unconnected", False, "1", False, 5.0, True, False, "ok", [], 0),
            ("stock", True, "0", False, 5.0, True, False, "ok", [], 0),
            ("unknown host", True, "1", False, 5.0, False, False, "ok", [], 0),
            ("deadline expired", True, "1", False, 0.0, True, False, "ok", [], 0),
            ("session no longer current", True, "1", False, 5.0, True, False, "stale", ["session.resume"], 0),
            ("session identity mismatch", True, "1", False, 5.0, True, False, "wrong-id", ["session.resume"], 0),
            ("no rows", True, "1", True, 5.0, True, False, "empty", ["session.resume", "delivery.list"], 0),
            ("claims with a live follower", True, "1", True, 5.0, True, False, "ok",
             ["session.resume", "delivery.list", "row-1", "row-2"], 0),
            ("unwritten output", True, "1", True, 5.0, True, True, "ok", ["session.resume", "delivery.list"], 1),
            ("offline connected", True, "1", False, 5.0, True, False, "offline", [], 0),
        )
        for label, live, fork, held, deadline, codex, broken, response, expected, code in cases:
            with self.subTest(case=label):
                write(dataclasses.replace(connected, connected=live), home=home)
                observed = []
                claimed_holder = None
                lock = rm.WindowLock("cx-sess", home=self.base / "home")
                self.addCleanup(lock.release)
                if held:
                    self.assertTrue(lock.acquire())
                    self.assertTrue(lock.stamp("test-instance", os.getpid(), rm.process_start_time(os.getpid())))

                class Sink(rm.ByteSink):
                    def write(inner, data):
                        if broken:
                            raise BrokenPipeError()
                        return super().write(data)

                sink = Sink()

                class Client:
                    def call(inner, op, args, *, deadline):
                        nonlocal claimed_holder
                        observed.append(args["relay_id"] if op == "delivery.acknowledge" else op)
                        if op == "session.resume":
                            if response == "stale":
                                return api.ApiErrorValue("E_API_AUTH", "auth", {"kind": "session_not_current"}, "sign_in")
                            return {"session_id": "other" if response == "wrong-id" else "api-session",
                                    "generation": "1", "project_id": "p", "seat_id": "seat-a"}
                        if op == "delivery.list":
                            self.assertEqual((args["holder_kind"], args["claim"]), ("drain", "true"))
                            claimed_holder = args["holder_id"]
                            return {"rows": rows if response == "ok" else [], "more": "0"}
                        if op == "delivery.acknowledge":
                            self.assertEqual(args["holder_id"], claimed_holder)
                            self.assertIn("adt read " + args["relay_id"], json.loads(bytes(sink.buf))["reason"])
                            return {"outcome": "first"}
                        raise AssertionError(op)

                    def close(inner):
                        pass

                try:
                    with (
                        mock.patch.object(api, "read_ready_record", return_value=(matching_ready(api, ready), "1" * 64),
                                          side_effect=api.LocalRefusal("ready_file_invalid") if response == "offline" else None),
                        mock.patch.object(api, "read_key_file", return_value=api.SeatKey("id", "test-only")),
                        mock.patch.object(api.ApiClient, "open", return_value=Client()),
                        mock.patch.object(rm, "FdSink", return_value=sink),
                        mock.patch.object(rm, "bounded_root_call", side_effect=self.read_root),
                        mock.patch.object(rm, "read_index", side_effect=AssertionError("Stop read INDEX")),
                    ):
                        env = {**stop_environment(self.root), "CODEX_THREAD_ID": "sess", "ADT_CODEX_FORK": fork}
                        payload = self.codex_stop() if codex else {"session_id": "sess", "hook_event_name": "Stop"}
                        rc, out = self.run_drain(payload, deadline=deadline, env=env)
                    self.assertEqual((rc, observed), (code, expected))
                    document = out.encode() or bytes(sink.buf)
                    if code:
                        self.assertEqual(document, b"")
                    elif expected[-2:] == ["row-1", "row-2"]:
                        self.assertEqual(json.loads(document), {"decision": "block", "reason": (
                            "relay: row-1 from a closed team: A — read it with adt read row-1\n"
                            "relay: row-2 from lane.planner: B — read it with adt read row-2")})
                    else:
                        self.assertEqual(json.loads(document), {})
                finally:
                    lock.release()

    def read_root(self, fn):
        try:
            return self.rm.RootResult("ok", fn())
        except Exception as exc:
            return self.rm.RootResult("failed", exc=exc)

    def _stop_claim(self, *, acks=(), timeout_clock=None, row=None):
        from window_record import WindowRecord, write

        api = self.rm._session_api()
        home = pathlib.Path.home()
        ready, key = str(home / "claim.ready"), str(home / "claim.key")
        record = WindowRecord("cx-sess", "codex", "sess", "seat-a", "lane.implementer", "p",
                              key, "api-session", 1, ready, True, 1)
        write(record, home=home)
        trace, ack_calls = [], []
        args = None
        sink = self.rm.ByteSink()
        answers = iter(acks)

        class Client:
            def call(inner, op, request, *, deadline):
                nonlocal args
                trace.append(op)
                if op == "session.resume":
                    return {"session_id": "api-session", "generation": "1", "project_id": "p", "seat_id": "seat-a"}
                if op == "delivery.list":
                    args = request
                    return {"rows": [row or {"relay_id": "abc", "sender": "lane.planner", "subject": "Example"}],
                            "more": "0"}
                if op == "delivery.acknowledge":
                    self.assertEqual(request, {"relay_id": "abc", "holder_id": args["holder_id"]})
                    doc = json.loads(bytes(sink.buf))
                    self.assertIn("read it with adt read abc", doc["reason"])
                    ack_calls.append((request, deadline))
                    if timeout_clock is not None:
                        timeout_clock.now = deadline
                        raise api.EndpointUnavailable("unknown")
                    answer = next(answers, {"outcome": "first"})
                    if isinstance(answer, Exception):
                        raise answer
                    return answer
                raise AssertionError(op)

            def close(inner):
                trace.append("closed")

        with (
            mock.patch.object(api, "read_ready_record", return_value=(matching_ready(api, ready), "1" * 64)),
            mock.patch.object(api, "read_key_file", return_value=api.SeatKey("id", "test-only")),
            mock.patch.object(api.ApiClient, "open", return_value=Client()),
            mock.patch.object(self.rm, "FdSink", return_value=sink),
            mock.patch.object(self.rm, "read_index", side_effect=AssertionError("Stop read INDEX")),
            mock.patch.object(self.rm, "bounded_root_call", side_effect=self.read_root),
            mock.patch.object(self.rm, "time", timeout_clock) if timeout_clock else contextlib.nullcontext(),
        ):
            # No explicit test deadline. Exercise the production default.
            rc, out = self.run_drain(self.codex_stop(), deadline=8.0,
                                     env={"CODEX_THREAD_ID": "sess", "ADT_CODEX_FORK": "1"})
        return rc, trace, args, ack_calls, json.loads(bytes(sink.buf))

    def test_codex_stop_claim_prints_before_ack(self):
        rc, trace, args, _, _ = self._stop_claim()
        self.assertEqual(rc, 0)
        self.assertEqual(trace, ["session.resume", "delivery.list", "delivery.acknowledge", "closed"])
        self.assertEqual(args["holder_kind"], "drain")
        self.assertEqual(args["claim"], "true")

    def test_stop_drain_prints_foreign_row_with_foreign_line(self):
        foreign = {"relay_id": "abc", "sender": "lane.planner", "subject": "Example", "source_project": "alpha"}
        # A live doorbell must not change the drain output.
        lock = self.rm.WindowLock("cx-sess", home=self.base / "home")
        self.addCleanup(lock.release)
        self.assertTrue(lock.acquire())
        self.assertTrue(lock.stamp("test-instance", os.getpid(), self.rm.process_start_time(os.getpid())))
        rc, trace, _, acks, doc = self._stop_claim(row=foreign)
        self.assertEqual(rc, 0)
        self.assertEqual(doc, {"decision": "block", "reason": (
            "relay: abc from lane.planner in project alpha: Example"
            " — read it with adt read abc --source-project alpha")})
        self.assertEqual(trace, ["session.resume", "delivery.list", "delivery.acknowledge", "closed"])
        self.assertEqual(len(acks), 1)

    def test_stop_ack_hangs_leave_startup_and_exit_reserve(self):
        clock = mock.Mock(wraps=time)
        clock.now = 100.0
        clock.monotonic.side_effect = lambda: clock.now
        rc, _, _, acks, doc = self._stop_claim(timeout_clock=clock)
        self.assertEqual(rc, 0)
        self.assertEqual(doc["decision"], "block")
        self.assertTrue(acks)
        self.assertLessEqual(clock.now, 104.0)
        self.assertTrue(all(deadline <= 104.0 for _, deadline in acks))

    def test_stop_ack_retry_preserves_the_printed_row_and_holder(self):
        api = self.rm._session_api()
        transient = api.ApiErrorValue("E_API_UNAVAILABLE", "temporary", {"kind": "runtime_not_ready"}, "retry")
        for first, reconnect in ((transient, False), (api.EndpointUnavailable("unknown"), True)):
            with self.subTest(reconnect=reconnect):
                rc, trace, args, acks, doc = self._stop_claim(acks=(first,))
                self.assertEqual(rc, 0)
                self.assertEqual(doc["reason"].count("read it with adt read abc"), 1)
                self.assertEqual([req for req, _ in acks], [{"relay_id": "abc", "holder_id": args["holder_id"]}] * 2)
                self.assertEqual(trace.count("session.resume"), 1 + reconnect)
                self.assertEqual(trace.count("delivery.list"), 1)

    def test_codex_stop_only_drains_regardless_of_doorbell(self):
        rm = self.rm
        store = rm.NoteStore("sess")
        stamp = {"pid": os.getpid(), "start_time": rm.process_start_time(os.getpid())}
        for state, holder, liveness in (
            ("absent", None, rm.PROC_DEAD),
            ("held", stamp, rm.PROC_ALIVE),
            ("uncertain", stamp, rm.PROC_UNKNOWN),
            ("dead", stamp, rm.PROC_DEAD),
        ):
            with (
                self.subTest(state=state),
                mock.patch.object(rm.WindowLock, "holder", return_value=holder) as probe,
                mock.patch.object(rm, "process_liveness", return_value=liveness),
            ):
                store.update(lambda note: note.update(stop_rearm=None))
                rc, _, _, acks, doc = self._stop_claim()
                self.assertEqual((rc, len(acks)), (0, 1))
                self.assertEqual(doc, {"decision": "block", "reason":
                                       "relay: abc from lane.planner: Example — read it with adt read abc"})
                self.assertIsNone(store.load()["stop_rearm"])
                probe.assert_not_called()

    def test_codex_sessionstart_without_doorbell_has_no_start_line(self):
        with (
            mock.patch("sys.stdin", io.StringIO(json.dumps({"session_id": "sess", "source": "resume"}))),
            mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "sess", "CODEX_SESSION_ID": "sess", "ADT_CODEX_FORK": "1"}),
            mock.patch.object(self.rm, "emit_json", return_value=0) as emit,
            mock.patch.object(self.rm, "bounded_root_call", side_effect=self.read_root),
        ):
            self.assertEqual(self.rm.session_start(ns(host="codex")), 0)
        context = emit.call_args.args[0]["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("follow --host codex", context)
        self.assertNotIn("action `start`", context)

    def test_sessionstart_does_not_probe_the_doorbell_to_arm(self):
        rm = self.rm
        with (
            mock.patch("sys.stdin", io.StringIO(json.dumps({"session_id": "sess", "source": "startup"}))),
            mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "sess", "ADT_CODEX_FORK": "1"}),
            mock.patch.object(rm, "status_line", return_value="status"),
            mock.patch.object(rm, "bounded_root_call", side_effect=self.read_root),
            mock.patch.object(rm.WindowLock, "holder", return_value=None) as probe,
            mock.patch.object(rm, "emit_json", return_value=0) as emit,
        ):
            self.assertEqual(rm.session_start(ns(host="codex")), 0)
        self.assertEqual(emit.call_args.args[0]["hookSpecificOutput"]["additionalContext"], "status")
        probe.assert_not_called()

    def codex_stop(self, active=False):
        return {
            "session_id": "sess",
            "cwd": str(self.root),
            "hook_event_name": "Stop",
            "turn_id": "t",
            "stop_hook_active": active,
            "last_assistant_message": None,
            "model": "m",
            "permission_mode": "default",
            "transcript_path": None,
        }


    def run_drain(self, payload, deadline=5.0, env=None):
        r, w = os.pipe()
        writer = os.fdopen(w, "w")
        out = b""
        try:
            with (
                mock.patch("sys.stdin", io.StringIO(json.dumps(payload))),
                mock.patch.dict(os.environ, stop_environment(self.root) if env is None else env),
                mock.patch.object(sys, "stdout", writer),
            ):
                rc = self.rm.drain(ns(deadline=deadline))
            writer.close()
            while True:
                chunk = os.read(r, 65536)
                if not chunk:
                    break
                out += chunk
        finally:
            with contextlib.suppress(OSError):
                writer.close()
            with contextlib.suppress(OSError):
                os.close(r)
        return (
            rc,
            out.decode(),
            # the writer is closed before the read so EOF arrives; both ends closed
            # exactly
            # once (P4-R2)
        )


class SessionStartTests(TmpEnv):
    FRESH_CODEX = {
        "cwd": "/w",
        "hook_event_name": "SessionStart",
        "model": "m",
        "permission_mode": "default",
        "session_id": "sess",
        "source": "startup",
        "transcript_path": None,
    }

    def test_codex_sources_keep_status_without_start_words(self):
        for source in ("startup", "resume", "clear", "compact", "fork", "x`; run rm -rf /", 7, None):
            with self.subTest(source=source):
                payload = dict(self.FRESH_CODEX, source=source)
                if source is None:
                    payload.pop("source")
                ctx = self.run_ss(payload, {"ADT_HOST": "codex", "ADT_CODEX_FORK": "1"})
                self.assertNotIn("rm -rf", ctx)
                self.assertNotIn("x`;", ctx)
                self.assertEqual(ctx.splitlines()[1:], [self.rm.NOT_CONNECTED])

    def test_override_falls_back_on_every_non_boot_source(self):
        for source in ("resume", "clear", "compact", "fork", "weird", None):
            with self.subTest(source=source):
                payload = dict(self.FRESH_CODEX, source=source)
                if source is None:
                    payload.pop("source")
                ctx = self.run_ss(payload, {"ADT_HOST": "codex", "ADT_CODEX_FORK": "0"})
                self.assertIn("fallback: pointer (ADT_CODEX_FORK=0)", ctx)
                self.assertNotIn("action `start`", ctx)

    def run_ss(self, payload, env):
        out = io.StringIO()
        with (
            mock.patch("sys.stdin", io.StringIO(json.dumps(payload))),
            mock.patch("sys.stdout", out),
            mock.patch.dict(os.environ, env),
            mock.patch.object(
                self.rm,
                "check_identity",
                return_value=(
                    "ok",
                    {"kit": "2.9.3", "fp": "deadbeef"},
                    {"kit": "2.9.3", "fp": "deadbeef"},
                ),
            ),
            mock.patch.object(
                self.rm.subprocess,
                "run",
                side_effect=AssertionError("session-start must not spawn a process"),
            ),
            # A6.1: the identity check is stubbed (it is unchanged and tested in
            # StatusTests); anything else spawning is the removed probe
        ):
            self.rm.session_start(ns(plugin_root="/plug"))
        return json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"]

    def test_session_start_context_uses_new_grammar(self):
        self.rm.NoteStore("sess").update(lambda n: n.update(binding_source="hook", binding_degraded={"reason": "unsupported-shell"}))
        ctx = self.run_ss(self.FRESH_CODEX, {"ADT_HOST": "codex"})
        self.assertIn("binding=none", ctx.splitlines()[0])
        self.assertNotIn("last-bind=", ctx)
        self.assertNotIn("rebind", ctx)
        self.assertEqual(ctx.splitlines()[1], self.rm.NOT_CONNECTED)


    def test_evidence_free_claude_session_start_gets_status_only_and_writes_no_host(
        self,
    ):
        ctx = self.run_ss(
            {
                "session_id": "sess",
                "hook_event_name": "SessionStart",
                "source": "startup",
                "cwd": "/w",
                "transcript_path": "/t",
            },
            {},
        )
        self.assertIn("relay-monitor:", ctx)
        self.assertNotIn("action `start`", ctx)
        self.assertIsNone(self.rm.NoteStore("sess").load()["host"])

    def test_override_falls_back_without_arming(self):  # A6.2
        ctx = self.run_ss(
            self.FRESH_CODEX, {"ADT_HOST": "codex", "ADT_CODEX_FORK": "0"}
        )
        self.assertIn("fallback: pointer (ADT_CODEX_FORK=0)", ctx)
        self.assertNotIn("action `start`", ctx)
        self.assertTrue(self.rm.NoteStore("sess").load()["codex_fork_override"])
        ctx = self.run_ss(
            self.FRESH_CODEX, {"ADT_HOST": "codex", "ADT_CODEX_FORK": "1"}
        )
        self.assertNotIn("action `start`", ctx)
        self.assertNotIn("follow --host codex", ctx)

    def test_shipped_script_never_invokes_codex(self):  # A6.4 (source-level)
        text = SCRIPT.read_text()
        self.assertNotIn('"codex", "features"', text)
        self.assertNotIn("features list", text)
        self.assertNotIn("fork_marker", text)

    def test_ambiguous_host_writes_no_host(self):
        self.run_ss({**self.FRESH_CODEX, "prompt_id": "p"}, {"PLUGIN_ROOT": "/plug"})
        self.assertIsNone(self.rm.NoteStore("sess").load()["host"])


class StatusTests(TmpEnv):

    def _b7_status_probe(self,body):
        setup="""
index.write_text(header+one);(root/'lane'/'r1.md').write_text('relay')
store=m.NoteStore('fifo');store.update(lambda n:n.update(identity_cache=None,seat='b.implementer',root=str(root),binding_source='hook'))
commands=[]
engine=str(root/'.engine');isdir=m.os.path.isdir
def relay(plugin_root,*argv,**kw):
    commands.append(argv[0])
    return ({'kit':'v','fingerprint':'fp'} if argv[0]=='version' else {'daemon':{'identity':{'kit':'v','fp':'fp'}}}),0
m.run_relay=relay
m.read_payload=lambda:{}
def invoke(mode):
    output=io.StringIO()
    with __import__('contextlib').redirect_stdout(output):
        if mode=='status': rc=m.status(args())
        else: rc=m.session_start(args())
    t.assertEqual(rc,0)
    return output.getvalue() if mode=='status' else json.loads(output.getvalue())['hookSpecificOutput']['additionalContext']
"""
        FifoCallersTests._child(self,setup+body)

    def test_identity_engine_check_stall_is_bounded(self):
        for mode in ('status','session'):
            with self.subTest(mode=mode):
                self._b7_status_probe(f"""
def check(path):
    if str(path)==engine: blocked()
    return isdir(path)
m.os.path.isdir=check
start=time.monotonic();output=invoke({mode!r})
t.assertLess(time.monotonic()-start,1.5);t.assertTrue(entered.is_set())
t.assertIn('daemon=-',output);t.assertNotIn('hand-root',output)
t.assertEqual(commands,['version'])
""")

    def test_identity_subprocess_time_does_not_consume_budget(self):
        for mode in ('status','session'):
            with self.subTest(mode=mode):
                self._b7_status_probe(f"""
def slow_relay(plugin_root,*argv,**kw):
    now[0] += 0.55
    return relay(plugin_root,*argv,**kw)
now = [1000.0]
class Clock:
    def monotonic(self): return now[0]
    def sleep(self, seconds): now[0] += seconds
    def __getattr__(self, name): return getattr(time, name)
real_threading = m.threading
class RootThread:
    def __init__(self, *, target, **kwargs): self.target = target
    def start(self): self.target()
class Threading:
    def Thread(self, *args, **kwargs): return RootThread(*args, **kwargs)
    def __getattr__(self, name): return getattr(real_threading, name)
# Engine calls spend 1.10 virtual seconds, exceeding the 1.0 s root pool;
# later status reads retain the remaining overall status time.
m.time, m.threading = Clock(), Threading()
m.run_relay=slow_relay
output=invoke({mode!r})
t.assertIn('not connected',output)
t.assertEqual(commands,['version','status'])
""")

    def setUp(self):
        super().setUp()
        self.store = self.rm.NoteStore("sess")

    def _live_status(self, phase="following", bound=True):
        lock = self.rm.WindowLock("sess-sess", home=self.base / "home")
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        me = self.rm.leader_record()
        if phase == "following" and bound:
            me["doorbell_armed"] = True
        lock.stamp(me["instance"])
        def seed(note):
            note.update(leader=me, phase=phase)
            if bound:
                note.update(seat="a.planner", root=str(self.root), binding_source="hook")
                note["progress"][str(self.root)] = {"file": "lane/r1.md", "position": 1}
        self.store.update(seed)

    def _status(self, identity="ok"):
        with mock.patch.object(self.rm, "check_identity", return_value=(identity, {"kit": "new", "fp": "aa"}, {"kit": "old" if identity == "version-mismatch" else "new", "fp": "bb"})):
            return self.rm.status_line(self.store, None)

    def test_phase_unavailable_still_reads_unavailable(self):
        self._live_status(phase="unavailable")
        self.assertEqual(self.rm.readiness(self.store)[0], "unavailable")

    def test_unbound_live_follower_reports_waiting_and_not_connected(self):
        self._live_status(phase="waiting-for-binding", bound=False)
        lines = self._status().splitlines()
        self.assertTrue(lines[0].startswith("relay-monitor: waiting-for-binding "))
        self.assertIn("binding=none", lines[0])
        self.assertIn(self.rm.NOT_CONNECTED, lines)

    def test_mismatch_on_armed_seat_reads_armed_with_cell_and_remedy(self):
        self._live_status()
        lines = self._status("version-mismatch").splitlines()
        self.assertTrue(lines[0].startswith("relay-monitor: armed "))
        self.assertTrue(lines[0].endswith("identity=mismatch"))
        self.assertTrue(lines[1].startswith("remedy: "))

    def test_mismatch_with_no_follower_reads_not_started_with_cell(self):
        self.store.update(lambda n: n.update(root=str(self.root)))
        line = self._status("version-mismatch").splitlines()[0]
        self.assertTrue(line.startswith("relay-monitor: not-started "))
        self.assertTrue(line.endswith("identity=mismatch"))

    def test_mismatch_cell_on_every_reading(self):
        self.store.update(lambda n: n.update(root=str(self.root)))
        for _ in range(2):
            text = self._status("version-mismatch")
            self.assertTrue(text.splitlines()[0].endswith("identity=mismatch"))
            self.assertTrue(text.splitlines()[1].startswith("remedy: "))

    def test_leader_record_carries_own_install_identity(self):
        with mock.patch.object(self.rm, "run_relay", return_value=({"kit": "2.9.7", "fingerprint": "abc"}, 0)):
            self.assertEqual(self.rm.leader_record()["identity"], {"kit": "2.9.7", "fp": "abc"})

    def test_status_returns_word_for_out_of_range_leader_pid(self):
        lock = self.rm.WindowLock("sess-sess", home=self.base / "home")
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        lock.stamp("oversized")
        self.store.update(lambda n: n.update({
            "leader": {"pid": 2**31, "instance": "oversized"},
        }))
        # fold F2: holding is read from the stamp's process, and no process has this pid
        self.assertTrue(self.rm.status_line(self.store, None).startswith(
            "relay-monitor: not-started "
        ))

    def test_refused_probe_never_reads_dead(self):
        rm = self.rm
        leader = rm.leader_record()
        leader["doorbell_armed"] = True
        leader.pop("start_id", None)  # legacy stamp/leader pair exercises the old time comparison
        lock = rm.WindowLock("sess-sess", home=self.base / "home")
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        lock.stamp(leader["instance"])
        self.store.update(
            lambda note: note.update(
                {
                    "leader": leader,
                    "phase": "following",
                    "root": str(self.root),
                    "progress": {str(self.root): {"file": "x", "position": 1}},
                }
            )
        )
        for error, observed, expected in (
            (errno.EPERM, None, "armed"),
            (errno.EINVAL, None, "armed"),
            (errno.ESRCH, None, "not-started"),  # fold F2: the stamp's process is gone, so nobody holds it
            (errno.EPERM, "different-start", "not-started"),
        ):
            with self.subTest(error=error, observed=observed):
                with (
                    mock.patch.object(
                        rm.os, "kill", side_effect=OSError(error, "probe failed")
                    ),
                    mock.patch.object(rm, "process_start_time", return_value=observed),
                ):
                    self.assertEqual(rm.readiness(self.store)[0], expected)

    def test_readiness_states_tied_to_lock_holder(self):
        rm = self.rm
        self.assertEqual(rm.readiness(self.store)[0], "not-started")
        lock = rm.WindowLock("sess-sess", home=self.base / "home")
        lock.acquire()
        lock.stamp(None, os.getpid(), rm.process_start_time(os.getpid()))  # fold F2: follow's first stamp
        self.assertEqual(
            rm.readiness(self.store)[0], "starting"
        )  # lock taken, no leader record yet
        me = rm.leader_record()
        lock.stamp(me["instance"], me["pid"], me["start_time"])  # fold F2: the stamp follow writes
        self.store.update(
            lambda n: n.update({"leader": me, "phase": "waiting-for-binding"})
        )
        self.assertEqual(rm.readiness(self.store)[0], "waiting-for-binding")
        self.store.update(
            lambda n: (
                n.update({"phase": "following", "seat": "a", "root": str(self.root)}),
                n["progress"].__setitem__(str(self.root), {"file": "x", "position": 1}),
            )
        )
        self.assertEqual(rm.readiness(self.store)[0], "waiting-for-binding")
        me["doorbell_armed"] = True
        self.store.update(lambda n: n.update(leader=me))
        self.assertEqual(rm.readiness(self.store)[0], "armed")
        self.assertEqual(
            rm.readiness(self.store, _between=lambda: self.store.update(
                lambda n: n.update({"leader": {**me, "instance": "someone-else"}})))[0],
            "starting",
        )  # takeover between the stamp read and the record read (fold F2)
        lock.stamp(me["instance"], me["pid"], "1970")
        self.store.update(lambda n: n.update({"leader": {**me, "start_time": "1970"}}))
        self.assertEqual(rm.readiness(self.store)[0], "not-started")  # pid reuse: the stamp's process is gone (F2)
        lock.stamp(me["instance"], me["pid"], me["start_time"])
        self.store.update(
            lambda n: n.update(
                {
                    "leader": me,
                    "binding_degraded": {"reason": "no-receipt", "stamp": "s"},
                }
            )
        )
        self.assertEqual(rm.readiness(self.store)[0], "armed")
        lock.release()
        self.store.update(lambda n: n.update({"binding_degraded": None}))
        self.assertEqual(rm.readiness(self.store)[0], "not-started")  # no doorbell holds the window

    def test_real_stopped_daemon_classification_and_status_remedy(self):
        self.store.update(lambda note: note.update({"root": str(self.root)}))
        direct = subprocess.run(
            [
                sys.executable,
                str(SCRIPT.parents[1] / "relay"),
                "status",
                "--root",
                str(self.root),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(direct.returncode, 1)
        self.assertEqual(direct.stderr.splitlines()[0], "E-DAEMON-DOWN")
        remedy = next(
            line for line in direct.stderr.splitlines() if line.startswith("remedy:")
        )
        # erratum 2: these assert the classifier, so they give the real CLI 10 s instead of the 1.0 s share,
        # and no longer depend on two process starts finishing inside one second on a busy machine
        with self.subTest("classification"):
            self.assertEqual(
                self.rm.check_identity(None, str(self.root), budget=10.0)[0], "daemon-down"
            )
        out = io.StringIO()
        with (
            mock.patch("sys.stdout", out),
            mock.patch.object(self.rm, "IDENTITY_BUDGET", 10.0),
            mock.patch.object(self.rm, "STATUS_BUDGET", 10.0),
        ):
            self.assertEqual(self.rm.status(ns(session="sess")), 0)
        with self.subTest("rendered daemon"):
            self.assertIn("daemon=down", out.getvalue())
        with self.subTest("rendered remedy"):
            self.assertIn(remedy, out.getvalue().splitlines())

    def test_non_json_cli_errors_classify_first_stderr_line(self):
        client = {"kit": "2.9.5", "fingerprint": "aa"}
        for text, expected in (
            ("E-DAEMON-DOWN\ncause: not running", "daemon-down"),
            ("E-WIRE-VERSION\ncause: incompatible", "wire-version"),
            ("E-ROOT-MISSING\nremedy: choose root", "root-missing"),
            ("unrecognized socket diagnostic", "unknown"),
        ):
            with (
                self.subTest(text=text),
                mock.patch.object(
                    self.rm.subprocess,
                    "run",
                    side_effect=[
                        subprocess.CompletedProcess([], 0, json.dumps(client), ""),
                        subprocess.CompletedProcess([], 1, "diagnostic stdout", text),
                    ],
                ),
            ):
                self.assertEqual(
                    self.rm.check_identity(None, str(self.root))[0], expected
                )

    def test_identity_comparison_requires_both_valid_identities(self):
        client = {"kit": "2.9.5", "fingerprint": "aa"}
        daemon = {"daemon": {"identity": {"kit": "2.9.5", "fp": "aa"}}}
        for client_doc, daemon_doc in (
            ({"raw": "invalid version"}, daemon),
            (client, {"daemon": {"identity": {}}}),
            ({}, {}),
            ([], daemon),
            (client, {"daemon": {"identity": "invalid"}}),
        ):
            with self.subTest(client=client_doc, daemon=daemon_doc):
                with mock.patch.object(
                    self.rm,
                    "run_relay",
                    side_effect=[
                        (client_doc, 0),
                        (daemon_doc, 0),
                    ],
                ):
                    self.assertEqual(
                        self.rm.check_identity(None, str(self.root))[0], "unknown"
                    )

    def test_status_line_renders_identity_outcomes(self):
        client = {"kit": "2.9.5", "fingerprint": "aa"}
        hand = self.base / "hand-status"
        hand.mkdir()
        for root, responses, expected in (
            (hand, [(client, 0)], "daemon=hand-root"),
            (self.root, [(client, 0), ({"code": "E-DAEMON-DOWN"}, 1)], "daemon=down"),
            (
                self.root,
                [
                    (client, 0),
                    (
                        {
                            "daemon": {
                                "identity": {
                                    "kit": "2.9.4",
                                    "fp": "bb",
                                }
                            }
                        },
                        0,
                    ),
                ],
                "identity=mismatch",
            ),
        ):
            with self.subTest(expected=expected):
                self.store.update(lambda note: note.update({"root": str(root), "identity_cache": None}))
                with mock.patch.object(
                    self.rm,
                    "run_relay",
                    side_effect=responses,
                ):
                    self.assertIn(expected, self.rm.status_line(self.store, None))

    def test_identity_paths(self):
        rm = self.rm
        engine_root = str(self.root)
        with mock.patch.object(
            rm,
            "run_relay",
            side_effect=[
                ({"kit": "2.9.5", "fingerprint": "aa"}, 0),
                ({"daemon": {"identity": {"kit": "2.9.5", "fp": "aa"}}}, 0),
            ],
        ):
            self.assertEqual(rm.check_identity("/plug", engine_root)[0], "ok")
        with mock.patch.object(
            rm,
            "run_relay",
            side_effect=[
                ({"kit": "2.9.5", "fingerprint": "aa"}, 0),
                ({"daemon": {"identity": {"kit": "2.9.3", "fp": "bb"}}}, 0),
            ],
        ):
            self.assertEqual(
                rm.check_identity("/plug", engine_root)[0], "version-mismatch"
            )
        with mock.patch.object(
            rm,
            "run_relay",
            side_effect=[
                ({"kit": "2.9.5", "fingerprint": "aa"}, 0),
                ({"code": "E-WIRE-VERSION"}, 1),
            ],
        ):
            self.assertEqual(rm.check_identity("/plug", engine_root)[0], "wire-version")
        with mock.patch.object(
            rm,
            "run_relay",
            side_effect=[
                ({"kit": "2.9.5", "fingerprint": "aa"}, 0),
                ({"code": "E-DAEMON-DOWN"}, 1),
            ],
        ):
            self.assertEqual(rm.check_identity("/plug", engine_root)[0], "daemon-down")
        hand = self.base / "hand"
        hand.mkdir()
        with mock.patch.object(
            rm, "run_relay", side_effect=[({"kit": "2.9.5", "fingerprint": "aa"}, 0)]
        ):
            self.assertEqual(rm.check_identity("/plug", str(hand))[0], "hand-root")


class OperatorTests(TmpEnv):
    def rows(self, specs):
        write_index(
            self.index,
            "".join(row(i, frm=frm, to=to, cc=cc) for i, frm, to, cc in specs),
        )

    def test_operator_fires_once_per_new_row_not_for_backlog_and_not_after_restart(
        self,
    ):
        self.rows(
            [
                (1, "a.planner", "operator", "—"),
                (2, "a.planner", "b.implementer", "operator"),
            ]
        )
        fired = []
        with mock.patch.object(
            self.rm, "notify", side_effect=lambda t, x, notifier: fired.append(x)
        ):
            self.assertEqual(
                self.rm.operator_scan([str(self.root)], notifier="osascript"), 0
            )
            self.rows(
                [
                    (1, "a.planner", "operator", "—"),
                    (2, "a.planner", "b.implementer", "operator"),
                    (3, "a.planner", "operator", "—"),
                    (4, "a.planner", "x.planner", "—"),
                ]
            )
            self.assertEqual(
                self.rm.operator_scan([str(self.root)], notifier="osascript"), 1
            )
            self.assertIn("lane/r3.md", fired[0])
        self.rm = load_script()
        with mock.patch.object(
            self.rm, "notify", side_effect=lambda t, x, notifier: fired.append(x)
        ):
            self.assertEqual(
                self.rm.operator_scan([str(self.root)], notifier="osascript"), 0
            )

    def test_notifier_failure_is_recorded_and_does_not_stall(self):
        self.rows([(1, "a.planner", "operator", "—")])
        self.rm.operator_scan([str(self.root)], notifier="none")
        self.rows(
            [(1, "a.planner", "operator", "—"), (2, "a.planner", "operator", "—")]
        )
        with mock.patch.object(self.rm, "notify", side_effect=OSError("no osascript")):
            self.assertEqual(
                self.rm.operator_scan([str(self.root)], notifier="osascript"), 1
            )
        op = self.rm.NoteStore("operator").load()
        self.assertEqual(op["progress"][str(self.root)]["file"], "lane/r2.md")
        self.assertIn("notify-failed", op["reason"])


class CliSmokeTests(TmpEnv):
    def test_help_and_status_run_as_a_script(self):
        p = subprocess.run(
            [sys.executable, str(SCRIPT), "--help"],
            capture_output=True,
            text=True,
            env=dict(os.environ),
        )
        self.assertEqual(p.returncode, 0)
        for mode in (
            "follow",
            "drain",
            "session-start",
            "session-end",
            "status",
            "operator",
        ):
            self.assertIn(mode, p.stdout)
        p = subprocess.run(
            [sys.executable, str(SCRIPT), "status", "--session", "smoke"],
            capture_output=True,
            text=True,
            env=dict(os.environ),
        )
        self.assertEqual(p.returncode, 0)
        self.assertTrue(p.stdout.startswith("relay-monitor: not-started"))
        p = subprocess.run(
            [sys.executable, str(SCRIPT), "drain", "--host", "claude-code"],
            input="{}",
            capture_output=True,
            text=True,
            env=dict(os.environ),
        )
        self.assertEqual(json.loads(p.stdout), {})


class BoundedRootCallTests(TmpEnv):
    """Catch unbounded waits, duplicate workers and budget resets using raw barriers."""

    def _probe(self, body):
        import textwrap
        bootstrap = '''import importlib.util, sys, threading, time, unittest, errno, hashlib, json, pathlib
spec = importlib.util.spec_from_file_location("budget_probe", sys.argv[1])
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)
print("BUDGET_PROBE_IDENTITY " + json.dumps({
    "script": str(pathlib.Path(m.__file__).resolve()),
    "script_sha256": hashlib.sha256(pathlib.Path(m.__file__).read_bytes()).hexdigest(),
    "window": str(pathlib.Path(m.window.__file__).resolve()),
    "window_sha256": hashlib.sha256(pathlib.Path(m.window.__file__).read_bytes()).hexdigest(),
}), flush=True)
t = unittest.TestCase()
release = threading.Event()
entered = threading.Event()
def blocked():
    entered.set()
    release.wait()
    return "late"
def reap():
    release.set()
    for worker in threading.enumerate():
        if worker is not threading.current_thread():
            worker.join(float(sys.argv[2]))
            t.assertFalse(worker.is_alive(), "worker not reaped")
'''
        code = bootstrap + "\ntry:\n" + textwrap.indent(textwrap.dedent(body), "    ") + "\nfinally:\n    reap()\n"
        try:
            result = subprocess.run([sys.executable, "-c", code, str(SCRIPT), str(STARTUP_WAIT_SECONDS)],
                                    capture_output=True, text=True, timeout=60,
                                    env=dict(os.environ))
        except subprocess.TimeoutExpired as exc:
            self.fail(f"blocked past SUPERVISOR_TIMEOUT; stdout={exc.stdout!r}; stderr={exc.stderr!r}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_stalled_call_reports_and_starts_one_worker(self):
        self._probe('''
            start = time.monotonic()
            result = m.bounded_root_call(blocked)
            t.assertEqual(result.kind, "stalled")
            t.assertTrue(entered.is_set())
            t.assertLess(time.monotonic() - start, 1.25)
            count = threading.active_count()
            start = time.monotonic()
            t.assertEqual(m.bounded_root_call(lambda: t.fail("second worker")).kind, "stalled")
            t.assertLess(time.monotonic() - start, .5)  # half the 1.0 s root budget: a call that waits fails, scheduling has margin
            t.assertEqual(threading.active_count(), count)
            reap()
            t.assertEqual(m.bounded_root_call(lambda: 7).value, 7)
        ''')

    def test_late_result_is_discarded(self):
        self._probe('''
            store = m.NoteStore("late-result")
            before = store.load()
            with m.root_budget(.02):
                result = m.bounded_root_call(blocked)
            t.assertEqual(result.kind, "stalled")
            reap()
            t.assertIsNone(result.value)
            t.assertEqual(store.load(), before)
            t.assertEqual(m.bounded_root_call(lambda: "fresh").value, "fresh")
        ''')

    def test_immediate_stall_consumes_no_budget(self):
        self._probe('''
            from types import SimpleNamespace
            original = m.threading
            starts, callbacks = [], []
            def worker_thread(*args, **kwargs):
                starts.append(1)
                return threading.Thread(*args, **kwargs)
            m.threading = SimpleNamespace(Thread=worker_thread, Event=threading.Event)
            try:
                with m.root_budget(.02):
                    t.assertEqual(m.bounded_root_call(blocked).kind, "stalled")
                t.assertTrue(entered.is_set())
                with m.root_budget() as budget:
                    before = budget.remaining()
                    t.assertEqual(m.bounded_root_call(lambda: callbacks.append(1)).kind, "stalled")
                    t.assertEqual(budget.remaining(), before, "immediate_stall_balance")
                    t.assertEqual(starts, [1])
                    t.assertEqual(callbacks, [])
            finally:
                m.threading = original
                reap()
        ''')

    def _accounting_probe(self, scenario):
        self._probe("scenario = " + repr(scenario) + "\n" + '''
from types import SimpleNamespace
clock = SimpleNamespace(now=16.0)
states, workers, timeouts = [], [], []
original_time, original_threading = m.time, m.threading
schedule = [(0.125, False, None)] if scenario == "cap" else [(0.125, True, 0.25)]
if scenario == "shared":
    schedule += [(0.0, False, None), (0.0, False, None)]

class Completion:
    def __init__(self):
        self.pre_wait, self.complete, self.caller_wait = schedule[len(states)]
        self.done = threading.Event()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.callbacks = 0
        states.append(self)

    def is_set(self):
        return self.done.is_set()

    def set(self):
        self.done.set()

    def wait(self, timeout):
        timeouts.append(timeout)
        if self.complete:
            self.release.set()
            finished = self.done.wait(60)
            t.assertTrue(finished, "actual worker did not complete")
            clock.now += self.caller_wait
        else:
            finished = self.done.wait(0)
            t.assertFalse(finished, "incomplete worker escaped its barrier")
            clock.now += timeout
        return finished

class Worker:
    def __init__(self, **kwargs):
        self.state = states[-1]
        self.thread = threading.Thread(**kwargs)
        workers.append(self.thread)

    def start(self):
        self.thread.start()
        t.assertTrue(self.state.entered.wait(60), "worker did not enter callback")
        # Advance before the caller samples started_wait, never the real clock.
        clock.now += self.state.pre_wait

def callback():
    state = states[-1]
    state.callbacks += 1
    state.entered.set()
    if not state.release.wait(60):
        raise AssertionError("callback release timed out")
    return "actual-value"

def release_workers():
    for state in states:
        state.release.set()
    for worker in workers:
        worker.join(float(sys.argv[2]))
        t.assertFalse(worker.is_alive(), "controlled worker not reaped")

m.time = SimpleNamespace(monotonic=lambda: clock.now)
m.threading = SimpleNamespace(Event=Completion, Thread=Worker)
try:
    t.assertIsNone(m.current_budget())
    with m.root_budget(1.0, cap=16.5 if scenario == "cap" else None) as budget:
        t.assertIs(m.current_budget(), budget)
        t.assertEqual(budget.remaining(), 1.0)
        result = m.bounded_root_call(callback)
        if scenario == "cap":
            t.assertEqual(timeouts, [0.375], "absolute_deadline_timeout")
            t.assertEqual(result.kind, "stalled")
            t.assertIsNone(result.value)
            t.assertEqual(budget.remaining(), 0.625)
            t.assertFalse(states[0].is_set())
        else:
            t.assertEqual((result.kind, result.value), ("ok", "actual-value"))
            t.assertEqual(budget.remaining(), 0.75,
                          "shared_scope_balance" if scenario == "shared" else "caller_wait_balance")
            t.assertEqual(timeouts, [0.875], "completed_deadline_timeout")
            t.assertTrue(states[0].is_set())
        t.assertEqual(len(workers), 1)
        t.assertEqual([state.callbacks for state in states], [1])
        if scenario == "shared":
            result = m.bounded_root_call(callback)
            t.assertEqual(timeouts, [0.875, 0.75], "shared_scope_timeout")
            t.assertEqual(result.kind, "stalled")
            t.assertIsNone(result.value)
            t.assertEqual(budget.remaining(), 0.0, "exhausted_scope_balance")
            t.assertFalse(states[1].is_set())
            t.assertEqual(m.bounded_root_call(lambda: t.fail("spent callback")).kind, "stalled")
            t.assertEqual(len(workers), 2, "spent scope started another worker")
            t.assertEqual(timeouts, [0.875, 0.75])
            t.assertEqual([state.callbacks for state in states], [1, 1])
    t.assertIsNone(m.current_budget())
    if scenario == "shared":
        release_workers()
        with m.root_budget(1.0) as fresh:
            t.assertEqual(fresh.remaining(), 1.0)
            result = m.bounded_root_call(callback)
            t.assertEqual(timeouts, [0.875, 0.75, 1.0], "fresh_scope_timeout")
            t.assertEqual(result.kind, "stalled")
            t.assertEqual(fresh.remaining(), 0.0)
            t.assertEqual(len(workers), 3)
            t.assertEqual([state.callbacks for state in states], [1, 1, 1])
        t.assertIsNone(m.current_budget())
finally:
    try:
        release_workers()
    finally:
        m.time, m.threading = original_time, original_threading
''')

    def test_completed_call_debits_only_caller_wait(self):
        self._accounting_probe("completed")

    def test_scoped_remainder_and_fresh_scope_are_distinct(self):
        self._accounting_probe("shared")

    def test_pre_worker_deadline_remains_absolute(self):
        self._accounting_probe("cap")

    def test_spent_budget_returns_stalled_without_a_thread(self):
        self._probe('''
            with m.root_budget(0):
                count = threading.active_count()
                t.assertEqual(m.bounded_root_call(lambda: t.fail("started")).kind, "stalled")
                t.assertEqual(threading.active_count(), count)
        ''')

    def test_cap_bounds_the_deadline(self):
        self._probe('''
            start = time.monotonic()
            with m.root_budget(cap=start + .2):
                t.assertEqual(m.bounded_root_call(blocked).kind, "stalled")
            t.assertLess(time.monotonic() - start, .45)
        ''')

    def test_failed_carries_errno_name(self):
        self._probe('''
            def denied(): raise PermissionError(errno.EACCES, "denied")
            def invalid(): raise ValueError("invalid")
            for fn, detail in [(denied, "EACCES"), (invalid, "ValueError")]:
                result = m.bounded_root_call(fn)
                t.assertEqual((result.kind, result.detail), ("failed", detail))
        ''')

    def test_scoped_budget_is_shared_across_calls(self):
        self._probe('''
            with m.root_budget():
                t.assertEqual(m.bounded_root_call(lambda: threading.Event().wait(.6)).kind, "ok")
                start = time.monotonic()
                t.assertEqual(m.bounded_root_call(blocked).kind, "stalled")
                t.assertLess(time.monotonic() - start, .55)
            reap()
            release.clear()
            start = time.monotonic()
            with m.root_budget():
                t.assertEqual(m.bounded_root_call(blocked).kind, "stalled")
            t.assertGreaterEqual(time.monotonic() - start, .95)
        ''')

    def test_nested_scope_reuses_outer_budget(self):
        self._probe('''
            with m.root_budget() as outer:
                outer.spend(.8)
                with m.root_budget() as inner:
                    t.assertIs(inner, outer)
                    t.assertLessEqual(inner.remaining(), .2)
            for outer_cap, inner_cap in [(1, .1), (.1, 1)]:
                start = time.monotonic()
                release.clear()
                with m.root_budget(cap=start + outer_cap):
                    with m.root_budget(cap=start + inner_cap):
                        t.assertEqual(m.bounded_root_call(blocked).kind, "stalled")
                t.assertLess(time.monotonic() - start, .25)
                reap()
        ''')

    def test_scope_resets_on_normal_and_exceptional_exit(self):
        self._probe('''
            t.assertIsNone(m.current_budget())
            with m.root_budget() as outer:
                for throw in [False, True]:
                    try:
                        with m.use_budget(m.RootBudget(.2)):
                            t.assertIsNot(m.current_budget(), outer)
                            if throw: raise ValueError("scope")
                    except ValueError: pass
                    t.assertIs(m.current_budget(), outer)
            t.assertIsNone(m.current_budget())
            try:
                with m.root_budget(): raise ValueError("outer")
            except ValueError: pass
            t.assertIsNone(m.current_budget())
        ''')

    def test_use_budget_reactivates_a_retained_budget(self):
        self._probe('''
            a, b = m.RootBudget(), m.RootBudget()
            with m.use_budget(a):
                t.assertEqual(m.bounded_root_call(lambda: threading.Event().wait(.3)).kind, "ok")
                remaining = a.remaining()
            with m.use_budget(b):
                t.assertEqual(b.remaining(), 1)
                b.spend(.1)
            with m.use_budget(a):
                t.assertEqual(m.current_budget().remaining(), remaining)
            t.assertAlmostEqual(b.remaining(), .9)
        ''')

    def test_no_scope_gives_one_call_budget(self):
        self._probe('''
            t.assertIsNone(m.current_budget())
            start = time.monotonic()
            t.assertEqual(m.bounded_root_call(blocked).kind, "stalled")
            t.assertLess(time.monotonic() - start, 1.25)
            t.assertIsNone(m.current_budget())
        ''')


class ExitOwnershipTests(TmpEnv):
    """Forced writer order with the real window stamp and note lock."""

    def setUp(self):
        super().setUp()
        self.store = self.rm.NoteStore("ownership")
        self.leader = dict(instance="first", pid=os.getpid(), start_time="first")
        self.args = ns(host="codex", session=self.store.session)

    def successor(self, state):
        note = self.rm.default_note()
        if state == "active":
            note["leader"] = {"instance": "next"}
        elif state == "unresolved":
            self.rm.set_reason(note, "window-identity-unreadable", "unresolved")
        else:
            note["exit"] = dict(instance="next", reason=state, detail="saved")
            note["reason"] = state
        note["updated"] = "successor"
        with self.store.state_lock():
            self.store._write(note)
        self.saved = self.store.path.read_bytes()

    def run_writer(self, reason="terminated", at_exit=None, after_stamp=None):
        rm = self.rm
        stamp = rm.WindowLock.stamp

        def stamped(lock, instance, *args, **kwargs):
            ok = stamp(lock, instance, *args, **kwargs)
            if instance and after_stamp:
                after_stamp(lock)
            return ok

        def serve(*args, **kwargs):
            if at_exit:
                at_exit()
            if reason == "transport-failed":
                raise BrokenPipeError("closed")
            if reason == "follower-error":
                raise RuntimeError("fault")
            return reason, None

        errors = io.StringIO()
        with (
            mock.patch.object(rm, "NoteStore", return_value=self.store),
            mock.patch.object(rm, "leader_record", return_value=self.leader.copy()),
            mock.patch.object(rm, "resolve_binding", return_value=None),
            mock.patch.object(rm, "_STOP_SIGNAL", []),
            mock.patch.object(rm, "_STOP_RELEASE", []),
            mock.patch.object(rm.WindowLock, "stamp", stamped),
            mock.patch.object(rm, "stop_line"),
            mock.patch.object(rm, "FdSink"),
            mock.patch.object(rm, "_serve_api_doorbell", side_effect=serve) as loop,
            contextlib.redirect_stderr(errors),
        ):
            if reason == "follower-error":
                with self.assertRaisesRegex(RuntimeError, "fault"):
                    rm._follow(self.args, self.store.session)
            else:
                code = rm._follow(self.args, self.store.session)
                self.assertEqual(code, int(reason == "transport-failed"))
        return loop.called, errors.getvalue()

    def test_old_writer_cannot_replace_successor_exit(self):
        for reason in ("terminated", "transport-failed", "follower-error"):
            for state in ("active", "version-mismatch", "window-gone"):
                _, errors = self.run_writer(reason, lambda: self.successor(state))
                self.assertEqual(self.store.path.read_bytes(), self.saved, (reason, state))
                self.assertIn(f"relay-monitor: exit not recorded: {reason} "
                              "(this instance is no longer the leader)", errors)

    def test_absent_leader_refuses_exit(self):
        _, errors = self.run_writer(at_exit=lambda: self.successor("unresolved"))
        self.assertEqual(self.store.path.read_bytes(), self.saved)
        self.assertIn("exit not recorded: terminated", errors)

    def test_stopped_writer_never_publishes(self):
        for state in ("active", "version-mismatch", "window-gone"):
            def stopped(lock):
                self.rm._request_stop(signal.SIGTERM, None)
                self.successor(state)

            called, _ = self.run_writer(after_stamp=stopped)
            self.assertFalse(called)
            self.assertEqual(self.store.path.read_bytes(), self.saved)

    def test_foreign_stamp_never_publishes(self):
        def foreign(lock):
            # Forced foreign stamp, with no stop flag.
            self.successor("active")
            self.assertTrue(stamp(lock, "next"))
            self.assertFalse(self.rm._STOP_SIGNAL)

        stamp = self.rm.WindowLock.stamp
        called, _ = self.run_writer(after_stamp=foreign)
        self.assertFalse(called)
        self.assertEqual(self.store.path.read_bytes(), self.saved)

    def test_holder_records_each_exit(self):
        def published():
            self.assertEqual(self.store.load()["leader"]["instance"], "first")

        # Positive control for both publication with our own stamp and the exit writer.
        for reason, detail in (("terminated", None), ("transport-failed", "closed"),
                               ("follower-error", "RuntimeError")):
            called, errors = self.run_writer(reason, published)
            self.assertTrue(called)
            self.assertNotIn("exit not recorded", errors)
            note = self.store.load()
            self.assertIsNone(note["leader"])
            self.assertEqual((note["exit"]["reason"], note["exit"]["detail"],
                              note["exit"].get("instance")), (reason, detail, None))

    def test_busy_exit_leaves_the_note_unchanged(self):
        def busy():
            self.saved = self.store.path.read_bytes()
            self.store.observer = mock.Mock(side_effect=self.rm.LockTimeout())

        for reason in ("terminated", "transport-failed", "follower-error"):
            try:
                _, errors = self.run_writer(reason, at_exit=busy)
            except self.rm.LockTimeout:
                self.fail("exit lock timeout escaped the writer")
            finally:
                self.store.observer = None
            self.assertIn(f"relay-monitor: exit not recorded: {reason}", errors)
            self.assertEqual(self.store.path.read_bytes(), self.saved)


class ExitRecordTests(FollowProcessMixin, TmpEnv):
    """Exit durability, legacy interoperation, and follower-only recovery."""

    def setUp(self):
        super().setUp()
        self.store = self.rm.NoteStore("psess")
        write_index(self.index, "")
        self.store.update(lambda n: n.update(
            seat="b.implementer", root=str(self.root), binding_source="hook",
            progress={str(self.root): {"file": None, "position": 0}}))

    def _status(self):
        with mock.patch.object(self.rm, "check_identity", return_value=("ok", {}, {})):
            return self.rm.status_line(self.store, None)

    def _seed_exit(self, reason="follower-error"):
        # A persisted B7 record is a fixture, not a call to the helper under test.
        record = dict(reason=reason, detail="ValueError", at="20261015-000000", instance="b7")
        self.store.update(lambda n: n.update(exit=record, reason=reason, leader=None, phase="unavailable"))
        return record

    def _legacy_exit(self):
        self.store.update(lambda n: n.update(phase="unavailable", reason="transport-failed", leader=None))

    def _child_error(self, lock_failure=False):
        # Inject at the API turn boundary, after follower leader setup.
        code = f'''
import importlib.util, sys, os, subprocess
from types import SimpleNamespace
spec = importlib.util.spec_from_file_location("relay_monitor", {str(SCRIPT)!r})
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)
holder = None
def fail(*args, **kwargs):
    global holder
    if {lock_failure!r}:
        holder = subprocess.Popen([sys.executable, "-c", "import fcntl,sys; f=open(sys.argv[1],'a'); fcntl.flock(f,fcntl.LOCK_EX); print('ready',flush=True); sys.stdin.read()", str(m.NoteStore('psess').path.parent / 'psess.state')], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        assert holder.stdout.readline() == b'ready\\n'
    raise ValueError("original-loop-error")
m.resolve_binding = lambda *a, **kw: SimpleNamespace(connected=True)
m._serve_api_doorbell = fail
try:
    m.follow(SimpleNamespace(session="psess", host="claude-code", root=None, anchor=None, plugin_root=None))
finally:
    if holder:
        holder.communicate(timeout={STARTUP_WAIT_SECONDS!r})
'''
        return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)

    def test_recorded_exit_is_shown_and_cleared(self):
        gate = self.base / "offer-row"
        p = self.spawn_api_follower(os.getpid(), release_row=gate)
        # Close only after U3. The failed write must belong to the arrival.
        self.wait_note(lambda n: (n.get("u3") or {}).get("state") == "printed")
        p.stdout.close()
        gate.touch()
        p.wait(timeout=60)
        self.assertIn("relay-monitor: unavailable: transport-failed", self._status())
        self.assertEqual(self.store.load()["exit"]["reason"], "transport-failed")
        self.assertIn("Broken pipe", self.store.load()["exit"]["detail"] or "")
        # A successful API arm, even with no rows, clears the old exit.
        q = self.spawn_api_follower(os.getpid())
        self.wait_for_armed(q)
        self.assertIsNone(self.store.load()["exit"])
        q.kill()
        q.wait(timeout=10)
        failed = self._child_error()
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("ValueError: original-loop-error", failed.stderr)
        self.assertEqual(self.store.load()["exit"]["detail"], "ValueError")
        self.assertIn("relay-monitor: unavailable: follower-error", self._status())
        final = self.spawn_api_follower(os.getpid())
        self.wait_for_armed(final)
        self.assertIsNone(self.store.load()["exit"])
        self.assertIsNone(self.store.load().get("reason"))

    def _drain(self):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "drain", "--host", "codex", "--session", "psess"],
            input="{}", text=True, capture_output=True, timeout=60,
            env={**os.environ, **stop_environment(self.root)},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def test_drain_scan_does_not_hide_or_clear_follower_exit(self):
        for unavailable in (False, True):
            with self.subTest(unavailable=unavailable):
                record = self._seed_exit()
                if unavailable:
                    self.index.unlink()
                self._drain()
                self.assertEqual(self.store.load()["exit"], record)
                self.assertIn("relay-monitor: unavailable: follower-error", self._status())

    def test_last_resort_record_failure_keeps_original(self):
        failed = self._child_error(lock_failure=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("follower error: ValueError (not recorded:", failed.stderr)
        self.assertIn("ValueError: original-loop-error", failed.stderr)
        self.assertNotIn("raise LockTimeout", failed.stderr)

    def test_legacy_leader_sequence_follows_contract(self):
        self._seed_exit()
        lock = self.rm.WindowLock("sess-psess", home=self.base / "home")
        self.assertTrue(lock.acquire())
        legacy = self.rm.leader_record()
        lock.stamp(legacy["instance"])
        try:
            self.store.update(lambda n: n.update(leader=legacy, phase="following", reason=None))
            self.assertIn("relay-monitor: waiting-for-binding", self._status())
            self.assertNotIn("follower-error", self._status())
            self._legacy_exit()
        finally:
            lock.release()
        self.assertIn("relay-monitor: unavailable: transport-failed", self._status())

    def test_reason_writer_preserves_later_exit(self):
        for writer in ("operator", "session"):
            with self.subTest(writer=writer):
                self.store = self.rm.NoteStore("operator" if writer == "operator" else "psess")
                write_index(self.index, "")
                self._seed_exit()
                self._legacy_exit()
                if writer == "operator":
                    self.store.update(lambda n: n["progress"].update({str(self.root): dict(file="gone.md", position=9)}))
                    self.rm.operator_scan([str(self.root)], notifier="none")
                else:
                    with mock.patch.object(self.rm, "read_payload", return_value={}), mock.patch.object(self.rm, "decide_host", return_value="host-unknown"), mock.patch.object(self.rm, "check_identity", return_value=("ok", {}, {})), contextlib.redirect_stdout(io.StringIO()):
                        self.rm.session_start(ns(session="psess"))
                self.assertEqual(self.store.load()["exit"], dict(reason="transport-failed", detail=None, at=None, instance=None, inferred=True))
                self.assertIn("relay-monitor: unavailable: transport-failed", self._status())

    def test_stop_does_not_rewrite_previous_follower_exit(self):
        self._seed_exit()
        self._legacy_exit()
        before = self.store.load()
        self.index.unlink()
        self.assertEqual(json.loads(self._drain().stdout), {})
        self.assertEqual(self.store.load(), before)

    def test_legacy_writer_residual_is_pinned(self):
        self._seed_exit()
        self._legacy_exit()
        self.store.update(lambda n: n.update(reason="index-missing"))
        self.assertIn("relay-monitor: unavailable: follower-error", self._status())

    def test_same_reason_exit_keeps_reason(self):
        self._seed_exit("transport-failed")
        self._legacy_exit()
        self.assertIn("relay-monitor: unavailable: transport-failed", self._status())
        self.assertEqual(self.store.load()["exit"]["instance"], "b7")

    def test_uninferred_same_reason_record_is_not_latest_provenance(self):
        self._seed_exit("transport-failed")
        self._legacy_exit()
        self.assertIn("relay-monitor: unavailable: transport-failed", self._status())
        record = self.store.load()["exit"]
        self.assertNotIn("inferred", record)
        self.assertEqual(record["instance"], "b7")
        self.assertNotEqual(record["instance"], "legacy")

    def test_signal_killed_follower_still_not_started(self):
        p = self.spawn_api_follower(os.getpid())
        p.kill()
        p.wait(timeout=10)
        self.assertFalse(self.store.load().get("exit"))
        self.assertIn("relay-monitor: not-started", self._status())

    def test_legacy_note_loads_in_every_mode(self):
        note = self.store.load()
        for key in ("exit", "reason_detail", "observation_seq", "seq"):
            note.pop(key, None)
        self.store.save(note)
        self._status()
        with mock.patch.object(self.rm, "read_payload", return_value={}), mock.patch.object(self.rm, "check_identity", return_value=("ok", {}, {})), contextlib.redirect_stdout(io.StringIO()):
            self.rm.session_start(ns(session="psess", host="claude-code"))
        self._drain()
        self.spawn_api_follower(os.getpid())
        self.wait_note(lambda n: (n.get("leader") or {}).get("doorbell_armed"))
        self.assertEqual(self.rm.readiness(self.store)[0], "armed")


class FifoCallersTests(FollowProcessMixin, TmpEnv):
    def _child(self, body):
        import textwrap
        code = f'''
import importlib.util,sys,os,io,json,time,threading,socket,stat
from pathlib import Path
from unittest import TestCase,mock
from types import SimpleNamespace
spec=importlib.util.spec_from_file_location('relay_monitor',{str(SCRIPT)!r})
m=importlib.util.module_from_spec(spec);sys.modules[spec.name]=m;spec.loader.exec_module(m)
t=TestCase();root=Path({str(self.root)!r});index=root/'INDEX.md'
header={HEADER!r};one={row(1, to='b.implementer, operator')!r};two={row(2, to='b.implementer, operator')!r}
release=threading.Event();entered=threading.Event()
def args(**kw):
    values=dict(session='fifo',after=None,token=None,limit=50,host='codex',plugin_root=None,root=None,anchor=None,manual=False,deadline=5.0)
    values.update(kw);return SimpleNamespace(**values)
def blocked():
    entered.set();release.wait();return None
raw_open=os.open;raw_read=os.read;raw_io_open=io.open;fds=set()
def track_open(path,*a,**k):
    fd=raw_open(path,*a,**k)
    if str(path)==str(index): fds.add(fd)
    return fd
def stalled_read(fd,*a,**k):
    if fd in fds: blocked()
    return raw_read(fd,*a,**k)
def stalled_io(path,*a,**k):
    if str(path)==str(index): blocked()
    return raw_io_open(path,*a,**k)
try:
{textwrap.indent(textwrap.dedent(body), '    ')}
finally:
    release.set()
    for worker in threading.enumerate():
        if worker is not threading.current_thread(): worker.join(60)
'''
        try:
            p = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired as exc:
            self.fail(f'blocked past SUPERVISOR_TIMEOUT: {exc.stdout!r} {exc.stderr!r}')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_each_unreadable_form_is_a_snapshot_error(self):
        for form, detail in [('rename', 'EACCES'), ('inplace', 'EACCES'), ('directory', 'not-regular-file'), ('fifo', 'not-regular-file'), ('socket', 'ENXIO'), ('utf8', 'not-utf-8'), ('root', 'EACCES'), ('large', 'too-large')]:
            with self.subTest(form=form):
                if self.index.is_dir() and not self.index.is_symlink(): self.index.rmdir()
                else: self.index.unlink(missing_ok=True)
                self._child(f'''
form={form!r};sock=None;expected_detail={detail!r}
index.write_text(header+one)
try:
    if form=='rename':
        replacement=root/'replacement';replacement.write_text(header);replacement.chmod(0);replacement.replace(index)
    elif form=='inplace': index.chmod(0)
    elif form=='directory': index.unlink();index.mkdir()
    elif form=='fifo': index.unlink();os.mkfifo(index)
    elif form=='socket':
        index.unlink();sock=socket.socket(socket.AF_UNIX);os.chdir(root);sock.bind('INDEX.md')
        # Socket-open errno differs by host; obtain the kernel's independent oracle.
        try:
            fd=raw_open(index,os.O_RDONLY|os.O_NONBLOCK|os.O_CLOEXEC)
        except OSError as exc: expected_detail=__import__('errno').errorcode[exc.errno]
        else: os.close(fd);expected_detail='not-regular-file'
    elif form=='utf8': index.write_bytes(b'\\xff')
    elif form=='root': root.chmod(0)
    elif form=='large': index.write_bytes(b'x'*(16*1024*1024+1))
    start=time.monotonic();snap=m.read_index(index)
    t.assertLess(time.monotonic()-start,1.0)
    t.assertEqual(snap.error,'index-unreadable');t.assertEqual(snap.detail,expected_detail)
finally:
    root.chmod(0o700)
    if form in ('rename','inplace'): index.chmod(0o600)
    if sock: sock.close()
    if form=='directory': index.rmdir()
    else: index.unlink(missing_ok=True)
''')

    def test_symlink_to_fifo_or_directory_is_refused(self):
        for form in ('fifo', 'directory', 'regular'):
            with self.subTest(form=form):
                if self.index.is_dir() and not self.index.is_symlink(): self.index.rmdir()
                else: self.index.unlink(missing_ok=True)
                self._child(f'''
index.unlink(missing_ok=True);target=root/'target-{form}'
if {form!r}=='fifo': os.mkfifo(target)
elif {form!r}=='directory': target.mkdir()
else: target.write_text(header+one)
index.symlink_to(target)
start=time.monotonic();snap=m.read_index(index)
t.assertLess(time.monotonic()-start,.5)  # half the 1.0 s root budget: a call that waits fails, scheduling has margin
if {form!r}=='regular': t.assertIsNone(snap.error);t.assertEqual(len(snap.rows),1)
else: t.assertEqual((snap.error,snap.detail),('index-unreadable','not-regular-file'))
index.unlink()
''')

    def test_growth_past_cap_reports_too_large(self):
        self._child('''
index.write_bytes(b'x'*(m.INDEX_MAX_BYTES+2));actual_fstat=os.fstat;requests=[]
def fstat(fd):
    original=actual_fstat(fd)
    return SimpleNamespace(st_mode=original.st_mode,st_size=m.INDEX_MAX_BYTES)
def read(fd,n):
    requests.append(n);return raw_read(fd,n)
with mock.patch.object(m.os,'fstat',fstat),mock.patch.object(m.os,'read',read):
    snap=m.read_index(index)
t.assertEqual((snap.error,snap.detail),('index-unreadable','too-large'))
t.assertTrue(requests);t.assertLessEqual(sum(requests),m.INDEX_MAX_BYTES+1)
''')

    def test_stalled_read_is_root_stalled(self):
        self._child('''
index.write_text(header+one)
with mock.patch.object(m.os,'open',track_open),mock.patch.object(m.os,'read',stalled_read),mock.patch.object(m.io if hasattr(m,'io') else io,'open',stalled_io):
    start=time.monotonic();snap=m.read_index(index)
    t.assertTrue(entered.is_set());t.assertLess(time.monotonic()-start,1.25)
    t.assertEqual((snap.error,snap.detail),('root-stalled','stalled'))
''')


    def test_fifo_index_never_blocks_any_caller(self):
        # Each short-lived command gets an independent external supervisor.
        for mode in ('status', 'session-start', 'session-end', 'drain'):
            with self.subTest(mode=mode):
                self.index.unlink(missing_ok=True)
                os.mkfifo(self.index)
                self._child(f'''
store=m.NoteStore('fifo');store.update(lambda n:n.update(identity_cache=None,seat='b.implementer',root=str(root),binding_source='hook',progress={{str(root):dict(file=None,position=0)}}))
(root/'lane'/'r1.md').write_text('relay')
m.run_relay=lambda *a,**k:({{}},0)
mode={mode!r};start=time.monotonic()
if mode=='status': m.status_line(store,None)
elif mode=='session-start':
    m.read_payload=lambda:{{}};m.session_start(args())
elif mode=='session-end':
    m.read_payload=lambda:{{'session_id':'fifo'}};m.session_end(args(host='codex'))
else:
    m.read_payload=lambda:{{}}
    with mock.patch.dict(os.environ, dict(ADT_SEAT='b.implementer', ADT_RELAY_ROOT=str(root))):
        m.drain(args())
t.assertLess(time.monotonic()-start,1.25)
''')
                self.index.unlink()
        self.index.unlink(missing_ok=True)
        os.mkfifo(self.index)
        follower = self.spawn_api_follower(os.getpid())
        self.assertIsNone(follower.poll())

    def test_operator_treats_new_tokens_as_unavailable(self):
        for token in ("index-unreadable", "root-stalled"):
            with self.subTest(token=token):
                self._child(f'''
other=root.parent/'other';other.mkdir(exist_ok=True);other_index=other/'INDEX.md'
index.write_text(header+one+two);other_index.write_text(header+one+two)
roots=[str(root),str(other)];op=m.NoteStore('operator')
op.update(lambda n:n.update(progress={{r:dict(file='lane/r1.md',position=1) for r in roots}}))
original=m.read_index;notifications=[]
m.notify=lambda *a,**k:notifications.append(a)
m.read_index=lambda path: m.IndexSnapshot(error={token!r}) if path==index else original(path)
t.assertEqual(m.operator_scan(roots,notifier='none'),1)
t.assertEqual(len(notifications),1)
t.assertEqual(op.load()['progress'][str(root)]['file'],'lane/r1.md')
t.assertEqual(op.load()['progress'][str(other)]['file'],'lane/r2.md')
''')

    def test_operator_releases_a_stalled_read_before_next_scan(self):
        self._child('''
other=root.parent/'other';other.mkdir(exist_ok=True);other_index=other/'INDEX.md'
index.write_text(header+one+two);other_index.write_text(header+one+two)
roots=[str(root),str(other)];op=m.NoteStore('operator')
op.update(lambda n:n.update(progress={r:dict(file='lane/r1.md',position=1) for r in roots}))
notifications=[];thread_counts=[]
original=m.read_index
m.notify=lambda *a,**k:notifications.append(a)
def read(path):
    thread_counts.append(threading.active_count())
    return original(path)
m.read_index=read;before=op.path.read_bytes()
with mock.patch.object(m.os,'open',track_open),mock.patch.object(m.os,'read',stalled_read),mock.patch.object(io,'open',stalled_io):
    start=time.monotonic()
    t.assertEqual(m.operator_scan(roots,notifier='none'),0)
    t.assertEqual(notifications,[]);t.assertEqual(op.path.read_bytes(),before)
    t.assertLess(time.monotonic()-start,1.3);t.assertTrue(entered.is_set())
    t.assertLessEqual(max(thread_counts),thread_counts[0]+1)
    release.set()
    t.assertTrue(m._root_pending[0].wait(60))
t.assertEqual(m.operator_scan(roots,notifier='none'),2)
t.assertEqual(len(notifications),2)
''')


class PanelFoldTests(TmpEnv):
    """Regression witnesses for the PR #33 panel's six bounded folds."""

    def test_operator_budget_is_per_root(self):
        # Sharing A's budget with B loses B's notification or shortens its wait.
        for stalled in (False, True):
            with self.subTest(stalled=stalled):
                FifoCallersTests._child(self, f'''
stalled={stalled!r}
other=root/'other';other.mkdir(exist_ok=True)
index.write_text(header+one);(other/'INDEX.md').write_text(header+two)
store=m.NoteStore('operator')
store.update(lambda n:n.update(progress={{str(root):dict(file=None,position=0),str(other):dict(file=None,position=0)}}))
original=m.os.read;raw=m.os.open;paths={{}};timers=[];seen=[];notified=[];measure=[]
def opened(path,*a,**k):
    fd=raw(path,*a,**k)
    if str(path) in (str(index),str(other/'INDEX.md')): paths[fd]=str(path)
    return fd
def delayed(fd,*a,**k):
    path=paths.pop(fd,None)
    if path:
        seen.append(path)
        if path==str(other/'INDEX.md') and stalled: release.wait()
        else:
            gate=threading.Event();timer=threading.Timer(0.6 if path==str(index) else 0.5,gate.set)
            timers.append(timer);timer.start();gate.wait()
    return original(fd,*a,**k)
read_index=m.read_index
def measured(path):
    start=time.monotonic();snap=read_index(path)
    measure.append((str(path),time.monotonic()-start,snap.error));return snap
try:
    with mock.patch.object(m.os,'open',opened),mock.patch.object(m.os,'read',delayed),mock.patch.object(m,'read_index',measured),mock.patch.object(m,'notify',side_effect=lambda title,text,notifier:notified.append(text)):
        m.operator_scan([str(root),str(other)],notifier='none')
    t.assertEqual(seen,[str(index),str(other/'INDEX.md')])
    if stalled:
        t.assertEqual(len(notified),1)
        t.assertEqual(measure[1][2],'root-stalled')
        t.assertGreaterEqual(measure[1][1],0.85)
        t.assertLess(measure[1][1],1.5)
        t.assertEqual(store.load()['progress'][str(other)],dict(file=None,position=0))
    else:
        t.assertEqual(len(notified),2)
        t.assertIn('lane/r1.md',notified[0]);t.assertIn('lane/r2.md',notified[1])
finally:
    release.set()
    for timer in timers: timer.join(60)
''')

    def test_failed_thread_start_leaves_no_outstanding_mark(self):
        FifoCallersTests._child(self, '''
with mock.patch.object(m.threading.Thread,'start',side_effect=RuntimeError('cannot start')):
    with t.assertRaisesRegex(RuntimeError,'cannot start'): m.bounded_root_call(lambda: 'unused')
result=m.bounded_root_call(lambda: 'next call')
t.assertEqual(result.kind,'ok');t.assertEqual(result.value,'next call')
''')


class NewlineCompatibilityTests(TmpEnv):
    """Keep the text-mode reader's measured newline semantics after bounding IO."""

    def test_index_line_endings_match_base(self):
        # Literal answers measured at b8d87eb, independent of the new decoder.
        complete = HEADER + row(1)
        cases = [
            ('LF', complete, None, ['lane/r1.md'], False),
            ('CRLF', complete.replace('\n', '\r\n'), None, ['lane/r1.md'], False),
            ('CR', complete.replace('\n', '\r'), None, ['lane/r1.md'], False),
            ('LF-header-CRLF-row', HEADER + row(1).replace('\n', '\r\n'), None, ['lane/r1.md'], False),
            ('CRLF-header-LF-row', HEADER.replace('\n', '\r\n') + row(1), None, ['lane/r1.md'], False),
            ('partial-tail-LF', complete + row(2).rstrip('\n'), None, ['lane/r1.md'], True),
            ('partial-tail-lone-CR', complete + row(2).rstrip('\n') + '\r', None, ['lane/r1.md', 'lane/r2.md'], False),
            ('partial-tail-CRLF', (complete + row(2).rstrip('\n')).replace('\n', '\r\n'), None, ['lane/r1.md'], True),
            ('CR-inside-cell', HEADER + row(1, file='lane/r\r1.md'), 'index-malformed-row:1', [], False),
        ]
        for name, text, error, files, partial in cases:
            with self.subTest(case=name):
                self.index.write_bytes(text.encode('utf-8'))
                snap = self.rm.read_index(self.index)
                self.assertEqual((snap.error, [r.cells['file'] for r in snap.rows], snap.partial_tail),
                                 (error, files, partial))
        # Normalizing first would shrink this below the cap and lose the refusal.
        for name, raw, detail in [
            ('raw-cap', b'\r\n' * (self.rm.INDEX_MAX_BYTES // 2) + b'\r', 'too-large'),
            ('strict-utf8', complete.replace('\n', '\r\n').encode() + b'\xff\r\n', 'not-utf-8'),
        ]:
            with self.subTest(control=name):
                self.index.write_bytes(raw)
                snap = self.rm.read_index(self.index)
                self.assertEqual((snap.error, snap.detail), ('index-unreadable', detail))


class DropTests(TmpEnv):
    def setUp(self):
        super().setUp()
        import pending_ends
        import window_record
        self.pending_ends, self.records = pending_ends, window_record
        self.home = pathlib.Path.home()
        self.claude = self.rm.window.Window("claude-code", "cc-test-window", 1, None, None, "test")
        self.key = self.home / "keys" / "the seat.key"
        self.key.parent.mkdir(parents=True)
        self.key.write_text("adt-seat-key-v1 12345678-abcd-1234-abcd-123456789abc " + "a" * 43 + "\n")
        self.key.chmod(0o600)
        self.calls = []
        self.refuse = False
        self.hang = False

        class Refused(Exception):
            pass

        class Unavailable(Exception):
            pass

        self.unavailable = Unavailable
        fixture = self

        class Client:
            @classmethod
            def open(cls, ready, *, deadline):
                fixture.trace("open", {"path": ready}, deadline)
                if fixture.refuse:
                    raise Unavailable()
                return cls()

            def call(self, operation, payload, *, deadline):
                fixture.trace(operation, payload, deadline)
                if operation == "session.end" and fixture.hang:
                    threading.Event().wait(max(0, deadline - time.monotonic()))
                    raise Unavailable()
                return {"doorbell_at": "1"} if operation == "session.doorbell-state" else {"session_id": payload["session_id"]}

            def close(self):
                pass

        self.api = types.SimpleNamespace(
            ApiClient=Client, LocalRefusal=Refused, EndpointUnavailable=Unavailable,
            ApiErrorValue=type("ApiErrorValue", (), {}),
            _registry_and_digest=self.rm._session_api()._registry_and_digest,
            read_ready_file=lambda ready: ready,
            read_ready_record=lambda ready: (ready, "1" * 64),
            read_key_file=lambda _: types.SimpleNamespace(key_id="fake-id", key_secret="test-only"),
        )
        self.enterContext(mock.patch.object(self.rm, "_session_api", return_value=self.api, create=True))
        self.enterContext(mock.patch.object(self.rm, "follow_window", return_value=self.claude))
        self.enterContext(mock.patch.object(self.rm, "status_line", return_value="relay-monitor: test"))

    def pending(self):
        return self.pending_ends._scan(home=self.home)[0]

    def trace(self, op, args, deadline):
        records = self.pending()
        self.assertEqual(len(records), 1, "must persist exactly one end before any transport")
        self.assertFalse(self.record_read().connected, "disconnect must precede any transport")
        self.assertGreater(deadline, time.monotonic())
        self.calls.append((op, args.copy(), deadline, records[0]))

    def record(self, host="claude-code", connected=True):
        self.window_key = self.claude.key if host == "claude-code" else "cx-codex-thread"
        record = self.records.WindowRecord(
            self.window_key, host, "old-conversation" if host == "claude-code" else "codex-thread",
            "seat-id", "lane.implementer", "project-id", str(self.key),
            "internal-session", 4, str(self.home / "ready.json"), connected, 300)
        self.records.write(record, home=self.home)
        return record

    def record_read(self):
        return self.records.read(self.window_key, home=self.home)

    def hook(self, mode, host, session, source=None):
        args = types.SimpleNamespace(host=host, session=session, plugin_root="/plug")
        payload = {"session_id": session}
        if source is not None:
            payload["source" if mode == "session_start" else "reason"] = source
        out = io.StringIO()
        with mock.patch.object(self.rm, "read_payload", return_value=payload), contextlib.redirect_stdout(out):
            self.assertEqual(getattr(self.rm, mode)(args), 0)
        return out.getvalue()

    def start(self, source, host="claude-code", session="new-conversation"):
        output = self.hook("session_start", host, session, source)
        return json.loads(output)["hookSpecificOutput"]["additionalContext"]

    def assert_end(self, record, *, dropped=False):
        expected = ["open", "session.resume", "session.end"]
        if dropped:
            expected.insert(2, "session.doorbell-state")
        self.assertEqual([row[0] for row in self.calls], expected)
        opened, resume, *reports, end = self.calls
        if dropped:
            state = reports[0][1]
            self.assertEqual(set(state), {"state", "reason", "instance_id"})
            self.assertEqual((state["state"], state["reason"]), ("off", "new-conversation"))
            self.assertTrue(state["instance_id"])
        self.assertEqual(opened[1]["path"], record.ready_path)
        self.assertEqual(resume[1], dict(key_id="fake-id", key_secret="test-only", session_id=record.session_id))
        self.assertEqual(end[1], dict(resume[1], operation_key=opened[3].operation_key))
        self.assertTrue(opened[3].operation_key)
        self.assertEqual(opened[3].host_session_id, record.host_session_id)
        self.assertEqual(opened[3].generation, record.generation)
        self.assertEqual(self.pending(), [])
        self.assertFalse(self.record_read().connected)
        self.assertEqual(self.record_read().key_path, record.key_path)

    def assert_no_carried_record(self):
        self.assertEqual(list((self.home / ".adt/sessions").glob("*.json")), [])

    def test_drop_clear_and_branch_end_without_record(self):
        for source in ("clear", "fork"):
            with self.subTest(source=source):
                self.calls.clear()
                record = self.record()
                self.assertIn("not connected — ask for your seat name and key", self.start(source))
                self.assert_end(record, dropped=True)
                self.assert_no_carried_record()

    def test_drop_resume_ends_without_carry(self):
        record = self.record()
        self.start("resume")
        self.assert_end(record, dropped=True)
        self.assert_no_carried_record()

    def _entrypoint_window_fixture(self):
        from .window_follow_fixture import fixed_window

        own_pid = os.getpid()
        own = fixed_window(self.rm.window, own_pid)
        sessions = self.home / ".claude" / "sessions"
        sessions.mkdir(parents=True, exist_ok=True)
        (sessions / f"{own_pid}.json").write_text(
            json.dumps({"pid": own_pid, "procStart": host_proc_start(own_pid)}),
        )
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        self.addCleanup(other.wait, timeout=5)
        self.addCleanup(other.kill)
        decoy = fixed_window(self.rm.window, other.pid)
        record = self.records.WindowRecord(
            decoy.key, "claude-code", "other-conversation",
            "seat-id", "lane.implementer", "project-id", str(self.home / "no-key"),
            "synthetic-session", 4, str(self.home / "no-endpoint"), True, 300,
        )
        self.records.write(record, home=self.home)
        env = dict(os.environ, ADT_WINDOW_PID=str(other.pid), ADT_WINDOW_START=decoy.proc_start_utc)
        return own.key, other, record, env

    def test_shipped_entrypoint_ignores_obsolete_window_inputs_before_session_start_close(self):
        from dataclasses import replace

        key, _, record, env = self._entrypoint_window_fixture()
        own = replace(record, window_key=key, host_session_id="old-conversation", session_id="old-session")
        self.records.write(own, home=self.home)
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "session-start", "--host", "claude-code", "--session", "psess"],
            input=json.dumps({"source": "clear", "session_id": "psess"}), text=True,
            capture_output=True, env=env, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records.read(key, home=self.home), replace(own, connected=False),
                         "SessionStart must end the old session under its own key")
        self.assertEqual(self.records.read(record.window_key, home=self.home), record)
        pending = self.pending()
        self.assertEqual([(item.host_session_id, item.session_id) for item in pending],
                         [(own.host_session_id, own.session_id)])

    def test_shipped_entrypoint_ignores_obsolete_window_inputs_before_window_gone_close(self):
        key, other, record, env = self._entrypoint_window_fixture()
        proc = subprocess.Popen(follow_argv(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        self.addCleanup(lambda: (proc.kill(), proc.wait(timeout=10.0), proc.stdout.close(), proc.stderr.close()))
        store = self.rm.NoteStore("psess")
        deadline = time.monotonic() + STARTUP_WAIT_SECONDS
        while not store.load().get("leader") and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        sampled = store.load()
        self.assertIsNotNone(sampled.get("leader"), sampled)
        other.kill()
        other.wait(timeout=10.0)
        try:
            proc.wait(timeout=0.6)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=10.0)
        self.assertEqual(self.records.read(record.window_key, home=self.home), record)
        self.assertEqual(self.pending(), [])
        self.assertEqual(sampled.get("window"), key)

    def test_claude_start_does_not_end_the_hooks_current_session(self):
        for source in ("clear", "fork", "resume"):
            with self.subTest(source=source):
                self.calls.clear()
                record = self.record()
                self.start(source, session=record.host_session_id)
                self.assertEqual(self.record_read(), record)
                self.assertEqual(self.calls, [])
                self.assertEqual(self.pending(), [])

    def test_claude_start_without_a_resolved_window_leaves_record_untouched(self):
        unresolved = getattr(self.rm.window, "Unresolved", lambda reason: None)("identity-unreadable")
        for found in (None, unresolved):
            with self.subTest(found=found):
                record = self.record()
                with mock.patch.object(self.rm, "follow_window", return_value=found):
                    self.start("clear")
                self.assertEqual(self.record_read(), record)
                self.assertEqual(self.calls, [])
                self.assertEqual(self.pending(), [])

    def test_drop_uses_the_registry_cause_kind(self):
        with mock.patch.object(sys, "path", [str(HERE.parent.parent), *sys.path]):
            from relay_engine.api_client import ApiErrorValue, _registry_and_digest
            from relay_engine.api_protocol import api_error

        registry, _ = _registry_and_digest()
        for operation, kind, state in (
            ("session.resume", "session_not_current", "deleted"),
            ("session.end", "session_not_current", "deleted"),
            ("session.resume", "key_rejected", "credential-failed"),
            ("session.end", "key_replaced", "credential-failed"),
            ("session.resume", "seat_stood_down", "deleted"),
            ("session.end", "seat_stood_down", "deleted"),
            ("session.end", "runtime_not_ready", "kept"),
            ("session.resume", None, "kept"),
        ):
            with self.subTest(operation=operation, kind=kind):
                self.calls.clear()
                record = self.record()
                if kind is None:
                    result = ApiErrorValue("E_API_AUTH", "auth", {"reason": "session_not_current"}, "")
                else:
                    wire = api_error(registry, kind)
                    result = ApiErrorValue(wire["code"], wire["class"], wire["cause"], wire["remedy"])
                call = self.api.ApiClient.call

                def refuse(client, op, payload, *, deadline):
                    answer = call(client, op, payload, deadline=deadline)
                    return result if op == operation else answer

                with (mock.patch.object(self.api, "ApiErrorValue", ApiErrorValue),
                      mock.patch.object(self.api.ApiClient, "call", refuse)):
                    self.start("clear")
                self.assertFalse(self.record_read().connected)
                self.assertEqual(self.calls[-1][0], operation)
                stamped = self.calls[-1][3]
                expected = [] if state == "deleted" else [dataclasses.replace(
                    stamped, credential_failed=(state == "credential-failed"),
                    next_eligible_ms=stamped.last_attempt_ms + 3600000
                    if state == "credential-failed" else 0)]
                remaining = self.pending()
                # Isolate the next case even if the current state is wrong.
                for pending in remaining:
                    self.assertTrue(self.pending_ends.replace_if(pending, None, home=self.home))
                self.assertEqual(stamped.session_id, record.session_id)
                self.assertEqual(remaining, expected)

    def test_drop_with_engine_down_ends_later(self):
        record = self.record()
        self.refuse = True
        self.start("clear")
        self.assertEqual([c[0] for c in self.calls], ["open"])
        pending, = self.pending()
        self.assertEqual((pending.session_id, pending.ready_path), (record.session_id, record.ready_path))
        self.assertFalse(self.record_read().connected)
        self.refuse = False
        attempts = []
        class Retry:
            def call(self, operation, args, *, deadline):
                attempts.append((operation, args.copy()))
                return {"session_id": args["session_id"]}
            def close(self):
                pass

        # Later service availability is consumed by Task 3's sender; do not run the hook again.
        with mock.patch.object(sys, "path", [str(HERE.parent.parent), *sys.path]):
            report = self.pending_ends.drain_share(open_record=lambda *, deadline: Retry(), ready_path=pending.ready_path,
                                                    home=self.home, share_s=2, clock=time)
        self.assertEqual(report.deleted, 1)
        self.assertEqual([a[0] for a in attempts], ["session.resume", "session.end"])
        self.assertEqual(attempts[1][1]["operation_key"], pending.operation_key)
        self.assertEqual(self.pending(), [])

    def follower_exit(self, session="old-conversation"):
        args = types.SimpleNamespace(host="claude-code", session=session, plugin_root=None)
        lines = []
        watch = mock.Mock()
        watch.gone.return_value = True
        with (mock.patch.object(self.rm.window, "ExitWatch", return_value=watch),
              mock.patch.object(self.rm, "FdSink"),
              mock.patch("sys.stdout", mock.Mock()),
              mock.patch.object(self.rm, "stop_line",
                                side_effect=lambda fd, why, *, end_partial: lines.append(why)) as stop):
            self.assertEqual(self.rm.follow(args), 0)
        self.assertEqual(lines, ["window gone"])
        self.assertFalse(stop.call_args.kwargs["end_partial"])
        watch.close.assert_called_once()

    def test_window_gone_ends_session(self):
        record = self.record()
        self.follower_exit()
        self.assert_end(record)
        record = self.record("codex")
        self.calls.clear()
        self.assertEqual(self.hook("session_end", "codex", "codex-thread"), "")
        self.assert_end(record)

    def test_window_gone_ends_same_windows_reconnected_session(self):
        record = self.record()
        self.assertNotEqual(record.host_session_id, "before-reconnect")
        self.follower_exit(session="before-reconnect")
        self.assert_end(record)

    def test_codex_resume_after_sessionend_names_connect(self):
        record = self.record("codex")
        connected_line = self.start("resume", "codex", "codex-thread")
        self.assertNotIn("adt connect --key", connected_line)
        self.hook("session_end", "codex", "codex-thread")
        self.assert_end(record)
        resumed = self.start("resume", "codex", "codex-thread")
        self.assertIn("adt connect --key " + shlex.quote(record.key_path), resumed)
        self.assertIn("If `monitor` is absent from your advertised tool surface, run `adt connect` "
                      "with `--without-monitor-tool`.", resumed)
        self.assertNotIn("follow --host codex", resumed)

    def test_claude_sessionend_clear_keeps_doorbell(self):
        record = self.record()
        with mock.patch.object(self.rm, "stop_line") as stop:
            for reason in ("clear", "resume", "prompt_input_exit"):
                self.assertEqual(self.hook("session_end", "claude-code", "old-conversation", reason), "")
        stop.assert_not_called()
        self.assertEqual((self.calls, self.pending(), self.record_read()), ([], [], record))

    def test_drop_within_sessionstart_budget(self):
        self.record()
        self.hang = True
        start = time.monotonic()
        self.start("clear")
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 1.3)
        self.assertEqual([c[0] for c in self.calls], ["open", "session.resume", "session.doorbell-state", "session.end"])
        self.assertEqual(len(self.pending()), 1)
        self.assertFalse(self.record_read().connected)

    def test_drop_bounded_while_write_blocked(self):
        record = self.record()
        r, w = os.pipe()
        try:
            os.set_blocking(w, False)
            while True:
                try:
                    os.write(w, b"x" * 4096)
                except BlockingIOError:
                    break
            leader = self.rm.WindowLock(record.window_key, home=self.base / "home")
            self.assertTrue(leader.acquire())
            try:
                start = time.monotonic()
                self.start("clear")
                self.assertLess(time.monotonic() - start, 1.3)
                self.assert_end(record, dropped=True)
            finally:
                leader.release()
        finally:
            os.close(r)
            os.close(w)

    def test_drop_without_connected_record_does_nothing(self):
        for connected in (None, False):
            for mode in ("start", "follower", "codex"):
                with self.subTest(connected=connected, mode=mode):
                    windows = self.home / ".adt/windows"
                    windows.mkdir(parents=True, exist_ok=True)
                    for path in windows.glob("*.json"):
                        path.unlink()
                    if connected is not None:
                        self.record("codex" if mode == "codex" else "claude-code", connected)
                    before = {p.name: p.read_bytes() for p in windows.glob("*.json")}
                    if mode == "start":
                        self.start("clear")
                    elif mode == "follower":
                        self.follower_exit()
                    else:
                        self.hook("session_end", "codex", "codex-thread")
                    self.assertEqual((self.calls, self.pending()), ([], []))
                    self.assertEqual({p.name: p.read_bytes() for p in windows.glob("*.json")}, before)
                    self.assert_no_carried_record()

    def test_session_end_hook_declared(self):
        expected = 'relay-monitor.py" session-end --host auto'
        for tier in ("adt-pair", "adt-orchestrator", "adt-master"):
            hooks = json.loads((REPO / f"plugins/{tier}/hooks/hooks.json").read_text())["hooks"]
            self.assertTrue(any(expected in h["command"] for item in hooks.get("SessionEnd", [])
                                for h in item["hooks"]), tier)


def _index_calls_reachable_from(source, *entrypoints):
    """Find legacy INDEX reads reached by a monitor entry point."""
    tree = ast.parse(source)
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    pending, seen, hits = list(entrypoints), set(), set()
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        for node in ast.walk(functions[name]):
            if not isinstance(node, ast.Call):
                continue
            call = node.func
            callee = (call.id if isinstance(call, ast.Name) else
                      call.attr if isinstance(call, ast.Attribute) else None)
            if callee in ("read_index", "index_signature"):
                hits.add((name, callee))
            elif callee in functions and isinstance(call, ast.Name):
                pending.append(callee)
    return hits


def _legacy_index_consumers(source, *, note_keys=True):
    """Inventory references to the retained INDEX helpers and note keys."""
    uses = set()

    def walk(node, scope="<module>"):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = node.name if scope == "<module>" else f"{scope}.{node.name}"
        if isinstance(node, ast.Name):
            use = node.id
        elif isinstance(node, ast.Attribute):
            use = node.attr
        elif isinstance(node, ast.alias):
            use = node.name
        elif note_keys and isinstance(node, ast.Constant) and node.value in ("progress", "printed"):
            use = node.value
        else:
            use = None
        if use in {"read_index", "deliver_once"} or (note_keys and use in {"progress", "printed"}):
            uses.add((scope, use))
        for child in ast.iter_child_nodes(node):
            # Count legacy keys, not this exact value of the nested U3 state.
            if (isinstance(node, ast.Assign) and child is node.value
                    and isinstance(child, ast.Constant) and child.value == "printed"
                    and len(node.targets) == 1 and ast.unparse(node.targets[0]) == "note['u3']['state']"):
                continue
            walk(child, scope)

    walk(ast.parse(source))
    return uses


class WindowRecordBindingTests(TmpEnv):
    NOT_CONNECTED = "not connected — ask for your seat name and key"
    NO_ANSWER = ("remedy: the engine check did not answer within 1.0 s; "
                 "run adt engine status to see the service's state")

    def test_no_shell_text_reader_remains(self):
        forbidden = {"bind", "parse_submit_command", "root_indications", "attribute_root", "rebind_line"}
        found = {node.name for path in SCRIPT.parent.rglob("*.py")
                 if "tests" not in path.relative_to(SCRIPT.parent).parts
                 for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and (node.name in forbidden if path == SCRIPT else node.name in forbidden - {"bind"})}
        self.assertEqual(found, set())
        self.assertNotIn("bind", load_script().MODES)
        hooks = json.loads((SCRIPT.parent / "plugin-hooks.json").read_text())["hooks"]
        self.assertFalse(any('relay-monitor.py" bind' in hook["command"]
                             for matcher in hooks["PostToolUse"] for hook in matcher["hooks"]))

    def test_unconnected_window_status_and_notice_ignore_legacy_binding(self):
        m = load_script()
        store = m.NoteStore("task6-no-window")
        store.update(lambda note: note.update(seat="wrong.implementer", root="/legacy"))
        with (mock.patch.object(m, "check_identity", return_value=("hand-root", {}, None)),
              mock.patch.object(m, "read_payload", return_value={"source": "startup"}),
              mock.patch.dict(os.environ, {"ADT_SEAT": "wrong.env", "ADT_RELAY_ROOT": "/legacy"})):
            text = m.status_line(store, None)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(m.session_start(ns(session=store.session, host="codex", plugin_root=None)), 0)
        context = json.loads(output.getvalue())["hookSpecificOutput"]["additionalContext"]
        for actual in (text, context):
            self.assertIn(self.NOT_CONNECTED, actual.splitlines())
            self.assertNotIn("wrong.", actual)
            self.assertNotIn("root=/legacy", actual)

    def test_status_no_answer_names_watched_service(self):
        m = load_script()
        import window_record
        store = m.NoteStore("task6-bound-window")
        key = "cx-" + store.session
        record = window_record.WindowRecord(
            key, "codex", store.session, "seat-id", "correct.implementer", "project-id",
            "/unused/key", "service-session", 2, "/pinned/endpoint.ready", True, 1,
        )
        window_record.write(record, home=pathlib.Path.home())
        store.update(lambda note: note.update(host="codex", window=key, seat="wrong.implementer", root="/legacy"))
        # The v3 check is stand-in here; the record read and status rendering are real.
        api = m._session_api()
        with (mock.patch.object(m, "check_identity", return_value=("no-answer", {}, None)),
              mock.patch.object(api, "read_ready_record", side_effect=api.EndpointUnavailable("not_performed")) as ready):
            text = m.status_line(store, None)
        self.assertIn(self.NO_ANSWER, text.splitlines())
        self.assertIn("seat=correct.implementer", text)
        self.assertNotIn("wrong.implementer", text)
        ready.assert_called_once_with(record.ready_path)


    def test_status_escapes_non_ascii_and_control_arguments(self):
        import window_record

        m = self.rm
        store = m.NoteStore("task6-printable-status")
        key = "cx-" + store.session
        window_record.write(window_record.WindowRecord(
            key, "codex", store.session, "seat-id", "correct.implementer", "project-id",
            "/unused/key", "service-session", 2, "/pinned/endpoint.ready", True, 1,
        ), home=pathlib.Path.home())
        store.update(lambda note: note.update(host="codex", window=key))
        note = store.load()
        note["updated"] = "café\x1b\nend"
        api = m._session_api()
        with (mock.patch.object(store, "load", return_value=note),
              mock.patch.object(api, "read_ready_record", return_value=(matching_ready(api, "ready"), "1" * 64)),
              mock.patch.object(api.ApiClient, "open", return_value=mock.Mock(spec=["close"]))):
            text = m.status_line(store, None, host="codex")
        self.assertIn("binding=window", text)
        self.assertIn(r"updated=caf\xe9\x1b\nend ", text)
        self.assertTrue(all(char.isascii() and char.isprintable() for char in text), repr(text))

    def test_connected_status_uses_bounded_discovery_and_closes_client(self):
        m = self.rm
        import window_record
        store = m.NoteStore("task6-connected-status")
        key = "cx-" + store.session
        record = window_record.WindowRecord(
            key, "codex", store.session, "seat-id", "correct.implementer", "project-id",
            "/unused/key", "service-session", 2, "/pinned/endpoint.ready", True, 1,
        )
        window_record.write(record, home=pathlib.Path.home())
        client = mock.Mock(spec=["close"])
        api = m._session_api()
        deadline = time.monotonic() + m.STATUS_BUDGET
        accepted = matching_ready(api, record.ready_path)
        with (mock.patch.object(m, "check_identity", side_effect=AssertionError("legacy identity check")),
              mock.patch.object(api, "read_ready_record", return_value=(accepted, "1" * 64)) as ready,
              mock.patch.object(api.ApiClient, "open", return_value=client) as open_client):
            text = m.status_line(store, None, host="codex", end=deadline)
        self.assertIn("binding=window", text)
        self.assertIn("daemon=v3", text)
        self.assertNotIn(self.NOT_CONNECTED, text)
        ready.assert_called_once_with(record.ready_path)
        open_client.assert_called_once()
        self.assertIs(open_client.call_args.args[0], accepted)
        self.assertLessEqual(open_client.call_args.kwargs["deadline"], deadline)
        client.close.assert_called_once_with()


class LandedWindowBindingTests(TmpEnv):
    def test_resumed_codex_seat_gets_one_wake(self):
        from base64 import b64encode
        from adapters import window_record
        from relay_engine import delivery_state
        from relay_engine.tests.test_api_service import ApiServiceTests, draft

        service = ApiServiceTests()
        self.addCleanup(service.doCleanups)
        service.setUp()
        use_account(self, service.home)
        ready, metadata = service.start()
        state = delivery_state.state_for(metadata["store_id"])
        marks = self.enterContext(mock.patch.object(state, "mark_acknowledged", wraps=state.mark_acknowledged))
        adt = [sys.executable, str(SCRIPT.parents[1] / "adt"), "connect"]
        thread = "resume-test"
        store = self.rm.NoteStore(thread)

        def run(args, env, payload=""):
            result = subprocess.run(args, env=env, capture_output=True, input=payload, text=True, timeout=60)
            self.assertEqual((result.returncode, result.stderr), (0, ""), result)
            return result.stdout

        def connect(role, session):
            key = service.keys[role]
            path = service.home / (role + ".key")
            with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
                file.write(f"adt-seat-key-v1 {key['key_id']} {key['key_secret']}\n")
            env = dict(os.environ, ADT_HOST="codex", CODEX_SESSION_ID=session, CODEX_THREAD_ID=session,
                       ADT_READY_FILE=str(ready), ADT_CODEX_FORK="1")
            run([*adt, "--key", str(path)], env)
            return env, window_record.read("cx-" + session, home=service.home)

        env, before = connect("implementer", thread)
        _, planner = connect("planner", "sender")
        sender = service.connect()
        reply = sender.call("session.resume", dict(service.keys["planner"], session_id=planner.session_id))
        self.assertIn("result", reply, reply)

        def submit(number, to, cc=None):
            receipt = sender.call("relay.submit", {
                "draft_base64": b64encode(draft(to=to, cc=cc, subject=f"resume {number}")).decode(),
                "submission_key": f"resume-control-{number}",
            })
            self.assertIn("result", receipt, receipt)
            return receipt["result"]["relay_id"]

        def launch(argv, environment):
            child = subprocess.Popen(argv, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

            def cleanup():
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=60)
                child.stdout.close()
                child.stderr.close()
            self.addCleanup(cleanup)
            return child

        command = follow_argv(session=thread, host="codex")
        first = launch(command, env)
        self.assertTrue(select.select([first.stdout], [], [], 60)[0], store.load())
        self.assertEqual(first.stdout.readline(), f"relay-monitor: armed for {before.seat_address}\n".encode())
        reader_exit(first, store)
        self.assertEqual((first.returncode, first.stderr.read()), (1, b""))
        check = [*adt, "--doorbell"]
        lines = run(check, env).splitlines()
        self.assertEqual(lines[0], "doorbell: off (transport-failed)")
        self.assertIn("action list", lines[2])
        watches = [p for p in [first] if p.poll() is None]
        self.assertFalse(watches)
        printed = shlex.split(lines[2].split("action start, command ", 1)[1].split(", and description ", 1)[0])

        def is_test_python(path):
            return os.path.isabs(path) and os.path.samefile(path, command[0])

        self.assertFalse(is_test_python(adt[1]))  # The executable tools/adt is a different file.
        self.assertTrue(is_test_python(printed[0]), (printed[0], command[0]))
        self.assertEqual(printed[1:], [*command[1:], "--plugin-root", str(REPO)])
        self.assertIn("Otherwise start one monitor only.", lines[3])

        # Extend only this disposable account's startup fixture. Keep the printed argv intact.
        events = service.base / "events"
        events.touch()
        site = pathlib.Path(env["PYTHONPATH"].split(os.pathsep)[0]) / "sitecustomize.py"
        self.assertTrue(site.resolve().is_relative_to(service.temp))
        with site.open("a") as file:
            file.write(r'''
import sys
if os.environ.get("TRACE_WAKE") and sys.argv[0].endswith("relay-monitor.py"):
    import json
    from relay_engine import api_client

    raw_write = os.write
    original_call = api_client.ApiClient.call

    def event(name, data):
        with open(os.environ["TRACE_WAKE"], "a") as target:
            print(json.dumps([name, data]), file=target)

    def write(fd, data):
        n = raw_write(fd, data)
        if fd == 1 and n:
            event("stdout", data[:n].hex())
        return n

    def call(client, op, args, **kwargs):
        if op == "delivery.acknowledge":
            event("ack", args["relay_id"])
        answer = original_call(client, op, args, **kwargs)
        if op == "delivery.wait" and isinstance(answer, dict):
            event("wait", [row["relay_id"] for row in answer["rows"]])
        return answer

    os.write = write
    api_client.ApiClient.call = call
''')

        def trace():
            return [json.loads(line) for line in events.read_text().splitlines(keepends=True) if line.endswith("\n")]

        second = launch(printed, dict(env, TRACE_WAKE=str(events)))
        watches.append(second)

        def answered():
            note = store.load()
            leader = note.get("leader") or {}
            return (leader.get("pid") == second.pid
                    and (note.get("last_wait") or {}).get("instance") == leader["instance"])

        await_child(second, answered, store.load)
        self.assertEqual(trace()[0], ["wait", []])
        self.assertTrue(run(check, env).startswith("doorbell: armed for " + before.seat_address))
        self.assertEqual([p for p in watches if p.poll() is None], [second])
        stop = [sys.executable, str(SCRIPT), "drain", "--host", "codex", "--session", thread]
        self.assertEqual(json.loads(run(stop, env, json.dumps(dict(session_id=thread, stop_hook_active=False)))), {})

        copied = submit(1, "platform.planner", "platform.implementer")
        addressed = submit(2, "platform.implementer")

        def after_ack():
            rows = trace()
            return ["ack", addressed] in rows and ["wait", []] in rows[rows.index(["ack", addressed]) + 1:]

        await_child(second, after_ack, trace)
        second.terminate()
        out, err = second.communicate(timeout=60)
        self.assertEqual((second.returncode, err), (0, b""))
        arrivals = [line for line in out.splitlines(keepends=True) if line.startswith(b"relay: ")]
        self.assertEqual(len(arrivals), 1, out)
        self.assertIn(f"adt read {addressed}\n".encode(), arrivals[0])
        self.assertNotIn(copied.encode(), out)
        rows = trace()
        self.assertEqual([value for op, value in rows if op == "ack"], [addressed])
        ack = rows.index(["ack", addressed])
        self.assertEqual(b"".join(bytes.fromhex(data) for op, data in rows[:ack] if op == "stdout"), arrivals[0])
        self.assertEqual(next(data for op, data in rows[ack + 1:] if op == "wait"), [])
        self.assertEqual(marks.call_count, 1)
        self.assertEqual(marks.call_args.args[:3], (before.project_id, before.seat_id, addressed))
        self.assertEqual(window_record.read(before.window_key, home=service.home), before)

    def test_cc_relay_never_rings(self):
        from base64 import b64encode
        from relay_engine.tests.test_api_service import ApiServiceTests, draft

        # Use the real service fixture's disposable store, socket and credentials.
        scratch = ApiServiceTests()
        self.addCleanup(scratch.doCleanups)
        scratch.setUp()
        use_account(self, scratch.home)
        ready, _ = scratch.start()
        adt = SCRIPT.parents[1] / "adt"

        def connect_as(role, thread_id, *, host_session_id=None):
            key = scratch.keys[role]
            key_path = scratch.home / f"{role}.key"
            with os.fdopen(os.open(key_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
                file.write(f"adt-seat-key-v1 {key['key_id']} {key['key_secret']}\n")
            env = dict(os.environ, HOME=str(scratch.home), TMPDIR=str(scratch.home),
                       ADT_HOST="codex", CODEX_SESSION_ID=host_session_id or thread_id,
                       CODEX_THREAD_ID=thread_id,
                       ADT_READY_FILE=str(ready))
            result = subprocess.run([sys.executable, str(adt), "connect", "--key", str(key_path)],
                                    env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            return env

        import window_record
        session = "task6-cc-control"
        host_session_id = "task6-cc-host-session"
        env = connect_as("implementer", session, host_session_id=host_session_id)
        recipient = window_record.read("cx-" + session, home=scratch.home)
        self.assertIsNotNone(recipient)
        self.assertEqual(recipient.host_session_id, host_session_id)
        self.assertNotEqual(recipient.host_session_id, session)
        sender_session = "task6-cc-sender"
        connect_as("planner", sender_session)
        record = window_record.read("cx-" + sender_session, home=scratch.home)
        self.assertIsNotNone(record)
        sender = scratch.connect()
        resumed = sender.call("session.resume", dict(scratch.keys["planner"], session_id=record.session_id))
        self.assertIn("result", resumed, resumed)

        def submit(counter, to, cc=None):
            receipt = sender.call("relay.submit", {
                "draft_base64": b64encode(draft(to=to, cc=cc, subject=f"doorbell {counter}")).decode(),
                "submission_key": f"task6-delivery-{counter}",
            })
            self.assertIn("result", receipt, receipt)
            return receipt["result"]["relay_id"]

        cc_only = submit(1, "platform.planner", cc="platform.implementer")
        addressed = submit(2, "platform.implementer")
        command = [sys.executable, str(SCRIPT), "follow", "--host", "codex", "--session", session]
        with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              bufsize=0) as follower:
            try:
                self.assertTrue(select.select([follower.stdout], [], [], 60)[0],
                                "positive control never reached the doorbell")
                self.assertEqual(follower.stdout.readline().decode(),
                                 f"relay-monitor: armed for {recipient.seat_address}\n")
                self.assertTrue(select.select([follower.stdout], [], [], 60)[0],
                                "addressed relay missing after U3")
                line = follower.stdout.readline().decode()
                self.assertIn(f"adt read {addressed}", line)
                self.assertNotIn(cc_only, line)
                self.assertFalse(select.select([follower.stdout], [], [], 0.2)[0],
                                 "unexpected extra ring after the addressed relay")
            finally:
                if follower.poll() is None:
                    follower.terminate()
                actual, errors = follower.communicate(timeout=10)
            self.assertEqual(follower.returncode, 0, errors)
            self.assertNotIn(cc_only.encode(), actual)


class ApiIndexBoundaryTests(unittest.TestCase):
    # Extend the Task 7 inventory after Task 8 moves Stop onto delivery claims.
    _TASK7_INDEX_CONSUMERS = {
        "default_note": {"progress", "printed"},
        "status_line": {"progress"},
        "operator_scan": {"read_index", "progress"},
    }

    def _assert_task7_index_consumers(self, source):
        allowed = {(caller, name) for caller, names in self._TASK7_INDEX_CONSUMERS.items()
                   for name in names}
        self.assertSetEqual(_legacy_index_consumers(source), allowed)

    def test_task7_legacy_index_caller_census(self):
        self._assert_task7_index_consumers(SCRIPT.read_text(encoding="utf-8"))
        for path in SCRIPT.parent.rglob("*.py"):
            if path == SCRIPT or "tests" in path.relative_to(SCRIPT.parent).parts:
                continue
            with self.subTest(path=path):
                self.assertFalse(_legacy_index_consumers(
                    path.read_text(encoding="utf-8"), note_keys=False))

    def test_u3_state_does_not_exempt_a_legacy_key_in_the_same_function(self):
        source = "def writer(note):\n    note['u3']['state'] = 'printed'\n"
        self.assertEqual(_legacy_index_consumers(source), set())
        for statement in ("note['printed']", "note['u3']['state'] = note.get('printed')"):
            self.assertEqual(_legacy_index_consumers(source + "    " + statement + "\n"),
                             {("writer", "printed")})

    def test_task7_census_rejects_each_new_consumer(self):
        source = SCRIPT.read_text(encoding="utf-8")
        for expression in ("read_index(path)", "monitor.deliver_once(path)",
                           "note['progress']", "note.get('printed')"):
            with self.subTest(expression=expression), self.assertRaisesRegex(AssertionError, "unexpected_reader"):
                self._assert_task7_index_consumers(source + f"\ndef unexpected_reader():\n    return {expression}\n")

    def test_legacy_replay_floor_is_not_persisted(self):
        with tempfile.TemporaryDirectory() as scratch, mock.patch.dict(os.environ, {"TMPDIR": scratch}):
            monitor = load_script()
            store = monitor.NoteStore("retired-floor")
            store.path.write_text(json.dumps({"floors": [{"position": 1}], "seat": "a.planner"}))
            note = store.update(lambda n: None)
            self.assertNotIn("floors", note)
            self.assertNotIn("floors", json.loads(store.path.read_text()))
            self.assertEqual(note["seat"], "a.planner")

    def test_legacy_replay_mode_is_retired(self):
        monitor = load_script()
        self.assertNotIn("replay", monitor.MODES)
        self.assertNotIn("replay", monitor.build_parser().format_help())
        self.assertFalse(hasattr(monitor, "replay"))

    def test_follower_has_no_index_calls_but_operator_still_does(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(_index_calls_reachable_from(source, "drain"), set())
        self.assertEqual(_index_calls_reachable_from(source, "follow"), set())
        self.assertIn(("operator_scan", "read_index"), _index_calls_reachable_from(source, "operator"))
        self.assertIn(("operator", "index_signature"), _index_calls_reachable_from(source, "operator"))

    def test_index_boundary_detects_a_follower_call_through_a_helper(self):
        source = """
def follow(args):
    return _follow(args)

def _follow(args):
    return legacy(args)

def legacy(args):
    return read_index(args)
"""
        self.assertEqual(_index_calls_reachable_from(source, "follow"), {("legacy", "read_index")})


class ApiDoorbellTests(unittest.TestCase):
    def setUp(self):
        self.module = load_script()
        self.assertTrue(hasattr(self.module, "_ApiDoorbell"), "API doorbell delivery loop is absent")
        from relay_engine.api_client import ApiErrorValue
        self.refusal = ApiErrorValue
        self.calls, self.answers, self.lines = [], [], []
        self.now = 100.0
        self.after_print = lambda: None

        def call(operation, args, *, deadline):
            self.assertGreater(deadline, self.now)
            self.calls.append((operation, dict(args), len(self.lines)))
            if operation == "delivery.wait":
                return self.answers.pop(0)
            if operation == "delivery.claim":
                self.assertEqual(args["holder_kind"], "doorbell")
                return {"claimed": "true"}
            if operation == "delivery.acknowledge":
                return {"outcome": "first"}
            if operation == "session.doorbell-state":
                return {"doorbell_at": "1"}
            self.fail(operation)

        def emit(line):
            self.lines.append(line)
            self.after_print()

        self.loop = self.module._ApiDoorbell(
            types.SimpleNamespace(call=call), "doorbell-i", emit, now=lambda: self.now)

    @staticmethod
    def answer(rows=(), *, more="0", bound=None, held=None):
        return {"rows": rows, "more": more, "newest_handle": bound, "held": held}

    @staticmethod
    def row(number):
        return {"relay_id": f"relay-{number}", "sender": "operator", "subject": f"Notice {number}",
                "reoffer": "false"}

    def test_claim_carries_holder_and_kind_and_ack_follows_line(self):
        self.answers.append(self.answer([self.row(1)], bound="12"))
        self.loop.arm()
        self.loop.ring()
        report, wait, claim, ack = self.calls
        self.assertEqual(report, ("session.doorbell-state", {"state": "armed", "instance_id": "doorbell-i"}, 0))
        self.assertEqual(wait, ("delivery.wait", {"instance_id": "doorbell-i",
                                                  "timeout_ms": "0", "limit": "20"}, 0))
        self.assertEqual(claim, ("delivery.claim", {"relay_id": "relay-1", "holder_id": "doorbell-i",
                                                    "holder_kind": "doorbell"}, 0))
        self.assertEqual(ack, ("delivery.acknowledge", {"relay_id": "relay-1",
                                                        "holder_id": "doorbell-i"}, 1))
        self.assertEqual(self.lines, ["relay: relay-1 from operator: Notice 1 — read it with adt read relay-1"])

    def test_held_answer_clears_backlog_at_held_zero_without_moving_bound(self):
        self.answers.extend((self.answer([self.row(1)], more="7", bound="12"),
                             self.answer(bound="12", held="7"),
                             self.answer(bound="12", held="0"),
                             self.answer([self.row(13)], bound="13", held="0")))
        self.loop.arm()
        for _ in range(4):
            self.loop.ring()
        states = [(args["state"], args.get("reason")) for op, args, _ in self.calls
                  if op == "session.doorbell-state"]
        self.assertEqual(states, [("armed", None), ("armed", "backlog"), ("armed", None)])
        waits = [args for op, args, _ in self.calls if op == "delivery.wait"]
        self.assertEqual([args.get("after_handle") for args in waits], [None, "12", "12", "12"])
        self.assertEqual([args["timeout_ms"] for args in waits], ["0", "5000", "5000", "5000"])
        self.assertEqual([args["limit"] for args in waits], ["20"] * 4)
        self.assertEqual(self.lines[1], "and 7 more — run adt connect --list")

    def test_beat_comes_from_the_delivery_loop_between_slow_writes(self):
        first, second, third = (self.row(i) for i in (1, 2, 3))
        self.answers.extend((self.answer([first, second], bound="12"),
                             self.answer([third], bound="13", held="0")))
        self.after_print = lambda: setattr(self, "now", 105.5)
        self.loop.arm()
        self.loop.ring()
        operations = [op for op, _, _ in self.calls]
        self.assertEqual(operations, ["session.doorbell-state", "delivery.wait",
                                      "delivery.claim", "delivery.acknowledge", "delivery.wait",
                                      "delivery.claim", "delivery.acknowledge",
                                      "delivery.claim", "delivery.acknowledge"])
        beat = self.calls[4]
        self.assertEqual(beat, ("delivery.wait", {"instance_id": "doorbell-i",
                                                   "timeout_ms": "0", "limit": "20",
                                                   "after_handle": "12"}, 1))


    def test_every_ring_caps_at_twenty(self):
        self.answers.extend((
            self.answer([self.row(n) for n in range(1, 21)], more="2", bound="22"),
            self.answer([self.row(n) for n in range(23, 43)], more="1", bound="43", held="2"),
            self.answer([self.row(43)], bound="43", held="2"),
        ))
        self.loop.arm()
        self.loop.ring()
        self.assertEqual(sum(line.startswith("relay:") for line in self.lines), 20)
        self.assertEqual(self.lines[-1], "and 2 more — run adt connect --list")
        self.loop.ring()
        self.assertEqual(sum(line.startswith("relay:") for line in self.lines), 40)
        self.assertEqual(self.lines[-1], "and 1 more — run adt connect --list")
        self.loop.ring()
        self.assertEqual(sum(line.startswith("relay:") for line in self.lines), 41)
        self.assertEqual([req["limit"] for op, req, _ in self.calls if op == "delivery.wait"],
                         ["20"] * 3)
        self.assertEqual(sum(op == "session.doorbell-state" for op, _, _ in self.calls), 2,
                         "subsequent pages do not report armed backlog")

    def test_doorbell_rings_foreign_row_with_foreign_line(self):
        foreign = {**self.row(1), "sender": "alpha.planner", "source_project": "alpha"}
        self.answers.extend((self.answer([foreign], bound="12"), self.answer(bound="12", held="0")))
        self.loop.arm()
        self.loop.ring()
        self.loop.ring()
        self.assertEqual(self.lines, ["relay: relay-1 from alpha.planner in project alpha: Notice 1"
                                      " — read it with adt read relay-1 --source-project alpha"])
        self.assertEqual([(op, args["relay_id"]) for op, args, _ in self.calls
                          if op in ("delivery.claim", "delivery.acknowledge")],
                         [("delivery.claim", "relay-1"), ("delivery.acknowledge", "relay-1")])
        waits = [args for op, args, _ in self.calls if op == "delivery.wait"]
        self.assertEqual([args.get("after_handle") for args in waits], [None, "12"])
        states = [(args["state"], args.get("reason")) for op, args, _ in self.calls
                  if op == "session.doorbell-state"]
        self.assertEqual(states, [("armed", None)])

    def test_held_rows_ring_as_the_wait_gives_them(self):
        self.answers.extend((self.answer(bound="8"), self.answer([self.row(9)], bound="9", held="2")))
        self.loop.arm()
        self.loop.ring()
        self.assertFalse(self.lines)
        self.loop.ring()
        self.assertEqual(len(self.lines), 1)
        self.assertEqual(self.lines[0], "relay: relay-9 from operator: Notice 9 — read it with adt read relay-9")
        wait, claim, ack = self.calls[-3:]
        self.assertEqual((wait[0], wait[1]["after_handle"], wait[1]["timeout_ms"]),
                         ("delivery.wait", "8", "5000"))
        self.assertEqual((claim[0], claim[2], ack[0], ack[2]), ("delivery.claim", 0, "delivery.acknowledge", 1))

    def test_idle_doorbell_sends_only_wait_beats_with_its_instance(self):
        self.answers.extend(self.answer(bound="8") for _ in range(4))
        self.loop.arm()
        for _ in range(4):
            self.loop.ring()
            self.assertEqual(self.loop.last_wait, self.now)
            self.now += self.loop.interval
        self.assertEqual(self.lines, [])
        self.assertEqual([op for op, _, _ in self.calls], ["session.doorbell-state"] + ["delivery.wait"] * 4)
        waits = [args for op, args, _ in self.calls if op == "delivery.wait"]
        self.assertEqual([args["timeout_ms"] for args in waits], ["0", "5000", "5000", "5000"])
        self.assertEqual({args["instance_id"] for args in waits}, {"doorbell-i"})

    def test_platform_interval_mirror_matches(self):
        from delivery_interface import DOORBELL_POLL_INTERVAL_S, NOT_HEARD_AFTER_S
        # Platform r8 section 5.2, pinned stand-in values. The Platform module
        # is not on the Task 7 base and is deliberately not imported from PATH.
        self.assertEqual((DOORBELL_POLL_INTERVAL_S, NOT_HEARD_AFTER_S), (5.0, 10.0))
        self.assertEqual(self.loop.interval, 5.0)

    def test_idle_doorbell_stays_heard(self):
        tests = self
        current, last_beat = None, None

        def call(op, args, *, deadline):
            nonlocal current, last_beat
            if op == "session.doorbell-state":
                current, last_beat = args["instance_id"], self.now
                return {}
            tests.assertEqual(op, "delivery.wait", "idle Adapter may not take a claim")
            if args["instance_id"] == current:
                last_beat = self.now
            return self.answer(bound="0")

        self.loop.client.call = call
        self.loop.arm()
        for _ in range(4):
            self.loop.ring()
            self.now += 5.0
            self.assertLess(self.now - last_beat, 10.0)
        self.assertEqual(self.lines, [])
        call("delivery.wait", {"instance_id": "other"}, deadline=self.now + 1)
        self.now += 5.0
        self.assertEqual(self.now - last_beat, 10.0, "foreign beat must not keep the owner heard")

    def test_per_row_claim_rings_once(self):
        self.answers.append(self.answer([self.row(1), self.row(1), self.row(2)], bound="2"))
        self.loop.arm()
        self.loop.ring()
        self.assertEqual([line.split()[1] for line in self.lines], ["relay-1", "relay-2"])
        for op in ("delivery.claim", "delivery.acknowledge"):
            self.assertEqual([args["relay_id"] for name, args, _ in self.calls if name == op],
                             ["relay-1", "relay-2"])

    def _replacement_model(self, *, suppress_arm=False, unopened=False):
        """Platform r8 4.3 and 5.3 as a stand-in, not a service test."""
        active = {}
        marked = set()
        offers = []
        trace = []
        holders = {
            ("session-1", "own-other"): ("doorbell", "doorbell-1"),
            ("session-1", "list-other"): ("list", "old"),
            ("foreign", "relay-1"): ("doorbell", "old"),
        }
        generation = 1
        reoffered = set()
        stale = []
        delivered = unopened

        def ack(session, row, instance):
            nonlocal delivered
            if holders.get((session, row)) != ("doorbell", instance):
                return self.refusal("E_API_CONFLICT", "conflict", {"kind": "claim_not_held"}, "retry")
            self.assertNotIn(generation, marked)
            marked.add(generation)
            outcome = "repeat" if delivered else "first"
            delivered = True
            return {"outcome": outcome}

        def call(op, args, *, deadline):
            session = f"session-{generation}"
            trace.append((op, dict(args)))
            if op == "session.doorbell-state":
                instance = args["instance_id"]
                if not suppress_arm and args["state"] == "armed" and active.get(session) != instance:
                    active[session] = instance
                    for key, holder in list(holders.items()):
                        if key[0] == session and holder[0] == "doorbell" and holder[1] != instance:
                            del holders[key]
                    snapshot = (delivered, marked.copy())
                    stale.append(ack(session, "relay-1", "old").cause["kind"])
                    self.assertEqual((delivered, marked), snapshot, "stale ack changed a mark")
                return {}
            if op == "delivery.wait":
                deliver = generation not in marked and generation not in reoffered
                if deliver:
                    reoffered.add(generation)
                    offers.append(generation)
                return self.answer([dict(self.row(1), reoffer=str(delivered).lower())] if deliver else [],
                                   bound="1")
            if op == "delivery.claim":
                key = (session, args["relay_id"])
                holder = (args["holder_kind"], args["holder_id"])
                if key in holders and holders[key] != holder:
                    return self.refusal("E_API_CONFLICT", "conflict", {"kind": "claim_held"}, "retry")
                holders[key] = holder
                return {"claimed": "true"}
            if op == "delivery.acknowledge":
                return ack(session, args["relay_id"], args["holder_id"])
            self.fail(op)

        lines = []
        for generation in range(1, 3 if unopened else 2):
            holders[(f"session-{generation}", "relay-1")] = ("doorbell", "old")
            loop = self.module._ApiDoorbell(types.SimpleNamespace(call=call), f"doorbell-{generation}",
                                            lines.append, now=lambda: self.now)
            loop.arm()
            loop.ring()
            loop.ring()
            if suppress_arm:
                break  # register the first-generation starvation in the negative control
        self.assertEqual(holders[("session-1", "own-other")], ("doorbell", "doorbell-1"))
        self.assertEqual(holders[("session-1", "list-other")], ("list", "old"))
        self.assertEqual(holders[("foreign", "relay-1")], ("doorbell", "old"))
        for generation, _ in enumerate(offers, 1):
            instance = f"doorbell-{generation}"
            by_instance = [op for op, args in trace if args.get("instance_id") == instance]
            self.assertEqual(by_instance[:2], ["session.doorbell-state", "delivery.wait"])
        return marked, offers, lines, stale

    def _assert_release_control(self, *, unopened=False):
        expected = {1, 2} if unopened else {1}
        for suppressed in (False, True):
            with self.subTest(suppressed=suppressed):
                marks, offers, lines, stale = self._replacement_model(
                    suppress_arm=suppressed, unopened=unopened)
                def success():
                    self.assertEqual(marks, expected, "replacement lost the claimed row")
                    self.assertEqual(offers, sorted(expected))
                    self.assertEqual(len(lines), len(expected))
                if suppressed:
                    self.assertEqual(lines, [])
                    with self.assertRaisesRegex(AssertionError, "replacement lost the claimed row"):
                        success()
                else:
                    success()
                    self.assertEqual(stale, ["claim_not_held"] * len(expected))

    def test_lifetime_lock_releases_window_claims(self):
        self._assert_release_control()

    def test_delivered_unopened_reoffered_once_per_generation(self):
        self._assert_release_control(unopened=True)

    def test_stale_ack_refused(self):
        marks, offers, lines, stale = self._replacement_model()
        self.assertEqual(stale, ["claim_not_held"])
        self.assertEqual((marks, offers, len(lines)), ({1}, [1], 1))

    def test_claim_held_never_prints_or_acknowledges_that_row(self):
        self.answers.append(self.answer([self.row(1), self.row(2)], bound="2"))
        call = self.loop.client.call

        def held(operation, args, *, deadline):
            if operation == "delivery.claim" and args["relay_id"] == "relay-1":
                self.calls.append((operation, dict(args), len(self.lines)))
                return self.refusal("E_API_CONFLICT", "conflict", {"kind": "claim_held"}, "retry")
            return call(operation, args, deadline=deadline)

        self.loop.client.call = held
        self.loop.arm()
        self.loop.ring()
        self.assertEqual([line.split()[1] for line in self.lines], ["relay-2"])
        self.assertEqual([args["relay_id"] for op, args, _ in self.calls
                          if op == "delivery.acknowledge"], ["relay-2"])

    def _ambiguous_ack(self, *, committed=False, held_elsewhere=False,
                       overflow=False, wait_fault=False, buffered=False, mid_page=False):
        from relay_engine.api_client import EndpointUnavailable

        owed = set(range(1, 22 if overflow else 4))
        acknowledged = []
        waits = 0
        ack_attempts = 0
        held_waits = []

        def call(operation, args, *, deadline):
            self.assertGreater(deadline, self.now)
            self.calls.append((operation, dict(args), len(self.lines)))
            if operation == "delivery.claim":
                return {"claimed": "true"}
            if operation == "delivery.acknowledge":
                number = int(args["relay_id"].split("-")[-1])
                if number == 2:
                    nonlocal ack_attempts
                    ack_attempts += 1
                    if ack_attempts == 1:
                        if committed:
                            owed.discard(number)
                        raise EndpointUnavailable("unknown")
                    if mid_page:
                        self.now += self.loop.interval
                    return self.refusal("E_API_CONFLICT", "conflict",
                                        {"kind": "claim_not_held"}, "retry")
                acknowledged.append(number)
                owed.discard(number)
                return {"outcome": "first"}
            if operation == "delivery.wait":
                nonlocal waits
                waits += 1
                bound = args.get("after_handle")
                if wait_fault and waits == 2:
                    raise EndpointUnavailable("unknown")
                eligible = sorted(n for n in owed if bound is None or n > int(bound))
                # Engine excludes another holder only from eligible rows, not held.
                if held_elsewhere and ack_attempts >= 2:
                    eligible = [n for n in eligible if n != 2]
                held = None if bound is None else str(sum(n <= int(bound) for n in owed))
                held_waits.append((ack_attempts, held))
                limit = int(args["limit"])
                return self.answer([self.row(n) for n in eligible[:limit]],
                                   more=str(max(0, len(eligible) - limit)),
                                   bound=str(eligible[-1]) if eligible else None, held=held)
            if operation == "session.doorbell-state":
                return {"doorbell_at": "1"}
            self.fail(operation)

        self.loop.client.call = call
        self.loop.arm()
        with self.assertRaisesRegex(EndpointUnavailable, "unknown"):
            self.loop.ring()
        if buffered:
            self.loop._read_page(0)
        self.loop.ring()
        return owed, acknowledged, held_waits

    def _ambiguous_backlog_reports(self):
        return [args.get("reason") for op, args, _ in self.calls
                if op == "session.doorbell-state"]

    def test_ambiguous_ack_keeps_page_and_rings_later_rows_once(self):
        _, acknowledged, _ = self._ambiguous_ack()
        self.assertEqual([line.split()[1] for line in self.lines],
                         ["relay-1", "relay-2", "relay-3"])
        self.assertEqual([args["relay_id"] for op, args, _ in self.calls if op == "delivery.claim"],
                         ["relay-1", "relay-2", "relay-3"])
        self.assertEqual(acknowledged, [1, 3])

    def test_ambiguous_ack_held_zero_prints_nothing(self):
        self._ambiguous_ack(committed=True)
        self.loop.ring()
        self.assertFalse(any(line.startswith("and ") for line in self.lines))
        self.assertEqual(self._ambiguous_backlog_reports(), [None])

    def test_ambiguous_ack_held_above_zero_prints_overflow(self):
        owed, _, _ = self._ambiguous_ack()
        self.loop.ring()
        self.assertEqual(self.lines[-1], "and 1 more — run adt connect --list")
        self.assertEqual(self._ambiguous_backlog_reports(), [None, "backlog"])
        owed.remove(2)
        self.loop.ring()
        self.assertEqual(self._ambiguous_backlog_reports(), [None, "backlog", None])

    def test_ambiguous_ack_held_elsewhere_counts_in_held(self):
        _, _, held_waits = self._ambiguous_ack(held_elsewhere=True)
        self.loop.ring()
        self.assertEqual(held_waits[-1], (2, "1"))
        self.assertEqual(self.lines[-1], "and 1 more — run adt connect --list")
        self.assertEqual(self._ambiguous_backlog_reports(), [None, "backlog"])

    def test_ambiguous_ack_after_overflow_prints_nothing_more(self):
        self._ambiguous_ack(overflow=True)
        self.loop.ring()
        self.assertEqual([line for line in self.lines if line.startswith("and ")],
                         ["and 1 more — run adt connect --list"])
        self.assertEqual(self._ambiguous_backlog_reports(), [None, "backlog"])

    def test_ambiguous_ack_survives_a_failed_wait(self):
        from relay_engine.api_client import EndpointUnavailable

        self._ambiguous_ack(wait_fault=True)
        with self.assertRaisesRegex(EndpointUnavailable, "unknown"):
            self.loop.ring()
        self.loop.ring()
        self.assertEqual(self.lines[-1], "and 1 more — run adt connect --list")
        self.assertEqual(self._ambiguous_backlog_reports(), [None, "backlog"])

    def test_ambiguous_ack_ignores_a_wait_buffered_before_refusal(self):
        _, _, held_waits = self._ambiguous_ack(buffered=True)
        self.assertEqual(held_waits[-1], (1, "2"))
        self.assertFalse(any(line.startswith("and ") for line in self.lines))
        self.loop.ring()
        self.assertEqual(held_waits[-1], (2, "1"))
        self.assertEqual(self.lines[-1], "and 1 more — run adt connect --list")

    def test_ambiguous_ack_ignores_a_wait_made_mid_page(self):
        _, acknowledged, held_waits = self._ambiguous_ack(committed=True, mid_page=True)
        self.assertEqual(held_waits, [(0, None), (2, "1")])
        self.assertEqual(acknowledged, [1, 3])
        self.assertEqual([line.split()[1] for line in self.lines],
                         ["relay-1", "relay-2", "relay-3"])
        self.loop.ring()
        self.assertEqual(held_waits[-1], (2, "0"))
        self.assertFalse(any(line.startswith("and ") for line in self.lines))
        self.assertEqual(self._ambiguous_backlog_reports(), [None])

    def test_blocked_write_reads_not_heard_without_a_replay_beat(self):
        self.answers.append(self.answer([self.row(1)], bound="1"))
        entered, release = threading.Event(), threading.Event()

        def hold_output():
            entered.set()
            if not release.wait(60):
                self.fail("fixture did not release its write")

        self.after_print = hold_output
        self.loop.arm()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as thread:
            future = thread.submit(self.loop.ring)
            try:
                self.assertTrue(entered.wait(60))
                reads = [op for op, _, _ in self.calls]
                self.now += 10.0
                wait_age = self.now - self.loop.last_wait
                self.assertEqual(reads.count("delivery.wait"), 1)
                self.assertNotIn("delivery.acknowledge", reads)
                self.assertGreaterEqual(wait_age, 2 * self.loop.interval)
            finally:
                release.set()
            future.result(timeout=60)


class MismatchTests(FollowProcessMixin, TmpEnv):
    line = ("relay: kit and engine do not match. Ask the operator to finish the upgrade "
            "or rollback and then restart this session.")

    def setUp(self):
        super().setUp()
        self.api = self.rm._session_api()
        self.record = types.SimpleNamespace(session_id="session", generation=1, ready_path="ready",
                                            key_path="key", window_key="cx-test", seat_address="seat",
                                            seat_id="seat", project_id="project")

    def sequence(self, steps, *, interrupt=None):
        import pending_ends

        api = self.api
        current = self.record
        opened = []
        pauses = []
        reads = []
        stopped = None
        worker = mock.Mock()
        client = mock.Mock()
        calls = []

        def call(op, args, **kw):
            calls.append(op)
            if steps[len(reads) - 1] == "later-refusal":
                raise api.LocalRefusal("ready_file_mismatch")
            if op == "delivery.wait" or steps[len(reads) - 1] == "success":
                raise api.EndpointUnavailable("unknown")
            if op == "session.resume":
                return dict(session_id=current.session_id, generation=str(current.generation),
                            seat_id=current.seat_id, project_id=current.project_id)
            return {}

        client.call.side_effect = call

        def read(path):
            event = steps[len(reads)]
            self.assertEqual(path, current.ready_path)
            value = api.ReadyFile(path, "/unused", "store", "build", "foreign", 1)
            reads.append(value)
            if event == "missing":
                raise api.LocalRefusal("ready_file_invalid")
            raw = b'{"pid":1}' + (b"\n" if event == "B" else b"")
            return value, hashlib.sha256(raw).hexdigest()

        def opening(value, **kw):
            nonlocal current, stopped
            self.assertIs(value, reads[-1])
            event = steps[len(reads) - 1]
            opened.append(event)
            if len(reads) == 2 and interrupt:
                if interrupt in ("terminated", "window-gone"):
                    stopped = interrupt
                else:
                    current = types.SimpleNamespace(**{**vars(current), interrupt: 2})
            if event in ("success", "later-refusal", "armed"):
                return client
            if event == "outage":
                raise api.EndpointUnavailable("not_performed")
            if event == "refused":
                raise api.LocalRefusal("ready_file_invalid")
            raise api.LocalRefusal("ready_file_mismatch")

        def pause():
            nonlocal stopped, current
            pauses.append(len(reads))
            if len(reads) == 1 and steps[0] in ("generation", "ready_path", "session_id", "key_path"):
                field = steps[0]
                value = 2 if field == "generation" else "replacement"
                current = types.SimpleNamespace(**{**vars(current), field: value})
            if len(reads) >= len(steps):
                stopped = "terminated"  # Bound the original retry loop without a wall clock.

        with (
            mock.patch.object(api, "read_key_file", return_value=api.SeatKey("id", "fixture")),
            mock.patch.object(api, "read_ready_record", side_effect=read),
            mock.patch.object(api.ApiClient, "open", side_effect=opening),
            mock.patch.object(pending_ends, "ReplayWorker", return_value=worker),
        ):
            result = self.rm._serve_api_doorbell(
                current, "instance", self.fail, lambda: stopped,
                home=self.base, pause=pause, read_record=lambda: current, on_refused=self.fail)
        if "armed" in steps:
            self.assertEqual(calls, ["session.resume", "session.doorbell-state", "delivery.wait"])
            worker.start.assert_called_once_with()
            worker.cancel.assert_called_once_with()
        else:
            worker.start.assert_not_called()
            worker.cancel.assert_not_called()
            self.assertEqual(calls, ["session.resume"] * (steps.count("success") + steps.count("later-refusal")))
        return result, opened, pauses

    def test_mismatch_counts_equal_bytes_only(self):
        result, opened, pauses = self.sequence(["A", "B", "B"])
        self.assertEqual(result, ("version-mismatch", self.line))
        self.assertEqual(opened, ["A", "B", "B"])
        self.assertEqual(pauses, [1, 2])

    def test_mismatch_count_resets(self):
        for event in ("missing", "success", "outage", "refused", "later-refusal"):
            result, opened, pauses = self.sequence(["A", event, "A", "A"])
            self.assertEqual(result[0], "version-mismatch", event)
            self.assertEqual(len(opened), 3 if event == "missing" else 4)
            self.assertEqual(pauses, [1, 2, 3])
        for field in ("generation", "ready_path", "session_id", "key_path"):
            result, opened, pauses = self.sequence([field, "A", "A"])
            self.assertEqual(result[0], "version-mismatch", field)
            self.assertEqual(pauses, [1, 2])

    def test_stop_or_rebind_wins_over_mismatch(self):
        for reason in ("terminated", "window-gone"):
            result, _, _ = self.sequence(["A", "A"], interrupt=reason)
            self.assertEqual(result[0], reason)
        result, opened, _ = self.sequence(["A"] * 4, interrupt="generation")
        self.assertEqual(opened, ["A"] * 4)
        self.assertEqual(result[0], "version-mismatch")

    def test_host_stop_and_rebind_before_exit(self):
        from .window_follow_fixture import fixed_window

        rm, api = self.rm, self.api
        for host, event in (("codex", "stop"), ("codex", "rebind"), ("claude-code", "stop"),
                            ("claude-code", "rebind"), ("claude-code", "gone")):
            session = host + "-" + event
            win = (fixed_window(rm.window, os.getpid()) if host == "claude-code"
                   else rm.follow_window(host, session))
            watch = mock.Mock()
            watch.gone.return_value = False
            record = types.SimpleNamespace(**{**vars(self.record), "window_key": win.key})
            generations = []

            def opening(*args, **kwargs):
                nonlocal record
                generations.append(record.generation)
                self.assertLessEqual(len(generations), 3)
                if len(generations) == 2 and event == "rebind":
                    record = types.SimpleNamespace(**{**vars(record), "generation": 2})
                elif len(generations) >= 2:
                    if event == "gone":
                        watch.gone.return_value = True
                    else:
                        rm._request_stop(signal.SIGTERM, None)
                raise api.LocalRefusal("ready_file_mismatch")

            with (
                mock.patch.object(rm, "follow_window", return_value=win),
                mock.patch.object(rm.window, "ExitWatch", return_value=watch),
                mock.patch.object(rm, "run_relay", return_value=({}, 1)),
                mock.patch.object(rm, "resolve_binding", side_effect=lambda *a, **k: record),
                mock.patch.object(rm, "_finish_window_session") as finish,
                mock.patch.object(rm, "_STOP_SIGNAL", []),
                mock.patch.object(rm, "_STOP_RELEASE", []),
                mock.patch.object(rm, "BACKOFF", 0),
                mock.patch.object(rm, "FdSink", return_value=rm.ByteSink()),
                mock.patch.object(rm, "stop_line") as stop_line,
                mock.patch.object(api, "read_key_file", return_value=api.SeatKey("id", "fixture")),
                mock.patch.object(api, "read_ready_record", return_value=(
                    api.ReadyFile("ready", "/unused", "store", "build", "foreign", 1), "1" * 64)),
                mock.patch.object(api.ApiClient, "open", side_effect=opening),
            ):
                self.assertEqual(rm._follow(ns(session=session, host=host), session), 0)
            self.assertEqual(generations, [1, 1, 2] if event == "rebind" else [1, 1])
            self.assertEqual(finish.call_count, int(event == "gone"))
            stop_line.assert_called_once()
            reason = "window-gone" if event == "gone" else "terminated"
            self.assertEqual(rm.NoteStore(session).load()["exit"]["reason"], reason)

    def test_mismatch_open_claims_nothing(self):
        for steps in (["A", "A"], ["armed", "A", "A"]):
            result, opened, _ = self.sequence(steps)
            self.assertEqual(result, ("version-mismatch", self.line))
            self.assertEqual(opened, steps)

    def forced_exit(self, host, *, busy=False, fault=None):
        """Force the boundary after the mismatch decision. Keep real scratch locks."""
        from .window_follow_fixture import fixed_window

        rm = self.rm
        session = "exit-" + host
        store = rm.NoteStore(session)
        win = (fixed_window(rm.window, os.getpid()) if host == "claude-code"
               else rm.follow_window(host, session))
        contender = rm.WindowLock(win.key)
        err = io.StringIO()
        output = bytearray()
        held = []
        clock = mock.Mock(wraps=time)
        now = 0.0
        elapsed = []
        snapshots = []
        saved = []
        raw_write = os.write

        def advance(delay):
            nonlocal now
            now += delay

        clock.monotonic.side_effect = lambda: now
        clock.sleep.side_effect = advance

        def observe():
            if contender.acquire():
                contender.release()
                held.append(False)
            else:
                held.append(True)

        def write(fd, data):
            if fd != sys.stdout.fileno():
                return raw_write(fd, data)
            if not output:
                snapshots.append(store.load())
                elapsed.append(now)
            observe()
            if fault == "blocked":
                self.assertLess(len(held), 100, "output did not stop at the deadline")
                return 0
            if fault:
                raise fault
            size = len(data) if busy else min(5, len(data))
            output.extend(data[:size])
            return size

        with contextlib.ExitStack() as stack:
            def mismatch(*args, **kwargs):
                kwargs["on_mismatch"](args[0])
                saved.append(store.path.read_bytes())
                if busy:
                    stack.enter_context(store.state_lock())
                stack.enter_context(mock.patch.object(rm, "time", clock))
                stack.enter_context(mock.patch.object(os, "write", side_effect=write))
                return "version-mismatch", self.line

            leader = dict(instance="old", pid=os.getpid(), start_time="then",
                          doorbell={"sha256": "a" * 64, "loaded": "verified"})
            with (
                mock.patch.object(rm, "follow_window", return_value=win),
                mock.patch.object(rm, "leader_record", return_value=leader),
                mock.patch.object(rm, "resolve_binding", return_value=self.record),
                mock.patch.object(rm, "_serve_api_doorbell", side_effect=mismatch),
                mock.patch.object(rm.FdSink, "__init__", lambda sink, fd: setattr(sink, "fd", fd)),
                mock.patch.object(rm.FdSink, "wait_writable", side_effect=advance),
                mock.patch.object(rm.FdSink, "flush", side_effect=observe) as flush,
                contextlib.redirect_stderr(err),
            ):
                code = rm._follow(ns(session=session, host=host), session)
            if busy:
                self.assertEqual(store.path.read_bytes(), saved[0])
        self.assertTrue(contender.acquire(), host)
        contender.release()
        return code, bytes(output), err.getvalue(), snapshots[0], held, flush.call_count, elapsed[0], now

    def test_mismatch_exit_before_line_and_release_after_line(self):
        results = [self.forced_exit(host) for host in ("codex", "claude-code")]
        for code, out, err, note, held, flushes, _, _ in results:
            self.assertTrue(all(held), "window released before the line completed")
            self.assertIsNone(note["leader"])
            self.assertEqual(note["exit"]["reason"], "version-mismatch")
            self.assertEqual(note["exit"]["instance"], "old")
            self.assertEqual(note["exit"]["monitor_sha256"], "a" * 64)
            self.assertEqual(note["exit"]["monitor_loaded"], "verified")
            self.assertEqual((code, out, err, flushes), (0, (self.line + "\n").encode(), "", 1))

    def test_mismatch_busy_note_still_writes_line(self):
        for host in ("codex", "claude-code"):
            code, out, err, note, _, _, waited, _ = self.forced_exit(host, busy=True)
            self.assertGreaterEqual(waited, 2.0)
            self.assertLessEqual(waited, 2.0 + self.rm.LOCK_STEP)
            self.assertIsNone(note["exit"])
            self.assertIn("exit not recorded: version-mismatch", err)
            self.assertNotIn("follower error", err)
            self.assertEqual(code, 0)
            self.assertEqual(out, (self.line + "\n").encode())

    def test_mismatch_line_is_bounded(self):
        rm = self.rm
        hosts = ("codex", "claude-code")
        for fault in (BrokenPipeError(), OSError(), "blocked"):
            results = [self.forced_exit(host, fault=fault) for host in hosts]
            for code, out, err, _, held, _, start, end in results:
                self.assertEqual((code, out), (1, b""))
                self.assertTrue(all(held))
                self.assertLessEqual(end - start, 1.0)
                self.assertEqual(err, "relay-monitor: version mismatch (line not shown)\n")
        for host in hosts:
            code, out, err, *_ = self.forced_exit(host, busy=True, fault=BrokenPipeError())
            self.assertEqual((code, out), (1, b""))
            self.assertIn("exit not recorded: version-mismatch", err)
            self.assertIn("relay-monitor: version mismatch (line not shown)\n", err)
        sink = rm.ByteSink()
        write = sink.write
        # Forced partial frame from an earlier arrival.
        with mock.patch.object(sink, "write", side_effect=lambda data: write(data[:3])):
            self.assertEqual(rm._write_mismatch(sink, self.line, partial=True), 0)
        self.assertEqual(bytes(sink.buf), ("\n" + self.line + "\n").encode())

    def test_loaded_evidence(self):
        raw = SCRIPT.read_bytes()
        schema = self.api._registry_and_digest()[1]
        with mock.patch.object(self.rm, "run_relay", return_value=({}, 1)):
            for data in (raw, raw + b"\n# trailing comment\n"):
                with mock.patch.object(pathlib.Path, "read_bytes", return_value=data) as read:
                    leader = self.rm.leader_record(str(self.base / "sub" / ".."))
                read.assert_called_once_with()
                current = leader["doorbell"]
                self.assertEqual(current.get("loaded"), "verified")
                self.assertEqual(current["sha256"], hashlib.sha256(data).hexdigest())
                self.assertEqual(current["schema_digest"], schema)
                self.assertEqual(leader["plugin_root"], str(self.base))
            with mock.patch.object(pathlib.Path, "read_bytes", return_value=b"other = 1\n"):
                changed = self.rm.leader_record()["doorbell"]
        self.assertEqual(changed["loaded"], "unverified")
        self.assertIsNone(changed["sha256"])

    def check_client_import_failure(self, binding):
        from .window_follow_fixture import fixed_window

        rm = self.rm
        results = {}
        for host in ("codex", "claude-code"):
            session = "load-" + host
            win = (fixed_window(rm.window, os.getpid()) if host == "claude-code"
                   else rm.follow_window(host, session))
            store = rm.NoteStore(session)
            snapshots = []
            err = io.StringIO()

            def unavailable():
                snapshots.append(store.load()["leader"])
                raise ImportError("client unavailable")

            with (
                mock.patch.object(rm, "run_relay", return_value=({}, 1)),
                mock.patch.object(rm, "follow_window", return_value=win),
                mock.patch.object(rm, "resolve_binding", return_value=binding) as resolve,
                mock.patch.object(rm, "FdSink", return_value=rm.ByteSink()),
                mock.patch.object(rm, "_session_api", side_effect=unavailable),
                mock.patch.object(rm, "_follow_wait", side_effect=AssertionError("unexpected binding wait")),
                contextlib.redirect_stderr(err),
                self.assertRaisesRegex(ImportError, "client unavailable"),
            ):
                rm.follow(ns(host=host, session=session))
            results[host] = (snapshots[-1], store.load(), err.getvalue(), resolve.called)

        missing = [host for host, result in results.items() if result[0] is None]
        self.assertEqual(missing, [], "no leader published before the delivery client import")
        for leader, note, err, resolved in results.values():
            self.assertTrue(resolved)
            monitor = leader["doorbell"]
            self.assertIsNone(monitor["schema_digest"])
            self.assertEqual(monitor["loaded"], "verified")
            self.assertEqual(monitor["sha256"], hashlib.sha256(SCRIPT.read_bytes()).hexdigest())
            self.assertIsNone(note["leader"])
            self.assertNotIn("instance", note["exit"])  # import failed before service
            self.assertEqual(note["exit"]["reason"], "follower-error")
            self.assertEqual(note["exit"]["detail"], "ImportError")
            self.assertIn("follower error: ImportError", err)

    def test_bound_client_import_failure(self):
        self.check_client_import_failure(self.record)

    def test_unbound_client_import_failure(self):
        self.check_client_import_failure(None)

    def test_replaced_ready_stops_process(self):
        retried = []
        for host in ("codex", "claude-code"):
            session = "test-" + host
            folder = self.base / host
            folder.mkdir(mode=0o700)
            ready = folder / "ready.json"
            contents = dict(format="adt-ready-v1", socket=str(folder / "api.sock"), store_id="store",
                            build_id="b" * 64, schema_digest=self.api._registry_and_digest()[1], pid=os.getpid())
            ready.write_text(json.dumps(contents))
            ready.chmod(0o600)
            proc = self.spawn_api_follower(os.getpid(), wait=False, host=host, session=session, actual_ready=ready)
            self.wait_note(lambda n: n.get("delivery_retry") == "not_performed", session=session)
            replacement = folder / "replacement"
            replacement.write_text(json.dumps({**contents, "schema_digest": "0" * 64}))
            replacement.chmod(0o600)
            replacement.replace(ready)
            extra = folder / "third-mismatch"
            self.wait_note(lambda n: proc.poll() is not None or extra.exists(), session=session)
            if extra.exists():
                retried.append(host)
                proc.terminate()
                proc.communicate(timeout=60)
                continue
            out, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, err)
            self.assertEqual(out.decode(), self.line + "\n")
            note = self.rm.NoteStore(session).load()
            self.assertIsNone(note["leader"])
            self.assertEqual(note["exit"]["reason"], "version-mismatch")
            self.assertEqual(note["exit"]["monitor_loaded"], "verified")
            self.assertEqual(note["exit"]["monitor_sha256"], hashlib.sha256(SCRIPT.read_bytes()).hexdigest())
        self.assertEqual(retried, [], "follower retried after two equal mismatches")

    def test_lost_reply_and_opened_row(self):
        # Force a lost reply at the service boundary. Re-arm with a fresh
        # doorbell and keep the same service-side state between attempts.
        for committed, opened, generation, expected in (
            (True, False, 1, []), (False, False, 1, ["false"]),
            (True, False, 2, ["true"]), (True, True, 2, []), (False, True, 1, []),
        ):
            marked = None
            holder = None
            reoffers = []
            lines = []
            active = 1
            is_open = False

            def call(op, args, *, deadline):
                nonlocal marked, holder
                if op == "session.doorbell-state":
                    self.assertEqual(args["state"], "armed")
                    holder = None
                    return {}
                if op == "delivery.wait":
                    eligible = not is_open and marked != active and holder is None
                    rows = []
                    if eligible:
                        row = dict(ApiDoorbellTests.row(1), reoffer=str(marked is not None).lower())
                        rows.append(row)
                        reoffers.append(row["reoffer"])
                    return ApiDoorbellTests.answer(rows, bound="1")
                if op == "delivery.claim":
                    self.assertIsNone(holder)
                    holder = args["holder_id"]
                    return {"claimed": "true"}
                self.assertEqual(op, "delivery.acknowledge")
                self.assertEqual(holder, args["holder_id"])
                self.assertEqual(len(lines), len(reoffers))
                if committed or holder == "new":
                    marked, holder = active, None
                if args["holder_id"] == "old":
                    raise self.api.EndpointUnavailable("unknown")
                return {"outcome": "first"}

            client = types.SimpleNamespace(call=call)
            first = self.rm._ApiDoorbell(client, "old", lines.append)
            first.arm()
            with self.assertRaises(self.api.EndpointUnavailable):
                first.ring()
            self.assertEqual(marked, 1 if committed else None)
            self.assertEqual(holder, None if committed else "old")
            self.assertEqual(len(lines), 1)
            active, is_open = generation, opened
            second = self.rm._ApiDoorbell(client, "new", lines.append)
            second.arm()
            second.ring()
            self.assertEqual(reoffers[1:], expected)
            self.assertEqual(len(lines), 1 + len(expected))
            self.assertEqual(marked, generation if expected else (1 if committed else None))


def _plain_status_child():
    """Record even a write that the monitor catches. Keep controls out of the measured tree."""
    import fcntl

    mode, scratch, *argv = sys.argv[1:]
    control = pathlib.Path(scratch) / "control"
    phase = "command"
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

    def audit(event, args):
        if event == "open":
            if not args[2] & write_flags:
                return
        elif event not in {"os.mkdir", "os.chmod", "os.remove", "os.rename", "os.rmdir",
                           "os.truncate", "fcntl.flock"}:
            return
        target = args[0]
        if isinstance(target, int):
            info = os.fstat(target)
            detail = {"fd": target, "dev": info.st_dev, "ino": info.st_ino}
        else:
            paths = [os.path.abspath(os.fsdecode(p)) for p in args[:2 if event == "os.rename" else 1]]
            if not any(os.path.commonpath([scratch, p]) == scratch for p in paths):
                return
            detail = {"paths": paths}
        if event == "open":
            detail["flags"] = args[2]
        row = json.dumps(dict(phase=phase, event=event, **detail))
        os.write(2, ("AUDIT " + row + "\n").encode())
        if mode == "refuse":
            raise PermissionError(event)

    sys.addaudithook(audit)
    monitor = load_script()
    phase = "control"
    with mock.patch.dict(os.environ, TMPDIR=str(control)):
        try:
            store = monitor.NoteStore("control")
            with store.state_lock():
                monitor.WindowLock("cx-control", home=control)
        except PermissionError:
            if mode != "refuse":
                raise
        else:
            if mode == "refuse":
                raise AssertionError("path control was not refused")

    # The first refusal can precede state_lock. Probe a known descriptor independently.
    phase = "descriptor"
    with (control / "probe").open("rb") as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except PermissionError:
            if mode != "refuse":
                raise
        else:
            if mode == "refuse":
                raise AssertionError("descriptor control was not refused")

    phase = "command"
    # Supply only the service answer. The window, leader, generation and stamp are real.
    monitor.watched_service_identity = lambda record, end: ("match", {"answer": "ok"})
    monitor.STATUS_BUDGET = monitor.IDENTITY_BUDGET = ROOMY_DEADLINE_S
    with monitor.root_budget(ROOMY_DEADLINE_S):
        raise SystemExit(monitor.main(argv))


class StatusEvidenceTests(TmpEnv):
    hosts = ("codex", "claude-code")
    stamp = "2026-12-20T12:00:00.000Z"

    def setUp(self):
        super().setUp()
        self.api = self.rm._session_api()
        self.schema = self.api._registry_and_digest()[1]
        self.identity = self.api.ConnectIdentity("store", "engine1", "build", self.schema)
        self.plugin = self.base / "plugin"
        for folder in ("hooks", "tools", ".claude-plugin"):
            (self.plugin / folder).mkdir(parents=True)
        (self.plugin / ".claude-plugin/plugin.json").write_text('{"name":"test-kit","version":"1"}')
        (self.plugin / "tools/a").write_bytes(b"a")
        (self.plugin / "hooks/z").write_bytes(b"z")

    def record(self, host):
        import window_record
        from .window_follow_fixture import fixed_window

        session = "thread-" + host
        win = (self.rm.follow_window(host, session) if host == "codex"
               else fixed_window(self.rm.window, os.getpid()))
        record = window_record.WindowRecord(
            win.key, host, session, "id", "seat@v3", "project", "key", "bound", 7,
            str(self.base / "ready"), True, 1)
        window_record.write(record, home=pathlib.Path.home())
        return win, record

    def ready(self, record, schema=None):
        return self.api.ReadyFile(record.ready_path, str(self.base / "absent.sock"), "store",
                                  "build", schema or self.schema, 1)

    def test_schema_check_results(self):
        rm, api = self.rm, self.api
        _, record = self.record("codex")
        good = self.ready(record)
        bad = self.ready(record, "foreign")
        a, b = (bad, "a" * 64), (bad, "b" * 64)
        match = (good, "c" * 64)
        with (
            mock.patch.object(api, "read_ready_record", return_value=a) as checked,
            mock.patch.object(api.ApiClient, "open", side_effect=api.LocalRefusal("ready_file_mismatch")) as opened,
        ):
            rm.status_line(rm.NoteStore(record.host_session_id), None, host="codex")
        self.assertEqual(checked.call_count, 2, "schema refusal requires two checked reads")
        opened.assert_not_called()
        refused = api.LocalRefusal("ready_file_invalid")
        for reads, expected, budget in (
            ([match], "match", 1), ([a, a], "mismatch", 1),
            ([a, b], "uncertain", 1), ([a, match], "uncertain", 1),
            ([refused], "uncertain", 1), ([a, refused], "uncertain", 1),
            ([FileNotFoundError()], "uncertain", 1), ([], "uncertain", 0),
            ([a], "uncertain", 0.05),
        ):
            with (
                mock.patch.object(api, "read_ready_record", side_effect=reads) as read,
                mock.patch.object(api.ApiClient, "open", side_effect=AssertionError("schema opened socket")),
                mock.patch.object(rm.time, "sleep") as pause,
            ):
                result = rm._check_schema(record, time.monotonic() + budget)
            self.assertEqual(result.state, expected)
            self.assertEqual(read.call_args_list, [mock.call(record.ready_path)] * len(reads))
            self.assertEqual(pause.call_args_list, [mock.call(0.1)] if len(reads) == 2 else [])
            if expected != "uncertain":
                self.assertIs(result.ready, reads[0][0])
                self.assertEqual(result.sha256, reads[0][1])

        # The path changes before the socket opens. Only the accepted object is eligible.
        path = pathlib.Path(record.ready_path)
        path.write_bytes(b"old")
        client = mock.Mock(connect_identity=self.identity)

        def replace(_):
            path.write_bytes(b"new")
            return match

        with (
            mock.patch.object(api, "read_ready_record", side_effect=replace) as read,
            mock.patch.object(api.ApiClient, "open", return_value=client) as opened,
        ):
            line = rm.status_line(rm.NoteStore(record.host_session_id), None, host="codex")
        self.assertEqual(path.read_bytes(), b"new")
        self.assertIn("daemon=v3", line)
        read.assert_called_once_with(str(path))
        self.assertIs(opened.call_args.args[0], good)
        client.close.assert_called_once()

    def test_plugin_digest_rule(self):
        store, _, _ = self.seed("codex")
        root = self.plugin
        (root / "tools/d").mkdir()
        (root / "tools/d/x").write_bytes(b"x")
        (root / "tools/d-x").write_bytes(b"y")
        observed = self.status("codex", store.session)["plugin"]["tree_sha256"]
        digest = self.rm._plugin_digest
        sha = lambda data: hashlib.sha256(data).hexdigest()
        # Text order puts '-' before '/', unlike a sort by path components.
        expected = sha((f"{sha(b'z')} hooks/z\n{sha(b'a')} tools/a\n"
                        f"{sha(b'y')} tools/d-x\n{sha(b'x')} tools/d/x\n").encode())
        self.assertEqual(observed, expected)
        (root / "tools/__pycache__").mkdir()
        (root / "tools/__pycache__/ignored").write_text("cache")
        (root / "hooks/a.pyc").touch()
        self.assertEqual(digest(root), expected)
        path = root / "tools/new\nline"
        path.touch()
        self.assertIsNone(digest(root))
        path.unlink()

        # Forced entry on both hosts. macOS cannot create this name on disk.
        invalid = root / "tools" / "\udcff"
        class ForcedPath(type(root)):
            def iterdir(self):
                yield from super().iterdir()
                if self == root / "tools":
                    yield self / invalid.name

            def lstat(self):
                return (root / "tools/a").lstat() if self == invalid else super().lstat()

            def read_bytes(self):
                return b"a" if self == invalid else super().read_bytes()

        self.assertIsNone(digest(ForcedPath(root)))
        link = root / "hooks/link"
        link.symlink_to(root / "tools/a")
        self.assertIsNone(digest(root))
        link.unlink()
        os.mkfifo(link)
        self.assertIsNone(digest(root))
        link.unlink()
        (root / "tools/a").write_bytes(b"changed")
        self.assertNotEqual(digest(root), expected)
        self.assertIsNone(digest(root / "missing"))

    def status(self, host, session):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                code = self.rm.main(["status", "--host", host, "--session", session, "--json"])
            except SystemExit as exc:
                code = exc.code
        self.assertEqual(code, 0, "status --json unavailable")
        return json.loads(out.getvalue())

    def snapshot(self):
        return {p: (s.st_mode, s.st_mtime_ns, s.st_ino, p.read_bytes() if p.is_file() else None)
                for p in self.base.rglob("*") for s in [p.lstat()]}

    def test_empty_explicit_session(self):
        for host in self.hosts:
            env = dict(os.environ, CLAUDE_CODE_SESSION_ID="claude", CODEX_THREAD_ID="thread")
            env["CODEX_THREAD_ID" if host == "codex" else "CLAUDE_CODE_SESSION_ID"] = ""
            result = subprocess.run([sys.executable, "-B", str(SCRIPT), "status", "--host", host,
                                     "--session", "", "--json"], env=env, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, b"")

    def seed(self, host):
        win, record = self.record(host)
        store = self.rm.NoteStore(record.host_session_id)
        lock = self.rm.WindowLock(win.key)
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        with mock.patch.object(self.rm, "run_relay", return_value=({}, 1)):
            leader = self.rm.leader_record(str(self.plugin))
        self.assertTrue(lock.stamp(leader["instance"], leader["pid"], leader["start_time"],
                                   start_id=leader.get("start_id")))
        leader.update(doorbell_armed=True, arm=dict(
            window=win.key, generation=7, session="bound", seat="seat@v3", armed_at=self.stamp,
            ready_sha256="2" * 64, **dataclasses.asdict(self.identity)))
        store.update(lambda n: n.update(leader=leader, host=host, window=win.key))
        return store, record, leader

    def _check_status_controls(self, proc, control, mode):
        probe = control / "probe"
        events = [json.loads(line[6:]) for line in proc.stderr.splitlines() if line.startswith("AUDIT ")]
        controls = [row for row in events if row["phase"] == "control"]
        descriptors = [row for row in events if row["phase"] == "descriptor"]
        measured = [row for row in events if row["phase"] == "command"]
        self.assertTrue(controls, proc.stderr)
        self.assertEqual(controls[0]["event"], "os.mkdir")
        self.assertEqual(controls[0]["paths"], [str(control / "adt-relay-monitor")])
        if mode == "allow":
            self.assertTrue(any(r["event"] == "fcntl.flock" for r in controls))
            self.assertTrue(any(r["event"] == "os.chmod" and "fd" in r for r in controls))
        else:
            self.assertEqual(len(controls), 1)
        self.assertEqual(len(descriptors), 1, proc.stderr)
        self.assertEqual(descriptors[0]["event"], "fcntl.flock")
        self.assertEqual((descriptors[0]["dev"], descriptors[0]["ino"]),
                         (probe.stat().st_dev, probe.stat().st_ino))
        return measured

    def _status_case(self, host, case, mode, command="status", *, check_note=False):
        from .account_fixture import disposable_account

        # The control has a sibling directory outside snapshot(). Each case starts anew.
        scratch = pathlib.Path(tempfile.mkdtemp(dir=self.base))
        control = scratch / "control"
        control.mkdir()
        (control / "probe").touch()
        home = scratch / "measured" / "home"
        home.mkdir(parents=True)
        with (mock.patch.object(self, "base", home.parent), disposable_account(home),
              mock.patch.dict(os.environ, TMPDIR=str(home.parent), ADT_CODEX_FORK="1")):
            session = "thread-" + host
            windows = self.rm.account_layout.windows(home)
            notes = self.rm.note_dir(read_only=True)
            note = notes / (session + ".json")
            connected = case == "connected"
            if connected:
                store, record, leader = self.seed(host)
                self.assertEqual(store.path, note)
                self.assertEqual(record.generation, 7)
                self.assertTrue(leader["doorbell_armed"])
                (notes / (session + ".owner.stale")).touch()
            elif case == "legacy":
                self.rm.NoteStore(session)
                windows.mkdir(parents=True)
                self.assertTrue((self.root / ".engine").is_dir())
                note.write_text(json.dumps(dict(version=1, host=host, root=str(self.root))))
                (self.plugin / "tools/relay").write_text(
                    "import json, sys\n"
                    "answer = {'kit': '9', 'fingerprint': 'f' * 16} if sys.argv[1] == 'version' else "
                    "{'daemon': {'identity': {'kit': '9', 'fp': 'f' * 16}}}\n"
                    "print(json.dumps(answer))\n")
            else:
                self.assertEqual(case, "fresh")
                self.assertFalse(notes.exists())
                self.assertFalse(windows.exists())
            if case != "fresh":
                notes.chmod(0o750)
                windows.chmod(0o750)

            before = self.snapshot()
            proc = subprocess.run(
                [sys.executable, "-B", "-c",
                 "from tools.adapters.tests.test_relay_monitor import _plain_status_child; _plain_status_child()",
                 mode, str(scratch), command, "--host", host, "--session", session,
                 "--plugin-root", str(self.plugin)],
                input=json.dumps(dict(session_id=session, source="startup")), text=True,
                capture_output=True, timeout=60)
            after = self.snapshot()
            measured = self._check_status_controls(proc, control, mode)
            self.assertEqual(proc.returncode, 0, proc.stderr)

            if command == "session-start":
                for folder in (notes, windows):
                    self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
                if case == "legacy":
                    cache = json.loads(note.read_text())["identity_cache"]
                    self.assertEqual(cache["ident"], "ok")
                    self.assertEqual(cache["root"], str(self.root))
                return

            lines = proc.stdout.splitlines()
            if connected:
                self.assertTrue(lines[0].startswith("relay-monitor: armed "), lines)
                for cell in ("binding=window", "seat=seat@v3", "generation=7", "daemon=v3"):
                    self.assertIn(cell, lines[0].split())
                self.assertEqual(lines[1:], [])
            else:
                self.assertTrue(lines[0].startswith("relay-monitor: not-started "), lines)
                self.assertIn("binding=none", lines[0].split())
                self.assertEqual(lines[1:], ["not connected — ask for your seat name and key"])
                if case == "legacy":
                    self.assertIn("client=9@ffffffff", lines[0].split())
                    self.assertIn("daemon=9@ffffffff", lines[0].split())
            if check_note:
                self.assertEqual(note.read_bytes(), before[note][-1])
                for folder in (notes, windows):
                    self.assertEqual(folder.stat().st_mode & 0o777, 0o750)
            # Retain inode matches even for the stale file that the old sweep removes.
            inodes = {str(p): value[2] for p, value in {**before, **after}.items()
                      if p in (windows, windows.parent, note) or p.name.endswith((".state", ".owner.stale"))}
            self.assertEqual(measured, [], json.dumps(dict(events=measured, inodes=inodes)))
            self.assertEqual(after, before)

    def test_plain_status_records_no_change(self):
        for host in self.hosts:
            for case in ("fresh", "connected", "legacy"):
                with self.subTest(host=host, case=case):
                    self._status_case(host, case, "allow")

    def test_plain_status_works_when_writes_are_refused(self):
        for host in self.hosts:
            for case in ("fresh", "connected", "legacy"):
                with self.subTest(host=host, case=case):
                    self._status_case(host, case, "refuse")

    def test_session_start_keeps_its_writes(self):
        for host in self.hosts:
            for case in ("legacy", "fresh"):
                with self.subTest(host=host, case=case, command="session-start"):
                    self._status_case(host, case, "allow", "session-start")
            with self.subTest(host=host, case="legacy", command="status"):
                self._status_case(host, "legacy", "allow", check_note=True)

    def test_status_json_fields_and_no_write(self):
        for host in self.hosts:
            before = self.snapshot()
            empty = self.status(host, "unbound")
            self.assertEqual(self.snapshot(), before)
            self.assertIsNone(empty["arm"])
            self.assertEqual(empty["status_engine"]["answer"], "unchecked")
        self.assertFalse((self.base / "adt-relay-monitor").exists())
        for host in self.hosts:
            store, record, leader = self.seed(host)
            (store.path.parent / f"{store.session}.owner.stale").touch()
            store.path.parent.chmod(0o750)
            self.rm.account_layout.windows(pathlib.Path.home()).chmod(0o750)
            client = mock.Mock(connect_identity=self.identity)
            before = self.snapshot()
            with (
                mock.patch.object(self.api, "read_ready_record", return_value=(self.ready(record), "2" * 64)),
                mock.patch.object(self.api.ApiClient, "open", return_value=client),
                mock.patch.object(self.rm.NoteStore, "save", side_effect=AssertionError("save")),
            ):
                doc = self.status(host, store.session)
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(doc["format"], "adt-monitor-status-v1")
            self.assertRegex(doc["checked_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
            self.assertEqual((doc["host"], doc["host_session"], doc["session"]), (host, store.session, "bound"))
            self.assertEqual((doc["window"], doc["seat"], doc["generation"]), (record.window_key, "seat@v3", 7))
            self.assertEqual((doc["state"], doc["reason"], doc["exit"]), ("armed", None, None))
            self.assertEqual(doc["leader"], dict(alive="alive", **{k: leader[k] for k in ("pid", "start_id", "instance")}))
            self.assertEqual(doc["arm"], leader["arm"])
            self.assertEqual(doc["status_engine"], dict(answer="ok", **dataclasses.asdict(self.identity)))
            self.assertEqual(doc["monitor"], {k: leader["doorbell"][k] for k in ("kit", "loaded", "sha256", "schema_digest")})
            self.assertEqual(doc["plugin"], dict(name="test-kit", tree_sha256=self.rm._plugin_digest(self.plugin)))
            self.assertEqual(doc["hook_config"], "not-proven")
            self.assertIsNone(doc["drain_warning"])
            self.assertEqual(doc["display"], dict(doorbell="1@" + script_digest8(), schema=self.schema[:8], generation=7))
            client.close.assert_called_once()
            with (mock.patch.object(self.api, "read_ready_record", return_value=(self.ready(record, "other"), "3" * 64)),
                  mock.patch.object(self.api.ApiClient, "open", side_effect=AssertionError("mismatch opened"))):
                self.assertEqual(self.status(host, store.session)["status_engine"]["answer"], "mismatch")
            store.path.unlink()
            before = self.snapshot()
            self.assertIsNone(self.status(host, store.session)["arm"])
            self.assertEqual(self.snapshot(), before)

    def test_older_records(self):
        store = self.rm.NoteStore("legacy")
        old = ('{"version":1,"host":"codex","window":"cx-legacy","phase":"unavailable",'
               '"exit":{"reason":"terminated","detail":null,"at":"20261220-010101","instance":"a"},'
               '"leader":null,"updated":"20261220-010101"}')
        store.path.write_text(old)
        self.assertEqual(store.load()["exit"]["reason"], "terminated")
        self.assertEqual(self.status("codex", "legacy")["exit"], "terminated")
        old_leader = ('{"pid":1,"instance":"a","start_time":null,"identity":null,'
                      '"doorbell":{"kit":"1","sha":"12345678"}}')
        store.path.write_text(old.replace('"leader":null', '"leader":' + old_leader))
        self.assertEqual(store.load()["leader"]["doorbell"]["sha"], "12345678")
        self.assertEqual(self.status("codex", "legacy")["monitor"]["loaded"], "absent")
        store.update(lambda n: n["leader"]["doorbell"].update(loaded="unverified", sha256=None))
        self.assertEqual(self.status("codex", "legacy")["monitor"]["loaded"], "unverified")

    def test_plain_status_mismatch_word(self):
        for host in self.hosts:
            store, record, leader = self.seed(host)
            bad = self.ready(record, "foreign")
            values = [(bad, "1" * 64), (bad, "2" * 64)]
            for reads, expected in ((values[:1] * 2, "mismatch"), (values, None),
                                    ([self.api.EndpointUnavailable("unknown")], "no-answer"),
                                    ([self.api.LocalRefusal("ready_file_invalid")], None)):
                with (
                    mock.patch.object(self.api, "read_ready_record", side_effect=reads),
                    mock.patch.object(self.api.ApiClient, "open", side_effect=AssertionError("unexpected open")),
                ):
                    line = self.rm.status_line(store, None, host=host)
                self.assertEqual("engine=mismatch" in line, expected == "mismatch")
                self.assertEqual("engine=no-answer" in line, expected == "no-answer")
                self.assertIn("schema=" + self.schema[:8], line)
                self.assertIn("generation=7", line)
            path = pathlib.Path(record.ready_path)
            path.write_text(json.dumps(dict(format="adt-ready-v1", socket=bad.socket, store_id="store",
                                            build_id="b" * 64, schema_digest="0" * 64, pid=os.getpid())))
            path.chmod(0o600)
            start = time.monotonic()
            result = subprocess.run([sys.executable, "-B", str(SCRIPT), "status", "--host", host,
                                     "--session", store.session], capture_output=True, text=True, timeout=60)
            elapsed = time.monotonic() - start
            print(f"A29_COLD_STATUS host={host} elapsed_s={elapsed:.3f}")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("engine=mismatch", result.stdout)

    def test_pass_rule_failures(self):
        # Apply the operator's comparison independently to two actual status reads.
        store, record, leader = self.seed("codex")
        install = dict(kit="1", monitor_sha256=hashlib.sha256(SCRIPT.read_bytes()).hexdigest())
        engine = dataclasses.asdict(self.identity)
        with (
            mock.patch.object(self.api, "read_ready_record", return_value=(self.ready(record), "2" * 64)),
            mock.patch.object(self.api.ApiClient, "open", return_value=mock.Mock(connect_identity=self.identity)),
        ):
            first, second = [self.status("codex", store.session) for _ in range(2)]
            plain = self.rm.status_line(store, None, host="codex")
        plugin = dict(name="test-kit", tree_sha256=self.rm._plugin_digest(self.plugin))

        def proven(doc, *, plugins=(plugin,), checked="2026-12-20T11:59:59.999Z"):
            arm, monitor, process = doc["arm"], doc["monitor"], doc["leader"]
            observed = doc["status_engine"]
            return bool(
                doc["state"] == "armed" and process["alive"] == "alive" and arm
                and doc["host_session"] == store.session
                and plain.startswith("relay-monitor: armed ")
                and all(f"{k}={doc[k]}" in plain.split() for k in ("window", "generation"))
                and all(doc[k] == arm[k] for k in ("window", "generation", "session", "seat"))
                and arm["armed_at"] > checked and arm == first["arm"]
                and all(process[k] and process[k] == first["leader"][k] for k in ("instance", "start_id"))
                and monitor["loaded"] == "verified" and monitor["kit"] == install["kit"]
                and monitor["sha256"] == install["monitor_sha256"]
                and monitor.get("schema_digest") and monitor["schema_digest"] == engine["schema_digest"]
                and observed["answer"] == "ok"
                and all(observed[k] == arm[k] == v for k, v in engine.items())
                and doc["plugin"]["tree_sha256"]
                and [p for p in plugins if p["name"] == doc["plugin"]["name"]] == [doc["plugin"]]
                and doc["hook_config"] == "not-proven")

        self.assertTrue(proven(first))
        self.assertTrue(proven(second))
        for key, value in (("session", "changed"), ("generation", 8), ("arm", None)):
            self.assertFalse(proven({**second, key: value}))
        for field, key, value in (
            ("status_engine", "runtime_instance_id", "engine2"), ("leader", "instance", "new"),
            ("leader", "alive", "unknown"), ("leader", "start_id", "changed"),
            ("monitor", "loaded", "unverified"), ("monitor", "schema_digest", None),
        ):
            changed = copy.deepcopy(second)
            changed[field][key] = value
            self.assertFalse(proven(changed))
        self.assertFalse(proven(second, checked=self.stamp))
        self.assertFalse(proven(second, checked="2026-12-20T12:00:00.001Z"))
        self.assertFalse(proven(second, plugins=[plugin, plugin]))
        del second["monitor"]["schema_digest"]
        self.assertFalse(proven(second))
        store.update(lambda n: n["leader"]["doorbell"].update(schema_digest=None))
        with (
            mock.patch.object(self.api, "read_ready_record", return_value=(self.ready(record), "2" * 64)),
            mock.patch.object(self.api.ApiClient, "open", return_value=mock.Mock(connect_identity=self.identity)),
        ):
            missing = self.status("codex", store.session)
        self.assertIsNone(missing["monitor"]["schema_digest"])
        self.assertFalse(proven(missing))

    def test_arm_record_life(self):
        import pending_ends

        rm, api = self.rm, self.api
        snapshots = {}
        for host in self.hosts:
            win, record = self.record(host)
            store = rm.NoteStore(record.host_session_id)
            waits, disarms = [], []
            clock = mock.Mock(wraps=time)
            clock.time.return_value = 0
            original = rm.NoteStore.update_owner
            busy = True
            opens = 0

            def delayed(note_store, instance, fn, **kwargs):
                nonlocal busy
                if busy and fn.__name__ == "set_arm":
                    busy = False
                    raise rm.LockTimeout()
                return original(note_store, instance, fn, **kwargs)

            def opening(*args, **kwargs):
                nonlocal opens
                opens += 1
                self.assertLessEqual(opens, 2)
                if opens == 2:
                    disarms.append(store.load()["leader"])
                identity = dataclasses.replace(self.identity, runtime_instance_id=f"engine{opens}")
                return mock.Mock(connect_identity=identity, call=call)

            def call(op, args, **kwargs):
                if op == "session.resume":
                    self.assertEqual(args["session_id"], "bound")
                    return dict(session_id=record.session_id, generation=str(record.generation),
                                project_id=record.project_id, seat_id=record.seat_id)
                if op == "session.doorbell-state":
                    clock.time.return_value = opens
                if op == "delivery.wait":
                    waits.append(store.load()["leader"])
                    if len(waits) == 1:
                        clock.time.return_value = 10  # publication retry, after the successful arm
                        return ApiDoorbellTests.answer()
                    if len(waits) in (2, 4):
                        return ApiDoorbellTests.answer()
                    if opens == 2:
                        rm._request_stop(signal.SIGTERM, None)
                    raise api.EndpointUnavailable("unknown")
                return {}

            with (
                mock.patch.object(rm, "time", clock),
                mock.patch.object(rm, "BACKOFF", 0),
                mock.patch.object(rm, "run_relay", return_value=({}, 1)),
                mock.patch.object(rm, "follow_window", return_value=win),
                mock.patch.object(rm, "stop_line"),
                tempfile.TemporaryFile(mode="w+") as output, contextlib.redirect_stdout(output),
                mock.patch.object(rm.NoteStore, "update_owner", delayed),
                mock.patch.object(pending_ends, "ReplayWorker"),
                mock.patch.object(api, "read_key_file", return_value=api.SeatKey("id", "fixture")),
                mock.patch.object(api, "read_ready_record", side_effect=[
                    (self.ready(record), "1" * 64), (self.ready(record), "2" * 64)]),
                mock.patch.object(api.ApiClient, "open", side_effect=opening),
            ):
                self.assertEqual(rm.follow(ns(host=host, session=store.session)), 0)
            self.assertFalse(busy, "first publication did not encounter a busy lock")
            snapshots[host] = (win.key, waits, disarms)

        for key, waits, disarms in snapshots.values():
            self.assertEqual((len(waits), len(disarms)), (5, 1))
            for index in (1, 3):
                self.assertIsNone(waits[index].get("arm"))
            self.assertFalse(waits[0].get("doorbell_armed"))
            self.assertFalse(disarms[0]["doorbell_armed"])
            self.assertIsNone(disarms[0].get("arm"))
            for i, leader in enumerate(waits[2::2], 1):
                self.assertTrue(leader["doorbell_armed"])
                self.assertIsNotNone(leader.get("arm"), "successful arm has no connection record")
                identity = dataclasses.replace(self.identity, runtime_instance_id=f"engine{i}")
                self.assertEqual(leader["arm"], dict(
                    window=key, session="bound", seat="seat@v3", generation=7,
                    armed_at=f"1970-01-01T00:00:0{i}.000Z", ready_sha256=str(i) * 64,
                    **dataclasses.asdict(identity)))


class HookMismatchTests(TmpEnv):
    warning = MismatchTests.line
    again = ("relay: this session's monitor stopped. Kit and engine match again. "
             "Ask the operator to restart this session.")
    arm = "follow --host codex --session sess"

    def setUp(self):
        super().setUp()
        import window_record

        rm = self.rm
        self.api = rm._session_api()
        self.good = matching_ready(self.api, "ready")
        self.bad = dataclasses.replace(self.good, schema_digest="other")
        self.record = window_record.WindowRecord("cx-sess", "codex", "sess", "seat", "a@v3", "p",
                                                 "key", "bound", 1, "ready", True, 1)
        self.rebind()
        self.store = rm.NoteStore("sess")
        self.args = ns(host="codex", session="sess", plugin_root=str(self.base))
        self.serial = 0
        self.local = threading.local()
        os.environ.update(CODEX_THREAD_ID="sess", ADT_CODEX_FORK="1")
        self.enterContext(mock.patch.object(rm, "read_payload", side_effect=lambda: self.local.payload))
        self.enterContext(mock.patch.object(rm, "FdSink", side_effect=lambda fd: self.local.sink))
        self.enterContext(mock.patch.object(rm, "emit_json", side_effect=self.output))
        self.enterContext(mock.patch.object(self.api, "read_key_file", return_value=self.api.SeatKey("id", "fixture")))
        self.enterContext(mock.patch.object(self.api, "read_ready_record", side_effect=self.read))
        self.enterContext(mock.patch.object(self.api.ApiClient, "open", side_effect=self.open))
        # These cases exercise the lock and hook ordering. T4 checks the actual bounded slot.
        if self._testMethodName != "test_bounded_stop":
            self.enterContext(inline_root_reads(rm))
        self.exit()

    def rebind(self, **changes):
        import window_record
        self.record = dataclasses.replace(self.record, **changes)
        window_record.write(self.record, home=pathlib.Path.home())

    def exit(self, reason="version-mismatch", *, changed=False):
        self.serial += 1
        instance = str(self.serial)
        digest = "0" * 64 if changed else hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
        leader = dict(instance=instance, doorbell=dict(loaded="verified", sha256=digest))
        self.store.update(lambda n: n.update(window=self.record.window_key, host="codex", leader=leader, stop_rearm=None))
        self.rm.record_own_exit(self.store, reason=reason, instance=instance, refused=self.record)
        self.assertEqual(self.store.load()["exit"]["reason"], reason)

    def output(self, doc):
        self.local.sink.write(json.dumps(doc).encode())
        return 0

    def read(self, path):
        local = self.local
        local.reads += 1
        self.assertEqual(path, self.record.ready_path)
        if local.mode == "missing":
            raise self.api.LocalRefusal("ready_file_invalid")
        if local.mode == "change" and local.reads == 2:
            return self.good, "0" * 64
        return (self.good if local.mode in ("match", "down") else self.bad,
                hashlib.sha256(local.mode.encode()).hexdigest())

    def open(self, ready, *, deadline):
        local, record = self.local, self.record
        local.opens += 1
        if ready is self.bad:
            raise self.api.LocalRefusal("ready_file_mismatch")
        self.assertIs(ready, self.good)
        if local.mode == "down":
            raise self.api.EndpointUnavailable("not_performed")
        if local.on_open:
            local.on_open()

        def call(op, args, **kwargs):
            if op == "session.resume":
                return dict(session_id=record.session_id, generation=str(record.generation),
                            project_id=record.project_id, seat_id=record.seat_id)
            if op == "delivery.list":
                local.events.append("claim")
                self.assertEqual(args["claim"], "true")
                if local.on_claim:
                    local.on_claim()
                return dict(rows=[dict(relay_id="r1", subject="test", sender="b")] if local.row else [])
            self.assertEqual(op, "delivery.acknowledge")
            self.assertIn("adt read r1", json.loads(bytes(local.sink.buf))["reason"])
            local.events.append("ack")
            return {"outcome": "first"}

        return types.SimpleNamespace(call=call, close=lambda: None)

    @contextlib.contextmanager
    def turn(self, mode, payload, *, row=False, on_open=None, on_claim=None, sink=None):
        local = self.local
        old = vars(local).copy()
        local.mode, local.payload = mode, payload
        local.on_open, local.on_claim = on_open, on_claim
        local.row, local.events = row, []
        local.reads = local.opens = 0
        local.sink = sink or self.rm.ByteSink()
        try:
            yield local
        finally:
            vars(local).clear()
            vars(local).update(old)

    def stop(self, mode="A", active=False, *, row=False, failure=False, **kwargs):
        payload = {} if active == "missing" else {"stop_hook_active": active}
        payload["session_id"] = self.args.session
        with self.turn(mode, payload, row=row, **kwargs) as turn:
            code = self.rm.drain(self.args)
            self.assertEqual(code, int(failure))
            if row:
                self.assertEqual(turn.events, ["claim"] if failure else ["claim", "ack"])
            if mode not in ("match", "down"):
                self.assertFalse(turn.events)
            if failure:
                return bytes(turn.sink.buf)
            doc = json.loads(bytes(turn.sink.buf))
            if not doc:
                self.assertEqual(doc, {})
                return ""
            self.assertEqual(doc["decision"], "block")
            return doc["reason"]

    def start(self, source, mode="match"):
        payload = {"session_id": self.args.session}
        if source is not None:
            payload["source"] = source
        with self.turn(mode, payload) as turn:
            self.assertEqual(self.rm.session_start(self.args), 0)
            return json.loads(bytes(turn.sink.buf))["hookSpecificOutput"]["additionalContext"]

    def status(self):
        with self.turn("missing", {}) as turn:
            try:
                code = self.rm.main(["status", "--host", "codex", "--session", "sess", "--json"])
            except (AttributeError, OSError, ValueError, TypeError) as exc:
                self.fail(f"status could not report damaged note: {type(exc).__name__}")
            self.assertEqual(code, 0)
            return json.loads(bytes(turn.sink.buf))

    def test_drain_warning_sequences(self):
        with self.turn("A", {"stop_hook_active": False}) as turn:
            self.assertEqual(self.rm.drain(self.args), 0)
            self.assertEqual(json.loads(bytes(turn.sink.buf)), {"decision": "block", "reason": self.warning})
            self.assertEqual((turn.opens, turn.reads), (0, 2))
        self.assertEqual([self.stop(x) for x in ("A", "B", "A")], ["", self.warning, ""])
        before = self.store.path.read_bytes()
        for mode in ("change", "missing"):
            self.assertEqual(self.stop(mode), "")
            self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual([self.stop(str(i)) for i in range(17)], [self.warning] * 17)
        self.assertEqual(self.stop("0"), "")
        self.store.update(lambda n: n.update(phase="unavailable"))
        first = self.store.load()["mismatch_warned"]
        self.assertEqual(len(first["digests"]), 19)
        self.assertEqual(self.status()["drain_warning"], "version-mismatch")
        self.assertEqual(self.stop("match"), self.again)
        self.assertIsNone(self.status()["drain_warning"])
        self.assertEqual(self.stop("A"), self.warning)
        self.rebind(generation=2)
        self.assertEqual(self.stop("A"), self.warning)
        self.rebind(session_id="other")
        self.assertEqual(self.stop("A"), self.warning)
        state = self.store.load()["mismatch_warned"]
        self.assertGreater(state["seq"], first["seq"])
        self.assertEqual(len(state["digests"]), 1)
        self.assertIsNone(state["pending"])

    def test_drain_warning_clear_order(self):
        self.assertEqual(self.stop(), self.warning)
        with mock.patch.object(self.rm.NoteStore, "save", side_effect=OSError("busy")):
            self.stop("match")
        self.assertEqual(self.status()["drain_warning"], "version-mismatch")
        self.assertEqual(self.stop(), "")
        self.stop("match")
        self.assertEqual(self.stop(), self.warning)

        def newer():
            self.assertEqual(self.stop("B"), self.warning)

        self.stop("match", on_open=newer)
        self.assertEqual(self.stop("B"), "", "a stale clear erased the newer warning")
        gate = threading.Barrier(2)
        def concurrent_stop():
            gate.wait(timeout=60)
            return self.stop("C")

        # This case observes serialization, independent of the speed of fsync.
        with (mock.patch.object(self.rm, "WRITE_BUDGET", 60.0),
              concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool):
            results = [pool.submit(concurrent_stop) for _ in range(2)]
            self.assertCountEqual([task.result(timeout=60) for task in results], [self.warning, ""])

    def test_drain_owner_rule(self):
        rm = self.rm
        for i, held in enumerate((None, True)):
            before = self.store.path.read_bytes()
            with (mock.patch.object(rm, "_window_has_doorbell", return_value=held),
                  mock.patch.object(rm.NoteStore, "state_lock", side_effect=AssertionError("early lock")),
                  mock.patch.object(rm.NoteStore, "save", side_effect=AssertionError("early save"))):
                self.assertEqual(self.stop(str(i)), "")
            self.assertEqual(self.store.path.read_bytes(), before)
            self.assertEqual(self.stop(str(i)), self.warning)
            self.assertEqual(self.stop(str(i)), "")
            before = self.store.path.read_bytes()
            with mock.patch.object(rm, "_window_has_doorbell", return_value=held):
                with self.store.state_lock():
                    self.assertEqual(self.stop("timeout"), "")
                with mock.patch.object(rm.NoteStore, "save", side_effect=OSError()):
                    self.assertEqual(self.stop("save"), "")
            self.assertEqual(self.store.path.read_bytes(), before)
        for i, held in enumerate((None, True)):
            mode = f"later-{i}"
            before = self.store.path.read_bytes()
            with mock.patch.object(rm, "_window_has_doorbell", side_effect=[False, held]):
                self.assertEqual(self.stop(mode), "")
            self.assertEqual(self.store.path.read_bytes(), before)
            self.assertEqual(self.stop(mode), self.warning)
            self.assertEqual(self.stop(mode), "")
        with self.store.state_lock():
            self.assertEqual(self.stop("timeout"), self.warning)
        with mock.patch.object(os, "replace", side_effect=OSError("save failed")):
            self.assertEqual(self.stop("save"), self.warning)
        self.exit("terminated")
        with mock.patch.object(rm, "_window_has_doorbell", return_value=None):
            self.assertEqual(self.stop("other"), self.warning)

    def test_drain_note_states(self):
        path = self.store.path
        path.unlink()
        self.assertNotIn(self.arm, self.stop("match", row=True))
        self.assertNotIn(self.arm, self.stop("match", row=True))
        self.assertFalse(path.exists())
        self.assertEqual(self.stop(), self.warning)
        self.assertEqual(self.stop(), "")
        for raw in (b"{", b"[]", b'{"exit":null}'):
            path.write_bytes(raw)
            unreadable = raw.startswith(b'{"')
            with contextlib.ExitStack() as stack:
                if unreadable:
                    reader = self.rm.doorbell_note
                    real = reader.read_note

                    def read(p):
                        return reader.Unreadable(PermissionError()) if p == path else real(p)
                    stack.enter_context(mock.patch.object(reader, "read_note", read))
                self.assertEqual(self.status()["leader"]["alive"], "unknown")
                self.assertEqual(self.stop(), "")
                line = self.stop("match", row=True)
                self.assertIn("adt read r1", line)
                self.assertNotIn(self.arm, line)
                self.assertNotIn(self.again, line)
                self.assertEqual(path.read_bytes(), raw)
                if unreadable:
                    with self.assertRaises(PermissionError):
                        self.store.update(lambda n: n.update(host="codex"))
                else:
                    self.store.update(lambda n: n.update(host="codex"))
                    self.assertEqual(json.loads(path.read_bytes())["host"], "codex")
        sink = self.rm.ByteSink()
        with mock.patch.object(sink, "write", side_effect=BrokenPipeError()):
            self.assertEqual(self.stop("match", row=True, sink=sink, failure=True), b"")

    def test_drain_warning_bound(self):
        rm = self.rm
        for mode in ("busy", "save"):
            with (self.store.state_lock() if mode == "busy"
                  else mock.patch.object(rm.NoteStore, "save", side_effect=OSError("failure"))):
                self.assertEqual(self.stop(mode, False), self.warning)
                for active in (True, "missing", None, 0, "false"):
                    self.assertEqual(self.stop(mode, active), "")
                self.assertEqual(self.stop(mode, False), self.warning)
            # P4: recovery within a turn can show a second warning, then none.
            self.assertEqual(self.stop(mode, True), self.warning)
            self.assertEqual(self.stop(mode, True), "")
        save = rm.NoteStore.save
        def fail_second(store, note):
            if note["mismatch_warned"]["pending"] is None:
                raise OSError("final save")
            save(store, note)
        with mock.patch.object(rm.NoteStore, "save", fail_second):
            self.assertEqual(self.stop("after"), self.warning)
        self.assertIsNotNone(self.store.load()["mismatch_warned"]["pending"])
        self.assertEqual(self.stop("after", True), "")
        self.assertEqual(self.stop("after"), self.warning)

    def test_incomplete_warning(self):
        rm = self.rm
        sink = rm.ByteSink()
        write = sink.write
        def partial(data):
            if sink.buf:
                raise BrokenPipeError()
            return write(data[:3])
        with mock.patch.object(sink, "write", side_effect=partial):
            self.assertEqual(self.stop("short", sink=sink, failure=True), b'{"d')
        self.assertIsNotNone(self.store.load()["mismatch_warned"]["pending"])
        self.assertEqual(self.stop("short"), self.warning)
        clock = mock.Mock(wraps=time)
        now = [0]
        clock.monotonic.side_effect = lambda: now[0]
        clock.sleep.side_effect = lambda dt: now.__setitem__(0, now[0] + dt)
        sink = rm.ByteSink()
        with (mock.patch.object(rm, "time", clock), mock.patch.object(sink, "write", return_value=0),
              mock.patch.object(sink, "wait_writable", side_effect=clock.sleep)):
            self.assertEqual(self.stop("late", sink=sink, failure=True), b"")
        self.assertLessEqual(now[0], 5.0)
        self.assertIsNotNone(self.store.load()["mismatch_warned"]["pending"])
        self.assertEqual(self.stop("late"), self.warning)

    def test_session_start_table(self):
        for changed in (False, True):
            self.exit(changed=changed)
            for source in ("startup", "resume", "compact", "clear", "fork", "other", None):
                for mode in ("A", "match", "change", "missing", "down"):
                    text = self.start(source, mode)
                    recovery = source in ("compact", "clear", "fork")
                    self.assertEqual(self.warning in text, mode == "A")
                    self.assertNotIn(self.arm, text)
                    self.assertEqual(self.again in text, recovery and mode == "match")
                    self.assertNotIn("notice_shown", self.store.load()["exit"])
            for held in (True, None):
                with mock.patch.object(self.rm, "_window_has_doorbell", return_value=held):
                    for mode, source in (("A", "resume"), ("match", "resume"), ("match", "compact")):
                        text = self.start(source, mode)
                        self.assertFalse(any(word in text for word in (self.arm, self.warning, self.again)))
        self.exit("terminated")
        self.assertNotIn(self.arm, self.start("compact", "A"))

    def test_stop_match_again_once_per_exit(self):
        for active in (True, "missing", 0):
            self.assertEqual(self.stop("match", active), "")
        self.assertEqual(self.stop("match"), self.again)
        self.assertTrue(self.store.load()["exit"]["notice_shown"])
        self.assertNotIn(self.arm, self.start("resume"))
        self.assertEqual(self.stop("match"), "")
        self.exit()
        self.assertNotIn(self.arm, self.start("resume"))
        self.assertEqual(self.stop("match"), self.again)
        self.assertEqual(self.stop("match"), "")
        with self.store.state_lock():
            self.assertEqual(self.stop("match"), "")
        for source in ("compact", "clear"):
            self.exit()
            self.assertIn(self.again, self.start(source))
            self.assertEqual(self.stop("match"), self.again)
            self.assertIn(self.again, self.start(source))
            self.assertEqual(self.stop("match"), "")
        self.exit()
        self.assertEqual(self.stop("down"), "")
        self.assertEqual(self.stop("change"), "")
        sink = self.rm.ByteSink()
        write = sink.write
        def short(data):
            if sink.buf:
                raise BrokenPipeError()
            self.assertIn(self.again.encode(), data)
            return write(data[:4])
        with mock.patch.object(sink, "write", side_effect=short):
            self.assertEqual(self.stop("match", sink=sink, failure=True), b'{"de')
        self.assertNotIn("notice_shown", self.store.load()["exit"])
        self.assertEqual(self.stop("match"), self.again)
        self.exit()
        with mock.patch.object(self.rm.NoteStore, "save", side_effect=OSError("failed mark")):
            self.assertEqual(self.stop("match"), self.again)
            self.assertEqual(self.stop("match", True), "")
        self.assertEqual(self.stop("match"), self.again)
        self.assertEqual(self.store.load()["exit"]["reason"], "version-mismatch")

    def test_no_stop_arming_after_mismatch_exit(self):
        for mode in ("duplicate", "pending", "lock", "save"):
            self.exit()
            if mode == "pending":
                self.store.update(lambda n: n.update(mismatch_warned=dict(
                    binding=["bound", 1], digests=[], seq=4, pending=hashlib.sha256(mode.encode()).hexdigest())))
            with contextlib.ExitStack() as stack:
                if mode == "lock":
                    stack.enter_context(self.store.state_lock())
                if mode == "save":
                    stack.enter_context(mock.patch.object(self.rm.NoteStore, "save", side_effect=OSError()))
                self.assertEqual(self.stop(mode, mode == "pending"), "" if mode == "pending" else self.warning)
            self.assertNotIn(self.arm, self.start("resume"))
            self.assertNotIn(self.arm, self.stop(mode, True))
            self.assertEqual(self.stop("match"), self.again)
            self.assertIsNone(self.store.load()["stop_rearm"])
            self.assertNotIn(self.arm, self.start("resume"))
        self.exit("terminated")
        self.assertNotIn(self.arm, self.stop("match"))

    def test_relays_independent_of_hints(self):
        def successor():
            self.store.update(lambda n: n.update(leader={"instance": "new", "doorbell_armed": True}, exit=None))

        for action in (successor, self.exit, lambda: self.rebind(generation=2)):
            self.exit()
            line = self.stop("match", row=True, on_claim=action)
            self.assertIn("adt read r1", line)
            self.assertNotIn(self.again, line)
            self.assertNotIn(self.arm, line)
        for held in (None, True):
            self.exit()
            with mock.patch.object(self.rm, "_window_has_doorbell", return_value=False) as holder:
                line = self.stop("match", row=True, on_claim=lambda: setattr(holder, "return_value", held))
                self.assertNotIn(self.again, line)
                self.assertNotIn(self.arm, line)
        for active in (True, "missing"):
            self.assertNotIn(self.again, self.stop("match", active, row=True))
        with self.store.state_lock():
            self.assertNotIn(self.again, self.stop("match", row=True))
        self.assertTrue(self.stop("match", row=True).endswith("\n" + self.again))
        self.assertNotIn(self.again, self.stop("match", row=True))
        # P5: before the stamp a newly acquired lock still looks absent.
        self.exit()
        lock = self.rm.WindowLock("cx-sess")
        self.assertTrue(lock.acquire())
        try:
            self.assertIn(self.again, self.stop("match", row=True))
        finally:
            lock.release()

    def test_nonobject_warning_status(self):
        self.store.update(lambda n: n.update(mismatch_warned="damaged"))
        self.assertIsNone(self.status()["drain_warning"])

    def test_failed_note_observation(self):
        reader = self.rm.doorbell_note
        with mock.patch.object(reader, "read_note", return_value=reader.Unreadable(PermissionError())):
            self.assertEqual(self.status()["leader"]["alive"], "unknown")
        with mock.patch.object(self.rm, "bounded_root_call", return_value=self.rm.RootResult("stalled")):
            self.assertEqual(self.status()["leader"]["alive"], "unknown")

    def test_cache_named_file(self):
        for name in ("hooks", "tools"):
            (self.base / name).mkdir()
        digest = self.rm._plugin_digest(self.base)
        self.assertIsNotNone(digest)
        (self.base / "tools/__pycache__").write_text("ignored")
        self.assertEqual(self.rm._plugin_digest(self.base), digest)

    def test_bounded_stop(self):
        # Worker threads do not share the per-turn test context.
        with mock.patch.object(self.api, "read_ready_record", return_value=(self.bad, "1" * 64)) as read:
            warning = self.stop()
            reads = read.call_count
        with mock.patch.object(self.api, "read_ready_record", return_value=(self.good, "2" * 64)) as read:
            line = self.stop("match", row=True)
            read.assert_called_once_with("ready")
        self.assertEqual(warning, self.warning)
        self.assertEqual(reads, 2)
        self.assertIn(self.again, line)

    def test_foreign_then_uncertain_never_arms(self):
        self.exit("terminated")
        before = self.store.path.read_bytes()
        for second in ((self.good, "2" * 64), (self.bad, "2" * 64),
                       self.api.LocalRefusal("ready_file_invalid")):
            with mock.patch.object(self.api, "read_ready_record", side_effect=[
                (self.bad, "1" * 64), second,
            ]) as read:
                self.assertEqual(self.stop("change"), "")
                self.assertEqual(read.call_count, 2)
            self.assertEqual(self.store.path.read_bytes(), before)
        self.assertNotIn(self.arm, self.stop("missing"))

    def test_warning_status_tracks_binding(self):
        self.assertEqual(self.stop(), self.warning)
        saved = self.store.load()["mismatch_warned"]
        with mock.patch.object(self.rm.NoteStore, "save", side_effect=OSError("failed clear")):
            self.stop("match")
        self.assertEqual(self.status()["drain_warning"], "version-mismatch")
        self.rebind(generation=2)
        self.stop("match")
        self.assertIsNone(self.status()["drain_warning"])
        self.rebind(generation=1, session_id="different")
        self.assertIsNone(self.status()["drain_warning"])
        self.rebind(connected=False)
        self.assertEqual(self.status()["drain_warning"], "version-mismatch")
        self.assertEqual(self.store.load()["mismatch_warned"], saved)

    def distinct_ids(self):
        os.environ["CODEX_THREAD_ID"] = "thread"
        self.args.session = "host"
        self.rebind(window_key="cx-thread", host_session_id="host", session_id="service")
        self.store = self.rm.NoteStore("thread")
        self.exit()

    def test_match_again_needs_current_binding(self):
        self.distinct_ids()
        line = self.stop("match", row=True)
        self.assertIn("adt read r1", line)
        self.assertIn(self.again, line)
        self.assertTrue(self.store.load()["exit"]["notice_shown"])

        def no_notice(**kwargs):
            line = self.stop("match", row=True, **kwargs)
            self.assertIn("adt read r1", line)
            self.assertNotIn(self.again, line)
            self.assertNotIn("notice_shown", self.store.load()["exit"])

        self.exit()
        self.rebind(generation=2)
        no_notice()
        self.exit()
        changed = mock.Mock(side_effect=lambda: self.rebind(session_id="B"))
        no_notice(on_claim=changed)
        changed.assert_called_once_with()
        for invalid in (dict(instance=None), dict(inferred=True), dict(window_key="cx-other")):
            self.exit()
            self.store.update(lambda n: n["exit"].update(invalid))
            no_notice()

    def test_session_start_uses_observed_record(self):
        self.distinct_ids()
        observe = self.rm.watched_service_identity
        with mock.patch.object(self.rm, "watched_service_identity", wraps=observe) as calls:
            self.assertIn(self.again, self.start("compact"))
            self.assertEqual(calls.call_count, 1)
            self.assertEqual(calls.call_args.args[0], self.record)
        self.assertNotIn("notice_shown", self.store.load()["exit"])
        answered = []

        def after_answer(record, end):
            result = observe(record, end)
            answered.append((record.session_id, result[1]["answer"]))
            self.rebind(session_id="B", generation=2)
            self.exit()
            return result

        with mock.patch.object(self.rm, "watched_service_identity", side_effect=after_answer):
            self.assertNotIn(self.again, self.start("compact"))
        self.assertEqual(answered, [("service", "ok")])
        entry = self.store.load()["exit"]
        self.assertTrue(self.rm.doorbell_note.bound(entry))
        self.assertEqual(entry["session_id"], "B")
        self.assertNotIn("notice_shown", entry)

    def test_ordinary_hooks_make_no_recovery_probe(self):
        self.distinct_ids()
        with mock.patch.object(self.rm, "_window_has_doorbell", return_value=False) as probe:
            self.store.path.unlink()
            for reason in (None, *sorted(self.rm.doorbell_note.LOCAL_EXITS)):
                if reason:
                    self.exit(reason)
                self.assertEqual(self.stop("match", row=True),
                                 "relay: r1 from b: test — read it with adt read r1")
                status = self.start("clear")
                self.assertTrue(status.startswith("relay-monitor: "))
                self.assertFalse(any(line in status for line in (self.warning, self.again, "follow --host")))
                probe.assert_not_called()
            self.exit()
            self.assertIn(self.again, self.start("clear"))
            probe.assert_called_once()
            self.assertEqual(probe.call_args.args[0], "cx-thread")

    def test_real_mismatch_shows_after_a_rebind(self):
        self.distinct_ids()
        self.rebind(session_id="B", generation=2)
        with mock.patch.object(self.rm.time, "sleep"):
            self.assertIn(self.warning, self.start("startup", "A"))
            self.assertEqual(self.stop("A"), self.warning)
            self.assertEqual(self.stop("A"), "")
        self.assertEqual(self.store.load()["mismatch_warned"]["binding"], ["B", 2])

    def test_unusable_thread_gives_no_notice(self):
        self.distinct_ids()
        rm = self.rm
        host = rm.NoteStore("host")
        entry = self.store.load()["exit"]
        host.update(lambda n: n.update(exit=entry))
        real_store = rm.NoteStore
        for thread in ("x" * 129, "absent", "wrong"):
            os.environ["CODEX_THREAD_ID"] = thread
            if thread != "absent":
                self.rebind(window_key="cx-" + thread,
                            host_session_id="other" if thread == "wrong" else "host")
            files = set(self.base.rglob("*"))
            def checked_store(session, **kwargs):
                self.assertEqual(session, "host", "attempted a store for an unusable thread")
                return real_store(session, **kwargs)

            with mock.patch.object(rm, "NoteStore", side_effect=checked_store) as stores:
                if thread in ("absent", "wrong"):
                    self.assertEqual(self.stop("match"), "")
                else:
                    self.assertEqual(self.stop("match", row=True),
                                     "relay: r1 from b: test — read it with adt read r1")
                self.assertEqual(stores.call_args_list, [])
                self.assertNotIn(self.again, self.start("compact"))
                self.assertEqual([c.args[0] for c in stores.call_args_list], ["host"])
            self.assertEqual(set(self.base.rglob("*")), files)

    def test_positive_delivery_control(self):
        self.store.path.unlink()
        self.assertNotIn(self.arm, self.stop("match", row=True))
        self.assertNotIn(self.arm, self.stop("match", row=True))
        self.assertNotIn(self.arm, self.start("resume"))


class CompletedPageTests(TmpEnv):
    def setUp(self):
        super().setUp()
        import window_record
        from relay_engine import api_client

        self.api = api_client
        self.win = self.rm.window.Window("codex", "cx-psess", None, None, "psess", "thread")
        self.record = window_record.WindowRecord(
            window_key=self.win.key, host="codex", host_session_id="psess", seat_id="seat",
            seat_address="seat@project", project_id="project", key_path="key", session_id="session",
            generation=1, ready_path="ready", connected=True, written_at_ms=1)
        self.store = self.rm.NoteStore("psess")
        self.tick, self.wall = 100.0, 10000
        self.clock = self.enterContext(mock.patch.object(self.rm, "time", wraps=time))
        self.clock.monotonic.side_effect = lambda: self.tick
        self.clock.time_ns.side_effect = lambda: self.wall * 1_000_000
        self.clock.sleep.side_effect = AssertionError("unexpected sleep")

    def _read(self):
        return self.rm.doorbell_note.read_note(self.store.path).get("last_wait")

    def _stamp(self, at_ms):
        return dict(instance="owner", window_key=self.win.key, session_id=self.record.session_id,
                    generation=self.record.generation, at_ms=at_ms)

    def _drive(self, buffered):
        """Use the public turn of the actual owner, including its output and note file."""
        import pending_ends
        import window_record

        m = self.rm
        events, loops, saves = [], [], []
        started = time.perf_counter_ns()
        waits = 0

        def event(name):
            events.append((name, time.perf_counter_ns() - started, self._read()))

        class Client:
            def call(inner, op, args, *, deadline):
                nonlocal waits
                if op == "session.resume":
                    return dict(session_id="session", generation="1", seat_id="seat", project_id="project")
                if op == "session.doorbell-state":
                    return {}
                if op == "delivery.wait":
                    waits += 1
                    if waits == 1:
                        self.wall = 11000
                        event("answer-A")
                        rows = [ApiDoorbellTests.row(i) for i in (1, 2)] if buffered else []
                        return ApiDoorbellTests.answer(rows, bound="2")
                    if buffered and waits == 2:
                        self.assertEqual(args["timeout_ms"], "0")
                        self.wall = 18000
                        event("answer-B")
                        return ApiDoorbellTests.answer([ApiDoorbellTests.row(3)], bound="3", held="0")
                    event("next")
                    m._STOP_SIGNAL.append(signal.SIGTERM)
                    return ApiDoorbellTests.answer()
                row = args["relay_id"]
                if op == "delivery.claim":
                    event("claim-" + row)
                    if row == "relay-3":
                        self.tick += 2
                        self.wall = 20000
                    return {"claimed": "true"}
                self.assertEqual(op, "delivery.acknowledge")
                event("ack-" + row)
                return {"outcome": "first"}

            def close(inner):
                pass

        def first(*args, **kwargs):
            self.wall = 14000
            event("callback")

        class Sink(m.FdSink):
            frames = 0

            def write(inner, data):
                if inner.frames == 0 and data.startswith(b"relay:"):
                    count = super().write(data[:7])
                    event("partial")
                    return count
                return super().write(data)

            def flush(inner):
                inner.frames += 1
                event("flush-" + str(inner.frames))
                if inner.frames == 1:
                    self.tick += 5.5

        original, save = m._ApiDoorbell, m.NoteStore.save

        def loop(*args, **kwargs):
            item = original(*args, **kwargs)
            item.now = lambda: self.tick
            loops.append(item)
            return item

        def record_save(store, note):
            previous = self._read() if store.path.exists() else None
            save(store, note)
            if note.get("last_wait") != previous:
                saves.append([page.wait_number for page in loops[-1].pages])
                event("saved")

        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        with (
            os.fdopen(writer, "w") as stream, contextlib.redirect_stdout(stream),
            mock.patch.object(m, "follow_window", return_value=self.win),
            mock.patch.object(m, "WindowLock") as lock,
            mock.patch.object(m, "process_start_time", return_value="fixture"),
            mock.patch.object(m, "leader_record", return_value=dict(pid=1, start_time="fixture", instance="owner")),
            mock.patch.object(m, "_STOP_SIGNAL", []),
            mock.patch.object(m, "_follow_wait", side_effect=AssertionError("unexpected retry")),
            mock.patch.object(m, "_ApiDoorbell", side_effect=loop),
            mock.patch.object(m, "_announce_armed", side_effect=first),
            mock.patch.object(m, "FdSink", Sink),
            mock.patch.object(m.NoteStore, "save", record_save),
            mock.patch.object(pending_ends, "ReplayWorker"),
            mock.patch.object(window_record, "read_checked", return_value=self.record),
            mock.patch.object(window_record, "write", side_effect=AssertionError("unexpected binding write")),
            mock.patch.object(self.api, "read_key_file", return_value=self.api.SeatKey("fixture", "secret")),
            mock.patch.object(self.api, "read_ready_record", return_value=("ready", "1" * 64)),
            mock.patch.object(self.api.ApiClient, "open", return_value=Client()),
        ):
            lock.return_value.holder_instance.return_value = "owner"
            self.assertEqual(m._follow(types.SimpleNamespace(host="codex"), "psess"), 0)
        return events, saves

    def test_empty_page_records_reply_before_next_wait(self):
        events, saves = self._drive(False)
        self.assertIsNotNone(events[-1][2], "missing last_wait for completed empty page")
        self.assertEqual(events[-1][2], self._stamp(11000))
        self.assertEqual([name for name, _, _ in events], ["answer-A", "callback", "saved", "next"])
        self.assertEqual(saves, [[]])

    def test_queued_read_keeps_first_page_time(self):
        events, saves = self._drive(True)
        observed = {name: stamp for name, _, stamp in events}
        self.assertIsNotNone(observed["claim-relay-3"], "missing last_wait at queued page claim")
        self.assertEqual(saves, [[2], []])
        self.assertEqual([name for name, _, _ in events], [
            "answer-A", "callback", "claim-relay-1", "partial", "flush-1", "ack-relay-1",
            "answer-B", "claim-relay-2", "flush-2", "ack-relay-2", "saved",
            "claim-relay-3", "flush-3", "ack-relay-3", "saved", "next"])
        self.assertEqual([stamp for _, _, stamp in events],
                         [None] * 10 + [self._stamp(11000)] * 4 + [self._stamp(18000)] * 2)
        print("A7 completed writes", len(saves), "elapsed_ns", [(k, t) for k, t, _ in events])

    def _owner(self):
        self.store.update(lambda n: n.update(window=self.win.key, leader={"instance": "owner"}))
        self.binding = self.record
        self.stopped = False
        self.writer = self.rm._LastWaitWriter(self.store, "owner", lambda: self.binding, lambda: "terminated" if self.stopped else None)
        self.save = self.enterContext(mock.patch.object(self.store, "save", wraps=self.store.save))
        self.lines = []
        self.replies = []
        self.answers = []

        def call(op, args, *, deadline):
            if op == "delivery.wait":
                return self.answers.pop(0)
            expected, reply = self.replies.pop(0)
            self.assertEqual(op, "delivery." + expected)
            if isinstance(reply, Exception):
                raise reply
            return reply

        self.client = types.SimpleNamespace(call=call)
        self.loop = self._attach()
        self._page()
        self.assertEqual(self._read(), self._stamp(10000))
        self.tick += 5
        self.wall += 5000
        self.save.reset_mock()

    def _attach(self):
        return self.rm._ApiDoorbell(self.client, "owner", self.lines.append, now=lambda: self.tick,
                                    record=self.binding, on_complete=self.writer)

    def _page(self, *ids):
        self.answers.append(ApiDoorbellTests.answer([ApiDoorbellTests.row(i) for i in ids], bound="9"))
        self.loop.ring()

    def _refusal(self, kind):
        return self.api.ApiErrorValue("E_API_CONFLICT", "conflict", {"kind": kind}, "retry")

    def test_idle_burst_and_reattach_share_one_success_clock(self):
        self._owner()
        original = self.store.save

        def slow(note):
            original(note)
            self.tick += 0.5

        with mock.patch.object(self.store, "save", side_effect=slow):
            self._page()
        self.assertEqual(self._read(), self._stamp(15000))
        self.assertEqual(self.save.call_count, 1)
        self.binding = dataclasses.replace(self.record, session_id="second", generation=2)
        self.loop = self._attach()
        for tick, wall in ((105.5, 16000), (107.499, 90000), (107.5, 14000)):
            self.tick, self.wall = tick, wall
            self.replies.extend([("claim", {"claimed": "true"}), ("acknowledge", {"outcome": "first"})])
            self._page(1)
            if tick < 107.5:
                self.assertEqual(self._read(), self._stamp(15000))
                self.assertEqual(self.save.call_count, 1)
        self.assertEqual(self._read(), dict(self._stamp(14000), session_id="second", generation=2))
        self.assertEqual((len(self.lines), self.save.call_count), (3, 2))

    def test_busy_and_failed_saves_do_not_move_the_cap(self):
        self._owner()
        before = self.store.path.read_bytes()
        files = set(self.store.path.parent.iterdir())
        with self.rm.NoteStore("psess").state_lock():
            self._page()
        self.save.assert_not_called()
        self.assertEqual(self.store.path.read_bytes(), before)
        self.wall += 1
        with mock.patch.object(self.rm.os, "replace", side_effect=OSError("cannot replace")) as replace:
            self._page()
        replace.assert_called_once()
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual(set(self.store.path.parent.iterdir()), files)
        self.wall += 1
        self._page()
        self.assertEqual(self.save.call_count, 2)
        self.assertEqual(self._read(), self._stamp(15002))

    def test_completed_page_rechecks_binding_window_and_leader(self):
        self._owner()
        for change in ("other", "lost", "stop", "window", "leader"):
            with self.subTest(change=change):
                self.binding, self.stopped = self.record, False
                self.answers.append(ApiDoorbellTests.answer())
                self.loop._read_page(0)
                if change == "other":
                    self.binding = dataclasses.replace(self.record, generation=2)
                elif change == "lost":
                    self.binding = None
                elif change == "stop":
                    self.stopped = True
                else:
                    self.rm.NoteStore("psess").update(lambda n: n.update(
                        window="other" if change == "window" else self.win.key,
                        leader={"instance": "next" if change == "leader" else "owner"}))
                before = self.store.path.read_bytes()
                self.loop.ring()
                self.save.assert_not_called()
                self.assertEqual(self.store.path.read_bytes(), before)

    def test_interrupted_flush_never_publishes(self):
        self._owner()
        self.replies.append(("claim", {"claimed": "true"}))

        def partial(line):
            self.lines.append(line[:7])
            raise self.rm._DoorbellStopped()

        self.loop.emit = partial
        with self.assertRaises(self.rm._DoorbellStopped):
            self._page(1)
        self.assertFalse(self.loop.pages[0].awaiting_ack)
        self.assertEqual(len(self.lines[0]), 7)
        self.save.assert_not_called()
        self.assertEqual(self._read(), self._stamp(10000))

    def test_retry_confirms_original_stamp_without_reprinting(self):
        self._owner()
        self.replies.extend([("claim", {"claimed": "true"}),
                             ("acknowledge", self.api.EndpointUnavailable("unknown")),
                             ("acknowledge", {"outcome": "repeat"})])
        with self.assertRaises(self.api.EndpointUnavailable):
            self._page(1)
        self.save.assert_not_called()
        self.wall += 800
        self.loop.ring()
        self.assertEqual(len(self.lines), 1)
        self.assertEqual(self._read(), self._stamp(15000))
        self.save.assert_called_once()

    def test_unproved_pages_can_outlast_the_heard_interval(self):
        self._owner()
        claimed = ("claim", {"claimed": "true"})
        for ids, attempts in (
            ([1], [("claim", self._refusal("claim_held"))]),
            ([1], [claimed, ("acknowledge", self._refusal("not_a_recipient"))]),
            ([1], [claimed, ("acknowledge", {"outcome": "stale"})]),
            ([1, 1], [claimed, ("acknowledge", {"outcome": "first"})]),
        ):
            self.replies.extend(attempts)
            self._page(*ids)
            self.tick += 5
            self.wall += 5000
            self.assertFalse(self.loop.pages)
            self.assertFalse(self.replies)
            self.save.assert_not_called()
        self.assertEqual(len(self.lines), 3)
        self.assertGreater(self.wall - self._read()["at_ms"], 10000)
        self.assertEqual(self._read(), self._stamp(10000))

    def test_ambiguous_first_page_and_abandoned_queue_do_not_publish(self):
        self._owner()
        for first in (True, False):
            if first:
                self.loop = self._attach()
            self.replies.extend([("claim", {"claimed": "true"}),
                                 ("acknowledge", self.api.EndpointUnavailable("unknown")),
                                 ("acknowledge", self._refusal("claim_not_held"))])
            with self.assertRaises(self.api.EndpointUnavailable):
                self._page(1)
            if not first:
                self.answers.append(ApiDoorbellTests.answer())
                self.loop._read_page(0)
            self.loop.ring()
            self.assertFalse(self.loop.pages)
            self.save.assert_not_called()
        self.assertEqual(self._read(), self._stamp(10000))


class FollowerDriver:
    def run_follower(self, responses, *, read_record=None, on_reply=None, on_pause=None, open_fault=None,
                     on_retry=None, on_disarmed=None, on_armed=None, on_first_wait=None,
                     lose_window_on_off=False):
        trace = self.trace
        replies = iter(responses)
        exits = []
        idle = []
        pauses = []

        def refused(record, reason, line):
            self.assertFalse(exits)
            exits.append((reason, line))
            return True

        def stop():
            if lose_window_on_off and any(t[0] == "session.doorbell-state" and t[1]["state"] == "off"
                                          for t in trace):
                return "window-gone"
            return "terminated" if len(idle) >= 3 else None

        class Worker:
            def __init__(self, *, client_factory, home, clock):
                self.factory = client_factory

            def start(self):
                trace.append(("replay-start",))

            def cancel(self):
                trace.append(("replay-cancel",))

        class Client:
            def call(self, op, args, *, deadline):
                trace.append((op, dict(args)))
                response = next(replies)
                if on_reply is not None:
                    on_reply(op, response)
                if isinstance(response, Exception):
                    raise response
                return response

            def close(self):
                trace.append(("close",))

        def open_client(ready, *, deadline):
            trace.append(("open", ready))
            if open_fault is not None and sum(t[0] == "open" for t in trace) == 1:
                raise open_fault
            return Client()

        def pause():
            pauses.append(None)
            self.assertLess(len(pauses), 16, "unbounded retry")
            if exits:
                idle.append(len(trace))
                return
            trace.append(("pause",))
            if on_pause is not None:
                on_pause()

        import pending_ends
        with (
            mock.patch.object(self.api, "read_key_file",
                              return_value=self.api.SeatKey("key-id", "fixture")),
            mock.patch.object(self.api, "read_ready_record", return_value=("ready-file", "1" * 64)),
            mock.patch.object(self.api.ApiClient, "open", side_effect=open_client),
            mock.patch.object(pending_ends, "ReplayWorker", Worker),
        ):
            result = self.m._serve_api_doorbell(
                self.record, "instance", lambda line: trace.append(("line", line)),
                stop, home=pathlib.Path("."), pause=pause, read_record=read_record,
                on_retry=on_retry, on_disarmed=on_disarmed, on_armed=on_armed,
                on_first_wait=on_first_wait, on_refused=refused)
        if not exits:
            # A mismatched resume is local. Only that case can return without a test stop.
            self.assertEqual([event[0] for event in trace], ["open", "session.resume", "close"])
            return result
        if lose_window_on_off:
            self.assertEqual(result[0], "window-gone")
            self.assertEqual(idle, [])
        else:
            self.assertEqual(result, ("terminated", None))
            self.assertEqual(idle, [len(trace)] * 3)
        return exits[0]


class ArmedLineTests(FollowerDriver, TmpEnv):
    def setUp(self):
        super().setUp()
        import window_record
        from relay_engine import api_client

        self.m = self.rm
        self.api = api_client
        self.trace = []
        self.home = pathlib.Path.home()
        self.store = self.m.NoteStore("psess")
        self.record = window_record.WindowRecord(
            window_key="cx-psess", host="codex", host_session_id="psess", seat_id="seat",
            seat_address="seat@project", project_id="project", key_path="key", session_id="session",
            generation=1, ready_path="ready", connected=True, written_at_ms=1)
        self.store.update(lambda n: n.update(window=self.record.window_key, leader={"instance": "instance"}))
        self.publish(self.record)
        self.reader, writer = os.pipe()
        self.addCleanup(os.close, self.reader)
        self.addCleanup(os.close, writer)
        os.set_blocking(self.reader, False)
        self.sink = self.m.FdSink(writer)

    def publish(self, record):
        import store_lock
        import window_record

        with store_lock.held(store_lock.WINDOWS, home=self.home, deadline=None):
            window_record.write(record, home=self.home)

    def serve(self, *, on_reply=None, arrivals=False):
        record = self.record
        resumed = dict(session_id=record.session_id, generation=str(record.generation),
                       seat_id=record.seat_id, project_id=record.project_id)
        ended = self.api.ApiErrorValue("E_API_AUTH", "refused", {"kind": "session_not_current"}, "retry")
        replies = [resumed, {}]
        for handle in ("1", "2"):
            row = dict(relay_id=handle, sender="operator", subject="notice")
            replies.append(dict(rows=[row] if arrivals else [], more="0", newest_handle=handle, held="0"))
            if arrivals:
                replies.extend([{"claimed": "true"}, {"outcome": "first"}])
        replies.extend([ended, {}])

        def confirm(served):
            self.assertEqual(served, record)
            self.trace.append(("first",))
            self.m._announce_armed(self.store, self.sink, served, "instance", lambda: None, home=self.home)

        self.trace.clear()
        self.run_follower(replies, on_reply=on_reply, on_first_wait=confirm)
        self.assertEqual(self.trace.count(("first",)), 1)
        if arrivals:
            order = [item[0] for item in self.trace if item[0] in
                     ("first", "delivery.claim", "line", "delivery.acknowledge")]
            self.assertEqual(order, ["first"] + ["delivery.claim", "line", "delivery.acknowledge"] * 2)
            self.assertEqual([x[1]["relay_id"] for x in self.trace if x[0] == "delivery.acknowledge"],
                             ["1", "2"])

    def no_frame(self):
        with self.assertRaises(BlockingIOError):
            os.read(self.reader, 65536)

    def one_frame(self):
        expected = f"relay-monitor: armed for {self.record.seat_address}\n".encode()
        self.assertEqual(os.read(self.reader, 65536), expected)
        self.no_frame()
        self.assertEqual(self.store.load()["u3"]["state"], "printed")

    def test_changed_during_arm_is_not_confirmed(self):
        def change(op, reply):
            if op == "session.doorbell-state" and reply == {}:
                self.publish(dataclasses.replace(self.record, written_at_ms=2))

        self.serve(on_reply=change)
        self.no_frame()

    def check_retry(self, replace):
        import fcntl
        import window_record
        from relay_engine import account_layout

        next_record = dataclasses.replace(self.record, session_id="next", generation=2)
        directory = os.open(account_layout.windows(self.home), os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, directory)
        wait = self.sink.wait_writable
        write = os.write
        attempts = []
        turns = []
        reads = []
        read = window_record.read

        def writable(seconds):
            # Each wait, including the retry, must be outside both locks.
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(directory, fcntl.LOCK_UN)
            with self.store.state_lock(timeout=60):
                self.assertEqual(self.store.load()["u3"]["state"], "reserved")
            turns.append(len(attempts))
            if replace and attempts:
                self.publish(next_record)
            return wait(seconds)

        def current(key, *, home):
            with self.assertRaises(BlockingIOError):
                fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            reads.append(len(turns))
            return read(key, home=home)

        def blocked(fd, data):
            if fd != self.sink.fd:
                return write(fd, data)
            # A parallel connect cannot enter WINDOWS between the read and this write.
            with self.assertRaises(BlockingIOError):
                fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(reads[-1], len(turns))
            attempts.append(data)
            if len(attempts) == 1:
                raise BlockingIOError(errno.EAGAIN, "not writable")
            return write(fd, data)

        with (mock.patch.object(self.sink, "wait_writable", writable),
              mock.patch.object(window_record, "read", current),
              mock.patch.object(os, "write", blocked)):
            self.serve()
        self.assertEqual(turns, [0, 1])
        self.assertEqual(reads, [1, 2])
        self.assertEqual(attempts, [b"relay-monitor: armed for seat@project\n"] * (1 if replace else 2))
        if replace:
            self.no_frame()
            self.record = next_record
            self.serve()
        self.one_frame()
        self.serve()
        self.no_frame()

    def test_zero_write_retries_only_for_unchanged_record(self):
        self.check_retry(False)

    def test_record_change_between_attempts_drops_old_line_until_new_answer(self):
        self.check_retry(True)

    def test_encoded_limit_includes_lf(self):
        length = select.PIPE_BUF - len("relay-monitor: armed for é\n".encode())
        for delta in (0, -1):
            self.record = dataclasses.replace(self.record, generation=1 - delta,
                                              seat_address="é" + "s" * (length + delta))
            self.publish(self.record)
            self.serve(arrivals=True)
            if delta == 0:
                self.no_frame()
            else:
                self.one_frame()

    def test_blocking_pipe_keeps_arrivals(self):
        os.set_blocking(self.sink.fd, True)
        self.serve(arrivals=True)
        self.no_frame()

    def test_regular_file_keeps_arrivals(self):
        with tempfile.TemporaryFile(dir=self.base) as stream:
            self.sink = self.m.FdSink(stream.fileno())
            self.serve(arrivals=True)
            self.assertEqual(stream.tell(), 0)

    def test_failed_reservation_keeps_arrivals_and_does_not_try_a_later_page(self):
        with mock.patch.object(self.store, "save", side_effect=OSError("save failed")) as save:
            self.serve(arrivals=True)
        save.assert_called_once()
        self.no_frame()
        self.assertNotIn("u3", self.store.load())

    def test_stale_owner_never_saves(self):
        store_type = self.rm.NoteStore
        update = store_type.update_owner
        seen = set()

        def check(store, instance, fn, **kwargs):
            site = fn.__name__
            original = store.load()
            for exited in (False, True):
                successor = self.rm.default_note()
                if exited:
                    successor["exit"] = dict(instance="next", reason="terminated")
                else:
                    successor["leader"] = dict(instance="next")
                with store.state_lock():
                    store._write(successor)
                before = store.path.read_bytes(), store.path.stat().st_ino
                with mock.patch.object(store, "save", wraps=store.save) as save:
                    update(store, instance, fn, **kwargs)
                self.assertEqual(save.call_count, 0, (site, exited))
                self.assertEqual((store.path.read_bytes(), store.path.stat().st_ino), before, (site, exited))
                seen.add(site)
            with store.state_lock():
                store._write(original)
            return update(store, instance, fn, **kwargs)

        with mock.patch.object(store_type, "update_owner", check):
            self.serve()
            owner = DoorbellOwner(self.rm)
            owner.run("refuse-wait")
            owner.write(owner.a)
            owner.store.update(lambda n: n.update(u3={"state": "suppressed"}))
            resolve = self.rm.resolve_binding
            first = [True]

            def initially_missing(*args, **kwargs):
                if first:
                    first.pop()
                    return None
                return resolve(*args, **kwargs)

            with mock.patch.object(self.rm, "resolve_binding", side_effect=initially_missing):
                owner.run("mismatch", instance="new")
        self.assertTrue({"reserve", "mark_printed", "bind_pending", "set_refusal",
                         "set_retry", "set_arm"} <= seen, seen)

    def test_successor_entry_survives_a_late_printed_update(self):
        successor = dict(instance="next", state="reserved", window_key=self.record.window_key,
                         session_id="next", generation=2)
        update = self.store.update_owner
        fired = []

        def take_over(instance, fn, *args, **kwargs):
            if fn.__name__ == "mark_printed":
                fired.append(instance)
                self.store.update(lambda n: n.update(leader={"instance": "next"}, u3=successor))
            return update(instance, fn, *args, **kwargs)

        with mock.patch.object(self.store, "update_owner", take_over):
            self.serve()
        self.assertEqual(len(fired), 1)
        self.assertEqual(os.read(self.reader, 65536), b"relay-monitor: armed for seat@project\n")
        self.assertEqual(self.store.load()["u3"], successor)


F1 = "relay: session not current. Follow the reconnect section of your role instructions."


class ApiFollowerTests(FollowerDriver, unittest.TestCase):
    def setUp(self):
        self.m = load_script()
        self.assertTrue(hasattr(self.m, "_serve_api_doorbell"), "API follower is absent")
        from relay_engine import api_client
        self.api = api_client
        self.trace = []
        self.record = types.SimpleNamespace(key_path="key", ready_path="ready", session_id="session",
                                            generation=1, seat_id="seat", project_id="project",
                                            seat_address="seat@project", window_key="cx-test")
        self.resumed = dict(session_id="session", generation="1", seat_id="seat", project_id="project")
        self.replaced = self.api.ApiErrorValue("E_API_AUTH", "refused", {"kind": "session_replaced"}, "retry")
        self.ended = self.api.ApiErrorValue("E_API_AUTH", "refused", {"kind": "session_not_current"}, "retry")

    def _idle_case(self, cause, reason, line, *, operation="wait", reconnect=False, host="codex"):
        import pending_ends
        import window_record

        m, api = self.m, self.api
        home = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        use_account(self, home)
        win = m.window.Window(host, "cx-psess", None, None, "psess", "thread")
        old = window_record.WindowRecord(
            window_key=win.key, host=host, host_session_id="psess", seat_id="seat",
            seat_address="seat@project", project_id="project", key_path="key", session_id="session",
            generation=1, ready_path="ready", connected=True, written_at_ms=1)
        new = dataclasses.replace(old, session_id="next", generation=2)
        current = old
        empty = dict(rows=[], more="0", held="0", newest_handle="0")
        refused = api.ApiErrorValue("E_API_AUTH", "auth", {"kind": cause}, "retry")
        calls, workers, polls, reports = [], [], [], []
        displaced = operation == "resume"
        prior_waits = 0
        next_waits = 0
        store = None

        class Worker:
            def __init__(inner, **kwargs):
                workers.append(inner)
                inner.events = []

            def start(inner):
                inner.events.append("start")

            def cancel(inner):
                inner.events.append("cancel")

        class Client:
            def call(inner, op, args, *, deadline):
                nonlocal prior_waits, next_waits, displaced
                calls.append(op)
                if op == "session.resume":
                    self.assertEqual(args["session_id"], current.session_id)
                    if operation == "resume":
                        return refused
                    return dict(self.resumed, session_id=current.session_id, generation=str(current.generation))
                if op == "session.doorbell-state":
                    reports.append((args["state"], args.get("reason")))
                    return refused if args["state"] == "off" else {}
                self.assertEqual(op, "delivery.wait")
                if current == new:
                    next_waits += 1
                    if next_waits == 1:
                        self.assertEqual(store.load()["exit"]["session_id"], "session")
                    else:
                        self.assertIsNone(store.load()["exit"])
                        self.assertTrue(store.load()["leader"]["doorbell_armed"])
                        m._STOP_SIGNAL.append(signal.SIGTERM)
                    return empty
                prior_waits += 1
                if prior_waits == 1 and (reconnect or operation == "later"):
                    return empty
                if operation == "parked":
                    self.assertFalse(displaced)
                    displaced = True  # The successor signs in during this wait.
                if operation == "later":
                    self.assertTrue(displaced)
                return refused

            def close(inner):
                calls.append("close")

        def read_record(key, *, home):
            nonlocal displaced
            self.assertEqual(key, win.key)
            if operation == "later" and prior_waits == 1:
                displaced = True  # The successor signs in before the next wait.
            return current

        # Drive one wake per pause without sleeping. A refusal must survive each
        # non-connection and every return to the original connected record.
        sequence = [old, window_record.Unreadable(), old, window_record.Absent(),
                    dataclasses.replace(old, connected=False), old]

        tick = 0.0

        def wake(_delay):
            nonlocal current, tick
            tick += m.BACKOFF
            lock.return_value.release.assert_not_called()
            polls.append((store.load(), calls.copy(), [w.events.copy() for w in workers],
                          read_key.call_count, read_ready.call_count, opened.call_count))
            if len(polls) <= len(sequence):
                current = sequence[len(polls) - 1]
            elif reconnect and len(polls) == len(sequence) + 1:
                current = new
            else:
                m._STOP_SIGNAL.append(signal.SIGTERM)

        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        with (
            os.fdopen(writer, "w") as stream, contextlib.redirect_stdout(stream),
            mock.patch.object(m, "note_dir", return_value=home),
            mock.patch.object(m, "follow_window", return_value=win),
            mock.patch.object(m, "WindowLock") as lock,
            mock.patch.object(m, "process_start_time", return_value="fixture"),
            mock.patch.object(m, "leader_record", return_value=dict(pid=1, start_time="fixture", instance="owner")),
            mock.patch.object(m, "time", wraps=time) as clock,
            mock.patch.object(m, "_follow_wait", wake),
            mock.patch.object(m, "_STOP_SIGNAL", []),
            mock.patch.object(pending_ends, "ReplayWorker", Worker),
            mock.patch.object(window_record, "read_checked", read_record),
            mock.patch.object(window_record, "write", side_effect=AssertionError("follower wrote window")),
            mock.patch.object(api, "read_key_file", return_value=api.SeatKey("fixture", "secret")) as read_key,
            mock.patch.object(api, "read_ready_record", return_value=("ready", "1" * 64)) as read_ready,
            mock.patch.object(api.ApiClient, "open", side_effect=lambda *a, **kw: Client()) as opened,
        ):
            lock.return_value.holder_instance.return_value = "owner"
            clock.monotonic.side_effect = lambda: tick
            clock.time_ns.side_effect = lambda: (20 if current == new else 10) * 1_000_000_000
            store = m.NoteStore("psess")
            result = m._follow(types.SimpleNamespace(host=host), "psess")
            self.assertTrue(polls, "missing idle poll after engine refusal")
            self.assertEqual(result, 0)
            self.assertEqual(len(polls), len(sequence) + 1)
            self.assertEqual(opened.call_count, 2 if reconnect else 1)
            self.assertEqual(read_key.call_count, opened.call_count)
            self.assertEqual(read_ready.call_count, opened.call_count)
            self.assertTrue(lock.return_value.release.called)
        expected = [] if operation == "resume" else [["start", "cancel"]]
        for note, history, replay, keys, ready, opens in polls:
            if reconnect or operation == "later":
                self.assertEqual(note.get("last_wait"), dict(instance="owner", window_key=win.key,
                                                            session_id="session", generation=1, at_ms=10000))
            else:
                self.assertNotIn("last_wait", note)
            self.assertEqual(note["leader"]["instance"], "owner")
            self.assertFalse(note["leader"]["doorbell_armed"])
            self.assertEqual({k: note["exit"][k] for k in ("instance", "window_key", "session_id", "generation", "reason")},
                             dict(instance="owner", window_key=win.key, session_id="session", generation=1, reason=reason))
            self.assertEqual(history, polls[0][1])
            self.assertEqual(history[-1], "close")
            self.assertEqual(replay, expected)
            self.assertEqual((keys, ready, opens), (1, 1, 1))
        self.assertEqual([w.events for w in workers], expected + ([["start", "cancel"]] if reconnect else []))
        self.assertEqual(reports, ([] if operation == "resume" else [("armed", None)]) +
                         [("off", reason)] + ([("armed", None)] if reconnect else []))
        armed = "relay-monitor: armed for seat@project"
        before = [armed] if reconnect or operation == "later" else []
        after = [armed] if reconnect else []
        self.assertEqual(os.read(reader, 65536).decode().splitlines(),
                         before + [line] + after + ["relay-monitor: stopped: terminated"])
        if reconnect:
            self.assertEqual(next_waits, 2)
            self.assertEqual(store.load()["u3"]["session_id"], "next")
            self.assertEqual(m.doorbell_note.read_note(store.path)["last_wait"], dict(
                instance="owner", window_key=win.key, session_id="next", generation=2, at_ms=20000))

    def test_idle_sign_out_then_reconnect(self):
        self._idle_case("session_not_current", "session-not-current", F1, reconnect=True)

    def test_idle_parked_wait_replaced(self):
        self._idle_case("session_replaced", "replaced", "relay: replaced by another window", operation="parked")

    def test_idle_later_wait_replaced(self):
        self._idle_case("session_replaced", "replaced", "relay: replaced by another window", operation="later")

    def test_idle_displaced_resume(self):
        self._idle_case("session_not_current", "session-not-current", F1, operation="resume", host="claude-code")

    def test_idle_key_replaced(self):
        self._idle_case("key_replaced", "replaced", "relay: seat key was replaced")

    def test_idle_seat_stood_down(self):
        self._idle_case("seat_stood_down", "stood-down", "relay: seat stood down")

    def test_idle_team_closed(self):
        self._idle_case("team_closed", "stood-down", "relay: your team was closed")

    def test_matching_resume_confirms_only_after_first_wait_answer(self):
        empty = {"rows": [], "more": "0", "newest_handle": "0", "held": "0"}
        self.run_follower(
            [self.resumed, {}, empty, self.ended, {}],
            on_reply=lambda op, reply: self.trace.append(("answered",)) if reply is empty else None,
            on_armed=lambda arm: self.trace.append(("confirmed",)))
        self.assertEqual([op for op, *_ in self.trace], [
            "open", "session.resume", "session.doorbell-state", "replay-start",
            "delivery.wait", "answered", "confirmed", "delivery.wait",
            "session.doorbell-state", "close", "replay-cancel"])

    def test_wrong_or_missing_resume_field_prevents_arming(self):
        for field in self.resumed:
            wrong = {**self.resumed, field: "2" if field == "generation" else "other"}
            missing = {k: v for k, v in self.resumed.items() if k != field}
            for reply in (wrong, missing):
                with self.subTest(field=field, missing=field not in reply):
                    self.trace.clear()
                    result = self.run_follower([reply, {}], on_armed=lambda arm: self.fail("confirmed"),
                                               on_first_wait=lambda _: self.fail("unexpected U3"))
                    self.assertEqual(result, ("session-not-current", F1))
                    self.assertEqual([op for op, *_ in self.trace], ["open", "session.resume", "close"])

    def test_accepted_report_and_failed_first_wait_do_not_confirm(self):
        result = self.run_follower([self.resumed, {}, self.ended, {}],
                                   on_armed=lambda arm: self.fail("confirmed before a wait answer"),
                                   on_first_wait=lambda _: self.fail("U3 before a wait answer"))
        self.assertEqual(result[0], "session-not-current")
        self.assertEqual([entry[1]["state"] for entry in self.trace
                          if entry[0] == "session.doorbell-state"], ["armed", "off"])
        self.assertEqual(sum(op == "delivery.wait" for op, *_ in self.trace), 1)

    def test_ambiguous_ack_wait_retry_disarms_and_preserves_backlog(self):
        row = {"relay_id": "r1", "sender": "operator", "subject": "notice", "reoffer": "false"}
        first = {"rows": [row], "more": "0", "newest_handle": "1", "held": None}
        held = {"rows": [], "more": "0", "newest_handle": None, "held": "1"}
        lost = self.api.EndpointUnavailable("unknown")
        refusal = self.api.ApiErrorValue(
            "E_API_CONFLICT", "conflict", {"kind": "claim_not_held"}, "retry")

        def disarm():
            self.trace.append(("disarm",))
            # Simulate a busy note on the first publication attempt.
            return sum(op == "disarm" for op, *_ in self.trace) > 1

        def retry(reason):
            self.trace.append(("retry", reason))
            return True

        result = self.run_follower([
            self.resumed, {}, first, {"claimed": "true"}, lost,
            self.resumed, {}, refusal, self.api.EndpointUnavailable("endpoint_mismatch"),
            self.resumed, {}, held, {}, self.ended, self.ended,
        ], on_disarmed=disarm, on_retry=retry)
        self.assertEqual(result[0], "session-not-current")
        self.assertEqual([args.get("after_handle") for op, *values in self.trace
                          if op == "delivery.wait" for args in values], [None, "1", "1", "1"])
        self.assertEqual([item[1] for item in self.trace if item[0] == "retry"],
                         ["unknown", "endpoint_mismatch", None])
        disarms = [i for i, item in enumerate(self.trace) if item[0] == "disarm"]
        opens = [i for i, item in enumerate(self.trace) if item[0] == "open"]
        self.assertEqual(len(disarms), 3)
        self.assertLess(disarms[1], opens[1], "disarm was not retried before reconnect")
        self.assertIn(("line", "and 1 more — run adt connect --list"), self.trace)

    def test_engine_outage_does_not_exit_and_recovers_an_arrival(self):
        row = {"relay_id": "recovered", "sender": "operator", "subject": "notice"}
        answer = {"rows": [row], "more": "0", "newest_handle": "1", "held": "0"}
        result = self.run_follower([
            self.resumed, {}, self.api.EndpointUnavailable("unknown"),
            self.resumed, {}, answer, {"claimed": "true"}, {"outcome": "first"},
            self.ended, {},
        ], on_armed=lambda arm: self.trace.append(("confirmed",)))
        self.assertEqual([op for op, *_ in self.trace if op in ("delivery.wait", "confirmed")],
                         ["delivery.wait", "delivery.wait", "confirmed", "delivery.wait"])
        self.assertEqual(result[0], "session-not-current")
        self.assertIn(("line", "relay: recovered from operator: notice — read it with adt read recovered"),
                      self.trace)
        self.assertEqual([op for op, *_ in self.trace].count("open"), 2)
        self.assertEqual([op for op, *_ in self.trace].count("delivery.acknowledge"), 1)

    def test_reports_armed_again_after_reconnect_and_cancels_worker_before_exit(self):
        result = self.run_follower([
            self.resumed, {}, self.api.EndpointUnavailable("unknown"),
            self.resumed, {}, self.replaced, self.ended,
        ])
        ops = [entry[0] for entry in self.trace]
        self.assertEqual(ops, ["open", "session.resume", "session.doorbell-state", "replay-start",
                               "delivery.wait", "close", "pause",
                               "open", "session.resume", "session.doorbell-state", "delivery.wait",
                               "session.doorbell-state", "close", "replay-cancel"])
        self.assertEqual(self.trace[2][1], {"state": "armed", "instance_id": "instance"})
        self.assertEqual(self.trace[9][1], self.trace[2][1])
        self.assertEqual(self.trace[11][1], {"state": "off", "instance_id": "instance", "reason": "replaced"})
        self.assertEqual(result, ("replaced", "relay: replaced by another window"))

    def test_doorbell_reports_state_changes(self):
        page = {"rows": [], "more": "2", "newest_handle": "1", "held": "2"}
        clear = {"rows": [], "more": "0", "newest_handle": "1", "held": "0"}
        result = self.run_follower([self.resumed, {}, page, {}, clear, {}, self.ended, {}])
        reports = [(args["state"], args.get("reason")) for op, *rest in self.trace
                   if op == "session.doorbell-state" for args in rest]
        self.assertEqual(reports, [("armed", None), ("armed", "backlog"),
                                   ("armed", None), ("off", "session-not-current")])
        self.assertEqual(result, ("session-not-current", F1))
        self.assertEqual(self.trace[-2:], [("close",), ("replay-cancel",)])

    def test_terminal_session_refusal_reports_off_once_and_ends_output_turn(self):
        for refusal, reason, line in (
            (self.ended, "session-not-current", F1),
            (self.replaced, "replaced", "relay: replaced by another window"),
        ):
            with self.subTest(reason=reason):
                self.trace.clear()
                result = self.run_follower([self.resumed, {}, refusal, {}])
                self.assertEqual(result, (reason, line))
                self.assertEqual([op[0] for op in self.trace],
                                 ["open", "session.resume", "session.doorbell-state", "replay-start",
                                  "delivery.wait", "session.doorbell-state", "close", "replay-cancel"])
                self.assertEqual(self.trace[5][1], {"state": "off", "instance_id": "instance", "reason": reason})

    def test_wire_stand_down_uses_registry_cause_kind(self):
        from relay_engine.api_protocol import api_error

        registry, _ = self.api._registry_and_digest()
        wire = api_error(registry, "seat_stood_down")
        refused = self.api.ApiErrorValue(
            wire["code"], wire["class"], wire["cause"], wire["remedy"]
        )
        result = self.run_follower([self.resumed, {}, refused, {}])
        self.assertEqual(result, ("stood-down", "relay: seat stood down"))
        self.assertEqual(
            [item[1]["state"] for item in self.trace if item[0] == "session.doorbell-state"],
            ["armed", "off"],
        )

    def test_team_close_line_and_stand_down_share_stored_reason(self):
        for cause, line in (("team_closed", "relay: your team was closed"),
                            ("seat_stood_down", "relay: seat stood down")):
            with self.subTest(cause=cause):
                self.trace.clear()
                refused = self.api.ApiErrorValue("E_API_AUTH", "refused", {"kind": cause}, "retry")
                result = self.run_follower([self.resumed, {}, refused, self.ended])
                self.assertEqual(result, ("stood-down", line))
                reports = [item[1] for item in self.trace if item[0] == "session.doorbell-state"]
                self.assertEqual([args.get("reason") for args in reports], [None, "stood-down"])
                # Loss during the off attempt must not report off again in finally.
                self.trace.clear()
                self.assertEqual(self.run_follower([self.resumed, {}, refused, self.ended],
                                                   lose_window_on_off=True), ("stood-down", line))
                self.assertEqual([t[1]["state"] for t in self.trace if t[0] == "session.doorbell-state"],
                                 ["armed", "off"])
                self.assertEqual(self.trace[-2:], [("close",), ("replay-cancel",)])


    def test_interrupted_claim_reoffered_after_drop_on_the_same_follower(self):
        current = [self.record]
        next_record = types.SimpleNamespace(key_path="key", ready_path="ready", session_id="next",
                                            generation=2, seat_id="seat", project_id="project")
        next_resume = dict(self.resumed, session_id="next", generation="2")
        row = {"relay_id": "r1", "sender": "operator", "subject": "moved", "reoffer": "false"}
        page = {"rows": [row], "more": "0", "newest_handle": "1", "held": None}

        def after_reply(op, response):
            if op == "delivery.claim" and current[0] is self.record:
                current[0] = None  # SessionStart marked the old window not connected.

        def after_pause():
            if current[0] is None:
                current[0] = next_record

        result = self.run_follower([
            self.resumed, {}, page, {"claimed": "true"},  # Drop interrupts after claim and before write.
            next_resume, {}, page, {"claimed": "true"}, {"outcome": "first"},
            self.ended, self.ended,
        ], read_record=lambda: current[0], on_reply=after_reply, on_pause=after_pause)
        self.assertEqual(result[0], "session-not-current")
        self.assertEqual([t[1]["session_id"] for t in self.trace if t[0] == "session.resume"],
                         ["session", "next"])
        self.assertEqual(sum(t[0] == "line" for t in self.trace), 1)
        self.assertEqual(sum(t[0] == "delivery.acknowledge" for t in self.trace), 1)
        self.assertEqual(sum(t[0] == "replay-start" for t in self.trace), 1)

    def test_endpoint_identity_mismatch_retries_without_version_off(self):
        result = self.run_follower([self.resumed, {}, self.ended, self.ended],
                                   open_fault=self.api.EndpointUnavailable("endpoint_mismatch"))
        self.assertEqual(result[0], "session-not-current")
        self.assertEqual([item[0] for item in self.trace[:3]], ["open", "pause", "open"])
        reasons = [item[1].get("reason") for item in self.trace
                   if item[0] == "session.doorbell-state"]
        self.assertEqual(reasons, [None, "session-not-current"])


class InterpreterTests(TmpEnv):
    def test_ChildRelayUsesOwnInterpreter(self):
        monitor = load_script()
        with mock.patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('relay', 1)) as run:
            monitor.run_relay('/plugin', 'status')
        self.assertEqual(run.call_args.args[0][0], sys.executable)
        self.assertIn('shlex.join([sys.executable, str(relay_program(', SCRIPT.read_text())

    def test_VersionRuleBeforeImports(self):
        code = ("import sys,runpy; sys.version_info=(3,9,6); sys.argv=sys.argv[1:]\n"
                "try: runpy.run_path(sys.argv[0],run_name='__main__')\n"
                "finally: assert 'relay_engine' not in sys.modules")
        for mode in ('follow', 'status', 'operator', 'session-start', 'session-end', 'drain'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as home:
                result = subprocess.run([sys.executable, '-c', code, str(SCRIPT), mode, "--help"],
                                        capture_output=True, text=True, input='', timeout=60,
                                        env=dict(HOME=home, PATH=os.environ["PATH"]))
                self.assertIn('adt.python-too-old', result.stderr)
                self.assertIn('next:', result.stderr)
                self.assertEqual(result.returncode, int(mode in ('follow', 'status', 'operator')))


class DoorbellOwner:
    """Drive the real owner against on-disk records, with scripted service answers."""

    def __init__(self, rm, host="codex"):
        from adapters import window_record
        self.rm, self.home = rm, pathlib.Path.home()
        self.follow = "stable-thread" if host == "codex" else "root-session"
        key = "cx-" + self.follow if host == "codex" else "cc-fixture"
        pid = None if host == "codex" else os.getpid()
        self.win = rm.window.Window(host, key, pid, None, self.follow, "thread")
        self.a = window_record.WindowRecord(
            key, host, "root-session", "seat", "lane-b.implementer", "project",
            str(self.home / "private-key"), "A", 1, str(self.home / "private-ready"), True, 1000)
        self.b = dataclasses.replace(self.a, session_id="B", generation=2)
        self.store = rm.NoteStore(self.follow)
        self.write(self.a)

    def write(self, record):
        from adapters import window_record
        window_record.write(record, home=self.home)
        self.current = record

    def state(self, now=12000):
        from .test_connect import local_observation
        with local_observation(self.rm, self.a):
            return self.rm.doorbell_note.doorbell_state(
                self.win.key, self.follow, self.win.host, self.a.host_session_id, home=self.home, now_ms=now)

    def lines(self, now=12000):
        from .test_connect import doorbell_command
        return doorbell_command(self.rm, self.a, now)[1]

    def run(self, action="terminated", observe=None, *, instance="owner"):
        import pending_ends
        from relay_engine import api_client as api

        m = self.rm
        stopped, reports, calls = [], [], []
        self.reports, self.calls = reports, calls
        refused = api.ApiErrorValue("E_API_AUTH", "auth", {"kind": "session_replaced"}, "retry")
        waits = 0
        watch = mock.Mock()
        watch.gone.return_value = False

        mismatches = self.mismatches = []
        real_open = api.ApiClient.open
        foreign = api.ReadyFile(self.a.ready_path, "/unused", "store", "build", "foreign", 1)

        def ready_pair(path):
            if action == "mismatch" or (action in ("after-service", "after-refusal") and self.current == self.b):
                return foreign, "f" * 64
            return "ready", "1" * 64

        def open_client(ready, *, deadline):
            if ready is foreign:
                mismatches.append(self.current.session_id)
                if len(mismatches) > 2:
                    raise AssertionError("two identical refusals did not stop the monitor")
                return real_open(ready, deadline=deadline)
            return Client()

        def pause(_delay):
            if action == "after-refusal" and self.current == self.a:
                self.write(self.b)
            elif action in ("mismatch", "after-service", "after-refusal"):
                pass
            elif action == "refuse-B" and calls[-1] == ("delivery.wait", "A"):
                pass
            elif action == "rearm" and self.current == self.a:
                self.write(self.b)
                clock.monotonic.return_value += 3
                clock.time_ns.return_value = 20_000_000_000
            elif action in ("refuse-first", "refuse-B", "refuse-wait"):
                if observe:
                    observe()
                stopped.append(signal.SIGTERM)
            elif action not in ("stop-B", "arm-B", "failed-arm"):
                raise AssertionError("unexpected retry")
            # End the backoff without a real sleep.
            clock.monotonic.return_value += m.BACKOFF + 1

        class Client:
            def call(inner, op, args, *, deadline):
                nonlocal waits
                calls.append((op, self.current.session_id))
                if len(calls) > 24:
                    raise AssertionError(calls)
                rec = self.current
                if op == "session.resume":
                    if action == "refuse-first" or (action == "refuse-B" and rec == self.b):
                        return refused
                    if action == "before" or (action == "stop-B" and rec == self.b):
                        stopped.append(signal.SIGTERM)
                    return dict(session_id=rec.session_id, generation=str(rec.generation),
                                seat_id=rec.seat_id, project_id=rec.project_id)
                if op == "session.doorbell-state":
                    reports.append((args["state"], args.get("reason")))
                    if action == "failed-arm" and rec == self.b:
                        stopped.append(signal.SIGTERM)
                        raise api.EndpointUnavailable("unknown")
                    if rec == self.b and args["state"] == "armed" and action == "arm-B":
                        stopped.append(signal.SIGTERM)
                    return {}
                if op == "delivery.claim":
                    return {"claimed": "true"}
                if op == "delivery.acknowledge":
                    return {"outcome": "first"}
                if op != "delivery.wait":
                    raise AssertionError(op)
                waits += 1
                if waits == 1:
                    return ApiDoorbellTests.answer([ApiDoorbellTests.row(1)], bound="1", held="0")
                if waits == 2 and action in ("stop-B", "arm-B", "refuse-B", "failed-arm", "after-service"):
                    self.write(self.b)
                elif waits == 2 and action in ("refuse-wait", "rearm", "after-refusal"):
                    return refused
                elif action == "rearm" and waits == 3:
                    if not self.store.load()["exit"]:
                        raise AssertionError("exit cleared before answered wait")
                else:
                    if observe:
                        observe()
                    if action == "transport-failed":
                        raise m.TransportFailed("blocked")
                    if action == "follower-error":
                        raise ValueError("fixture")
                    if action == "window-gone":
                        watch.gone.return_value = True
                    else:
                        stopped.append(signal.SIGTERM)
                return ApiDoorbellTests.answer(bound="1", held="0")

            def close(inner):
                pass

        leader = dict(instance=instance, pid=os.getpid(), start_time=m.process_start_time(os.getpid()))
        with (
            tempfile.TemporaryFile(mode="w+") as output, contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(io.StringIO()), mock.patch.object(m, "_STOP_SIGNAL", stopped),
            mock.patch.object(m, "_STOP_RELEASE", []), mock.patch.object(m, "time", wraps=time) as clock,
            mock.patch.object(m, "follow_window", return_value=self.win),
            mock.patch.object(m, "leader_record", return_value=leader),
            mock.patch.object(m.window, "ExitWatch", return_value=watch),
            mock.patch.object(m, "_finish_window_session"),
            mock.patch.object(m, "_follow_wait", side_effect=pause),
            mock.patch.object(pending_ends, "ReplayWorker"),
            mock.patch.object(api, "read_key_file", return_value=api.SeatKey("fixture", "secret")),
            mock.patch.object(api, "read_ready_record", side_effect=ready_pair),
            mock.patch.object(api.ApiClient, "open", side_effect=open_client),
        ):
            clock.monotonic.return_value = 100.0
            clock.time_ns.return_value = 11_000_000_000
            clock.sleep.side_effect = AssertionError("unexpected sleep")
            try:
                code = m._follow(types.SimpleNamespace(host=self.win.host), self.follow)
            except ValueError as error:
                if action != "follower-error" or str(error) != "fixture":
                    raise
            else:
                if code != int(action == "transport-failed") or action == "follower-error":
                    raise AssertionError((action, code))
            output.seek(0)
            self.output = output.read().splitlines()
        return self.store.load()


class HolderCases:
    """Canonical writer values and deterministic answers for a fictional process."""

    def __init__(self):
        from adapters import window

        linux = "linux:12345678-abcd-1234-abcd-123456789abc:"
        darwin = sys.platform == "darwin"
        self.start = "darwin:123.000123" if darwin else linux + "123"
        self.other = "darwin:124.000123" if darwin else linux + "124"
        self.padded = "darwin:0123.000123" if darwin else linux + "0123"
        self.foreign = linux + "123" if darwin else "darwin:123.000123"
        self.when = time.strftime(window.LSTART, time.gmtime(1700000000))
        self.later = time.strftime(window.LSTART, time.gmtime(1700000001))
        self.spaced = self.when.replace(" ", "  ", 1)
        self.live = dict(instance="a", pid=123, start_id=self.start)
        self.old = dict(instance="a")

    def faults(self):
        for key, values in (
            ("pid", [2**100, 2147483648, 0, -1, True, "123"]),
            ("start_id", ["", "broken", self.foreign, self.padded]),
            ("start_time", ["", "broken", self.spaced]),
            ("instance", [""]),
        ):
            for value in values:
                bad = dict(self.live, **{key: value})
                yield bad, self.live
                yield self.old, bad
        yield self.old, None

    @contextlib.contextmanager
    def process(self, result="alive"):
        from adapters import window

        def probe(pid, sig):
            if result != "alive":
                code = {"unknown": errno.EIO, "dead": errno.ESRCH, "eperm": errno.EPERM}[result]
                raise OSError(code, "fixture")

        with (mock.patch.object(os, "kill", side_effect=probe),
              mock.patch.object(window, "process_start_id", return_value=self.start),
              mock.patch.object(window, "process_start", return_value=self.when)):
            yield

    def write(self, owner, stamp, *, leader=True, recent=True, exit_reason=None, previous="a"):
        path = owner.rm.WindowLock(owner.win.key)._path
        if path.is_dir():
            path.rmdir()
        else:
            path.unlink(missing_ok=True)
        if stamp == "unreadable":
            path.mkdir()
        elif stamp is not None:
            path.write_bytes(stamp if isinstance(stamp, bytes) else json.dumps(stamp).encode())
        identity = dict(window_key=owner.win.key, session_id=owner.a.session_id, generation=owner.a.generation)
        note = {"leader": self.live if leader is True else leader}
        if recent:
            note["last_wait"] = dict(identity, instance="a", at_ms=11000)
        if exit_reason is not None:
            note["exit"] = dict(identity, instance=previous, reason=exit_reason)
        owner.store.path.write_text(json.dumps(note))


class LocalDoorbellTests(FollowProcessMixin, TmpEnv):
    def test_holder_results(self):
        from adapters import window

        dn = self.rm.doorbell_note
        self.assertTrue(hasattr(dn, "holder_state"), "holder_state is missing")
        data = HolderCases()
        stamp_file = self.base / "stamp"

        def check(stamp, leader, wanted, probe="alive", *, inspect=True):
            def liveness(record, timeout):
                return dn.process_liveness(record, timeout, window=window, probe_pid=dn.process_probe,
                                           start_time=window.process_start)
            callback = mock.Mock(side_effect=liveness)
            with self.subTest(stamp=stamp, leader=leader, probe=probe), data.process(probe):
                self.assertEqual(dn.holder_state(stamp, leader, callback, 5), wanted)
                if not inspect:
                    callback.assert_not_called()

        for stamp, leader in data.faults():
            check(stamp, leader, "unknown", inspect=False)
        check(data.live, None, "unknown", "unknown")
        check(dict(data.live, instance=None), None, "alive")
        check(dict(instance="a", pid=123, start_time=data.when), None, "alive", "unknown")
        check(data.live, None, "alive", "eperm")
        check(data.live, None, "dead", "dead")
        check(dict(data.live, start_id=data.other), None, "dead")
        check(dict(instance="a", pid=123, start_time=data.later), None, "dead")
        check(dn.read_stamp(stamp_file), None, "dead", inspect=False)
        stamp_file.write_bytes(b"")
        check(dn.read_stamp(stamp_file), None, "dead", inspect=False)
        for raw in (b" ", b"\xff", b"[]", b"{}", b"{", b'{"instance":"a","instance":"b"}'):
            stamp_file.write_bytes(raw)
            check(dn.read_stamp(stamp_file), None, "unknown", inspect=False)

    def test_state_rows(self):
        data = HolderCases()
        owner = DoorbellOwner(self.rm)

        def check(expected, probe="alive"):
            with data.process(probe):
                self.assertEqual(owner.state().kind, expected)

        owner.write(dataclasses.replace(owner.a, connected=False))
        check("not connected")
        owner.write(owner.a)
        owner.store.path.write_bytes(b"{")
        check("unknown")
        data.write(owner, data.live, leader="damaged")
        check("unknown")
        for stamp, leader in data.faults():
            with self.subTest(stamp=stamp, leader=leader):
                data.write(owner, stamp, leader=leader)
                check("uncertain")
        data.write(owner, data.live)
        check("uncertain", "unknown")
        owner.store.path.unlink()
        check("uncertain")
        check("not started", "dead")
        data.write(owner, data.live, leader=None)
        check("starting")
        data.write(owner, data.live, exit_reason="")
        check("unknown")
        data.write(owner, data.live, exit_reason="transport-failed")
        check("not heard")
        check("off", "dead")
        data.write(owner, data.live, exit_reason="replaced")
        check("off")
        data.write(owner, data.live, exit_reason="terminated", previous="old")
        check("armed")
        data.write(owner, data.live)
        check("not running", "dead")
        check("armed")
        data.write(owner, data.live, recent=False)
        check("not heard")

    def test_contender_changes_nothing(self):
        import fcntl
        from adapters import window_record
        from .test_connect import codex_success

        owner = DoorbellOwner(self.rm)
        claims = self.base / "claims"
        claims.write_text(json.dumps(dict(trace=[], claims={}, marks=[], current=None)))
        gate = self.base / "startup"
        session = self.rm.SessionLock(owner.follow)._path
        window = self.rm.WindowLock(owner.win.key)._path
        record = window_record._path(owner.win.key, home=owner.home)
        paths = session, window, owner.store.path, record, claims

        def snapshot():
            return [(p.stat().st_ino, p.read_bytes()) if p.exists() else None for p in paths]

        def spawn(name, **kwargs):
            return self.spawn_api_follower(os.getpid(), wait=False, connected=False, session=name,
                                           host="codex", thread=owner.follow, claims_path=claims, **kwargs)

        first = spawn(owner.follow, hold_startup=gate)
        await_child(first, gate.with_suffix(".entered").exists, snapshot)
        self.assertEqual(window.read_bytes(), b"")
        self.assertIn(codex_success().splitlines()[1], owner.lines())
        initial = snapshot()
        attempt = fcntl.LOCK_EX | fcntl.LOCK_NB
        for name in (owner.follow, "another-session"):
            trace = self.base / name
            contender = spawn(name, trace_locks=trace)
            out, err = contender.communicate(timeout=60)
            self.assertEqual((contender.returncode, out, err), (0, b"", b""))
            own = self.rm.SessionLock(name)._path.stat().st_ino
            if name == owner.follow:
                expected = [[session.stat().st_ino, attempt, "BlockingIOError"]]
            else:
                self.assertNotEqual(own, session.stat().st_ino)
                expected = [[own, attempt, "ok"], [window.stat().st_ino, attempt, "BlockingIOError"]]
                self.assertFalse(self.rm.NoteStore(name).path.exists())
            self.assertEqual([json.loads(row) for row in trace.read_text().splitlines()], expected)
            self.assertEqual(snapshot(), initial)
            self.assertEqual(window.read_bytes(), b"")
            self.assertIsNone(first.poll())
        gate.touch()
        armed = self.wait_for_armed(first, session=owner.follow)
        stamp = json.loads(window.read_bytes())
        self.assertEqual((stamp["pid"], stamp["instance"]), (first.pid, armed["leader"]["instance"]))
        self.assertEqual(json.loads(claims.read_text())["current"], stamp["instance"])

    def identity(self, owner, entry, record):
        self.assertEqual((entry["instance"], entry["window_key"], entry["session_id"], entry["generation"]),
                         ("owner", owner.win.key, record.session_id, record.generation))

    def test_mismatch_exit_names_refused_binding(self):
        from .test_connect import RECONNECT
        for action in ("mismatch", "after-service"):
            owner = DoorbellOwner(self.rm)
            entry = owner.run(action)["exit"]
            refused = owner.a if action == "mismatch" else owner.b
            self.assertEqual(owner.mismatches, [refused.session_id] * 2)
            self.assertEqual(entry["reason"], "version-mismatch")
            self.assertTrue(self.rm.doorbell_note.bound(entry), "missing refused identity")
            self.identity(owner, entry, refused)
            self.assertEqual(owner.lines(), ["doorbell: off (version-mismatch)" + RECONNECT])

    def test_refusal_then_mismatch_keeps_both(self):
        owner = DoorbellOwner(self.rm)
        entry = owner.run("after-refusal")["exit"]
        self.assertEqual(entry["reason"], "version-mismatch")
        self.identity(owner, entry, owner.b)
        self.assertIn("refusal", entry)
        self.assertEqual(entry["refusal"]["reason"], "replaced")
        self.identity(owner, entry["refusal"], owner.a)

    def test_mismatch_survives_other_reasons(self):
        owner = DoorbellOwner(self.rm)
        entry = owner.run("after-refusal")["exit"]
        self.identity(owner, entry, owner.b)
        self.identity(owner, entry["refusal"], owner.a)
        owner.store.update(lambda n: n.update(reason="terminated"))
        owner.store.update(lambda n: self.rm.set_reason(n, "legacy"))
        self.assertEqual(owner.store.load()["exit"], entry)
        with mock.patch.object(self.rm, "follow_window", return_value=self.rm.window.Unresolved("lost")):
            self.assertEqual(self.rm._follow(ns(host="codex"), owner.follow), 0)
        self.assertEqual(owner.store.load()["exit"], entry)
        heard = []
        owner.run(observe=lambda: heard.append(owner.store.load()["exit"]), instance="next")
        self.assertEqual(heard, [None])
        owner.write(owner.a)
        owner.run("after-refusal")
        later = owner.run("before", instance="later")["exit"]
        self.assertEqual(later["reason"], "terminated")
        self.assertNotIn("refusal", later)
        self.assertFalse(self.rm.doorbell_note.bound(later))
        owner.write(owner.a)
        owner.run("after-refusal")
        last = owner.run("refuse-first", instance="last")["exit"]
        self.assertEqual((last["instance"], last["reason"]), ("last", "replaced"))
        self.assertNotIn("refusal", last)

    def test_refusal_clears_arm(self):
        owner = DoorbellOwner(self.rm)
        seen = []
        owner.run("refuse-wait", observe=lambda: seen.append(owner.store.load()["leader"]))
        self.assertEqual(len(seen), 1)
        self.assertFalse(seen[0]["doorbell_armed"])
        self.assertIsNone(seen[0].get("arm"))

    def test_completed_page_is_armed(self):
        owner = DoorbellOwner(self.rm)
        seen = []

        def live():
            note = owner.store.load()
            self.assertEqual(note["leader"]["instance"], "owner")
            self.identity(owner, note["last_wait"], owner.a)
            self.assertEqual(note["last_wait"]["at_ms"], 11000)
            reader = getattr(self.rm.doorbell_note, "doorbell_state", None)
            self.assertTrue(callable(reader), "completed page lacks doorbell_state")
            seen.append(owner.state().kind)

        owner.run(observe=live)
        self.assertEqual(seen, ["armed"])

    def test_stopped_owner_names_served_window(self):
        owner = DoorbellOwner(self.rm)
        entry = owner.run()["exit"]
        self.assertEqual((entry["reason"], entry["instance"]), ("terminated", "owner"))
        self.assertTrue("window_key" in entry, "terminated exit lacks served window_key")
        self.identity(owner, entry, owner.a)
        self.assertEqual(owner.lines()[0], "doorbell: off (terminated)")

    def test_local_reasons(self):
        from .test_connect import CLAUDE_HINT, START, W5, W6
        for action, detail in (("terminated", None), ("window-gone", None),
                               ("transport-failed", "blocked"), ("follower-error", "ValueError")):
            host = "claude-code" if action == "window-gone" else "codex"
            owner = DoorbellOwner(self.rm, host)
            note = owner.run(action)
            self.assertIsNone(note["leader"])
            self.identity(owner, note["exit"], owner.a)
            self.assertEqual((note["exit"]["reason"], note["exit"]["detail"]), (action, detail))
            self.assertEqual((owner.state().kind, owner.state().reason), ("off", action))
            hints = [CLAUDE_HINT] if host == "claude-code" else [W6, START, W5]
            self.assertEqual(owner.lines(), [f"doorbell: off ({action})", *hints])

    def test_stop_before_service_and_legacy_exits(self):
        from .test_connect import START, W1, W5, W6
        owner = DoorbellOwner(self.rm)
        entry = owner.run("before")["exit"]
        self.assertEqual(entry["reason"], "terminated")
        self.assertFalse(set(entry) & {"instance", "window_key", "session_id", "generation"})
        self.assertEqual(owner.state().kind, "not running")
        self.assertEqual(owner.lines(), [W1, W6, START, W5])
        bound = owner.run()["exit"]
        for field in ("instance", "window_key", "session_id", "generation", "inferred"):
            old = dict(bound)
            if field == "inferred":
                old[field] = True
            else:
                del old[field]
            owner.store.update(lambda n: n.update(exit=old))
            self.assertEqual(owner.state().kind, "not running")
            self.assertEqual(owner.store.load()["exit"], old)

    def test_reattach_boundaries(self):
        for action in ("terminated", "stop-B", "failed-arm", "arm-B"):
            owner = DoorbellOwner(self.rm)
            note = owner.run(action)
            self.identity(owner, note["exit"], owner.b if action == "arm-B" else owner.a)
            self.identity(owner, note["last_wait"], owner.a)
            self.assertNotIn(("delivery.wait", "B"), owner.calls)
            if action != "terminated":
                self.assertIn(("session.resume", "B"), owner.calls)
            if action in ("stop-B", "failed-arm"):
                self.assertEqual((owner.state().kind, owner.state().seconds), ("not running", 11))
            else:
                self.assertEqual(owner.state().kind, "off")

    def test_late_final_save_is_forbidden(self):
        for successor in ({"instance": "successor"}, None):
            for reason in self.rm.doorbell_note.LOCAL_EXITS:
                owner = DoorbellOwner(self.rm)

                def change_owner():
                    nonlocal snapshot
                    owner.store.update(lambda n: n.update(leader=successor,
                                                          exit=dict(instance="successor", reason="replaced")))
                    snapshot = owner.store.path.read_bytes(), owner.store.path.stat().st_ino

                snapshot = None
                if reason == "window-gone":
                    owner = DoorbellOwner(self.rm, "claude-code")
                with mock.patch.object(self.rm.NoteStore, "save", autospec=True,
                                       side_effect=self.rm.NoteStore.save) as saves:
                    owner.run(reason, change_owner)
                    self.assertEqual(saves.call_args.args[1]["leader"], successor)
                self.assertEqual((owner.store.path.read_bytes(), owner.store.path.stat().st_ino), snapshot)

    def test_retained_refusal_and_conflicting_legacy_reason(self):
        from .test_connect import RECONNECT
        for action in ("refuse-first", "refuse-B", "refuse-wait"):
            owner = DoorbellOwner(self.rm)
            prior = []

            def idle():
                prior.append(owner.store.load())
                for now in (12000, 22000):
                    self.assertEqual(owner.state(now).reason, "replaced")
                    self.assertEqual(owner.lines(now), ["doorbell: off (replaced)" + RECONNECT])

            saved = owner.run(action, idle)
            self.assertEqual(len(prior), 1)
            self.assertEqual(saved["reason"], "replaced")
            self.assertEqual(saved["exit"], prior[0]["exit"])
            self.identity(owner, saved["exit"], owner.b if action == "refuse-B" else owner.a)
            self.assertEqual(owner.reports.count(("off", "replaced")), 1)
            self.assertEqual(owner.output.count("relay-monitor: stopped: terminated"), 1)
            self.assertIsNone(saved["leader"])
            self.assertEqual(owner.lines(), ["doorbell: off (replaced)" + RECONNECT])
            owner.store.update(lambda n: n.update(reason="terminated"))
            owner.store.update(lambda n: self.rm.set_reason(n, None))
            self.assertEqual(owner.store.load()["exit"], saved["exit"])
            with mock.patch.object(self.rm, "follow_window", return_value=self.rm.window.Unresolved("lost")):
                self.assertEqual(self.rm._follow(types.SimpleNamespace(host="codex"), owner.follow), 0)
            restart = owner.store.load()
            self.assertEqual((restart["phase"], restart["reason"]), ("unavailable", "window-identity-unreadable"))
            self.assertEqual(restart["exit"], saved["exit"])
            owner.store.update(lambda n: n.update(reason="follower-error"))
            owner.store.update(lambda n: self.rm.set_reason(n, "unrelated"))
            self.assertEqual(owner.store.load()["exit"], saved["exit"])
            self.assertEqual(owner.lines(), ["doorbell: off (replaced)" + RECONNECT])
            owner.write(owner.a)
            owner.run(observe=lambda: self.assertIsNone(owner.store.load()["exit"]))

    def test_confirmed_rearm_clears_refusal(self):
        owner = DoorbellOwner(self.rm)
        heard = []

        def live():
            note = owner.store.load()
            self.assertIsNone(note["exit"])
            self.identity(owner, note["last_wait"], owner.b)
            heard.append(owner.state(20000).kind)

        owner.run("rearm", live)
        self.assertEqual(heard, ["armed"])

    def test_wait_age_and_locked_updates(self):
        owner = DoorbellOwner(self.rm)
        observations = []

        def live():
            for now, kind, seconds in ((10999, "not heard", 0), (11000, "armed", 0),
                                       (21000, "armed", 0), (21001, "not heard", 10)):
                state = owner.state(now)
                self.assertEqual((state.kind, state.seconds), (kind, seconds))
            before = owner.state()
            owner.store.update(lambda n: n.update(reason_detail="unrelated"))
            self.assertEqual(owner.state(), before)
            observations.append(before)
            owner.store.update(lambda n: n.pop("last_wait"))
            self.assertEqual((owner.state().kind, owner.state().seconds), ("not heard", 11))

        owner.run(observe=live)
        normal = owner.output
        owner.store.update(lambda n: n.update(u3={"state": "suppressed"}))
        note = owner.run(observe=live)
        self.assertEqual(note["u3"]["state"], "suppressed")
        self.assertEqual(len(observations), 2)
        self.assertEqual(observations[0], observations[1])
        self.assertEqual(owner.output, normal)
        self.assertEqual(sum(line.startswith("relay: relay-1 ") for line in normal), 1)

    def test_predecessor_wait_and_exit(self):
        from .test_connect import W2
        owner = DoorbellOwner(self.rm)
        previous = owner.run()
        self.assertEqual(owner.state().kind, "off")
        lock = self.rm.WindowLock(owner.win.key)
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        for instance in (None, "next"):
            self.assertTrue(lock.stamp(instance, os.getpid()))
            self.assertEqual((owner.state().kind, owner.state().seconds), ("starting", 11))
            self.assertEqual(owner.lines(), ["doorbell: not heard for 11 s", W2])
        owner.store.update(lambda n: n.update(leader={"instance": "next"}))
        self.assertEqual((owner.state().kind, owner.state().seconds), ("not heard", 11))
        owner.store.update(lambda n: n.update(exit=None))
        lock.release()
        self.assertEqual((owner.state().kind, owner.state().seconds), ("not running", 1))
        owner.store.update(lambda n: n.update(exit=previous["exit"]))
        for change in (dict(session_id="next"), dict(generation=2)):
            owner.write(dataclasses.replace(owner.a, **change))
            self.assertEqual((owner.state().kind, owner.state().seconds), ("not running", 11))

    def test_invalid_files(self):
        from relay_engine import account_layout
        owner = DoorbellOwner(self.rm)
        self.assertEqual(owner.state().kind, "not started")
        owner.store.path.write_bytes(b"{")
        self.assertEqual(owner.state().kind, "unknown")
        owner.store.path.unlink()
        owner.store.path.mkdir()
        self.assertEqual(owner.state().kind, "unknown")
        path = account_layout.windows(owner.home) / (owner.win.key + ".json")
        path.chmod(0o644)
        self.assertEqual(owner.state().kind, "unknown")
        path.chmod(0o600)
        owner.write(dataclasses.replace(owner.a, host_session_id="departed", connected=False))
        self.assertEqual(owner.state().kind, "unknown")
        owner.write(dataclasses.replace(owner.a, connected=False))
        self.assertEqual(owner.state().kind, "not connected")
        path.unlink()
        self.assertEqual(owner.state().kind, "not connected")
