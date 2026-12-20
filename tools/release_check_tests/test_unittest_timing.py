"""Run the timing fixtures in fresh interpreters, separate from discovery."""
from collections import Counter
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
try:
    import unittest_timing as timing
finally:
    sys.path.pop(0)

MIX = "good failure error expected unexpected skip good"
METHODS = ("_callSetUp", "_callTestMethod", "_callTearDown", "doCleanups", "subTest")
KEYS = ("ADT_TEST_TIMING", "ADT_TEST_TIMING_REVISION")


def event(name):
    with open("events", "a", encoding="utf-8") as stream:
        print(name, file=stream)


class Case(unittest.TestCase):
    def _callSetUp(self):
        super()._callSetUp()
        if self._testMethodName == "setup_error":
            raise ValueError()

    def tearDown(self):
        if self._testMethodName == "teardown_error":
            raise ValueError()

    def good(self):
        event(self.id())
        print("fixture stdout")

    def failure(self):
        event(self.id())
        self.fail("deliberate")

    def error(self):
        event(self.id())
        raise ValueError("deliberate")

    @unittest.expectedFailure
    def expected(self):
        event(self.id())
        self.fail()

    @unittest.expectedFailure
    def unexpected(self):
        event(self.id())

    def skip(self):
        event(self.id())
        self.skipTest("deliberate")

    setup_error = teardown_error = good

    def cleanup_error(self):
        event(self.id())
        self.addCleanup(int, "x")

    def both(self):
        event(self.id())
        self.addCleanup(int, "x")
        self.fail()

    def parts(self):
        event(self.id())
        for secret in ("private-alpha", "private-beta"):
            with self.subTest(secret=secret):
                self.assertEqual(secret, "private-alpha")

    def child(self):
        event(self.id())
        self.assertFalse(any(k in os.environ for k in KEYS))
        subprocess.run([sys.executable, "-B", "-c",
                        "import os,sys; sum(range(2000000)); sys.exit(any(k in os.environ for k in sys.argv[1:]));",
                        *KEYS], check=True)

    def siblings(self):
        event(self.id())
        self.assertIn('"nested"', Path(RECORD + ".partial").read_text())

    def three(self):
        event(self.id())
        nested = unittest.TestSuite([unittest.TestSuite([Case("good"), Case("siblings")]),
                                     unittest.TestSuite([Case("child")])])
        self.assertTrue(nested.run(unittest.TestResult()).wasSuccessful())

    def two(self):
        event(self.id())
        result = unittest.TestResult()
        unittest.TestSuite([Case("failure"), Case("good")]).run(result)
        self.assertEqual(len(result.failures), 1)

    def interrupt(self):
        event(self.id())
        raise KeyboardInterrupt

    def kill(self):
        event(self.id())
        os.kill(os.getpid(), signal.SIGKILL)

    def interrupted_parent(self):
        event(self.id())
        unittest.TestSuite([Case("good"), Case("kill")]).run(unittest.TestResult())


class Broken(Case):
    @classmethod
    def setUpClass(cls):
        raise ValueError("class fixture")


