"""Exercise the parts checker without running a guard or an adapter suite."""

import contextlib
import errno
import hashlib
import io
import json
import os
import pwd
import re
import select
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import adapter_parts as ap


REPO = Path(__file__).resolve().parents[2]
SCRIPT = Path("tools/adapters/claude-code/test-adapter.sh")
REAL_KILLPG = os.killpg
SOURCE = Path(ap.__file__).resolve()
MODULES = ("one", "two", "three")
PROGRAM = """\
import unittest

class Sample(unittest.TestCase):
    def test_a(self): pass
    def test_b(self): pass
"""
SHELL = b"PASS alpha\nnoise\nPASS beta\n"
META = dict(type=stat.S_IFDIR, mode=448, mtime_ns=1)
SEAL = dict(exists=True, folder=dict(META, uid=1, gid=2),
            entries={"projects": dict(META, uid=1, gid=2, size=32)},
            projects={"sample": META})
MESSAGE = "approval seal metadata changed"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write(path, value):
    path.write_text(json.dumps(value) + "\n", encoding="utf-8")


def read(path):
    return json.loads(path.read_bytes())


def script(*groups):
    return "".join('if (cd "$ROOT" && PYTHONPATH="$ROOT/tools" python3 -B -m unittest '
                   + group + ' >"$log" 2>&1) &&\n' for group in groups)


def launch(args, cwd, env=None):
    return subprocess.run(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=60)


def tree_state(root):
    def visit(p):
        s = p.lstat()
        value = (s.st_dev, s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
        if stat.S_ISLNK(s.st_mode):
            return value, os.readlink(p)
        if stat.S_ISDIR(s.st_mode):
            return value, {f.name: visit(f) for f in sorted(p.iterdir())}
        return value, p.read_bytes()
    return visit(root)


class Fixture(unittest.TestCase):
    def setUp(self):
        # OUT cannot live under /tmp. All fixtures stay inside this one folder.
        parent = Path(tempfile.gettempdir()).resolve()
        if parent.is_relative_to(Path("/tmp").resolve()):
            parent = Path("/var/tmp")
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(dir=parent))).resolve()
        self.repo = self.base / "repo"
        self.tools = self.repo / "tools"
        self.script = self.repo / SCRIPT
        self.script.parent.mkdir(parents=True)
        self.out = self.base / "output ' one"
        self.private = self.base / "private"
        self.private.mkdir()
        self.enterContext(patch.object(ap, "PRIVATE_PARENT", self.private))
        self.enterContext(patch.dict(ap.REFERENCES))
        self.enterContext(patch.dict(os.environ, {
            "PATH": os.pathsep.join([str(Path(sys.executable).parent), os.defpath]),
            "PYTHONDONTWRITEBYTECODE": "1",
        }))
        self.script.write_text(script(*MODULES))
        ap.REFERENCES[digest(self.script.read_bytes())] = (2, digest(b"PASS alpha\nPASS beta\n"))
        (self.tools / "__init__.py").touch()
        # A mutant must be the actual import, including in new interpreters.
        if "PX38_SOURCE_SHA256" in os.environ:
            self.assertEqual(SOURCE, Path(os.environ["PYTHONPATH"].split(os.pathsep)[0]).resolve()
                             / "adapter_parts.py")
            self.assertEqual(digest(SOURCE.read_bytes()), os.environ["PX38_SOURCE_SHA256"])
        shutil.copyfile(SOURCE, self.tools / "adapter_parts.py")
        for module in MODULES:
            source = PROGRAM.replace("test_b", "test_b_skipped") if module == "two" else PROGRAM
            if module == "one" and self._testMethodName == "test_ignored_cleanup_error_is_found":
                source = PROGRAM.replace("def test_a(self): pass", """
    def test_a(self):
        import os, tempfile
        inner = unittest.TestCase()
        folder = tempfile.mkdtemp(dir=os.environ['OUTSIDE'])
        print(folder, flush=True)
        with open(os.path.join(folder, "keep"), "w") as f:
            f.write("not empty")
        inner.addCleanup(os.rmdir, folder)
        self.addCleanup(inner.doCleanups)""")
            (self.tools / (module + ".py")).write_text(source)
        self.git("init", "-q")
        self.commit()

    def git(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        result = launch(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                         "-c", "commit.gpgsign=false", *args], self.repo, env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def commit(self):
        self.git("add", "tools")
        self.git("commit", "-qm", "fixture")

    def cli(self, *args):
        with contextlib.chdir(self.repo), contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code = ap.main([args[0], "--out", str(self.out), *args[1:]])
        self.output = out.getvalue()
        self.error = err.getvalue()
        return code

    def make_plan(self):
        self.assertEqual(self.cli("plan"), 0, self.error)
        self.file = self.out / "plan.json"
        self.spec = read(self.file)
        self.root = Path(self.spec["root"])
        self.assertEqual(self.root.parent, self.private)
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o700)
        self.assertEqual(self.spec["commit"], self.git("rev-parse", "HEAD"))
        self.assertEqual(self.spec["tree"], self.git("rev-parse", "HEAD^{tree}"))
        self.assertEqual(self.spec["script"], digest(self.script.read_bytes()))

    def attempt(self, part, number=1):
        return self.out / f"{part:02}-{number}"

    def record(self, stage):
        self.assertEqual(self.cli("bytecode", stage), 0, self.error)

    def reasons(self, *expected):
        reasons = ap.check(self.repo, self.out)
        self.assertEqual(sorted({int(line.split(":", 1)[0]) for line in reasons}),
                         sorted(expected), reasons)


class Parts(Fixture):
    def test_three_lines_in_order(self):
        self.script.write_text(script("a b", "c d", "e f"))
        self.assertEqual(ap.parts(self.script), [(), ("a", "b"), ("c", "d"), ("e",), ("f",)])
        for lines in (("a", "b"), ("a", "b", "c", "d"), ("a", "b", "c a")):
            with self.subTest(lines=lines):
                self.script.write_text(script(*lines))
                with self.assertRaises(ValueError):
                    ap.parts(self.script)

    def test_unknown_script_is_refused(self):
        self.script.write_bytes(self.script.read_bytes() + b"\n")
        self.commit()
        self.assertEqual(self.cli("plan"), 2)
        self.assertIn("no shell reference for this script, use the complete script", self.error)
        self.assertFalse(self.out.exists())

    def test_this_checkout(self):
        path = REPO / SCRIPT
        lines = [re.findall(r"tools\.adapters\.tests\.\w+", line)
                 for line in path.read_text().splitlines() if " -m unittest " in line]
        self.assertEqual(len(lines), 3)
        result = ap.parts(path)
        self.assertEqual(result, [(), tuple(lines[0]), tuple(lines[1]), *((m,) for m in lines[2])])
        for module in sum(lines, []):
            self.assertTrue(REPO.joinpath(*module.split(".")).with_suffix(".py").is_file())


class Plan(Fixture):
    def test_commands_are_exact(self):
        with patch.dict(os.environ, dict(ADT_SEAT="seat", CODEX_THREAD_ID="session",
                                         GIT_DIR="invalid", RELAY_ROOT="other")):
            self.make_plan()
        printed = []
        pairs = ap.commands(self.spec)
        self.assertEqual(len(pairs), 4)
        folders = set()
        for i, (modules, pair) in enumerate(zip([(), ("one",), ("two",), ("three",)], pairs), 1):
            self.assertEqual(len(pair), 2)
            for k, argv in enumerate(pair, 1):
                dest = self.attempt(i, k)
                self.assertEqual(list(dest.iterdir()), [])
                self.assertEqual(argv[:2], ["/usr/bin/env", "-i"])
                child = (["python3", "-B", "-m", "tools.adapter_parts", "witness",
                          str(dest / "witness"), *modules] if modules else ["bash", str(SCRIPT), "shell"])
                tokens = argv[2:-len(child)]
                env = dict(word.split("=", 1) for word in tokens)
                self.assertEqual(len(tokens), len(env))
                home, tmp = self.root / dest.name / "home", self.root / dest.name / "tmp"
                expected = {key: os.environ[key] for key in ("PATH", "LANG", "USER", "LOGNAME")
                            if key in os.environ}
                expected.update(HOME=str(home), TMPDIR=str(tmp), TEMP=str(tmp), TMP=str(tmp),
                                PYTHONDONTWRITEBYTECODE="1")
                if modules:
                    expected["PYTHONPATH"] = str(self.tools)
                self.assertEqual(env, expected)
                self.assertEqual(argv[-len(child):], child)
                for path in (home, tmp):
                    self.assertNotIn(path, folders)
                    self.assertEqual(list(path.iterdir()), [])
                    folders.add(path)
                guard = ["python3", "-B", "tools/release-check.py", "guarded",
                         "--out", str(dest / "guard"), "--", *argv]
                line = f"cd {shlex.quote(str(self.repo))} && {shlex.join(guard)} > {shlex.quote(str(dest / 'log'))} 2>&1"
                self.assertEqual(self.spec["parts"][i-1]["commands"][k-1], line)
                if k == 1:
                    printed.append(line)
        self.assertEqual(self.output.splitlines(), printed)
        for name in ("home", "tmp"):
            loader = self.root / "loader" / name
            self.assertTrue(loader.is_dir())
            self.assertNotIn(loader, folders)

    def test_setup_faults_are_refused(self):
        def reject(case):
            with self.subTest(case=case):
                self.out = self.base / case
                self.assertEqual(self.cli("plan"), 2, self.output)
                self.assertFalse((self.out / "plan.json").exists())

        (self.base / "existing").mkdir()
        reject("existing")
        with patch.dict(os.environ, PATH=".:" + os.environ["PATH"]):
            reject("relative")
        with patch.dict(os.environ, PATH=os.environ["PATH"] + ":"):
            reject("empty")
        shim = self.base / "bin"
        shim.mkdir()
        (shim / "python3").write_text("#!/bin/sh\nprintf 'different interpreter\\n'\n")
        (shim / "python3").chmod(0o700)
        with patch.dict(os.environ, PATH=str(shim) + ":" + os.environ["PATH"]):
            reject("interpreter")
        one = self.tools / "one.py"
        one.write_text("raise ImportError('planned')\n")
        reject("dirty")
        self.commit()
        reject("load")
        one.write_text(PROGRAM + "\ndef load_tests(loader, suite, pattern):\n"
                       "    suite.addTests(list(suite))\n    return suite\n")
        self.commit()
        reject("duplicate")
        one.unlink()
        other = self.base / "foreign.py"
        other.write_text(PROGRAM)
        one.symlink_to(other)
        self.commit()
        reject("foreign")


