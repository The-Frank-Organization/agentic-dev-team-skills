"""Exercise the parts checker without running a guard or an adapter suite."""

import contextlib
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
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


class Bytecode(Evidence):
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


class Guide(unittest.TestCase):
    def test_note_commands_work(self):
        text = (REPO / "tools/TESTING.md").read_text()
        note = text.split("- The parts of `test-adapter.sh`", 1)[1]
        note = note.split("\n- ", 1)[0]
        commands = re.findall(r"\x60python3 -B tools/adapter_parts.py ([^\x60]+)\x60", note)
        self.assertEqual(commands, ["plan --out OUT", "bytecode --out OUT before", "check --out OUT"])
        for args in commands + ["bytecode --out OUT client", "bytecode --out OUT after"]:
            parsed = ap.parser().parse_args(shlex.split(args))
            self.assertEqual(parsed.command, args.split()[0])
            self.assertEqual(Path(parsed.out), Path("OUT"))


if __name__ == "__main__":
    unittest.main()