def fixture():
    global RECORD
    mode, RECORD, names, fault = sys.argv[1:]
    cls = Broken if mode == "broken" else Case
    tests = [cls(name) for name in names.split()]
    suite = unittest.TestSuite(tests)
    originals = unittest.TestCase.run, unittest.TestSuite.run, Case._callSetUp
    identity = dict(run="run1", step="001-case", worker="1", revision="abc")
    if mode == "null":
        identity = dict.fromkeys(identity)

    def restored():
        assert originals == (unittest.TestCase.run, unittest.TestSuite.run, Case._callSetUp)
        assert not any(name in vars(t) for t in tests for name in METHODS)

    def run():
        runner = unittest.TextTestRunner(verbosity=2)
        start = time.perf_counter_ns()
        result = runner.run(suite)
        Path("elapsed").write_text(str(time.perf_counter_ns() - start))
        return result

    if mode == "load":
        loaded = unittest.defaultTestLoader.loadTestsFromNames([t.id() for t in tests])
        print(json.dumps([t.id() for group in loaded for t in group]))
        return 0

    with contextlib.ExitStack() as stack:
        if fault in ("write", "sync", "close", "rename", "top-write", "top-sync",
                     "top-close", "top-rename", "orphan"):
            stage = fault.split("-")[-1]
            method = {"write": "write", "sync": "fsync", "close": "close",
                      "rename": "rename", "orphan": "rename"}[stage]
            original = getattr(os, method)
            count = 0

            def inject(*args):
                nonlocal count
                count += 1
                if method == "rename":
                    restored()
                    hit = str(args[1]).endswith(".top30.json") == fault.startswith("top-")
                elif method == "write":
                    hit = (b'"slowest"' in args[1] if fault.startswith("top-")
                           else b'"test"' in args[1])
                else:
                    hit = count == (2 if fault.startswith("top-") else 1)
                if hit:
                    if method == "close":
                        original(*args)
                    if fault == "orphan":
                        os._exit(19)
                    raise OSError("forced " + fault)
                return original(*args)

            stack.enter_context(patch.object(timing.os, method, inject))
        elif fault == "internal":
            stack.enter_context(patch.object(timing, "_outcomes", side_effect=ValueError("internal")))
        elif fault == "zero":
            stack.enter_context(patch.object(time, "thread_time_ns", side_effect=OSError()))
            stack.enter_context(patch.object(time, "process_time_ns", return_value=10))
        elif fault == "ticks":
            stack.enter_context(patch.object(time, "monotonic_ns", side_effect=iter(range(10000))))

        if mode == "cli":
            return timing.main(["--record", RECORD, "--", "python3", "-m", "unittest",
                                *[t.id() for t in tests]])
        if mode in ("stock", "off"):
            result = run()
        else:
            sentinel = RuntimeError("unchanged")
            result = None
            try:
                with timing.collecting(RECORD, suite=suite, **identity):
                    if mode == "exception":
                        with patch.object(suite, "run", side_effect=sentinel):
                            suite.run(unittest.TestResult())
                    result = run()
            except timing.TimingError as exc:
                restored()
                Path("fault").write_text(exc.at)
                if exc.at == "entry":
                    assert result is None
                    result = run()
            except RuntimeError as exc:
                assert exc is sentinel
                restored()
                return 12
            except KeyboardInterrupt:
                restored()
                return 13
        restored()
        print("status", result.testsRun, result.wasSuccessful())
        return int(not result.wasSuccessful())


def tests(rows, role="outer"):
    return [r for r in rows if r["kind"] == "test" and r["role"] == role]


def normalize(stream):
    return re.sub(r"Ran (\d+) tests? in [\d.]+s", r"Ran \1 tests in TIME", stream)