class Evidence(Fixture):
    """Synthetic guarded rows, including the exact shape of the seal metadata."""

    def setUp(self):
        super().setUp()
        self.make_plan()
        self.pairs = ap.commands(self.spec)
        self.sentinel = self.base / "sentinel"
        self.sentinel.mkdir()
        (self.sentinel / "keep").write_bytes(b"keep\n")
        self.enterContext(patch.object(ap.os, "killpg", side_effect=ProcessLookupError))
        self.log = self.attempt(2) / "log"
        self.proof = self.attempt(2) / "witness"
        self.guard = self.attempt(2) / "guard"
        self.result = self.guard / "result.json"
        self.child = self.guard / "guarded-child.json"

    def row(self, i, k=1, *, refused=False):
        dest = self.attempt(i, k)
        guard = dest / "guard"
        guard.mkdir()
        pid = 7000 + i * 10 + k
        argv = self.pairs[i-1][k-1]
        write(guard / "guarded-child.json", dict(pid=pid, pgid=pid, argv=argv))
        result = dict(argv=argv, command_exit=0, exit=0, error=None, seal_difference=False)
        after = json.loads(json.dumps(SEAL))
        if refused:
            result.update(exit=2, seal_difference=True, error=MESSAGE,
                          seal_stop=dict(kind="seal-difference", message=MESSAGE))
            after["projects"]["sample"]["mtime_ns"] += 1
        write(guard / "seal-before.json", SEAL)
        write(guard / "seal-after.json", after)
        write(guard / "result.json", result)
        if i == 1:
            (dest / "log").write_bytes(SHELL)
            return
        module = MODULES[i-2]
        names = [f"{module}.Sample.test_{x}" for x in "ab"]
        if module == "two":
            names[1] += "_skipped"
        self.assertEqual(self.spec["parts"][i-1]["names"], names)
        lines = "".join(f"{name.split('.')[-1]} ({name}) ... ok\n" for name in names)
        tail = ""
        if module == "two":
            lines = lines.replace("... ok", "... A2_PHASE b\nok", 1)
            tail = "A2_PHASE done\n"
        if refused:
            tail += "release-check guarded: approval seal metadata changed\n"
        (dest / "log").write_text(lines + "\n" + "-" * 70 + "\nRan 2 tests in 0.012s\n\nOK\n" + tail)
        probe = str(self.root / dest.name / "tmp" / "probe")
        rows = [dict(pid=pid, pgid=pid, executable=sys.executable, version=sys.version,
                     modules=[module]), {"path": probe}, {"probe": probe}, {"end": True}]
        (dest / "witness").write_text("".join(json.dumps(r) + "\n" for r in rows))

    def fill(self, retry=False):
        self.record("before")
        self.row(1)
        self.row(2, refused=retry)
        if retry:
            self.row(2, 2)
        self.record("client")
        self.row(3)
        self.row(4)
        self.record("after")

    def reset(self):
        for p in self.out.iterdir():
            if p.is_dir():
                shutil.rmtree(p)
                p.mkdir()
            elif p != self.file:
                p.unlink()
        write(self.file, self.spec)


class Witness(Evidence):
    def test_same_start_as_unittest(self):
        source = """\
import json, os, sys, tempfile, unittest

class Sample(unittest.TestCase):
    def test_example(self):
        print(json.dumps([sys.argv, sys.path, dict(os.environ), self.id()]), flush=True)
        def forbidden(*args):
            raise AssertionError("the witness used a replaced os.write")
        original = os.write
        os.write = forbidden
        try:
            folder = tempfile.mkdtemp(prefix="relative-", dir=".")
            os.rmdir(folder)
        finally:
            os.write = original
        pid = os.fork()
        if not pid:
            folder = tempfile.mkdtemp(prefix="fork-")
            os.rmdir(folder)
            os._exit(0)
        self.assertEqual(os.waitpid(pid, 0), (pid, 0))
"""
        record = self.base / "proof"
        env = dict(os.environ, TMPDIR=str(self.base), PYTHONPATH=str(self.tools))
        for code in (0, 1):
            with self.subTest(code=code):
                (self.tools / "one.py").write_text(source + ("        self.fail('planned')\n" if code else ""))
                normal = launch(["python3", "-B", "-m", "unittest", "-v", "one"], self.repo, env)
                seen = launch(["python3", "-B", "-m", "tools.adapter_parts", "witness",
                               str(record), "one"], self.repo, env)
                self.assertEqual((normal.returncode, seen.returncode), (code, code), seen.stderr)
                self.assertEqual(json.loads(seen.stdout), json.loads(normal.stdout))
                self.assertIn("test_example (one.Sample.test_example)", seen.stderr)
                rows = [json.loads(line) for line in record.read_bytes().splitlines()]
                self.assertEqual(rows[0]["modules"], ["one"])
                self.assertTrue(any(Path(r.get("path", "")).name.startswith("fork-") for r in rows))
                relative, = [Path(r["path"]) for r in rows
                             if Path(r.get("path", "")).name.startswith("relative-")]
                self.assertEqual(relative.parent, self.repo)
                self.assertEqual(rows[-1], {"end": True})
                record.unlink()
        silent = launch(["python3", "-B", "-c",
                         "import sys; sys.addaudithook = lambda hook: None; "
                         "from tools.adapter_parts import witness; from pathlib import Path; "
                         "witness(Path(sys.argv[1]), ['one'])", str(record)], self.repo, env)
        self.assertEqual(silent.returncode, 2, silent.stderr)
        self.assertNotIn("test_example", silent.stderr)
        self.assertEqual(silent.stdout, "")

    def test_ignored_cleanup_error_is_found(self):
        # The nested instance gets no TestResult. Its caller ignores False.
        self.record("before")
        self.row(1)
        self.row(2)
        folder = self.base / "stays"
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all", "--", "tools"), "")
        record = self.base / "actual"
        folder.mkdir()
        env = dict(os.environ, TMPDIR=str(self.root / "02-1/tmp"), OUTSIDE=str(folder),
                   PYTHONPATH=str(self.tools))
        result = launch(["python3", "-B", "-m", "tools.adapter_parts", "witness", str(record), "one"],
                        self.repo, env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.splitlines()[-1], "OK")
        leftover = Path(result.stdout.strip())
        self.assertEqual(leftover.parent, folder)
        self.assertTrue(leftover.is_dir())
        records = [json.loads(line) for line in record.read_bytes().splitlines()]
        self.assertIn({"path": str(leftover)}, records)
        # Keep the real audit lines, with the identity of the synthetic receipt.
        self.proof.write_bytes(self.proof.read_bytes().splitlines(keepends=True)[0] +
                               b"".join(record.read_bytes().splitlines(keepends=True)[1:]))
        self.record("client")
        self.row(3)
        self.row(4)
        self.record("after")
        self.reasons(11)
        (leftover / 'keep').unlink()
        leftover.rmdir()
        self.reasons()


# A second, independent checkout. Keep the four eligible modules in positions 4..7.
SPLIT_MODULES = {i: "tools.adapters.tests.test_" + name for i, name in enumerate(
    ("authority_hooks", "pre_tool_use", "act_contract", "relay_monitor"), 4)}
HOOK_FILES = ("authority_hooks", "authority-hook", "pre_tool_use", "hook_files", "window")
MONITOR_FILES = ("window", "window_record", "doorbell_note", "relay-monitor")
KEY = "KeyFolderTests.test_key_folders_supplied"
CHAT = "ReturningChatPassTests."
INHERITED = CHAT + "test_key_folders_supplied"
DESCRIPTION = "C2 replaces the former own-folder Read pass with a refusal."
BELL = "DoorbellExitTests.test_sigterm_during_startup_prints_one_line"
PHASE = "A2_PHASE primary-import-hold spawn=3.000000001 signal=5.000000001 hold=2.0"
REFUSAL = "release-check guarded: " + MESSAGE
LABELS = ("answer-A callback claim-relay-1 partial flush-1 ack-relay-1 answer-B "
          "claim-relay-2 flush-2 ack-relay-2 saved claim-relay-3 flush-3 ack-relay-3 saved next").split()
DOORBELL = ("adt connect --doorbell", "adt inbox fixture.implementer",
            "adt read c1234567-89ab-4def-8123-456789abcdef")
CONNECT = "adt connect --key /tmp/jack's key"
READER = "CodexReaderExitTests.test_closed_reader_ends_without_a_relay"
PROBE = "BoundedStatusTests.test_combined_worst_case_fits_status_budget"
WAITS = [["ps", 0.25], ["run", "version", 1.0]]
OPERATOR = "OperatorTests.test_notifier_failure_is_recorded_and_does_not_stall"
LOCK = "LockHomeCensusTests.test_lock_users_run_under_the_scratch_home"


def ordinary(method, commands):
    return [f"ReturningChatPassTests ordinary pass: {method} {host} {tool} " + repr({key: command})
            for host, tool, key in (("claude-code", "Bash", "command"), ("codex", "exec_command", "cmd"))
            for command in commands]


OUTPUT = {
    CHAT + "test_doorbell_inbox_read_classification":
        ordinary("test_doorbell_inbox_read_classification", DOORBELL),
    CHAT + "test_home_limits": ordinary("test_home_limits", ["adt connect --key /tmp/key"])
        + ordinary("test_home_limits", ["adt connect --key '/tmp/key'"]),
    CHAT + "test_pass_home_with_space_quoted": ordinary("test_pass_home_with_space_quoted", [CONNECT]),
    PROBE: ["STATUS_BUDGET_PROBE " + json.dumps(dict(mode=m, elapsed=0.5, waits=WAITS))
            for m in ("status", "session-start")],
    "BoundedStatusTests.test_root_reads_stay_inside_the_status_deadline":
        ["ROOT_CAP_PROBE " + json.dumps(dict(mode=m, elapsed=0.5, waits=WAITS + [["root", 0.5]]))
         for m in ("status", "session-start")],
    READER: ["reader exit observation 123 1 0.05", "reader exit observation 456 1 1e-05"],
    "CompletedPageTests.test_queued_read_keeps_first_page_time":
        ["A7 completed writes 2 elapsed_ns " + repr(list(zip(LABELS, range(16))))],
    LOCK: ['LOCK_HOME_HELPER_USERS {"helper": ["WindowTests"]}'],
    OPERATOR: [],  # Populated with the private root of each checkout.
    "StatusEvidenceTests.test_plain_status_mismatch_word":
        [f"A29_COLD_STATUS host={host} elapsed_s=0.25" for host in ("codex", "claude-code")],
}
# Include diagnostics on the small Mac side too, to exercise both readers.
SMALL = {
    4: ["GitHookTests.test_one_deadline_git", "GitHookTests.test_section_9_git_rows", "Other.test_z"],
    5: sorted([KEY, INHERITED, *(s for s in OUTPUT if s.startswith(CHAT))]),
    6: ["Contract.test_a", "Contract.test_b"],
    7: sorted([BELL, "Other.test_z", *(s for s in OUTPUT if not s.startswith(CHAT))]),
}
MAC = {4: SMALL[4][1::-1], 5: [KEY], 6: [], 7: list(reversed(SMALL[7]))}
GROUPS = [(), ("one",), ("two",), *((m,) for m in SPLIT_MODULES.values())]


