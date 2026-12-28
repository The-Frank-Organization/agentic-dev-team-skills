"""Opt-in timing for stock unittest suites. A final record is the publication signal."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import platform
import sys
import time
from typing import NamedTuple
import unittest

__unittest = True

_PHASES = {"_callSetUp": "setup_ns", "_callTestMethod": "body_ns",
           "_callTearDown": "teardown_ns", "doCleanups": "cleanup_ns"}
_RESULTS = {"failures": "failure", "errors": "error", "skipped": "skip",
            "expectedFailures": "expected-failure", "unexpectedSuccesses": "unexpected-success"}
_CPU = {"thread": "main thread", "process": "all threads in this process",
        "waited_children": "children reaped by this process"}
_CHECKS = ("published", "footer", "rows", "cohort", "nested", "references")


class TimingError(Exception):
    def __init__(self, *, at):
        self.at = at
        super().__init__(f"timing record failed at {at}")


class Record(NamedTuple):
    lines: list[dict]
    verdict: str
    failed_checks: tuple[str, ...]


def _encode(value):
    return (json.dumps(value, separators=(",", ":"), allow_nan=False) + "\n").encode()


def _digest(ids):
    return f"{len(ids)}:{hashlib.sha256(_encode(ids)).hexdigest()}"


def _summary(rows):
    counts = {"outer": Counter(), "nested": Counter()}
    ids = []
    for row in rows:
        if row["kind"] == "test":
            counts[row["role"]][row["outcome"]] += 1
            if row["role"] == "outer":
                ids.append(row["id"])
    return dict(counts=counts, executed=_digest(ids),
                repeated=[name for name, count in Counter(ids).items() if count > 1])


def _key(row):
    return {k: row[k] for k in ("case", "id", "occurrence")}


def _check_rows(lines, failed):
    if not lines or lines[0]["kind"] != "header" or lines[-1]["kind"] != "footer":
        failed.add("footer")
    summary = _summary(lines)
    if lines and lines[-1]["kind"] == "footer":
        if any(lines[-1].get(k) != v for k, v in summary.items()):
            failed.add("rows")
    cases = {}
    references = []
    children = Counter()
    for seq, row in enumerate(lines, 1):
        kind = row["kind"]
        if row["seq"] != seq or row["schema"] != 1:
            failed.add("rows")
        if row["cohort"] != summary["executed"] or kind == "missing":
            failed.add("cohort")
        if kind == "test":
            if row["outcome"] == "interrupted":
                failed.add("cohort")
            if row["case"] in cases:
                failed.add("references")
            cases[row["case"]] = row
            if row["role"] == "nested":
                parent = row["parent"]
                references.append(parent)
                children[parent["case"]] += 1
        elif kind == "subtest":
            references.append(_key(row))
    for ref in references:
        if ref["case"] not in cases or ref != _key(cases[ref["case"]]):
            failed.add("references")
    for case, row in cases.items():
        expected = row["nested"]["expected"]
        if expected is not None and children[case] != expected:
            failed.add("nested")


def read(path: str | os.PathLike) -> Record:
    """Keep all readable events, including records interrupted before publication."""
    lines = []
    failed = set()
    path = Path(path)
    published = path.is_file()
    source = path if published else Path(str(path) + ".partial")
    try:
        raw = source.read_bytes()
    except OSError:
        raw = b""
        published = False
    if published:
        try:
            top = json.loads(Path(str(path) + ".top30.json").read_bytes())
            published = (isinstance(top, dict) and top.get("size") == len(raw)
                         and top.get("sha256") == hashlib.sha256(raw).hexdigest())
        except (OSError, ValueError):
            published = False
    if not published:
        failed.add("published")
    for line in raw.splitlines():
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError()
            lines.append(row)
        except ValueError:
            failed.add("rows")
    try:
        _check_rows(lines, failed)
    except (ValueError, TypeError, KeyError):
        failed.add("rows")
    return Record(lines, "partial" if failed else "complete",
                  tuple(k for k in _CHECKS if k in failed))


def _write(fd, data):
    # No buffered stream. A completed event is readable by the next test.
    remaining = memoryview(data)
    while remaining:
        n = os.write(fd, data if len(remaining) == len(data) else remaining)
        if n <= 0:
            raise OSError("short write")
        remaining = remaining[n:]


def _new(path):
    return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)


def _ids(suite):
    for item in suite:
        if isinstance(item, unittest.BaseTestSuite):
            yield from _ids(item)
        else:
            yield item.id()


def _waited():
    times = os.times()
    return round((times.children_user + times.children_system) * 1_000_000_000)


def _cpu():
    readings = {}
    for name, clock in (("thread", "thread_time_ns"), ("process", "process_time_ns"),
                        ("waited_children", None)):
        try:
            readings[name] = getattr(time, clock)() if clock else _waited()
        except (AttributeError, OSError, NotImplementedError):
            readings[name] = None
    return readings


def _outcomes(result, cursor, test):
    """Read only result entries added for this case since the previous phase."""
    if result is None:
        return []
    classes = []
    for attr, label in _RESULTS.items():
        entries = getattr(result, attr, ())
        for entry in entries[cursor.get(attr, 0):]:
            target = entry[0] if isinstance(entry, tuple) else entry
            if target is test:
                classes.append(label)
            elif getattr(target, "test_case", None) is test:
                classes.append("subtest failure" if label == "failure" else label)
        cursor[attr] = len(entries)
    return classes


def _outcome(classes):
    for label, name in (("error", "error"), ("failure", "fail"), ("subtest failure", "fail"),
                        ("unexpected-success", "unexpected-success"),
                        ("expected-failure", "expected-failure"), ("skip", "skip")):
        if label in classes:
            return name
    return "ok"


class _Scope:
    def __init__(self, record, suite, identity):
        self.record = record
        self.suite = suite
        self.common = dict(identity, schema=1, pid=os.getpid())
        self.fd = None
        self.fault = None
        self.restore = ExitStack()
        self.seq = self.number = 0
        self.stack = []
        self.occurrences = Counter()
        self.rows = []
        self.loaded = None
        self.result = None
        self.last_end = None

    def observe(self, fn, *args):
        """A recorder error may prevent publication, never execution."""
        try:
            return fn(*args)
        except Exception as exc:
            if self.fault is None:
                self.fault = exc
            return None

    def emit(self, kind, **fields):
        if self.fault is None:
            self.seq += 1
            row = dict(self.common, kind=kind, seq=self.seq, **fields)
            _write(self.fd, _encode(row))
            if kind == "test":
                self.rows.append(row)

    def header(self, suite):
        self.loaded = list(_ids(suite))
        reasons = {k: "not supplied" for k, v in self.common.items() if v is None}
        self.common["cohort"] = _digest(self.loaded)
        modules = list(dict.fromkeys(name.rsplit(".", 2)[0] for name in self.loaded))
        self.emit("header", python=platform.python_version(), platform=sys.platform,
                  argv=sys.argv, modules=modules, reasons=reasons, cpu_scopes=_CPU,
                  clocks=["monotonic_ns", "thread_time_ns", "process_time_ns", "os.times"])

    def __enter__(self):
        try:
            dest = self.record
            if not isinstance(dest, str) or any(v is not None and not isinstance(v, str)
                                                for k, v in self.common.items() if k not in ("pid", "schema")):
                raise TypeError("expected text")
            if not os.path.isabs(dest) or Path(dest).resolve().is_relative_to(Path.cwd().resolve()):
                raise ValueError("record must be absolute and outside the working tree")
            self.partial = dest + ".partial"
            self.top = dest + ".top30.json"
            self.temp = dest + ".top30.partial"
            if any(os.path.lexists(p) for p in (dest, self.partial, self.top, self.temp)):
                raise FileExistsError(dest)
            self.fd = _new(self.partial)
            for name in ("ADT_TEST_TIMING", "ADT_TEST_TIMING_REVISION"):
                os.environ.pop(name, None)
            self.start = time.monotonic_ns()
            if self.suite is not None:
                self.header(self.suite)
            suite_run = unittest.TestSuite.run
            case_run = unittest.TestCase.run

            def run_suite(suite, *args, **kwargs):
                parent = self.stack[-1] if self.stack else None
                result = args[0] if args else kwargs.get("result")
                if parent is not None:
                    self.observe(parent.begin_suite, suite)
                elif self.result is None:
                    self.result = result
                    if self.loaded is None:
                        self.observe(self.header, suite)
                try:
                    return suite_run(suite, *args, **kwargs)
                finally:
                    if parent is not None:
                        parent.suites -= 1

            def run_case(test, *args, **kwargs):
                result = args[0] if args else kwargs.get("result")
                case = self.observe(_Case, self, test, result)
                if case is None:
                    return case_run(test, *args, **kwargs)
                self.stack.append(case)
                interrupted = True
                try:
                    self.observe(case.install)
                    returned = case_run(test, *args, **kwargs)
                    interrupted = False
                    if result is None:
                        case.result = returned
                    return returned
                finally:
                    self.stack.pop()
                    self.observe(case.restore.close)
                    self.observe(case.finish, interrupted)

            self.restore.callback(setattr, unittest.TestSuite, "run", suite_run)
            self.restore.callback(setattr, unittest.TestCase, "run", case_run)
            unittest.TestSuite.run = run_suite
            unittest.TestCase.run = run_case
            return self
        except Exception as exc:
            self.restore.close()
            self.observe(self.close)
            raise TimingError(at="entry") from exc

    def close(self):
        if self.fd is not None:
            fd, self.fd = self.fd, None
            os.close(fd)

    def publish(self):
        if self.result is None or self.loaded is None:
            raise ValueError("no suite result")
        for target, _ in self.result.errors:
            if not isinstance(target, unittest.TestCase):
                self.emit("fixture-error", id=target.id())
        ran = Counter(r["id"] for r in self.rows if r["role"] == "outer")
        for name in self.loaded:
            if ran[name]:
                ran[name] -= 1
            else:
                self.emit("missing", id=name)
        self.emit("footer", **_summary(self.rows), wall_ns=time.monotonic_ns() - self.start,
                  status="ok" if self.result.wasSuccessful() else "failed")
        os.fsync(self.fd)
        self.close()
        raw = Path(self.partial).read_bytes()
        outer = (r for r in self.rows if r["role"] == "outer")
        slowest = sorted(outer, key=lambda r: (-r["elapsed_ns"], r["id"], r["occurrence"]))[:30]
        fd = _new(self.temp)
        try:
            _write(fd, _encode(dict(sha256=hashlib.sha256(raw).hexdigest(),
                                    size=len(raw), slowest=slowest)))
            os.fsync(fd)
        finally:
            os.close(fd)
        if os.path.lexists(self.top) or os.path.lexists(self.record):
            raise FileExistsError(self.record)
        os.rename(self.temp, self.top)
        os.rename(self.partial, self.record)

    def __exit__(self, typ, value, tb):
        self.observe(self.restore.close)
        if typ is None and self.fault is None:
            self.observe(self.publish)
        self.observe(self.close)
        if typ is None and self.fault is not None:
            raise TimingError(at="exit") from self.fault
        return False


class _Case:
    def __init__(self, scope, test, result):
        self.scope, self.test, self.result = scope, test, result
        self.restore = ExitStack()
        self.suites = 0
        self.expected = None
        self.children = 0
        self.cursor = {k: len(getattr(result, k, ())) for k in _RESULTS}
        self.classes = []
        self.reasons = {}
        self.phases = dict.fromkeys(_PHASES.values())
        self.parts = dict(count=0, failed=0)
        self.depth = len(scope.stack)
        self.role = "nested" if self.depth else "outer"
        name = test.id()
        scope.number += 1
        scope.occurrences[self.role, name] += 1
        self.key = dict(case=scope.number, id=name, occurrence=scope.occurrences[self.role, name])
        self.parent = None
        if self.depth:
            parent = scope.stack[-1]
            parent.children += 1
            self.parent = parent.key
        self.start = time.monotonic_ns()
        self.cpu = _cpu()

    def begin_suite(self, suite):
        self.suites += 1
        if self.suites == 1:
            self.expected = (self.expected or 0) + suite.countTestCases()

    def capture(self):
        if self.result is None:
            self.result = getattr(getattr(self.test, "_outcome", None), "result", None)
        changes = _outcomes(self.result, self.cursor, self.test)
        self.classes.extend(changes)
        return changes

    def timed(self, original, phase):
        def call(*args, **kwargs):
            self.scope.observe(self.capture)
            start = self.scope.observe(time.monotonic_ns)
            try:
                return original(*args, **kwargs)
            finally:
                end = self.scope.observe(time.monotonic_ns)
                if end is not None and start is not None:
                    self.phases[phase] = (self.phases[phase] or 0) + end - start
        return call

    def subtests(self, original):
        @contextmanager
        def part(*args, **kwargs):
            self.parts["count"] += 1
            index = self.parts["count"]
            start = self.scope.observe(time.monotonic_ns)
            try:
                with original(*args, **kwargs) as value:
                    yield value
            finally:
                self.scope.observe(self.finish_part, start, index)
        return part

    def finish_part(self, start, index):
        elapsed = time.monotonic_ns() - start
        outcome = _outcome(self.capture())
        if outcome in ("error", "fail"):
            self.parts["failed"] += 1
        self.scope.emit("subtest", **self.key, index=index, outcome=outcome, elapsed_ns=elapsed)

    def install(self):
        if not self.depth and self.scope.last_end is not None:
            self.scope.emit("between", elapsed_ns=self.start - self.scope.last_end)
        for attr in (*_PHASES, "subTest"):
            original = getattr(self.test, attr, None)
            if original is None:
                self.reasons[_PHASES.get(attr, attr)] = "unavailable"
                continue
            wrapper = (self.subtests(original) if attr == "subTest"
                       else self.timed(original, _PHASES[attr]))
            if attr in vars(self.test):
                self.restore.callback(setattr, self.test, attr, vars(self.test)[attr])
            else:
                self.restore.callback(delattr, self.test, attr)
            setattr(self.test, attr, wrapper)

    def finish(self, interrupted):
        end = time.monotonic_ns()
        if not self.depth:
            self.scope.last_end = end
        cpu = {}
        for k, value in _cpu().items():
            if value is None or self.cpu[k] is None:
                self.reasons[k] = "unavailable"
                cpu[k] = None
            else:
                cpu[k] = value - self.cpu[k]
        self.capture()
        self.scope.emit("test", **self.key, module=type(self.test).__module__,
                        role=self.role, depth=self.depth, parent=self.parent,
                        classes=self.classes, outcome="interrupted" if interrupted else _outcome(self.classes),
                        start_ns=self.start, elapsed_ns=end - self.start, phases=self.phases,
                        cpu_ns=cpu, reasons=self.reasons, subtests=self.parts,
                        nested=dict(count=self.children, expected=self.expected))


def collecting(record, *, run, step, worker, revision, suite):
    """Time one loaded suite. Only an entry refusal permits an untimed fallback."""
    return _Scope(record, suite, dict(run=run, step=step, worker=worker, revision=revision))


class _Program(unittest.TestProgram):
    # Keep unittest's parser, loader, runner and exit conventions.
    def runTests(self):
        try:
            super().runTests()
        except SystemExit as exc:
            self.status = int(exc.code or 0)


def main(argv):
    parser = argparse.ArgumentParser(prog="python3 -m unittest_timing", allow_abbrev=False)
    parser.add_argument("--record", required=True)
    for option in ("run", "step", "worker", "revision"):
        parser.add_argument("--" + option)
    if "--" not in argv:
        return 2
    end = argv.index("--")
    if argv[end + 1:end + 4] != ["python3", "-m", "unittest"]:
        return 2
    try:
        args = parser.parse_args(argv[:end])
    except SystemExit as exc:
        return int(exc.code)
    program = None
    try:
        with collecting(suite=None, **vars(args)):
            program = _Program(module=None, argv=["python3 -m unittest", *argv[end + 4:]])
    except TimingError:
        return program.status if program and program.status else 2
    return program.status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