class TimingTests(unittest.TestCase):
    def invoke(self, names="good", *, mode="on", fault="", code=0, existing=None, dest=None):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        work = directory / "work"
        work.mkdir()
        self.record = str(directory / "record")
        if dest:
            self.record = str(work / "local") if dest == "local" else "relative"
        if existing is not None:
            Path(self.record + existing).write_text("previous")
        env = dict(os.environ, PYTHONPATH=str(TOOLS))
        for key in KEYS:
            env.pop(key, None)
            if mode == "cli":
                env[key] = "hidden"
        # An importable fixture gives the loader a module spec on Python 3.15.
        start = "from release_check_tests.test_unittest_timing import fixture; raise SystemExit(fixture())"
        child = subprocess.run([sys.executable, "-B", "-c", start,
                                mode, self.record, names, fault],
                               cwd=work, env=env, text=True, capture_output=True)
        self.assertEqual(child.returncode, code, child.stderr)
        self.work = work
        self.log = (work / "events").read_text().splitlines() if (work / "events").exists() else []
        self.result = timing.read(directory / "record")
        self.rows = self.result.lines
        self.outer = tests(self.rows)
        self.nested = tests(self.rows, "nested")
        self.top = directory / "record.top30.json"
        self.err = child.stderr
        return normalize(child.stdout), normalize(child.stderr), self.log, child.returncode

    def complete(self):
        self.assertEqual(self.result[1:], ("complete", ()))
        self.assertEqual([r["seq"] for r in self.rows], list(range(1, len(self.rows) + 1)))

    def test_off_changes_nothing(self):
        self.assertEqual(self.invoke(MIX, mode="stock", code=1), self.invoke(MIX, mode="off", code=1))
        self.assertFalse(list(self.work.parent.glob("record*")))

    def test_on_keeps_streams(self):
        off = self.invoke(MIX, mode="off", code=1)
        before = int((self.work / "elapsed").read_text())
        on = self.invoke(MIX, code=1)
        after = int((self.work / "elapsed").read_text())
        print(f"px02-overhead off_ns={before} on_ns={after}", file=sys.stderr)
        self.assertEqual(off, on)
        self.complete()

    def test_record_matches_independent_log(self):
        self.invoke(MIX, code=1)
        counts = Counter()
        lines = [line for line in self.err.splitlines() if " ... " in line]
        self.assertEqual(len(lines), len(self.log))
        self.assertEqual(len(self.outer), len(lines))
        for line, name, row in zip(lines, self.log, self.outer):
            counts[name] += 1
            self.assertIn(name.rsplit(".", 1)[0], line)
            self.assertTrue(line.startswith(name.split(".")[-1] + " "))
            outcome = line.split(" ... ")[-1].lower().replace(" ", "-")
            self.assertEqual((row["id"], row["occurrence"], row["outcome"]),
                             (name, counts[name], "skip" if outcome.startswith("skipped") else outcome))
        self.assertEqual(self.rows[-1]["status"], "failed")

    def test_outcomes(self):
        self.invoke(MIX, code=1)
        self.assertEqual([r["outcome"] for r in self.outer],
                         ["ok", "fail", "error", "expected-failure", "unexpected-success", "skip", "ok"])

    def test_exit_status(self):
        for name, code in (("good", 2), ("failure", 1)):
            self.invoke(name, mode="cli", fault="rename", code=code)
            self.assertEqual(len(self.log), 1)
            self.assertFalse(Path(self.record).exists())

    def test_ordered_ids_match_plain_load(self):
        plain = json.loads(self.invoke(MIX, mode="load")[0])
        self.assertFalse(self.log)
        self.invoke(MIX, code=1)
        self.assertEqual([r["id"] for r in self.outer], plain)

    def test_run_identity(self):
        for mode in ("on", "null"):
            self.invoke("three good", mode=mode)
            self.complete()
            header = self.rows[0]
            self.assertRegex(header["cohort"], r"^2:[0-9a-f]{64}$")
            self.assertGreater(header["pid"], 0)
            for row in self.rows:
                for k in ("cohort", "pid"):
                    self.assertEqual(row[k], header[k])
                for key, value in zip(("run", "step", "worker", "revision"),
                                      ("run1", "001-case", "1", "abc")):
                    self.assertEqual(row[key], value if mode == "on" else None)
                    if mode == "null":
                        self.assertTrue(header["reasons"][key])

    def test_repeated_id(self):
        self.invoke("good good")
        self.assertEqual([t["occurrence"] for t in self.outer], [1, 2])
        self.assertEqual(self.rows[-1]["repeated"], [self.log[0]])

    def test_phase_boundaries_on_success(self):
        self.invoke(fault="ticks")
        row, = self.outer
        self.assertEqual(list(row["phases"]), ["setup_ns", "body_ns", "teardown_ns", "cleanup_ns"])
        self.assertEqual(list(row["phases"].values()), [1] * 4)
        self.assertTrue(row["elapsed_ns"] >= sum(row["phases"].values()))

    def test_phase_failures(self):
        self.invoke("setup_error teardown_error cleanup_error", code=1)
        self.assertEqual([t["outcome"] for t in self.outer], ["error"] * 3)
        self.assertEqual([k for k, v in self.outer[0]["phases"].items() if v is None],
                         ["body_ns", "teardown_ns"])
        for row in self.outer[1:]:
            self.assertNotIn(None, row["phases"].values())

    def test_body_failure_and_cleanup_error(self):
        self.invoke("both", code=1)
        self.assertEqual(self.outer[0]["classes"], ["failure", "error"])
        self.assertEqual(self.outer[0]["outcome"], "error")

    def test_override_timed_and_restored(self):
        for name, code in (("good", 0), ("setup_error", 1)):
            self.invoke(name, code=code)
            self.assertIsInstance(self.outer[0]["phases"]["setup_ns"], int)

    def test_subtests(self):
        self.invoke("parts", code=1)
        lines = [r for r in self.rows if r["kind"] == "subtest"]
        self.assertEqual([r["outcome"] for r in lines], ["ok", "fail"])
        self.assertEqual(self.outer[0]["subtests"], {"count": 2, "failed": 1})
        for row in lines:
            self.assertIsInstance(row["elapsed_ns"], int)
            self.assertNotIn("private-", str(row))
        self.complete()

    def test_cpu_scopes(self):
        self.invoke("child")
        cpu = self.outer[0]["cpu_ns"]
        self.assertEqual(set(cpu), {"thread", "process", "waited_children"})
        self.assertEqual(set(cpu), set(self.rows[0]["cpu_scopes"]))
        self.assertTrue(all(isinstance(v, int) for v in cpu.values()))
        self.assertGreater(cpu["waited_children"], 0)

    def test_unavailable_is_null(self):
        self.invoke(fault="zero")
        self.assertIsNone(self.outer[0]["cpu_ns"]["thread"])
        self.assertEqual(self.outer[0]["reasons"]["thread"], "unavailable")
        self.assertEqual(self.outer[0]["cpu_ns"]["process"], 0)

    def test_nested_exact_children(self):
        self.invoke("three")
        parent, = self.outer
        self.assertEqual([r["id"] for r in self.nested], self.log[1:])
        self.assertEqual(len(self.nested), 3)
        for row in self.nested:
            self.assertEqual(row["parent"], {k: parent[k] for k in ("case", "id", "occurrence")})
            self.assertTrue(row["seq"] < parent["seq"] and row["case"] > parent["case"])
        self.complete()

    def rewrite(self):
        for seq, row in enumerate(self.rows, 1):
            row["seq"] = seq
        raw = "".join(json.dumps(r) + "\n" for r in self.rows).encode()
        Path(self.record).write_bytes(raw)
        top = json.loads(self.top.read_bytes())
        top.update(sha256=hashlib.sha256(raw).hexdigest(), size=len(raw))
        self.top.write_text(json.dumps(top))

    def only(self, check):
        result = timing.read(self.record)
        self.assertEqual(result[1:], ("partial", (check,)))

    def test_exchanged_parents_detected(self):
        self.invoke("two three")
        self.complete()
        self.assertEqual([r["parent"]["occurrence"] for r in self.nested], [1] * 5)
        self.assertEqual([(r["id"], r["parent"]["id"]) for r in self.nested],
                         [(self.log[i], self.log[0 if i < 3 else 3]) for i in (1, 2, 4, 5, 6)])
        a, b = self.nested[0]["parent"], self.nested[-1]["parent"]
        self.assertNotEqual(a["case"], b["case"])
        for row in self.nested:
            row["parent"] = b if row["parent"] == a else a
        self.rewrite()
        self.only("nested")

    def test_private_result(self):
        self.invoke("two")
        self.assertEqual(self.outer[0]["outcome"], "ok")
        self.assertEqual([r["outcome"] for r in self.nested], ["fail", "ok"])
        self.assertEqual(self.rows[-1]["status"], "ok")

    def test_first_child_flushed_before_sibling(self):
        self.invoke("three")
        self.assertEqual(self.nested[1]["outcome"], "ok")
        self.assertEqual(self.nested[1]["id"], self.log[2])

    def test_interrupt_in_nested_run(self):
        self.invoke("interrupted_parent", code=-signal.SIGKILL)
        self.assertFalse(self.outer)
        self.assertEqual(self.nested[0]["parent"],
                         dict(case=1, id=self.log[0], occurrence=1))
        self.assertIn("references", self.result.failed_checks)

    def test_root_counted_once(self):
        self.invoke("three")
        self.assertEqual(self.outer[0]["nested"], {"count": 3, "expected": 3})
        self.complete()

    def test_dropped_nested_row(self):
        self.invoke("three")
        self.complete()
        self.rows.remove(self.nested[1])
        self.rows[-1]["counts"]["nested"]["ok"] -= 1
        self.rewrite()
        self.only("nested")

    def test_class_setup_failure_only(self):
        self.invoke("good failure", mode="broken", code=1)
        self.assertEqual([r["kind"] for r in self.rows],
                         ["header", "fixture-error", "missing", "missing", "footer"])
        self.assertEqual(self.rows[-1]["status"], "failed")
        self.only("cohort")

    def test_keyboard_interrupt(self):
        self.invoke("interrupt", code=13)
        self.assertEqual(self.outer[0]["outcome"], "interrupted")
        self.assertIn("cohort", self.result.failed_checks)
        self.assertIn("footer", self.result.failed_checks)

    def test_killed_run(self):
        self.invoke("good kill", code=-signal.SIGKILL)
        self.assertTrue(Path(self.record + ".partial").exists())
        self.assertEqual([t["id"] for t in self.outer], self.log[:1])
        self.assertEqual(self.result.verdict, "partial")

    def test_publication_failures(self):
        self.invoke()
        self.complete()
        for target in ("", "top-"):
            for operation in ("write", "sync", "close", "rename"):
                with self.subTest(target=target, operation=operation):
                    self.invoke(fault=target + operation)
                    self.assertEqual((self.work / "fault").read_text(), "exit")
                    self.assertFalse(Path(self.record).exists())
                    self.assertEqual(timing.read(self.record).verdict, "partial")

    def test_orphan_top30(self):
        self.invoke(fault="orphan", code=19)
        self.assertTrue(self.top.is_file())
        self.assertFalse(Path(self.record).exists())
        self.top.write_text("invalid")
        self.only("published")

    def test_companion_mismatch(self):
        self.invoke()
        self.complete()
        top = json.loads(self.top.read_bytes())
        for key, value in (("sha256", "f" * 64), ("size", 0)):
            self.top.write_text(json.dumps({**top, key: value}))
            self.only("published")

    def test_rows_against_footer(self):
        self.invoke()
        self.complete()
        self.rows[-1]["counts"]["outer"]["ok"] += 1
        self.rewrite()
        self.only("rows")
        self.invoke("parts", code=1)
        self.complete()
        next(r for r in self.rows if r["kind"] == "subtest")["case"] = 999
        self.rewrite()
        self.only("references")
        self.invoke()
        self.rows[0]["kind"] = "invalid"
        self.rewrite()
        self.only("footer")

    def test_slowest_30(self):
        self.invoke("two " + "good " * 32 + "child", fault="ticks")
        self.complete()
        expected = sorted(self.outer, key=lambda r: (-r["elapsed_ns"], r["id"], r["occurrence"]))
        self.assertEqual(json.loads(self.top.read_bytes())["slowest"], expected[:30])

    def test_path_refusals(self):
        for dest in ("local", "relative"):
            self.invoke(mode="cli", code=2, dest=dest)
            self.assertFalse(list(self.work.iterdir()))

    def test_each_existing_name_refused(self):
        for suffix in ("", ".partial", ".top30.partial", ".top30.json"):
            self.invoke(mode="cli", existing=suffix, code=2)
            self.assertFalse(self.log)
            self.assertEqual(Path(self.record + suffix).read_text(), "previous")
            self.assertEqual(len(list(self.work.parent.glob("record*"))), 1)

    def test_variables_hidden(self):
        self.invoke("child", mode="cli")
        self.complete()
        self.assertEqual(len(self.log), 1)

    def test_traceback_frames_unchanged(self):
        self.invoke("failure", mode="stock", code=1)
        frames = re.findall(r'File .*', self.err)
        self.assertTrue(frames)
        self.invoke("failure", code=1)
        self.assertEqual(re.findall(r'File .*', self.err), frames)

    def test_entry_refusal_leaves_suite_runnable(self):
        self.invoke(existing=".partial")
        self.assertEqual((self.work / "fault").read_text(), "entry")
        self.assertEqual(len(self.log), 1)
        self.assertEqual(Path(self.record + ".partial").read_text(), "previous")

    def test_write_failure_keeps_outcomes(self):
        control = self.invoke(MIX, code=1)
        self.complete()
        self.assertEqual(self.invoke(MIX, fault="write", code=1), control)
        self.assertEqual((self.work / "fault").read_text(), "exit")
        self.assertFalse(Path(self.record).exists())

    def test_suite_exception_unchanged(self):
        self.invoke(mode="exception", code=12)
        self.assertFalse(Path(self.record).exists())
        self.assertFalse(self.log)

    def test_publication_failure_after_restore(self):
        self.invoke(fault="rename")
        self.assertEqual((self.work / "fault").read_text(), "exit")
        self.assertFalse(Path(self.record).exists())

    def test_collector_fault_wrapped(self):
        control = self.invoke()
        self.assertEqual(self.invoke(fault="internal"), control)
        self.assertEqual((self.work / "fault").read_text(), "exit")
        self.assertEqual(len(self.log), 1)
        self.assertFalse(Path(self.record).exists())