def rule_files(i):
    yield SPLIT_MODULES[i].replace(".", "/") + ".py"
    for name in (HOOK_FILES if i in (4, 5) else MONITOR_FILES if i == 7 else ()):
        yield "tools/adapters/" + name + ".py"
    if i in (4, 5):
        yield "tools/relay_engine/approval_seal.py"


def small_module(i, trace):
    code = ["import os, sys, unittest, json",
            f"with open({str(trace)!r}, 'a') as f:",
            "    print(json.dumps(dict(os.environ)), file=f)"]
    previous = None
    for name in SMALL[i]:
        cls, method = name.split(".")
        if cls != previous:
            parent = "KeyFolderTests" if cls == "ReturningChatPassTests" else "unittest.TestCase"
            code.append(f"class {cls}({parent}):")
            previous = cls
        if name == INHERITED:
            continue
        code.append(f"    def {method}(self):")
        if name == KEY:
            code.append(f"        {DESCRIPTION!r}")
        if name == BELL:
            code.append(f"        print({PHASE!r}, file=sys.stderr)")
        for line in OUTPUT.get(name, ()):
            code.append(f"        print({line!r})")
        code.append("        pass")
    return "\n".join(code) + "\n"


def inventory(folder):
    return {p.relative_to(folder).as_posix(): digest(p.read_bytes())
            for p in folder.rglob("*") if p.is_file()}


def vectors(spec, i, modules):
    """Build expected commands without calling commands(), _env() or _printed()."""
    pair, printed = [], []
    for k in (1, 2):
        tag = f"{i:02}-{k}"
        dest = Path(spec["out"]) / tag
        root = Path(spec["root"]) / tag
        tmp = str(root / "tmp")
        env = dict(spec["env"], HOME=str(root / "home"), TMPDIR=tmp, TEMP=tmp, TMP=tmp,
                   PYTHONDONTWRITEBYTECODE="1")
        cmd = ["bash", str(SCRIPT), "shell"]
        if modules:
            env["PYTHONPATH"] = str(Path(spec["repo"]) / "tools")
            cmd = ["python3", "-B", "-m", "tools.adapter_parts", "witness", str(dest / "witness"), *modules]
        argv = ["/usr/bin/env", "-i", *(f"{a}={b}" for a, b in sorted(env.items())), *cmd]
        pair.append(argv)
        guard = ["python3", "-B", "tools/release-check.py", "guarded", "--out", str(dest / "guard"),
                 "--", *argv]
        log = shlex.quote(str(dest / "log"))
        redir = (f"> {shlex.quote(str(dest / 'stdout'))} 2> {log}"
                 if i >= 4 and GROUPS[i-1][0] in spec.get("selection", {}).get("modules", {})
                 else f"> {log} 2>&1")
        printed.append(f"cd {shlex.quote(spec['repo'])} && {shlex.join(guard)} {redir}")
    return pair, printed


def server_env(server, root, marker):
    tmp = str(root / "tmp")
    return dict(HOME=str(root / "home"), TMPDIR=tmp, TMP=tmp, TEMP=tmp, PATH=server["path"],
                USER=server["user"], LOGNAME=server["user"], LANG="C.UTF-8", PYTHON_COLORS="0",
                PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", ADT_RELEASE_STEP=marker,
                PYTHONPATH=str(Path(server["repo"]) / "tools"))


class SplitFixture(unittest.TestCase):
    git = Fixture.git
    attempt = Fixture.attempt

    def setUp(self):
        parent = Path(tempfile.gettempdir()).resolve()
        if parent.is_relative_to(Path("/tmp").resolve()):
            parent = Path("/var/tmp")
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(dir=parent))).resolve()
        self.repo = self.base / "repo"
        self.out = self.base / "output ' one"
        self.file = self.out / "plan.json"
        self.copy = self.base / "source"
        self.remote = self.base / "server out"
        self.trace = self.base / "imports"
        operator = {"dispatch": "d2", "file": "lane/r2.md", "root": str(self.base), "cc": None,
                    "from": "a.planner", "parent": None, "phase": "SITREP", "role": "Pair Planner",
                    "status": None, "time": "20260912-000002", "to": "operator"}
        self.enterContext(patch.dict(OUTPUT, {OPERATOR: [json.dumps(operator)]}))
        self.choice = self.base / "choice.json"
        self.private = self.base / "private"
        self.private.mkdir()
        self.enterContext(patch.object(ap, "PRIVATE_PARENT", self.private))
        self.enterContext(patch.dict(ap.REFERENCES))
        self.enterContext(patch.dict(os.environ, {
            "PATH": os.pathsep.join([str(Path(sys.executable).parent), os.defpath]),
            "PYTHONDONTWRITEBYTECODE": "1",
        }))
        os.environ.pop("ADT_RELEASE_STEP", None)
        if "PX38_SOURCE_SHA256" in os.environ:
            self.assertEqual(SOURCE, Path(os.environ["PYTHONPATH"].split(os.pathsep)[0]).resolve()
                             / "adapter_parts.py")
            self.assertEqual(digest(SOURCE.read_bytes()), os.environ["PX38_SOURCE_SHA256"])
        self.tools = self.repo / "tools"
        self.script = self.repo / SCRIPT
        self.script.parent.mkdir(parents=True)
        self.script.write_text(script("one", "two", " ".join(SPLIT_MODULES.values())))
        ap.REFERENCES[digest(self.script.read_bytes())] = (2, digest(b"PASS alpha\nPASS beta\n"))
        for name in ("release_check_integration.py", "release-check.py"):
            shutil.copyfile(REPO / "tools" / name, self.tools / name)
        shutil.copyfile(SOURCE, self.tools / "adapter_parts.py")
        for name in ("one", "two"):
            (self.tools / f"{name}.py").write_text(PROGRAM)
        for i in SPLIT_MODULES:
            for j, name in enumerate(rule_files(i)):
                path = self.repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("# dependency\n" if j else small_module(i, self.trace))
                path.chmod(0o644)
        for name in ("", "adapters", "adapters/tests"):
            (self.tools / name / "__init__.py").touch()
        (self.repo / "top").write_text("root file\n")
        self.git("init", "-q")
        self.git("config", "core.filemode", "true")
        self.git("add", ".")
        self.git("commit", "-qm", "reference")
        self.ref = self.git("rev-parse", "HEAD")
        self.git("commit", "--allow-empty", "-qm", "candidate")
        self.head = self.git("rev-parse", "HEAD")
        self.tree = self.git("rev-parse", "HEAD^{tree}")
        self.server = dict(host="debianHome", user=pwd.getpwuid(os.getuid()).pw_name,
                           path=os.environ["PATH"], repo=str(self.copy), out=str(self.remote))
        if hasattr(ap, "SPLIT") and self._testMethodName != "test_output_tables_name_real_tests":
            self.enterContext(patch.dict(ap.SPLIT, {
                m: replace(ap.SPLIT[m], mac=tuple(MAC[i])) for i, m in SPLIT_MODULES.items()
            }))

    def selection(self, indices):
        return dict(tree=self.tree, server=self.server.copy(), modules={
            SPLIT_MODULES[i]: dict(reference=self.ref, record="a" * 64) for i in indices})

    def call(self, command, *args):
        server = command == "server"
        target = self.remote if server else self.out
        with contextlib.chdir(self.copy if server else self.repo), \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                status = ap.main([command, "--out", str(target), *map(str, args)])
            except SystemExit as exc:
                if exc.code != 2 or "usage:" not in err.getvalue():
                    raise
                # An unknown CLI option cannot count as a domain refusal.
                status = None
        self.output, self.error = out.getvalue(), err.getvalue()
        return status

    def planned(self, indices):
        args = []
        if indices:
            write(self.choice, self.selection(indices))
            args = ["--select", self.choice]
        status = self.call("plan", *args)
        self.assertEqual(status, 0, f"{self.id()}: plan for {list(indices)}: {self.error}")
        self.spec = read(self.file)
        self.pin = digest(self.file.read_bytes())

    def reject_selection(self, obj, reason):
        write(self.choice, obj)
        status = self.call("plan", "--select", self.choice)
        self.assertIn(reason, self.error, f"{self.id()}: selection must identify {reason}")
        self.assertEqual(status, 2, self.error)
        self.assertFalse(self.file.exists())
        if self.out.exists():
            shutil.rmtree(self.out)

    def assert_vectors(self, indices):
        printed = []
        if indices:
            self.assertEqual(self.spec["selection"], self.selection(indices))
            printed.append(self.pin)
            for i in sorted(indices):
                argv = ["python3", "-B", "tools/adapter_parts.py", "server", "--out",
                        str(self.remote), "--plan", self.pin, str(i)]
                printed.append(f"cd {shlex.quote(str(self.copy))} && {shlex.join(argv)}")
        for i, (part, modules) in enumerate(zip(self.spec["parts"], GROUPS, strict=True), 1):
            self.assertEqual(part["modules"], list(modules))
            if i >= 4:
                names = [modules[0] + "." + s for s in SMALL[i]]
                self.assertEqual(part["names"], names)
            if i in indices:
                modules = [n for n in names if n.removeprefix(modules[0] + ".") in MAC[i]]
                self.assertEqual(part["mac"], modules)
                if not modules:
                    self.assertEqual(part["commands"], [])
                    continue
            else:
                self.assertEqual(set(part), {"modules", "names", "commands"})
            pair, lines = vectors(self.spec, i, modules)
            self.assertEqual(list(ap.commands(self.spec)[i-1]), pair)
            self.assertEqual(part["commands"], lines)
            printed.append(lines[0])
        self.assertEqual(self.output, "".join(s + "\n" for s in printed))


class Selection(SplitFixture):
    def test_default_plan_is_unchanged(self):
        self.planned([])
        self.assertEqual(set(self.spec), set("commit tree script repo out root identity programs "
                                             "env version executable parts lines".split()))
        self.assert_vectors([])

    def test_split_commands_are_exact(self):
        self.planned([7, 5, 4, 6])
        self.assert_vectors([4, 5, 6, 7])
        expected = []
        for entry in self.git("ls-tree", "-r", "HEAD").splitlines():
            mode, kind, blob, path = entry.split(maxsplit=3)
            self.assertEqual(kind, "blob")
            expected.append([path, mode, blob])
        self.assertEqual(self.spec["manifest"], sorted(expected))

    def test_part_without_mac_names(self):
        self.planned([6])
        self.assert_vectors([6])
        self.assertEqual(self.output.count("tools/adapter_parts.py server "), 1)
        for k in (1, 2):
            self.assertFalse(self.attempt(6, k).exists())
            self.assertFalse((Path(self.spec["root"]) / f"06-{k}").exists())

    def test_one_split_beside_complete_parts(self):
        self.planned([5])
        self.assert_vectors([5])

    def test_inherited_name_is_another_test(self):
        prefix = SPLIT_MODULES[5] + "."
        self.planned([5])
        part = self.spec["parts"][4]
        self.assertIn(prefix + INHERITED, part["names"])
        self.assertEqual(part["mac"], [prefix + KEY])

    def test_absent_listed_name_is_refused(self):
        missing = SPLIT_MODULES[5] + "." + KEY
        load = ap._load

        def omit(*args):
            return [n for n in load(*args) if n != missing]

        with patch.object(ap, "_load", omit):
            self.reject_selection(self.selection([5]), missing)

    def test_each_rule_file_requires_the_complete_module(self):
        for i, module in SPLIT_MODULES.items():
            for name in rule_files(i):
                for fault in ("mode", "byte", "type", "candidate missing", "reference missing"):
                    path = self.repo / name
                    self.git("checkout", "-q", "--detach", self.head)
                    if fault == "mode":
                        path.chmod(0o755)
                    elif fault == "byte":
                        with path.open("a") as stream:
                            stream.write("#\n")
                    else:
                        path.unlink()
                        if fault == "type":
                            path.symlink_to("missing")
                    self.git("add", "--", name)
                    self.git("commit", "-qm", fault)
                    obj = self.selection([i])
                    if fault == "reference missing":
                        obj["modules"][module]["reference"] = self.git("rev-parse", "HEAD")
                        self.git("checkout", self.head, "--", name)
                        self.git("commit", "-qm", "restore")
                    obj["tree"] = self.git("rev-parse", "HEAD^{tree}")
                    self.reject_selection(obj, name)
                    self.assertIn("complete", self.error)

    def test_invalid_selection_is_refused(self):
        side = self.git("commit-tree", self.tree, "-m", "other history")
        module = SPLIT_MODULES[5]
        for ref, reason in (("0" * 40, "commit"), (side, "ancestor")):
            obj = self.selection([5])
            obj["modules"][module]["reference"] = ref
            self.reject_selection(obj, reason)
        self.reject_selection(dict(self.selection([5]), tree="0" * 40), "tree")
        self.reject_selection(self.selection([]), "modules")
        for name in ("tools.adapters.tests.test_window", "invented"):
            obj = self.selection([5])
            obj["modules"][name] = obj["modules"].pop(module)
            self.reject_selection(obj, name)
        for level in ((), ("server",), ("modules", module)):
            obj = self.selection([5])
            row = obj
            for key in level:
                row = row[key]
            for key in list(row):
                saved = row.pop(key)
                self.reject_selection(obj, "field")
                row[key] = saved
            row["extra"] = True
            self.reject_selection(obj, "field")

    def test_output_tables_name_real_tests(self):
        tables = getattr(ap, "SPLIT", {})
        self.assertEqual(set(tables), set(SPLIT_MODULES.values()), "four real output tables")
        env = dict(os.environ, PYTHONPATH=str(REPO / "tools"))
        for i, module in SPLIT_MODULES.items():
            names = ap._load(REPO, env, [module])
            row = tables[module]
            self.assertEqual(set(row.files), set(rule_files(i)))
            self.assertEqual(len(row.mac), (6, 1, 0, 18)[i-4])
            self.assertTrue({module + "." + n for n in row.mac} <= set(names))
            for table, count in zip((row.descriptions, row.stderr, row.stdout),
                                    ((0, 0, 0), (2, 0, 5), (0, 0, 0), (0, 6, 13))[i-4]):
                owners = [module + "." + n for n in table]
                self.assertEqual(len(owners), count)
                self.assertEqual(owners, [n for n in names if n in owners])

    def test_foreign_namesake_is_refused(self):
        foreign = self.tools / "release_check_integration.py"
        fake = types.ModuleType("release_check_integration")
        fake.__file__ = str(foreign)
        with patch.dict(sys.modules, {fake.__name__: fake, "tools." + fake.__name__: fake}):
            with self.assertRaisesRegex(ValueError, re.escape(str(foreign))):
                if hasattr(ap, "_shared"):
                    ap._shared()

    def test_shared_functions_are_loaded_late(self):
        source = Path(os.environ.get("PX64_CHILD_SOURCE", self.tools / "adapter_parts.py")).resolve()
        expected = os.environ.get("PX64_CHILD_SHA256", digest(SOURCE.read_bytes()))
        self.assertEqual("PX64_CHILD_SOURCE" in os.environ, "PX64_CHILD_SHA256" in os.environ)
        env = dict(os.environ, PYTHONPATH=str(source.parent))
        probe = r"""
import contextlib, hashlib, importlib, io, json, runpy, sys
from pathlib import Path
src, form, action, private, out, script = sys.argv[1:]
sys.path[:0] = [str(Path(src).parent), str(Path(src).parent.parent)]
shared = "release_check_integration"
def loaded():
    return any(n.split(".")[-1] == shared for n in sys.modules)
if action == "first":
    importlib.import_module(("tools." if form.startswith("tools.") else "") + shared)
if form == "script":
    ns = runpy.run_path(src)
else:
    ns = vars(importlib.import_module(form))
actual = Path(ns["__file__"]).resolve()
print(json.dumps([str(actual), hashlib.sha256(actual.read_bytes()).hexdigest(), loaded()]), flush=True)
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    if action == "plan":
        ns["plan"].__globals__["PRIVATE_PARENT"] = Path(private)
        ns["REFERENCES"][script] = (2, "x")
        ns["plan"](Path.cwd(), Path(out))
    elif action == "names":
        ns["_names"](["one"])
    elif action == "witness":
        try:
            ns["witness"](Path(out), ["one"])
        except SystemExit as exc:
            if exc.code != 0:
                raise
before = loaded()
file = str(Path(ns["_shared"]().__file__).resolve()) if "_shared" in ns else None
print(json.dumps([before, file]))
"""
        for form in ("adapter_parts", "tools.adapter_parts", "script"):
            for action in ("names", "witness", "plan", "first"):
                dest = self.base / (form + "-" + action)
                # For the package form put the changed checkout first, too.
                tmp = self.base / (dest.name + "-tmp")
                tmp.mkdir(mode=0o700)
                child = dict(env, TMPDIR=str(tmp), PYTHONPATH=os.pathsep.join((str(source.parent),
                                                               str(source.parent.parent), str(self.tools))))
                result = launch([sys.executable, "-B", "-c", probe, str(source), form, action,
                                 str(self.private), str(dest), digest(self.script.read_bytes())],
                                self.repo, child)
                self.assertEqual(result.returncode, 0, result.stderr)
                identity, timing = map(json.loads, result.stdout.splitlines())
                self.assertEqual(identity[:2], [str(source), expected])
                self.assertEqual(identity[2], action == "first", "early PX62 import")
                self.assertEqual(timing, [action == "first", str(source.with_name("release_check_integration.py"))],
                                 f"{form} {action}: late local PX62")


def receipts(dest, argv, pid, refused=False):
    guard = dest / "guard"
    guard.mkdir()
    write(guard / "guarded-child.json", dict(pid=pid, pgid=pid, argv=argv))
    result = dict(argv=argv, command_exit=0, exit=0, error=None, seal_difference=False)
    after = json.loads(json.dumps(SEAL))
    if refused:
        result.update(exit=2, seal_difference=True, error=MESSAGE,
                      seal_stop=dict(kind="seal-difference", message=MESSAGE))
        after["projects"]["sample"]["mtime_ns"] += 1
    write(guard / "seal-before.json", SEAL)
    write(guard / "seal-after.json", after)
    write(guard / "result.json", result)


class RecordFixture(SplitFixture):
    @contextlib.contextmanager
    def short_tmp(self):
        with tempfile.TemporaryDirectory(dir=self.base) as name:
            path = Path(name).resolve()
            with patch.object(ap, "SHORT_TMP", re.compile(re.escape(str(path)))), \
                    patch.dict(os.environ, TMPDIR=str(path)):
                yield path

    def prepare(self, indices):
        """Construct a transported plan independently of plan --select."""
        self.indices = indices
        root = self.private / "ap-local"
        root.mkdir(mode=0o700)
        info = root.stat()
        env = {k: os.environ[k] for k in ("PATH", "LANG", "USER", "LOGNAME") if k in os.environ}
        spec = self.spec = dict(repo=str(self.repo), out=str(self.out), root=str(root),
                                identity=[info.st_dev, info.st_ino], executable=sys.executable,
                                version=sys.version, env=env, programs=ap._programs(env["PATH"]),
                                tree=self.tree, commit=self.head, script=digest(self.script.read_bytes()),
                                parts=[])
        if indices:
            manifest = []
            for row in self.git("ls-tree", "-r", "HEAD").splitlines():
                mode, kind, blob, path = row.split(maxsplit=3)
                manifest.append([path, mode, blob])
            spec.update(selection=self.selection(indices), manifest=sorted(manifest))
        self.out.mkdir(mode=0o700)
        self.pairs = {}
        for i, modules in enumerate(GROUPS, 1):
            names = ([modules[0] + "." + n for n in SMALL[i]] if i >= 4 else
                     [m + ".Sample.test_" + suffix for m in modules for suffix in "ab"])
            part = dict(modules=list(modules), names=names)
            spec["parts"].append(part)
            if i in indices:
                modules = part["mac"] = [n for n in names if n.removeprefix(modules[0] + ".") in MAC[i]]
                if not modules:
                    part["commands"] = []
                    continue
            self.pairs[i], part["commands"] = vectors(spec, i, modules)
            for k in (1, 2):
                dest = self.attempt(i, k)
                dest.mkdir(mode=0o700)
                for leaf in ("home", "tmp"):
                    (root / dest.name / leaf).mkdir(mode=0o700, parents=True)
        rows = [part["names"] for part in spec["parts"]]
        spec["lines"] = [rows[1], rows[2], sum(rows[3:], [])]
        write(self.file, spec)
        self.pin = digest(self.file.read_bytes())
        self.remote.mkdir()
        shutil.copyfile(self.file, self.remote / "plan.json")
        shutil.copytree(self.repo, self.copy, ignore=shutil.ignore_patterns(".git"))
        self.assertFalse((self.copy / ".git").exists())

    def pinned(self, command, *args):
        pin = ["--plan", self.pin] if self.indices else []
        return self.call(command, *pin, *args)

    def stage(self, stage):
        self.assertEqual(self.pinned("bytecode", stage), 0, f"{self.owner}: record {stage}: {self.error}")

    def check_rules(self, rules=(), *reasons):
        status = self.pinned("check")
        lines = self.error.splitlines()
        found = {int(m[1]) for line in lines if (m := re.match(r"^(\d+):", line))}
        self.assertEqual(found, set(rules), (self.owner, reasons, lines))
        self.assertEqual(status, int(bool(rules)), f"{self.owner}: check {rules} {reasons}: {self.error}")
        for reason in reasons:
            self.assertIn(reason, self.error)


@contextlib.contextmanager
def living_child(env):
    """Signal readiness after exec. Never signal a group or a PID from evidence."""
    code = "import sys; print('ready', flush=True); sys.stdin.read()"
    with subprocess.Popen([sys.executable, "-B", "-c", code], env=env, start_new_session=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        try:
            if not select.select([child.stdout], [], [], 60)[0] or child.stdout.readline() != b"ready\n":
                raise AssertionError("owned child did not become ready")
            yield child.pid
        finally:
            child.kill()
            child.wait(timeout=60)


class Server(RecordFixture):
    def setUp(self):
        super().setUp()
        self.prepare([4])
        self.dest = self.remote / "04-linux"
        self.started = []
        self.fault = None
        self.mutate = None
        self.host = dict(host="debianHome", system="Linux", machine="x86_64", release="fixture",
                         interpreter=sys.executable, version=list(sys.version_info[:3]),
                         python3=str(Path(sys.executable).resolve()), executable=str(Path(sys.executable).resolve()))
        if hasattr(ap, "_shared"):
            shared = ap._shared()
            self.enterContext(patch.object(shared, "host_fields", side_effect=lambda: self.host.copy()))
        self.enterContext(patch.object(ap, "_run_guard", self.guard, create=True))

    def guard(self, repo, dest, argv, env):
        """Replace only the outer guard. Run the real witness in the transported tree."""
        self.assertEqual((repo, dest), (self.copy, self.dest))
        self.assertNotIn("ADT_RELEASE_STEP", env)
        self.assertNotIn("ADT_RELEASE_STEP", os.environ)
        self.assertEqual(argv[:2], ["/usr/bin/env", "-i"])
        self.assertEqual(argv[-7:], ["python3", "-B", "-m", "tools.adapter_parts", "witness",
                                    str(dest / "witness"), SPLIT_MODULES[4]])
        child = dict(x.split("=", 1) for x in argv[2:-7])
        self.started.append(child)
        with (dest / "log").open("xb") as err, (dest / "stdout").open("xb") as out:
            with subprocess.Popen(argv, env=env, cwd=repo, start_new_session=True, stdin=subprocess.DEVNULL,
                                  stdout=out, stderr=err) as proc:
                try:
                    status = proc.wait(timeout=60)
                finally:
                    if proc.poll() is None:
                        proc.kill()
        self.assertEqual(status, 0, (dest / "log").read_text())
        pid = proc.pid
        proof = dest / "witness"
        rows = list(map(json.loads, proof.read_text().splitlines()))
        if self.fault == "group":
            pid = self.enterContext(living_child(dict(env)))
            rows[0].update(pid=pid, pgid=pid)
        elif self.fault == "marked":
            self.enterContext(living_child(child))
        elif self.fault == "folder":
            path = self.base / "leftover"
            path.mkdir()
            rows.insert(-1, dict(path=str(path)))
        elif self.fault == "bytecode":
            (repo / "tools" / "new.pyc").touch()
        elif self.fault == "Python":
            rows[0]["version"] = "another Python"
        elif self.fault == "marker":
            argv = [s for s in argv if not s.startswith("ADT_RELEASE_STEP=")]
        proof.write_text("".join(json.dumps(row) + "\n" for row in rows))
        receipts(dest, argv, pid)
        if self.mutate:
            self.mutate()
        return status

    def run_part(self, status=0, reason="", pin=None):
        actual = self.call("server", "--plan", self.pin if pin is None else pin, "4")
        self.assertEqual(actual, status, f"{self.id()}: server 04 {reason}: {self.error}")
        if status == 2:
            self.assertIn(reason, self.error)
            if reason != "exists":
                self.assertFalse(self.dest.exists())
                self.assertFalse(self.started)
        else:
            record = read(self.dest / "host.json")
            self.assertEqual(record["exit"], status)
            if status:
                self.assertIn(reason, str(record["errors"]))
            return record

    def test_good_half_is_recorded(self):
        row = self.check_environment()
        self.assertEqual(row["plan"], self.pin)
        self.assertEqual(row["host"], self.host)
        self.assertEqual(row["version"], sys.version)
        self.assertTrue(Path(row["root"]).is_absolute())
        self.assertTrue(row["marker"])
        self.assertEqual(row["marker"], self.started[0]["ADT_RELEASE_STEP"])
        self.assertEqual(row["errors"], [])
        self.assertEqual(row["files"], {p: h for p, h in inventory(self.dest).items() if p != "host.json"})
        self.assertTrue({"log", "stdout", "witness", "guard/result.json"} <= row["files"].keys())
        self.assertEqual((self.dest / "stdout").read_bytes(), b"")

    def test_environment_is_exact(self):
        with self.short_tmp() as tmp:
            self.check_environment(tmp)

    def check_environment(self, tmp=None):
        with contextlib.ExitStack() as scope:
            if hasattr(ap, "_shared"):
                shared = ap._shared()
                marked = shared.marked

                def observe(marker):
                    self.assertNotIn("ADT_RELEASE_STEP", os.environ)
                    return marked(marker)

                search = scope.enter_context(patch.object(shared, "marked", side_effect=observe))
            row = self.run_part()
            search.assert_called_with(row["marker"])
        expected = server_env(self.server, Path(row["root"]) / self.dest.name, row["marker"])
        if tmp is not None:
            self.assertEqual(row["tmpdir"], str(tmp))
            expected.update(TMPDIR=str(tmp), TMP=str(tmp), TEMP=str(tmp))
        else:
            self.assertNotIn("tmpdir", row)
        self.assertEqual(self.started, [expected])
        loader, witness = map(json.loads, self.trace.read_text().splitlines())
        self.assertNotIn("ADT_RELEASE_STEP", loader)
        if tmp is not None:
            for key in ("HOME", "TMPDIR", "TMP", "TEMP"):
                self.assertNotEqual(loader[key], str(tmp))
        if sys.platform == "darwin":
            witness.pop("__CF_USER_TEXT_ENCODING", None)
        self.assertEqual(witness, expected)
        return row

    def test_wrong_plan_digest(self):
        self.run_part(2, "digest", wrong_pin(self.pin))

    def test_wrong_system_or_host(self):
        with self.short_tmp() as tmp:
            tmp.chmod(0o755)
            self.run_part(2, "private directory permissions")
            tmp.chmod(0o700)
            (tmp / "existing").touch()
            self.run_part(2, "invalid short TMPDIR")
            self.assertTrue((tmp / "existing").is_file())
        for field, bad in (("system", "Darwin"), ("host", "other"), ("version", [3, 12, 9])):
            with patch.dict(self.host, {field: bad}):
                self.run_part(2, "Python" if field == "version" else field)
        for field in ("user", "path", "repo", "out"):
            obj = read(self.file)
            obj["selection"]["server"][field] += "-other"
            path = self.remote / "plan.json"
            write(path, obj)
            self.run_part(2, "PATH" if field == "path" else field, digest(path.read_bytes()))

    def change(self, fault):
        path = self.copy / "top"
        if fault == "mode":
            path.chmod(0o755)
        elif fault == "missing":
            path.unlink()
        elif fault == "extra":
            (self.copy / "extra").touch()
        else:
            path.write_text("changed")

    def restore_copy(self):
        shutil.rmtree(self.copy)
        shutil.copytree(self.repo, self.copy, ignore=shutil.ignore_patterns(".git"))

    def test_changed_copy_is_refused(self):
        for fault in ("mode", "missing", "extra", "blob"):
            self.change(fault)
            self.run_part(2, fault)
            self.assertIn("extra" if fault == "extra" else "top", self.error)
            self.restore_copy()
        self.run_part()

    def test_copy_changed_during_the_run(self):
        for fault in ("mode", "missing", "extra", "blob"):
            self.mutate = lambda: self.change(fault)
            record = self.run_part(1, fault)
            self.assertIn("extra" if fault == "extra" else "top", str(record["errors"]))
            self.dest.rename(self.base / fault)
            self.restore_copy()

    def test_loader_difference_is_refused(self):
        load = ap._load
        for change in (lambda ns: ns[1:], lambda ns: ns + [ns[0] + "_added"], lambda ns: ns[::-1]):
            with patch.object(ap, "_load", side_effect=lambda *args: change(load(*args))):
                self.run_part(2, "loader")

    def test_loader_has_its_own_private_folders(self):
        def imports():
            return [[Path(env["HOME"]), Path(env["TMPDIR"])]
                    for env in map(json.loads, self.trace.read_text().splitlines())]

        load = ap._load

        def failed(*args):
            load(*args)
            raise ValueError("loader failure")

        with patch.object(ap, "_load", failed):
            self.run_part(2, "loader failure")
        self.assertFalse(any(path.exists() for path in imports()[-1]))
        with patch.object(shutil, "rmtree", return_value=None):
            self.run_part(2, "loader")
        self.assertTrue(any(path.exists() for path in imports()[-1]))
        self.run_part()
        loader, witness = imports()[-2:]
        self.assertEqual(len(set(loader + witness)), 4)
        for path in loader:
            self.assertFalse(path.exists())
            self.assertTrue(path.is_absolute())

    def test_one_python_for_loader_and_witness(self):
        self.fault = "Python"
        self.run_part(1, "witness")

    def test_remaining_group_and_folder(self):
        for fault in ("group", "marked", "marker", "process list", "folder", "bytecode"):
            self.fault = fault
            with contextlib.ExitStack() as scope:
                if fault == "process list":
                    scope.enter_context(patch.object(ap._shared(), "marked", side_effect=OSError(fault)))
                self.run_part(1, fault)
            self.dest.rename(self.base / fault)
            self.restore_copy()

        with self.short_tmp() as tmp:
            self.fault = None
            self.mutate = lambda: (tmp / "leftover").touch()
            self.run_part(1, "folder remains in short TMPDIR")
            self.assertTrue((tmp / "leftover").is_file())

    def test_part_runs_once(self):
        for fault in (None, "Python", "interrupted"):
            self.fault = fault
            if fault == "interrupted":
                self.dest.mkdir()
                (self.dest / "log").write_bytes(b"partial")
            else:
                self.run_part(int(bool(fault)), "witness" if fault else "")
            before = tree_state(self.dest)
            count = len(self.started)
            self.run_part(2, "exists")
            self.assertEqual(len(self.started), count)
            self.assertEqual(tree_state(self.dest), before)
            self.dest.rename(self.base / (fault or "success"))


def wrong_pin(pin):
    return ("0" if pin[0] != "0" else "1") + pin[1:]


def output_pair(names, refused=False):
    log, stdout = [], []
    for full in names:
        short = full.split(".")[-1]
        suffix = ".".join(full.split(".")[-2:])
        header = f"{short} ({full})"
        if suffix in (KEY, INHERITED):
            header += "\n" + DESCRIPTION
        log.append(header + " ... " + (PHASE + "\n" if suffix == BELL else "") + "ok")
        stdout.extend(OUTPUT.get(suffix, ()))
    count = len(names)
    log.extend(["", "-" * 70, f"Ran {count} test{'s' if count != 1 else ''} in 0.012s", "", "OK"])
    if refused:
        log.append(REFUSAL)
    return "\n".join(log) + "\n", "".join(line + "\n" for line in stdout)


class SplitRows(RecordFixture):
    """Raw records produced without the reader, including its three separate inventories."""

    def linux(self, i):
        return self.out / f"{i:02}-linux"

    def row(self, i, k=1, *, server=False, refused=False, tmp=None):
        part = self.spec["parts"][i-1]
        names, modules = part["names"], part["modules"]
        if server:
            dest = self.linux(i)
            dest.mkdir()
            marker = f"{i:032x}"
            root = self.base / f"absent-{i}"
            env = server_env(self.server, root / dest.name, marker)
            if tmp is not None:
                env.update(TMPDIR=str(tmp), TMP=str(tmp), TEMP=str(tmp))
            argv = ["/usr/bin/env", "-i", *(f"{key}={v}" for key, v in sorted(env.items())),
                    "python3", "-B", "-m", "tools.adapter_parts", "witness",
                    str(self.remote / dest.name / "witness"), *modules]
        else:
            dest = self.attempt(i, k)
            argv = self.pairs[i][k-1]
            root = Path(self.spec["root"])
            if i in self.indices:
                names = modules = part["mac"]
        pid = (8000 if server else 7000) + i * 10 + k
        receipts(dest, argv, pid, refused)
        if i == 1:
            (dest / "log").write_bytes(SHELL)
            return
        log, stdout = output_pair(names, refused)
        (dest / "log").write_text(log)
        if i in self.indices:
            (dest / "stdout").write_text(stdout)
        probe = str((tmp or root / dest.name / "tmp") / "probe")
        rows = [dict(pid=pid, pgid=pid, executable=sys.executable, version=sys.version,
                     modules=modules), {"path": probe}, {"probe": probe}, {"end": True}]
        (dest / "witness").write_text("".join(json.dumps(r) + "\n" for r in rows))
        if server:
            host = dict(host=self.server["host"], system="Linux", machine="x86_64", release="fixture",
                        interpreter=sys.executable, version=list(sys.version_info[:3]),
                        python3=str(Path(sys.executable).resolve()), executable=str(Path(sys.executable).resolve()))
            record = dict(plan=self.pin, host=host, version=sys.version, root=str(root),
                          marker=marker, exit=0, errors=[], files=inventory(dest))
            if tmp is not None:
                record["tmpdir"] = str(tmp)
            write(dest / "host.json", record)

    def files(self, stage):
        paths = [self.linux(i) for i in self.indices]
        count = {"before": 0, "client": 2, "after": len(GROUPS)}[stage]
        paths.extend(self.attempt(i, k) for i in self.pairs if i <= count for k in (1, 2))
        return {f"{p.name}/{file}": sha for p in paths for file, sha in inventory(p).items()}

    def fill(self, retry=False, *, real_stages=False, short=None):
        for i in self.indices:
            self.row(i, server=True, tmp=short if i == 4 else None)
        for stage, numbers in (("before", ()), ("client", (1, 2)), ("after", range(3, 8))):
            for i in numbers:
                if i in self.pairs:
                    refused = retry and i == 5
                    self.row(i, refused=refused)
                    if refused:
                        self.row(i, 2)
            if real_stages:
                self.stage(stage)
            else:
                write(self.out / (stage + ".json"),
                      dict(stage=stage, plan=self.pin, pyc=[], files=self.files(stage)))

    def reseal(self, dest, *, host=True):
        path = dest / "host.json"
        if host and path.exists():
            record = read(path)
            record["files"] = {p: h for p, h in inventory(dest).items() if p != "host.json"}
            write(path, record)
        for stage in ("before", "client", "after"):
            path = self.out / (stage + ".json")
            if path.exists():
                record = read(path)
                record.update(files=self.files(stage), plan=digest(self.file.read_bytes()))
                write(path, record)

    @contextlib.contextmanager
    def change(self, path, data, *, host=True):
        original = path.read_bytes()
        dest = self.out / path.relative_to(self.out).parts[0]
        if data is None:
            path.unlink()
        elif isinstance(data, str):
            path.write_text(data)
        else:
            write(path, data)
        self.reseal(dest, host=host)
        try:
            yield
        finally:
            path.write_bytes(original)
            self.reseal(dest)

    def remove_name(self, i):
        obj = read(self.file)
        removed = obj["parts"][i-1]["names"].pop()
        obj["lines"][2].remove(removed)
        write(self.file, obj)
        shutil.copyfile(self.file, self.remote / "plan.json")
        for index in self.indices:
            dest = self.linux(index)
            path = dest / "host.json"
            row = read(path)
            row.update(plan=digest(self.file.read_bytes()))
            write(path, row)
            self.reseal(dest)


def prepared(case, indices=(4, 5, 6, 7)):
    f = SplitRows()
    f.owner = case.id()
    def cleanup():
        case.assertTrue(f.doCleanups(), "inner fixture cleanup failed")

    case.addCleanup(cleanup)
    f.setUp()
    f.prepare(indices)
    return f


def loose_faults(log):
    """Cases 20..23, applicable to complete records as well as split ones."""
    first = log.index(" ... ") + 5
    for token in (" ... ok\n", PHASE + "\nok\n"):
        if token in log:
            yield 20, log.replace(token, token + "ok\n", 1)
            yield 21, log.replace(token, token[:-3] + "\n", 1)
    if log.count(" ... ok\n") >= 2:
        yield 22, log.replace(" ... ok\n", " ... \n", 1).replace(" ... ok\n", " ... ok\nok\n", 1)
    for line in ("Warning: fixture", "Exception ignored", "Traceback (most recent call last):",
                 "ok", "invented text ... ok"):
        for pos in (0, first, len(log)):
            yield 23, log[:pos] + line + "\n" + log[pos:]
    yield 23, log + "\n"
    yield 23, log[:-1]


def log_faults(log):
    yield from loose_faults(log)
    if PHASE in log:
        yield 24, log.replace(PHASE + "\n", "")
        for value in (PHASE + "\n" + PHASE, PHASE + " more",
                      PHASE.replace("5.000000001", "3.000000000"),
                      PHASE.replace("5.000000001", "5.000000002"),
                      PHASE.replace("3.000000001", "3.00000000")):
            yield 24, log.replace(PHASE, value)
        yield 24, log.replace(PHASE + "\n", "").replace(" ... ok", " ... " + PHASE + "\nok", 1)
    if DESCRIPTION in log:
        yield 26, log.replace("\n" + DESCRIPTION, "", 1)
        yield 26, log.replace(DESCRIPTION, "changed", 1)
    if ") ... " in log:
        yield 26, log.replace(") ... ", ")\n" + DESCRIPTION + " ... ", 1)
    yield 27, log + REFUSAL + "\n"


def stdout_faults(text):
    for line in ("Warning: fixture", "Exception ignored", "Traceback (most recent call last):"):
        yield 23, text + line + "\n"
    yield 25, text + "unknown\n"
    if not text:
        return
    lines = text.splitlines(keepends=True)
    yield 25, "".join(lines[1:])
    yield 25, "".join([lines[1], lines[0], *lines[2:]])
    yield 25, text + lines[-1]
    yield 25, text + "\n"
    yield 25, text[:-1]
    if "STATUS_BUDGET_PROBE" in text:
        a7 = next(line for line in lines if line.startswith("A7 completed writes "))
        yield 25, text.replace(a7, a7[:-1] + " # Warning: text\n", 1)
        for ending in (" ", "\r"):
            yield 25, lines[0][:-1] + ending + "\n" + "".join(lines[1:])
        replacements = [
            ("writes 2 ", "writes 3 "), ("answer-A", "answer-Z"), ('"elapsed": 0.5', '"elapsed": 1e999'),
            ("0.25", "0.26"), ("123 1 ", "123 2 "), ('"d2"', '"d4"'), ("lane/r2.md", "lane/r7.md"),
            ('["WindowTests"]', "[]"), ("'answer-A', 0", "'answer-A', -1"),
            ('{"mode":', '{"extra": 0, "mode":'), ('{"dispatch":', '{"extra": 0, "dispatch":'),
            ('{"mode":', '{"mode": "status", "mode":'),
        ]
    else:
        yield 25, lines[0][:-1] + " # Warning: text\n" + "".join(lines[1:])
        replacements = [
            ("'command':", "'cmd':"), ("'cmd':", "'command':"),
            ("{'cmd':", "{'extra': 0, 'cmd':"), ("--key /tmp/", "--key tmp/"),
            ("--key '/tmp/key'", "--key /tmp/key"),
        ]
        yield 25, text.replace(DOORBELL[0], "placeholder").replace(DOORBELL[1], DOORBELL[0]).replace(
            "placeholder", DOORBELL[1])
    for initial, bad in replacements:
        if initial not in text:
            raise AssertionError(f"missing fixture token {initial}")
        yield 25, text.replace(initial, bad, 1)


def name_faults(log):
    headers = list(re.finditer(r"^test\w+ \([\w.]+\)", log, re.MULTILINE))
    start = headers[0].group()
    yield (6,), log.replace(start, "", 1)
    yield (6,), start + " ... ok\n" + log
    yield (8,), log.replace(" ... ok", " ... skipped 'reason'", 1)
    if len(headers) >= 2:
        other = headers[1].group()
        yield (6,), log.replace(start, "placeholder").replace(other, start).replace("placeholder", other)


def check_stream_faults(case, f, dest, refused=False):
    original = (dest / "log").read_text()
    for stream, faults in (("log", log_faults), ("stdout", stdout_faults)):
        path = dest / stream
        for number, changed in faults(path.read_text()):
            if refused and number != 27:
                continue
            case.assertNotEqual(changed, path.read_text(), (number, dest))
            with f.change(path, changed):
                f.check_rules((8,), dest.name, stream)
                case.assertRegex(f.error, r"line \d+")
                case.assertNotIn("invented text", f.error)
                if number == 27 or (number == 23 and changed.startswith(original)):
                    case.assertIn("expected end of file", f.error)
    with f.change(dest / "stdout", None):
        f.check_rules((8,), dest.name, "stdout")
    if not refused:
        with f.change(dest / "log", (dest / "stdout").read_text()), f.change(dest / "stdout", original):
            f.check_rules((6, 7), dest.name, "wrong name or order", "missing or incorrect summary")


class Bytecode(Evidence):
    def test_plan_digest_is_pinned(self):
        f = prepared(self, [4])
        f.fill()
        commands = [("server", ["4"]), ("bytecode", ["before"]), ("check", [])]

        def reject(case, pin, reason):
            for command, args in commands:
                status = case.call(command, *pin, *args)
                self.assertIn(reason, case.error, f"{command} must refuse {reason}")
                self.assertEqual(status, 1 if command == "check" else 2, case.error)
                self.assertFalse((case.remote / "04-linux").exists())
                if command == "check":
                    self.assertRegex(case.error, r"^1: ")
        reject(f, ["--plan", wrong_pin(f.pin)], "digest")
        reject(f, [], "required")
        complete = prepared(self, [])
        reject(complete, ["--plan", complete.pin], "without a split")
        for i in (4, 5):
            row = prepared(self, [4])
            row.fill()
            row.remove_name(i)
            reject(row, ["--plan", row.pin], "digest")

    def test_server_halves_come_first(self):
        f = prepared(self, [4, 5])

        def reject(reason):
            status = f.pinned("bytecode", "before")
            self.assertIn(reason, f.error, f"before must refuse {reason}")
            self.assertEqual(status, 2, f.error)
            self.assertFalse((f.out / "before.json").exists())
        f.row(4, server=True)
        reject("05-linux")
        dest = f.linux(5)
        dest.mkdir()
        reject("host.json")
        dest.rmdir()
        f.row(5, server=True)
        result = dest / "guard/result.json"
        with f.change(result, dict(read(result), command_exit=1)):
            reject("wrong guard result")
        child = dest / "guard/guarded-child.json"
        with f.change(child, dict(read(child), argv=["wrong"])):
            reject("wrong child")
        with f.change(dest / "log", (dest / "log").read_text() + "warning\n"):
            reject("log")
        f.row(1)
        reject("already started")

    def test_order_and_walk(self):
        def reject(stage, case):
            with self.subTest(case=case):
                original = tree_state(self.out)
                self.assertEqual(self.cli("bytecode", stage), 2, self.error)
                self.assertEqual(tree_state(self.out), original)

        reject("client", "client before results")
        reject("after", "after before results")
        scan = os.scandir

        def denied(path):
            if path == self.tools or path == str(self.tools):
                raise PermissionError(errno.EACCES, "denied")
            return scan(path)

        with patch.object(os, "scandir", side_effect=denied):
            reject("before", "unreadable folder")
        self.record("before")
        reject("before", "existing record")
        self.row(1)
        reject("client", "no part 2 result")
        self.row(2)
        with patch.object(ap.os, "killpg", return_value=None):
            reject("client", "group still present")
        late = self.attempt(3) / "log"
        late.touch()
        reject("client", "part 3 already started")
        late.unlink()
        walk = ap._pyc

        def change(repo):
            names = walk(repo)
            late.touch()
            return names

        with patch.object(ap, "_pyc", side_effect=change):
            with self.subTest(case="part 3 started during the walk"):
                self.assertEqual(self.cli("bytecode", "client"), 2)
                self.assertFalse((self.out / "client.json").exists())
        late.unlink()
        (self.out / "client.json").unlink(missing_ok=True)
        self.record("client")
        self.row(3)
        reject("after", "missing last result")
        self.row(4)
        with patch.object(ap.os, "killpg", side_effect=PermissionError):
            reject("after", "unknown group")
        self.record("after")
        self.reset()
        self.row(1)
        reject("before", "an attempt already started")


class Check(Evidence):
    def test_split_set_is_accepted(self):
        for indices, retry in (([5], False), ([4, 5, 6, 7], False), ([4, 5, 6, 7], True)):
            f = prepared(self, indices)
            f.fill(retry)
            f.check_rules()
            if retry:
                self.assertIn("refused first attempts 05-1", f.output)

    def test_good_split_output_is_accepted(self):
        f = prepared(self)
        f.fill(retry=True)
        self.assertIn(PHASE, (f.linux(7) / "log").read_text())
        self.assertIn("'/tmp/key'", (f.linux(5) / "stdout").read_text())
        self.assertIn(CONNECT, (f.linux(5) / "stdout").read_text())
        self.assertEqual((f.linux(6) / "stdout").read_bytes(), b"")
        self.assertTrue((f.attempt(5) / "log").read_text().endswith(REFUSAL + "\n"))
        f.check_rules()
        copied = prepared(self, [4])
        with copied.short_tmp() as tmp:
            copied.fill(short=tmp)
            self.assertEqual(read(copied.linux(4) / "host.json")["tmpdir"], str(tmp))
            copied.check_rules()

    def test_no_local_probe_for_the_server(self):
        f = prepared(self, [4])
        f.fill()
        record = read(f.linux(4) / "host.json")
        outside = f.base / "server-only-path"
        outside.mkdir()
        witness = f.linux(4) / "witness"
        rows = witness.read_text().splitlines()
        rows.insert(-1, json.dumps({"path": str(outside)}))
        witness.write_text("\n".join(rows) + "\n")
        f.reseal(f.linux(4))
        roots = [f.copy, f.remote, Path(record["root"]), outside]
        shutil.rmtree(f.copy)
        shutil.rmtree(f.remote)
        def local(original):
            def probe(path, *args, **kwargs):
                if not isinstance(path, int):
                    candidate = Path(os.path.abspath(os.fsdecode(path)))
                    self.assertFalse(any(candidate.is_relative_to(root) for root in roots), path)
                return original(path, *args, **kwargs)
            return probe

        def group(pgid):
            self.assertLess(pgid, 8000, "local probe of server process group")
            raise ProcessLookupError

        with contextlib.ExitStack() as scope:
            scope.enter_context(patch.object(os, "stat", local(os.stat)))
            scope.enter_context(patch.object(os, "lstat", local(os.lstat)))
            scope.enter_context(patch.object(ap.os, "killpg", side_effect=lambda pgid, sig: group(pgid)))
            if hasattr(ap, "_shared"):
                scope.enter_context(patch.object(ap._shared(), "marked", side_effect=self.fail))
            f.check_rules()

    def test_each_stage_binds_the_server_files(self):
        f = prepared(self)
        f.fill(real_stages=True)
        for stage in ("before", "client", "after"):
            path = f.out / (stage + ".json")
            record = read(path)
            self.assertEqual(record["files"], f.files(stage))
            self.assertEqual(record["plan"], f.pin)
            for i in f.indices:
                for name in ("host.json", "stdout", "log"):
                    key = f"{i:02}-linux/{name}"
                    files = record["files"].copy()
                    del files[key]
                    write(path, dict(record, files=files))
                    f.check_rules((10,), f"stale {stage} record")
                    write(path, record)

    def test_complete_parts_keep_their_log_rules(self):
        for selected in ([5], []):
            f = prepared(self, selected)
            f.fill()
            path = f.attempt(7) / "log"
            for number, changed in loose_faults(path.read_text()):
                with f.change(path, changed):
                    f.check_rules()
                    self.assertIn(number, range(20, 24))

    def test_each_split_fault_is_refused(self):
        f = prepared(self)
        f.fill()
        server = f.linux(4)
        # Cases 11 and 12. The one stale host digest is intentional.
        saved = f.base / "missing"
        server.rename(saved)
        f.reseal(server)
        f.check_rules((2,), "04-linux", "missing")
        saved.rename(server)
        f.reseal(server)
        host = server / "host.json"
        with f.short_tmp() as tmp:
            with f.change(host, dict(read(host), tmpdir=str(tmp) + "-other"), host=False):
                f.check_rules((12,), "04-linux", "host.json", "wrong short TMPDIR")
        for bad in (None, dict(read(host), plan=wrong_pin(f.pin)), dict(read(host), exit=1),
                    dict(read(host), host=dict(read(host)["host"], system="Darwin"))):
            with f.change(host, bad, host=False):
                f.check_rules((12,), "04-linux", "host.json")
        with f.change(server / "log", (server / "log").read_text().replace("0.012s", "0.013s"), host=False):
            f.check_rules((12,), "04-linux", "host.json")
        child = server / "guard/guarded-child.json"
        with f.change(child, dict(read(child), argv=["wrong"])):
            f.check_rules((3,), server.name, "wrong child")
        # Cases 13..16. Keep the other half correct.
        for dest in (server, f.attempt(4)):
            path = dest / "log"
            for rules, changed in name_faults(path.read_text()):
                with f.change(path, changed):
                    f.check_rules(rules, dest.name, "wrong name" if rules == (6,) else "unsuccessful test")
            result = dest / "guard/result.json"
            with f.change(result, dict(read(result), command_exit=1)):
                f.check_rules((3,), dest.name, "wrong guard result")
            seal = dest / "guard/seal-after.json"
            bad = read(seal)
            bad["projects"]["sample"]["mtime_ns"] += 1
            with f.change(seal, bad):
                f.check_rules((3,), dest.name, "wrong seal comparison")
        path = f.attempt(5) / "log"
        with f.change(path, path.read_text().replace(KEY, INHERITED)):
            f.check_rules((6,), "05-1", "wrong name")
        # Cases 17 and 18. Empty forbidden directories count.
        for name in ("04-linux-2", "06-1", "06-2", "03-linux"):
            dest = f.out / name
            dest.mkdir()
            f.check_rules((2,), "unexpected", name)
            dest.rmdir()
        # Cases 20..29, including the refused first Mac attempt.
        for i in f.indices:
            check_stream_faults(self, f, f.linux(i))
            if i != 6:
                check_stream_faults(self, f, f.attempt(i))
        retry = prepared(self, [5])
        retry.fill(retry=True)
        check_stream_faults(self, retry, retry.attempt(5), refused=True)
        # Case 19. Renew the inner bindings, never the pin held by the caller.
        f.remove_name(4)
        f.check_rules((1,), "digest")

    def test_complete_set_is_accepted(self):
        for retry in (False, True):
            with self.subTest(retry=retry):
                self.reset()
                self.fill(retry)
                self.reasons()
                self.assertEqual(self.cli("check"), 0, self.error)
                self.assertIn(digest(self.file.read_bytes()), self.output)
                self.assertIn(str(self.root), self.output)
                self.assertEqual("02-1" in self.output, retry)

    def seal_records(self):
        # Pin the synthetic inputs independently, even for a malformed receipt.
        for stage, n in (("before", 0), ("client", 2), ("after", 4)):
            path = self.out / (stage + ".json")
            files = {str(p.relative_to(self.out)): digest(p.read_bytes())
                     for i in range(1, n+1) for k in (1, 2)
                     for p in self.attempt(i, k).rglob("*") if p.is_file()}
            write(path, dict(stage=stage, plan=digest(self.file.read_bytes()), pyc=[], files=files))

    def test_each_fault_is_refused(self):
        shell = self.attempt(1) / "log"
        after = self.guard / "seal-after.json"

        def change(path, **values):
            write(path, {**read(path), **values})

        def replace(path, old, new):
            data = path.read_bytes()
            self.assertIn(old, data)
            path.write_bytes(data.replace(old, new, 1))

        def line(index, **values):
            rows = self.proof.read_bytes().splitlines(keepends=True)
            if values:
                rows[index] = (json.dumps({**json.loads(rows[index]), **values}) + "\n").encode()
            else:
                rows.pop(index)
            self.proof.write_bytes(b"".join(rows))

        def retry(kind):
            self.row(2, 2)
            if kind == "failed":
                change(self.result, command_exit=1, exit=1)
            if kind == "two fields":
                change(self.result, exit=2, seal_difference=True, error=MESSAGE,
                       seal_stop=dict(kind="seal-difference", message=MESSAGE))
                change(after, projects={"sample": dict(META, mtime_ns=9, mode=493)})
                self.log.write_bytes(self.log.read_bytes() + b"release-check guarded: approval seal metadata changed\n")

        def commands():
            spec = read(self.file)
            spec["parts"][0]["commands"][0] += " changed"
            write(self.file, spec)

        def missing():
            shutil.rmtree(self.attempt(3))
            self.attempt(3).mkdir()

        def leftover():
            replace(self.proof, b'{"end": true}',
                    json.dumps({"path": str(self.sentinel)}).encode() + b'\n{"end": true}')

        first = b"test_a (one.Sample.test_a) ... ok\n"
        second = first.replace(b"test_a", b"test_b")
        faults = [
            ("another commit", (1,), lambda: change(self.file, commit="0"*40)),
            ("another tree", (1,), lambda: change(self.file, tree="1"*40)),
            ("a changed command", (1,), commands),
            ("a missing part", (2,), missing),
            ("second attempt after pass", (2,), lambda: retry("passed")),
            ("second attempt after failure", (2,), lambda: retry("failed")),
            ("first refusal with two fields", (2,), lambda: retry("two fields")),
            ("changed argv", (3,), lambda: change(self.child, argv=["other"])),
            ("exchanged modules", (3,), lambda: change(self.result, argv=self.pairs[2][0])),
            ("exit 1", (3,), lambda: change(self.result, exit=1, command_exit=1)),
            ("true as exit", (3,), lambda: change(self.result, exit=True)),
            ("false as exit", (3,), lambda: change(self.result, command_exit=False)),
            ("signal", (3,), lambda: change(self.result, signal=15)),
            ("guard error", (3,), lambda: change(self.result, error="bad")),
            ("different seals", (3,), lambda: change(after, projects={})),
            ("empty seal", (3,), lambda: write(after, {})),
            ("missing key", (3,), lambda: replace(self.result, b'"error": null, ', b"")),
            ("added key", (3,), lambda: change(self.result, unexpected=0)),
            ("repeated key", (3,), lambda: replace(self.result, b"{", b'{"exit": 0, ')),
            ("zero group", (3,), lambda: change(self.child, pgid=0)),
            ("unequal pid and group", (3,), lambda: change(self.child, pgid=7999)),
            ("missing PASS", (5,), lambda: replace(shell, b"PASS beta\n", b"")),
            ("two exchanged PASS lines", (5,), lambda: shell.write_bytes(b"PASS beta\nPASS alpha\n")),
            ("CR in PASS", (5,), lambda: replace(shell, b"alpha", b"alpha\r")),
            ("last PASS without LF", (5,), lambda: shell.write_bytes(SHELL[:-1])),
            ("FAIL", (5,), lambda: shell.write_bytes(SHELL + b"FAIL x\n")),
            ("shell summary", (5,), lambda: shell.write_bytes(SHELL + b"Ran 1 test in 0.1s\n")),
            ("a replaced name", (6,), lambda: replace(self.log, first, first.replace(b"test_a", b"test_c"))),
            ("two exchanged names", (6,), lambda: replace(self.log, first+second, second+first)),
            ("a truncated log", (6, 7), lambda: self.log.write_bytes(first + second[:9])),
            ("no summary", (7,), lambda: replace(self.log, b"Ran 2 tests", b"none")),
            ("second summary", (7,), lambda: replace(self.log, b"OK\n", b"OK\nRan 2 tests in 0.1s\nOK\n")),
            ("skipped summary", (7, 8), lambda: replace(self.log, b"OK\n", b"OK (skipped=1)\n")),
            ("another number", (7,), lambda: replace(self.log, b"Ran 2", b"Ran 3")),
            ("skip", (8,), lambda: replace(self.log, b"... ok", b"... skipped 'x'")),
            ("expected failure", (8,), lambda: replace(self.log, b"... ok", b"... expected failure")),
            ("unexpected success", (8,), lambda: replace(self.log, b"... ok", b"... unexpected success")),
            ("load error", (8,), lambda: replace(self.log, b"---", b"unittest.loader._FailedTest\n---")),
            ("no last line", (11,), lambda: line(-1)),
            ("no self-test", (11,), lambda: line(2)),
            ("another pid", (11,), lambda: line(0, pid=7980)),
            ("other modules", (11,), lambda: line(0, modules=["two"])),
            ("folder still present", (11,), leftover),
        ]
        stale = [
            ("a new name only in client", (10,), lambda: change(self.out / "client.json", pyc=["tools/x.pyc"])),
            ("a new name in after", (10,), lambda: change(self.out / "after.json", pyc=["tools/x.pyc"])),
            ("another plan", (10,), lambda: change(self.out / "before.json", plan="d"*64)),
            ("one more byte", (10,), lambda: shell.write_bytes(SHELL + b"x")),
            ("new plan bytes", (10,), lambda: self.file.write_bytes(self.file.read_bytes() + b" ")),
        ]
        for cases in (faults, stale):
            for case, expected, apply in cases:
                with self.subTest(case=case):
                    self.reset()
                    for i in range(1, 5):
                        self.row(i)
                    if cases is stale:
                        self.seal_records()
                    apply()
                    if cases is faults:
                        self.seal_records()
                    self.reasons(*expected)

        self.reset()
        self.fill()
        with subprocess.Popen([sys.executable, "-B", "-c", "import sys; sys.stdin.read()"],
                              stdin=subprocess.PIPE, start_new_session=True) as child:
            try:
                change(self.child, pid=child.pid, pgid=child.pid)
                line(0, pid=child.pid, pgid=child.pid)
                self.seal_records()

                def probe(group, sig):
                    self.assertEqual(sig, 0)
                    if group == child.pid:
                        return REAL_KILLPG(group, sig)
                    raise ProcessLookupError

                with patch.object(ap.os, "killpg", side_effect=probe):
                    self.reasons(4)
            finally:
                child.communicate(timeout=60)

    def test_check_changes_nothing(self):
        self.fill()

        def check(*expected):
            paths = self.out, self.root, self.sentinel
            before = [tree_state(p) for p in paths]
            self.reasons(*expected)
            self.assertEqual(before, [tree_state(p) for p in paths])

        check()
        self.log.write_bytes(self.log.read_bytes() + b"x")
        check(10)
        self.reset()
        self.fill()
        write(self.file, {**self.spec, "root": str(self.sentinel)})
        self.seal_records()
        check(1)
        self.reset()
        self.fill()
        self.root.rename(self.private / "original")
        self.root.symlink_to(self.sentinel, target_is_directory=True)
        check(1)

        split = prepared(self)
        split.fill(retry=True)
        paths = split.out, Path(split.spec["root"]), split.copy, split.remote
        for error in (False, True):
            if error:
                path = split.linux(7) / "stdout"
                path.write_text("unexpected\n")
                split.reseal(path.parent)
            before = [tree_state(path) for path in paths]
            split.check_rules((8,) if error else ())
            self.assertEqual(before, [tree_state(path) for path in paths])


class Guide(unittest.TestCase):
    def test_table_equals_the_program(self):
        text = (REPO / "tools/TESTING.md").read_text()
        heading = "### Adapter modules with a short Mac list\n"
        self.assertEqual(text.count(heading), 1)
        section = text.split(heading)[1].split("\n### ", 1)[0]

        def rows(header):
            self.assertEqual(section.count(header), 1, f"missing or repeated {header}")
            table = section.split(header)[1].split("\n\n", 1)[0].splitlines()
            self.assertEqual(table[:2], ["", "|---|---|"])
            result = {}
            for line in table[2:]:
                match = re.fullmatch(r"\| `(test_\w+)` \| (.+) \|", line)
                self.assertIsNotNone(match, line)
                module = "tools.adapters.tests." + match[1]
                self.assertNotIn(module, result)
                result[module] = match[2]
            self.assertEqual(set(result), set(ap.SPLIT))
            return result

        for module, cell in rows("| Module in `tools.adapters.tests` | On this Mac |").items():
            names = []
            owner = None
            items = [] if cell == "none" else cell.split(", ")
            for item in items:
                match = re.fullmatch(r"(?:in `(\w+)`: )?`(?:(\w+)\.)?(test_\w+)`", item)
                self.assertIsNotNone(match, item)
                group, single, method = match.groups()
                self.assertFalse(group and single, item)
                if group or single:
                    owner = group
                self.assertTrue(single or owner, item)
                names.append(f"{single or owner}.{method}")
            self.assertEqual(tuple(names), ap.SPLIT[module].mac, module)

        rule = "| Module | Files for an integration check |"
        self.assertTrue(rule in section, "missing integration file rule")
        for module, cell in rows(rule).items():
            paths = ", ".join(f"`{path}`" for path in ap.SPLIT[module].files)
            self.assertEqual(cell, paths, module)

    def test_note_commands_work(self):
        text = (REPO / "tools/TESTING.md").read_text()
        note = text.split("- The parts of `test-adapter.sh`", 1)[1]
        note = note.split("\n- ", 1)[0]
        commands = re.findall(r"\x60python3 -B tools/adapter_parts\.py ([^\x60]+)\x60", note)
        default = ["plan --out OUT", "bytecode --out OUT before", "check --out OUT"]
        split = ["plan --out OUT --select FILE", "server --out SERVER_OUT --plan DIGEST 4"]
        self.assertEqual(commands[:3], default)
        self.assertEqual(commands[3:], split, "missing split plan and server commands")
        for args in commands + ["bytecode --out OUT client", "bytecode --out OUT after"]:
            parsed = ap.parser().parse_args(shlex.split(args))
            self.assertEqual(parsed.command, args.split()[0])
            self.assertEqual(parsed.out, Path("SERVER_OUT" if parsed.command == "server" else "OUT"))
            if parsed.command == "plan":
                self.assertEqual(parsed.select, Path("FILE") if args == split[0] else None)
            if parsed.command == "server":
                self.assertEqual((parsed.plan, parsed.part), ("DIGEST", 4))


if __name__ == "__main__":
    unittest.main()
