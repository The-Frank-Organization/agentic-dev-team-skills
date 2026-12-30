"""Controls for the isolated Linux development command. Only Containers needs Docker."""

import contextlib
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
MODULE = "tools.adapters.tests.test_delivery_interface"
SERVICE = "relay_engine.tests.test_api_service"
JOIN = "relay_engine.tests.test_operator_daemon_join"
FILES = ("tools/adapters/__init__.py", "tools/adapters/delivery_interface.py",
         "tools/adapters/tests/__init__.py", "tools/adapters/tests/test_delivery_interface.py")
IDS = [MODULE + ".DeliveryInterfaceTests.test_" + name for name in
       ("interface_module_imports_nothing", "poll_interval_is_the_exported_constant",
        "reason_lists_match_r8")]
INDEX, IMAGE, OTHER = ("sha256:" + c * 64 for c in "abc")
CID = "d" * 64
OVERRIDES = ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_TLS_VERIFY",
             "DOCKER_CERT_PATH", "DOCKER_API_VERSION", "DOCKER_DEFAULT_PLATFORM")


def read(path):
    return json.loads(path.read_bytes())


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data) + "\n")


def options(**changes):
    args = dict(name="sample", workers=2, cap_seconds=1200, modules=[MODULE + "=3"],
                image=None, tree=None, commit=None)
    return SimpleNamespace(**(args | changes))


def git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.run(["git", "-C", repo, *args], env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


def commit(repo):
    git(repo, "add", ".")
    git(repo, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-qm", "input")


class Control(unittest.TestCase):
    def setUp(self):
        import release_check_isolated as host
        import isolated_runner
        from test_release_check import rc

        self.host, self.runner, self.rc = host, isolated_runner, rc
        rc.STOP.clear()
        self.addCleanup(rc.STOP.clear)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.repo = self.home / "repository"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        for path in FILES:
            dest = self.repo / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes((ROOT / path).read_bytes())
        commit(self.repo)
        self.parent = self.home / "adt-isolated"
        self.dest = self.parent / "sample"
        self.outside = self.home / "outside"
        self.access = mock.Mock(return_value=self.outside)
        self.enterContext(mock.patch.object(rc, "_seal_path", self.access))
        self.enterContext(mock.patch("relay_engine.approval_seal.production_root", self.access))
        self.addCleanup(self.access.assert_not_called)

    def execute(self, **changes):
        args = options(**changes)
        self.dest = self.parent / args.name
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            code = self.host.run(self.rc, args, self.repo, os.environ, home=self.home)
        self.message = errors.getvalue()
        return code

    def stage(self, files=FILES):
        return self.host.stage(self.repo, git(self.repo, "rev-parse", "HEAD^{tree}"),
                               files, self.home / "source")


class Admission(Control):
    def test_name_is_checked_before_any_lookup(self):
        with mock.patch.object(self.host, "result_dir", side_effect=AssertionError), \
                mock.patch.object(self.host.os, "open", side_effect=AssertionError):
            for name in (str(self.outside), str(self.outside).upper(), "../outside",
                         "Case", "", "a.b", "a" * 41):
                self.assertEqual(self.execute(name=name), 2)
                self.assertIn("name", self.message)
        fd = os.open(self.home, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        result = self.host.result_dir(fd, "sample")
        os.close(result)
        for path in (self.parent, self.parent / "sample"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        self.assertEqual(self.execute(), 2)
        self.assertIn("exist", self.message.lower())

    def test_parent_must_be_private(self):
        self.outside.mkdir()
        self.parent.symlink_to(self.outside)
        self.assertEqual(self.execute(), 2)
        self.assertIn("parent", self.message)
        self.assertTrue(self.parent.is_symlink())
        self.assertFalse(list(self.outside.iterdir()))
        self.parent.unlink()
        self.parent.mkdir()
        for mode in (0o755, 0o770, 0o700):
            self.parent.chmod(mode)
            uid = os.getuid() + int(mode == 0o700)
            with mock.patch("os.getuid", return_value=uid):
                self.assertEqual(self.execute(), 2)
                self.assertIn("parent", self.message)
            self.assertEqual(stat.S_IMODE(self.parent.stat().st_mode), mode)
            self.assertFalse(list(self.parent.iterdir()))

    def test_changed_worktree_needs_a_named_source(self):
        (self.repo / FILES[0]).write_text("# modified\n")
        self.assertEqual(self.execute(), 2)
        self.assertIn("tracked", self.message)

    def test_staged_tree_is_accepted_by_id(self):
        (self.repo / FILES[0]).write_text("# staged\n")
        git(self.repo, "add", ".")
        tree = git(self.repo, "write-tree")
        (self.repo / FILES[0]).write_text("# later\n")
        self.assertEqual(self.host.source_tree(self.repo, options(tree=tree)), tree)
        target = self.home / "source"
        self.host.stage(self.repo, tree, FILES, target)
        self.assertEqual((target / FILES[0]).read_text(), "# staged\n")

    def test_links_and_missing_files_are_refused(self):
        for kind in ("commit", "tree"):
            with self.assertRaisesRegex(ValueError, kind):
                self.host.source_tree(self.repo, options(**{kind: "a" * 40}))
        path = self.repo / FILES[0]
        path.unlink()
        path.symlink_to("delivery_interface.py")
        commit(self.repo)
        for pattern, why in ((FILES[0], "mode"), ("missing", "missing"), ("", "empty")):
            with self.assertRaisesRegex(ValueError, why):
                self.host.stage(self.repo, git(self.repo, "rev-parse", "HEAD^{tree}"),
                                (pattern,), self.home / ("out-" + why))

    def test_unknown_and_repeated_modules_are_refused(self):
        with mock.patch("pwd.getpwuid", side_effect=AssertionError), \
                contextlib.redirect_stderr(io.StringIO()) as message:
            self.assertEqual(self.rc.main(["isolated", "--name", "x", "unknown"],
                                          repo=self.repo), 2)
        self.assertIn(MODULE, message.getvalue())
        for modules in (["unknown"], [MODULE, MODULE + "=3"]):
            self.assertEqual(self.execute(modules=modules), 2)
            self.assertIn(MODULE, self.message)
            self.assertIn("approved", self.message)


class Inputs(Control):
    def test_only_the_running_script_comes_from_the_guard(self):
        guard_modules = self.runner.guard_modules
        script = "/guard/tools/isolated_runner.py"
        main = SimpleNamespace(__file__=script)
        modules = {"__main__": main, "builtin": SimpleNamespace(),
                   "source": SimpleNamespace(__file__="/source/tools/example.py")}
        self.assertEqual(guard_modules(modules), [])
        modules["__mp_main__"] = main
        self.assertEqual(guard_modules(modules), [])
        other = SimpleNamespace(__file__=script)
        self.assertEqual(guard_modules(dict(modules, __mp_main__=other)), ["__mp_main__"])
        self.assertEqual(guard_modules(dict(modules, third=main)), ["third"])
        foreign = SimpleNamespace(__file__="/guard/tools/other.py")
        self.assertEqual(guard_modules(dict(modules, extra=foreign)), ["extra"])
        self.assertEqual(guard_modules({"__main__": foreign}), ["__main__"])
        alias = SimpleNamespace(__file__="/guard/tools/./isolated_runner.py")
        self.assertEqual(guard_modules({"__main__": alias}), ["__main__"])
        with (mock.patch.object(self.runner, "SOURCE", Path.cwd()),
              mock.patch.object(sys.modules["__main__"], "__file__", script, create=True),
              mock.patch.object(self.runner, "guard_modules", return_value=["x"])):
            with self.assertRaisesRegex(ValueError, r"\Aimport from guard: x\Z"):
                self.runner.test(dict(module="types", ids=[], origins={}))

        def replace_main(_name):
            sys.modules["__main__"] = other
            return unittest.TestSuite()

        with (mock.patch.dict(sys.modules),
              mock.patch.object(self.runner, "SOURCE", Path.cwd()),
              mock.patch.object(sys.modules["__main__"], "__file__", script, create=True),
              mock.patch.object(self.runner, "guard_modules", return_value=[]),
              mock.patch.object(unittest.defaultTestLoader, "loadTestsFromName",
                                side_effect=replace_main)):
            with self.assertRaisesRegex(ValueError, r"\Awrong running script\Z"):
                self.runner.test(dict(module="types", ids=[], origins={}))

    def test_patterns_stay_in_scope(self):
        row = self.host.Row(FILES[-1], FILES, ((MODULE, FILES[-1]),))
        with mock.patch.object(self.host, "git", side_effect=AssertionError):
            self.host.check_row(MODULE, row)
            for pattern in ("tools/other/*", "tools/*", "*", "tools/adapters/", "",
                            "../", "/tools/adapters/x", "tools/adapters//x", "tools/adapters/./x",
                            "tools/adapters/../x", "tools/adapters/\\x", "tools/adapters/*/x",
                            "tools/adapters/a?/x", "tools/adapters/[ab]/x"):
                bad = row._replace(patterns=FILES + (pattern,))
                with self.assertRaisesRegex(ValueError, "pattern"):
                    self.host.modules(options(), {MODULE: bad})
            for path in ("../x", "tools/adapters/*", "tools/adapters/x\\y",
                         "tools/adapters/./x", "/x", "tools/adapters//x"):
                for bad in (row._replace(file=path), row._replace(origins=((MODULE, path),))):
                    with self.assertRaisesRegex(ValueError, "path"):
                        self.host.check_row(MODULE, bad)

    def test_row_is_checked_exactly(self):
        row = self.host.Row(FILES[-1], FILES, ((MODULE, FILES[-1]),))
        for pair in (("HOME", "/source"), ("PYTHONPATH", "/guard"), ("PYTHONWARNINGS", "ignore")):
            with self.assertRaisesRegex(ValueError, "environment"):
                self.host.check_row(MODULE, row._replace(env=(pair,)))
        for bad in (row._replace(patterns=FILES[:-1]),
                    row._replace(origins=row.origins + (("extra", "tools/adapters/extra.py"),))):
            with self.assertRaisesRegex(ValueError, "outside"):
                self.host.check_files(bad, set(bad.patterns))
        for path in ("/source:/source/tools", "/source:/source/tools:/source/tools/kit_tests"):
            env = dict(PYTHONPATH=path, PYTHONWARNINGS="error::ResourceWarning")
            self.host.check_row(MODULE, row._replace(env=tuple(env.items())))
            actual = self.runner.test_environment({"env": env})
            for key, value in env.items():
                self.assertEqual(actual[key], value)

    def test_expected_tests_fail_closed(self):
        row = self.host.Row(FILES[-1], FILES, ((MODULE, FILES[-1]),))
        path = self.repo / row.file

        def names(text):
            path.write_text("import unittest\n" + text)
            return self.host.expected_ids(MODULE, row, self.repo)

        cls = "class Z(unittest.TestCase):\n"
        method = "    def test_x(self): pass\n"
        good = cls + method
        sample = good + "class A(unittest.TestCase):\n" + method + "    def test_a(self): pass\n"
        self.assertEqual(names(sample), [MODULE + s for s in (".A.test_a", ".A.test_x", ".Z.test_x")])
        for source, reason in (
                (good + "Z = 1", "duplicate Z"),
                (good + cls + "    def test_y(self): pass", "duplicate Z"),
                (good + "Alias = Z", "class alias"),
                (good + method, "duplicate test_x"),
                (good + "unittest = None", "duplicate unittest"),
                ("import other as unittest\n" + good, "duplicate unittest"),
                (good + "setattr(Z, 'test_x', None)", "statement"),
                (good + "a, b = (1, 2)", "assignment"),
                ("@wrap\n" + good, "class"),
                ("class Z(unittest.TestCase, metaclass=M):\n" + method, "class"),
                ("class Z(A, B):\n" + method, "base"),
                (cls + "    @wrap\n" + method, "method"),
                (cls + "    async def test_x(self): pass", "method"),
                (good + "    test_y = 0", "test_y"),
                (good + "    def runTest(self): pass", "runTest"),
                (good + "class Helper:\n    runTest = 1", "runTest"),
                (good + "class Helper(unittest.TestCase): pass", "helper"),
                (good + "class Helper(Z): pass", "helper"),
                (good + "from example import *", "import"),
                ("pass", "statement"), ("", "empty")):
            with self.assertRaisesRegex(ValueError, reason):
                names(source)
        for hook in ("load_tests", "setUpModule", "tearDownModule"):
            with self.assertRaisesRegex(ValueError, hook):
                names(good + hook + " = None")

    def test_base_chain_is_bounded(self):
        row = self.host.Row(FILES[-1], FILES, ((MODULE, FILES[-1]),))
        header = "from tools.adapters import delivery_interface as base\n"
        test = "class Case(base.A):\n    def test_one(self): pass\n"
        valid = header + "class Helper(unknown.Parent): pass\n" + test
        path = self.repo / row.file
        path.write_text(valid)
        first = "class A(base.B): pass\nclass B(base.C): pass\n"
        last = "class C(unittest.TestCase):\n    pass\n"

        def names(classes):
            (self.repo / FILES[1]).write_text("import unittest\n" + header + classes)
            return self.host.expected_ids(MODULE, row, self.repo)

        self.assertEqual(names(first + last), [MODULE + ".Case.test_one"])
        for classes, reason in (
                (first + last + "    def test_extra(self): pass", "base member"),
                (first + last + "    test_extra = 1", "base member"),
                (first + last + "    runTest = 1", "base member"),
                (first, "unknown base"),
                (first + last + "A = None", "duplicate A"),
                (first + "class C(base.A): pass", "cycle"),
                (first + "class C(base.D): pass\nclass D(unittest.TestCase): pass", "depth"),
                (first + "@decorator\n" + last, "base"),
                (first + "class C(unittest.TestCase, metaclass=M): pass", "base")):
            with self.assertRaisesRegex(ValueError, reason):
                names(classes)
        path.write_text(valid + "class Extra(base.B): pass")
        with self.assertRaisesRegex(ValueError, "helper"):
            names(first + last)

    def test_batch_read_is_exact(self):
        read_blobs = self.host.read_blobs
        payload = b"abc\n" + b"f" * 40 + b" blob 4\n\x00xyz\n"
        modes = {"a": 0o644, "b": 0o755, "c": 0o755}
        for name, mode in modes.items():
            path = self.repo / name
            path.write_bytes(b"" if name == "b" else payload)
            path.chmod(mode)
        commit(self.repo)
        ids = [git(self.repo, "rev-parse", "HEAD:" + name) for name in modes]
        self.assertEqual(ids[0], ids[2])
        self.assertNotEqual(ids[0], ids[1])
        with mock.patch.object(subprocess, "run", wraps=subprocess.run) as calls:
            rows = self.stage(("b", "c", "a"))
        batches = [call for call in calls.call_args_list if "--batch" in call.args[0]]
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0].args[0][-2:], ["cat-file", "--batch"])
        self.assertEqual(batches[0].kwargs["input"], ("\n".join(ids[:2]) + "\n").encode())
        self.assertEqual(batches[0].kwargs["timeout"], 60)
        self.assertTrue(batches[0].kwargs["capture_output"])
        self.assertEqual([r["path"] for r in rows], list(modes))
        for record, oid in zip(rows, ids):
            name = record["path"]
            staged = self.home / "source" / name
            data = (self.repo / name).read_bytes()
            self.assertEqual(staged.read_bytes(), data)
            self.assertEqual(stat.S_IMODE(staged.stat().st_mode), modes[name])
            self.assertEqual(record, dict(path=name, mode=modes[name], blob=oid,
                                          sha256=hashlib.sha256(data).hexdigest()))

        oid = ids[0].encode()
        frame = oid + b" blob 1\nx\n"
        for reply, status, reason in (
                (oid + b" missing\n", 0, "missing batch object"),
                (oid + b" tree 1\nx\n", 0, "wrong batch type"),
                (ids[1].encode() + b" blob 1\nx\n", 0, "wrong batch ID"),
                (oid + b" blob -1\nx\n", 0, "wrong batch size"),
                (oid + b" blob 01\nx\n", 0, "wrong batch size"),
                (oid + b" blob 1", 0, "missing batch header line end"),
                (frame[:-1], 0, "missing batch line end"),
                (oid + b" blob 3\nx", 0, "short batch reply"),
                (frame + b"x", 0, "additional batch data"),
                (frame, 1, "git failed")):
            with self.subTest(reason=reason), mock.patch.object(
                    subprocess, "run", return_value=subprocess.CompletedProcess([], status, reply, b"")):
                with self.assertRaisesRegex(ValueError, reason):
                    read_blobs(self.repo, ids[:1])
        with mock.patch.object(self.host, "read_blobs", return_value={ids[0]: b"wrong"}):
            with self.assertRaisesRegex(ValueError, "blob mismatch"):
                self.host.stage(self.repo, "HEAD", ("a",), self.home / "wrong")

    def test_wide_patterns_need_their_row(self):
        rows = self.host.APPROVED
        service = rows[SERVICE]
        join = rows[JOIN]
        extra = ("plugins/adt-orchestrator/*", "skills/*", "shared/*", "vendor/*", "LICENSE", "LICENSES/*")
        self.assertEqual(service.patterns, ("tools/*",))
        self.assertEqual(join.patterns, ("tools/*", *extra))
        for name, row in rows.items():
            self.host.check_row(name, row)
            for pattern in (*join.patterns, "tools/?", "plugins/*", "skills/a*", "LICENSE*"):
                if pattern in row.patterns:
                    continue
                with self.assertRaisesRegex(ValueError, "pattern", msg=(name, pattern)):
                    self.host.check_row(name, row._replace(patterns=(*row.patterns, pattern)))

    def test_join_inputs_are_complete(self):
        row = self.host.APPROVED[JOIN]
        root = self.home / "staged"
        tree = git(ROOT, "rev-parse", "HEAD^{tree}")
        self.host.stage(ROOT, tree, row.patterns, root)
        probe = """
from pathlib import Path
import runpy
import sys

root = Path.cwd().resolve()
tools = root / 'tools'
sys.path.insert(0, str(tools))
checks = runpy.run_path(str(tools / 'check-generate-plugins.py'))
plugin = checks['PLUGINS_ROOT'] / 'adt-orchestrator'
assert checks['ROOT'] == root == Path(sys.argv[1])
assert plugin.resolve(strict=True) == root / 'plugins/adt-orchestrator'
for name, module in sys.modules.items():
    if name == 'relay_engine' or name.startswith('relay_engine.'):
        assert Path(module.__file__).resolve().is_relative_to(tools), name
print(root, plugin, flush=True)
checks['validate_plugin_metadata']('adt-orchestrator', plugin)
"""
        def validate():
            result = subprocess.run([sys.executable, "-IB", "-S", "-c", probe, str(root)],
                                    cwd=root, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.stdout.strip(), f"{root} {root}/plugins/adt-orchestrator", result)
            return result

        good = validate()
        self.assertEqual((good.returncode, good.stderr), (0, ""))
        groups = ("skills", "shared", "vendor", "LICENSE", "LICENSES")
        for missing in (groups, *((name,) for name in groups)):
            with self.subTest(missing=missing), contextlib.ExitStack() as stack:
                for name in missing:
                    outside = self.home / name
                    (root / name).rename(outside)
                    stack.callback(outside.rename, root / name)
                bad = validate()
                self.assertEqual(bad.returncode, 1)
                reason = bad.stderr.splitlines()[-1]
                self.assertRegex(reason, r"^AssertionError: canonical (input|shared asset) is missing: ")
                path = reason.split(": ", 2)[2]
                self.assertIn(path.split("/")[0], missing)
                self.assertFalse((root / path).exists())
                self.assertTrue((self.home / path).exists())

    def test_local_base_and_module_setup(self):
        row = self.host.APPROVED[MODULE]

        def names(text):
            (self.repo / row.file).write_text("import unittest\n" + text)
            return self.host.expected_ids(MODULE, row, self.repo)

        base = "class Base(unittest.TestCase): pass\n"
        cases = "".join(f"class {name}(Base):\n    def test_one(self): pass\n" for name in "CAB")
        ids = [MODULE + f".{name}.test_one" for name in "ABC"]
        valid = base + cases
        self.assertEqual(names(valid), ids)
        setup = "def setUpModule(): pass\n"
        imported = "from tools.adapters import delivery_interface as impl\nsetUpModule = impl.prepare\n"
        fields = "from dataclasses import dataclass\n@dataclass\nclass Data:\n    x: int\n    y: int = 0\n"
        chain = "class Root(unittest.TestCase): pass\nclass Parent(Root): pass\nclass Base(Parent): pass\n"
        for text in (setup + valid, imported + valid, fields + valid, chain + cases):
            self.assertEqual(names(text), ids)
        for text, reason in (
                ("class Base(unittest.TestCase):\n    def test_extra(self): pass\n" + cases, "base member"),
                (valid + "class Empty(unittest.TestCase): pass", "helper base"),
                ("class Start(unittest.TestCase): pass\n" + chain.replace("unittest.TestCase", "Start")
                 + cases, "depth"),
                (valid + "def tearDownModule(): pass", "tearDownModule"),
                (valid + setup + imported, "duplicate setUpModule"),
                (valid + "impl = None\nsetUpModule = impl.prepare", "setUpModule"),
                (valid + "setUpModule = missing.prepare", "setUpModule"),
                (valid + fields + "    x: str", "duplicate x"),
                (valid + fields + "    runTest: int", "runTest"),
                (valid + "    test_x: int = 1", "test_x"),
                (valid + "x: int", "unsupported statement"),
                (valid + fields + "    (z): int", "unsupported statement"),
                (valid + fields + "    obj.z: int", "unsupported statement")):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                names(text)

    def test_differences_name_real_tests(self):
        row = self.host.Row(FILES[-1], FILES, ((MODULE, FILES[-1]),),
                            differences=((IDS[0], "fixture difference"),))
        self.assertEqual(self.host.expected_ids(MODULE, row, self.repo), IDS)
        with self.assertRaisesRegex(ValueError, "unknown difference"):
            self.host.expected_ids(MODULE, row._replace(differences=(("absent", "x"),)), self.repo)
        for module, count in ((SERVICE, 3), (JOIN, 4)):
            actual = self.host.APPROVED[module]
            ids = self.host.expected_ids(module, actual, ROOT)
            self.assertEqual(len(dict(actual.differences)), count)
            slot = dict(run="example", module=module, slot="1", count=len(ids),
                        differences=[list(pair) for pair in actual.differences])
            plan = dict(run="example", start=1, slots=[slot], folder=str(self.home))
            for status in (0, 1):
                worker = self.host.verdict(slot, status, "ok" if not status else "test failure")
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(self.host.report(plan, {"1": worker}, []), status)
                report = read(self.home / "isolated.json")
                self.assertIn("/proc", report["notice"])
                self.assertIn("/proc", out.getvalue())
                expected = slot["differences"] if not status else []
                self.assertEqual(report["workers"][0].get("differences", []), expected)
                for name, text in actual.differences:
                    self.assertIn(name, ids)
                    self.assertTrue(text)
                    self.assertEqual(f"{name} {text}" in err.getvalue(), status == 0)

    def test_rows_match_this_checkout(self):
        delivery = self.host.APPROVED[MODULE].file
        self.assertEqual(delivery, FILES[-1])
        counts = {MODULE: 3, "tools.adapters.tests.test_shell_lex": 8,
                  "test_kit_requirements": 4, "relay_engine.tests.test_no_bridge_runtime": 18,
                  "relay_engine.tests.test_store_create_request": 26,
                  "relay_engine.tests.test_provisioning_claim": 26, SERVICE: 171, JOIN: 62}
        import fnmatch
        modules = (
            MODULE, "tools.adapters.tests.test_shell_lex", "test_kit_requirements",
            "relay_engine.tests.test_no_bridge_runtime", "relay_engine.tests.test_store_create_request",
            "relay_engine.tests.test_store_cli",
            "relay_engine.tests.test_records_census",
            "relay_engine.tests.test_seal_secret_messages",
            "relay_engine.tests.test_seal_worker",
            "relay_engine.tests.test_principal_construction",
            "relay_engine.tests.test_draft_shape",
            "relay_engine.tests.test_queue_saga",
            "relay_engine.tests.test_checkout_route",
            "relay_engine.tests.test_xproject_answer_entry",
            "relay_engine.tests.test_queue_ingest",
            "relay_engine.tests.test_provisioning_claim",
            SERVICE, JOIN,
        )
        for module in modules:
            self.assertIn(module, self.host.APPROVED.keys())
            row = self.host.APPROVED[module]
            self.host.check_row(module, row)
            files = git(ROOT, "ls-files", "-z", "--", *row.patterns).split("\0")
            selected = set()
            for pattern in row.patterns:
                matches = fnmatch.filter(files, pattern)
                self.assertTrue(matches, pattern)
                selected.update(matches)
            self.assertIn(row.file, selected)
            self.assertTrue(set(dict(row.origins).values()) <= selected)
            ids = self.host.expected_ids(module, row, ROOT)
            self.assertTrue(ids, module)
            if module in counts:
                self.assertEqual(len(ids), counts[module], module)
            self.assertEqual(len(set(ids)), len(ids), module)
            self.assertEqual(ids, sorted(ids, key=lambda name: name.rsplit(".", 2)))
            if module.endswith("test_store_create_request"):
                text = (ROOT / row.file).read_text()
                for base in ("ProjectWriterFixture", "_CreationService"):
                    self.assertIn(base, text)

    def test_staged_bytes_equal_the_blobs(self):
        self.assertEqual(set(self.host.APPROVED), {
            MODULE, "tools.adapters.tests.test_shell_lex", "test_kit_requirements",
            "relay_engine.tests.test_no_bridge_runtime", "relay_engine.tests.test_store_create_request",
            "relay_engine.tests.test_store_cli",
            "relay_engine.tests.test_records_census",
            "relay_engine.tests.test_seal_secret_messages",
            "relay_engine.tests.test_seal_worker",
            "relay_engine.tests.test_principal_construction",
            "relay_engine.tests.test_draft_shape",
            "relay_engine.tests.test_queue_saga",
            "relay_engine.tests.test_checkout_route",
            "relay_engine.tests.test_xproject_answer_entry",
            "relay_engine.tests.test_queue_ingest",
            "relay_engine.tests.test_provisioning_claim",
            SERVICE, JOIN,
        })
        path = self.repo / FILES[1]
        path.chmod(0o755)
        commit(self.repo)
        rows = self.stage(self.host.APPROVED[MODULE].patterns)
        source = self.home / "source"
        self.assertCountEqual([p.relative_to(source).as_posix() for p in source.rglob("*")
                               if p.is_file()], FILES)
        self.assertCountEqual([r["path"] for r in rows], FILES)
        for row in rows:
            staged = source / row["path"]
            self.assertEqual(staged.read_bytes(), (self.repo / row["path"]).read_bytes())
            self.assertEqual(row["sha256"], hashlib.sha256(staged.read_bytes()).hexdigest())
            self.assertEqual(row["blob"], git(self.repo, "rev-parse", "HEAD:" + row["path"]))
            self.assertEqual(stat.S_IMODE(staged.stat().st_mode),
                             0o755 if row["path"] == FILES[1] else 0o644)

    def test_px39_provisioning_claim_row(self):
        module = "relay_engine.tests.test_provisioning_claim"
        self.assertIn(module, self.host.APPROVED.keys())
        row = self.host.APPROVED[module]
        names = (module, "relay_engine.api_provisioning_service", "relay_engine.api_writer",
                 "relay_engine.provisioning_cli", "relay_engine.tests.test_api_relay_read",
                 "relay_engine.tests.relay_reads_fixtures")
        origins = tuple((name, "tools/" + name.replace(".", "/") + ".py") for name in names)
        patterns = ("tools/relay_engine/*", "tools/adapters/*.py", "tools/adt",
                    "tools/adt-operator-check", "tools/relay")
        warnings = (("PYTHONWARNINGS", "error::ResourceWarning"),)
        self.assertEqual(row, self.host.Row(origins[0][1], patterns, origins, warnings, ()))

        # Keep the reviewed post-K27 order independent of the runner's discovery.
        expected = [module + "." + name for name in (
            "ClaimTests.test_adt_seat_group_claim_success",
            "ClaimTests.test_claim_actor_is_new_occupant",
            "ClaimTests.test_claim_checks_before_rules",
            "ClaimTests.test_claim_held_route",
            "ClaimTests.test_claim_post_commit_delete_fault_keeps_success",
            "ClaimTests.test_claim_role_mismatch_precedes_occupied_rules",
            "ClaimTests.test_claim_rule5_index_order",
            "ClaimTests.test_claim_rules",
            "ClaimTests.test_migrated_vacant_top_seat_claimed",
            "ClaimTests.test_new_team_refuses_every_existing_team",
            "ClaimTests.test_rule4_clock_set_back",
            "ClaimTests.test_rule4_ten_minute_boundary_on_fixed_clock",
            "ClaimTests.test_rule5_signed_in_before_replaces_at_once",
            "ClaimTests.test_run_seat_claim_success",
            "CreateRouteFaultTests.test_foreign_pointer_stays_internal",
            "CreateRouteFaultTests.test_held_route_stays_internal",
            "CreateRouteFaultTests.test_join_fault_stays_internal",
            "CreateRouteFaultTests.test_other_mapped_cause_stays_internal",
            "CreateRouteFaultTests.test_read_raise_reports_one_diagnostic",
            "CreateRouteFaultTests.test_seal_read_fault_stays_internal",
            "CreateRouteFaultTests.test_seal_unreadable_folder_stays_internal",
            "CreateRouteFaultTests.test_seal_unusable_after_link_stays_internal",
            "CreateRouteFaultTests.test_seal_unusable_unbound_unavailable",
            "CreateRouteFaultTests.test_store_reverted_pointer_bound_stays_internal",
            "CreateRouteFaultTests.test_store_reverted_refused",
            "CreateRouteFaultTests.test_unmapped_records_cause_stays_internal",
        )]
        tree = git(ROOT, "rev-parse", "HEAD^{tree}")
        plan = dict(run="px39", start=1, folder=str(self.home), tree=tree, cap=1200, slots=[])
        self.host.prepare(plan, ROOT, {module: 26}, self.host.APPROVED)
        slot, = read(self.home / "plan.json")["slots"]
        self.assertEqual(read(self.home / "1/input.json"), slot)
        self.assertEqual(slot["origins"], {name: "/source/" + path for name, path in origins})
        self.assertEqual(slot["env"], dict(warnings))
        self.assertEqual(slot["differences"], [])
        self.assertEqual(slot["count"], 26)
        self.assertEqual(slot["ids"], expected)

        def results(ids):
            return dict(origins=slot["origins"], loaded=ids, outcomes=[[name, "pass"] for name in ids])

        self.assertEqual(self.host.test_result(slot, results(expected)), 0)
        # Both lists in each result agree with each other, but differ from the staged IDs.
        added = module + ".ClaimTests.test_new_team_refuses_every_existing_team"
        stale = expected.copy()
        stale.remove(added)
        renamed = expected.copy()
        renamed[expected.index(added)] = added + "_renamed"
        for case, ids, count in (("pre-K27", stale, 25), ("renamed", renamed, 26)):
            with self.subTest(case=case):
                self.assertEqual(len(ids), count)
                with self.assertRaisesRegex(ValueError, "^wrong test IDs$"):
                    self.host.test_result(slot, results(ids))

    def test_guard_files_come_from_the_running_checkout(self):
        (self.repo / "tools/release-check.py").write_text("raise AssertionError\n")
        commit(self.repo)
        self.stage()
        target = self.home / "guard"
        records = self.host.copy_guard(target)
        self.assertEqual(len(records), 10)
        for row in records:
            data = (ROOT / row["path"]).read_bytes()
            self.assertEqual(row["sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual((target / row["path"]).read_bytes(), data)
        self.assertIn("tools/release-check.py", [r["path"] for r in records])

    def test_expected_ids_use_loader_order(self):
        self.assertEqual(self.host.expected_ids(MODULE, self.host.APPROVED[MODULE], self.repo), IDS)

    def test_ambiguous_definitions_are_refused(self):
        first = "class A(unittest.TestCase):\n    def test_one(self): pass\n"
        for more in (first, "    def test_one(self): pass\n", "class B(A): pass\n",
                     "setattr(A, 'test_new', lambda self: None)\n"):
            with self.assertRaisesRegex(ValueError, "definition"):
                (self.repo / FILES[-1]).write_text("import unittest\n" + first + more)
                self.host.expected_ids(MODULE, self.host.APPROVED[MODULE], self.repo)


def records(slot, cid=CID):
    """An intact worker. Build the evidence independently of the verdict."""
    identity = {k: slot[k] for k in ("run", "slot", "module")}
    seed = slot["seed"]
    argv = ["python3", "-B", "-P", "/guard/tools/isolated_runner.py", "run",
            slot["run"], slot["slot"], slot["module"]]
    return {
        "input.json": slot,
        "create.json": dict(identity, id=cid),
        "exit.json": dict(identity, id=cid, exit=0,
                          started="2026-12-26T01:00:00Z", finished="2026-12-26T01:00:01Z"),
        "evidence/output.log": " ".join(identity.values()) + "\n",
        "evidence/seed.json": dict(identity, seal=seed),
        "evidence/guard/seal-before.json": seed,
        "evidence/guard/seal-after.json": seed,
        "evidence/guard/guarded-child.json": dict(argv=argv, pid=31, pgid=31),
        "evidence/guard/result.json": dict(argv=argv, command_exit=0, exit=0, error=None,
                                           seal_difference=False),
        "evidence/runner.json": dict(identity, pid=31, pgid=31, adopted=True, drained=True,
                                     first=[], first_ns=50, end_ns=60, test_exit=0, reason="ok"),
        "evidence/tests.json": dict(identity, origins=slot["origins"], loaded=IDS,
                                   start_ns=10, end_ns=20, clock=dict(boot="boot", time="time"),
                                   outcomes=[[i, "pass"] for i in IDS]),
    }


def install(folder, files):
    for name, value in files.items():
        path = folder / name
        if isinstance(value, str):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value)
        else:
            put(path, value)


def network_fixture():
    """Local Docker observation. No interface addresses are in this fixture."""
    observed = [
        ("lo", 772, 9), ("tunl0", 768, 128), ("gre0", 778, 128),
        ("gretap0", 1, 4098), ("erspan0", 1, 4098), ("ip_vti0", 768, 128),
        ("ip6_vti0", 769, 128), ("sit0", 776, 128), ("ip6tnl0", 769, 128),
        ("ip6gre0", 823, 128),
    ]
    devices = {"bonding_masters": dict(directory=False)}
    indexed = []
    for index, (name, kind, flags) in enumerate(observed, 1):
        indexed.append([index, name])
        devices[name] = dict(directory=True, type=kind, flags=flags, ifindex=index,
                             iflink=1 if name == "lo" else 0,
                             operstate=dict(ok=True, text="unknown\n" if name == "lo" else "down\n"),
                             address4="present" if name == "lo" else dict(error="OSError", errno=99))
    default = dict(device="lo", flags="00200200", default=True)
    local = dict(device="lo", flags="80200001", default=False)
    return dict(names=sorted(devices), indexed=indexed, devices=devices,
                route4=dict(ok=True, rows=[]),
                address6=dict(ok=True, rows=[dict(device="lo", scope="10")]),
                route6=dict(ok=True, rows=[default, local, default.copy()]))


def interface_list(data):
    data["names"] = sorted(data["devices"])
    data["indexed"] = sorted([row["ifindex"], name] for name, row in data["devices"].items()
                             if row["directory"])


class Simulation(Control):
    """Answer only requests for this private daemon. No Docker CLI runs."""

    def setUp(self):
        super().setUp()
        self.sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.sock.close)
        self.sock.bind(str(self.home / "s"))
        self.endpoint = "unix://" + self.sock.getsockname()
        self.context = self.endpoint
        self.calls = []
        self.containers = {}
        self.image = IMAGE
        self.arch = "arm64"
        self.fault = None
        self.early = False
        self.enterContext(mock.patch.dict(os.environ, {"DOCKER": sys.executable}))
        for key in OVERRIDES:
            os.environ.pop(key, None)
        self.enterContext(mock.patch.object(self.host, "docker_call", self.answer))
        self.enterContext(mock.patch.object(self.rc, "_docker_child", self.probe))

    def probe(self, argv, deadline):
        if self.rc.STOP.is_set():
            return self.rc.DockerChild(None, b"", b"", stopped=True)
        return self.answer(argv, deadline)

    def answer(self, argv, seconds):
        verb = argv[1]
        self.calls.append(verb)

        def reply(data):
            if not isinstance(data, str):
                data = json.dumps(data)
            return self.rc.DockerChild(0, (data + "\n").encode(), b"")

        if verb == "context":
            result = reply([{"Endpoints": {"docker": {"Host": self.context}}}])
            self.context = "unix:///different"
            return result
        self.assertEqual(os.environ.get("DOCKER_HOST"), self.endpoint)
        if verb == "info":
            return reply(self.arch)
        if verb == "image":
            self.assertIn(INDEX, argv)
            return reply([dict(Id=self.image, Architecture="arm64", Os="linux",
                               Config=dict(Env=["LANG=C"], Labels={}))])
        if verb == "create":
            self.assertIn(INDEX, argv)
            self.assertIn("--pull=never", argv)
            self.assertNotIn(self.rc.image_tag(), argv)
            plan = read(self.dest / "plan.json")
            self.slot = plan["slots"][0]
            self.spec = self.host.launch_spec(plan, self.slot)
            self.inspect = self.sample(self.spec)
            if self.fault == "image":
                self.inspect["Image"] = OTHER
            if self.fault == "foreign":
                self.inspect["Name"] += "-other"
            if self.fault != "empty":
                self.containers[CID] = self.inspect
            if self.fault in ("interrupt", "empty"):
                self.rc.STOP.set()
            if self.fault in ("lost", "empty", "foreign"):
                return self.rc.DockerChild(None, b"", b"", timed_out=True)
            return reply(CID)
        if verb == "ps":
            self.early |= (self.dest / "isolated.json").exists()
            return reply("\n".join(self.containers))
        if verb == "inspect":
            return reply(list(self.containers.values()))
        if verb == "start":
            self.assertEqual(argv[-1], CID)
            install(self.dest / "1", {k: v for k, v in records(self.slot).items()
                                       if k.startswith("evidence/")})
            self.inspect["State"].update(Status="exited", ExitCode=0)
            return reply(CID)
        if verb == "rm":
            self.assertEqual(argv[-1], CID)
            self.containers.pop(CID)
            return reply(CID)
        self.fail(argv)

    @staticmethod
    def sample(spec):
        return dict(Id=CID, Name="/" + spec["name"], Image=spec["index"],
                    ImageManifestDescriptor=dict(digest=spec["image"]),
                    Config=dict(User="501:20", WorkingDir="/source",
                                Env=spec["env"], Cmd=spec["cmd"], Entrypoint=None,
                                Labels=spec["labels"], Image=INDEX),
                    HostConfig=dict(NetworkMode="none", PidMode="", IpcMode="private",
                                    Init=True, Privileged=False, Devices=[], DeviceRequests=None,
                                    CapAdd=None, SecurityOpt=None, Tmpfs=spec["tmpfs"]),
                    Mounts=[dict(Type="bind", Source=src, Destination=dst, RW=rw)
                            for dst, (src, rw) in spec["mounts"].items()],
                    State=dict(Status="created", Running=False, ExitCode=0,
                               StartedAt="2026-12-26T01:00:00Z", FinishedAt="2026-12-26T01:00:01Z"))

    def execute(self, **changes):
        self.context = self.endpoint
        self.calls.clear()
        self.rc.STOP.clear()
        image = self.rc.ImageRecord("fixture-tag", "present", INDEX, "linux/arm64", ())

        def resolve(docker, platform):
            self.assertEqual(os.environ["DOCKER_HOST"], self.endpoint)
            return image

        with mock.patch.object(self.rc, "resolve_image", side_effect=resolve) as resolver:
            result = super().execute(**changes)
            self.resolutions = resolver.call_count
        return result


class Launch(Simulation):
    def check_network(self):
        problems = self.runner.network_problems
        self.assertEqual(problems(network_fixture()), [])
        solo = network_fixture()
        solo["devices"] = {"lo": solo["devices"]["lo"]}
        interface_list(solo)
        self.assertEqual(problems(solo), [])

        def refused(case, reason):
            with self.subTest(network=reason):
                self.assertIn(reason, problems(case))

        for link in (11, 0):
            data = network_fixture()
            data["devices"]["eth0"] = dict(data["devices"]["gretap0"], iflink=link, ifindex=11)
            interface_list(data)
            refused(data, "eth0: unknown device or type")
        bad = dict(ok=False, error="PermissionError", errno=13)
        for device, field, value, reason in (
                ("gretap0", "iflink", 2, "unexpected iflink"),
                ("tunl0", "type", 1, "unknown device or type"),
                ("tunl0", "flags", 129, "interface up"),
                ("tunl0", "address4", "present", "IPv4 address present or unknown"),
                ("lo", "flags", 8, "expected loopback and up"),
                ("lo", "type", 1, "expected loopback and up"),
                ("tunl0", "flags", bad, "invalid flags"),
                ("tunl0", "iflink", bad, "invalid iflink"),
                ("tunl0", "address4", dict(error="OSError", errno=19),
                 "IPv4 address present or unknown")):
            data = network_fixture()
            data["devices"][device][field] = value
            refused(data, f"{device}: {reason}")
        for table, row in (("route4", dict(device="lo", flags="0001", default=False)),
                           ("address6", dict(device="sit0", scope="10")),
                           ("route6", dict(device="tunl0", flags="00000001", default=False))):
            data = network_fixture()
            data[table]["rows"].append(row)
            refused(data, f"{row['device']}: unexpected {table} entry")
        data = network_fixture()
        del data["devices"]["lo"]
        interface_list(data)
        refused(data, "lo: missing")
        data = network_fixture()
        data["indexed"][0][0] = 11
        refused(data, "interface names or indexes disagree")
        data = network_fixture()
        data["devices"]["other"] = dict(directory=False)
        interface_list(data)
        refused(data, "other: not a readable interface directory")
        data = network_fixture()
        data["route6"] = self.runner.observed(lambda: self.runner.network_table("route6", "broken"))
        refused(data, "route6: unreadable or malformed")
        for missing in (("address6",), ("route6",), ("address6", "route6")):
            data = network_fixture()
            for table in missing:
                data[table] = dict(ok=False, error="FileNotFoundError", errno=2)
            for table in missing:
                refused(data, f"{table}: unreadable or malformed")

    def test_each_launch_difference_is_found(self):
        self.check_network()
        self.assertEqual(self.execute(), 0, self.message)
        original = self.sample(self.spec)
        self.assertEqual(self.host.launch_problems(self.spec, original), [])
        alternate = dict(original, Image=IMAGE)
        del alternate["ImageManifestDescriptor"]
        self.assertEqual(self.host.launch_problems(self.spec, alternate), [])
        extra = dict(original["Mounts"][0], Destination="/extra")
        self.assertTrue(self.host.launch_problems(self.spec,
                        dict(original, Mounts=original["Mounts"] + [extra])),
                        "additional mount accepted")
        wrong = dict(original, ImageManifestDescriptor=dict(digest=OTHER))
        self.assertIn("image", self.host.launch_problems(self.spec, wrong))
        for group, values in (
                ("Config", dict(Cmd=["other"], User="0", WorkingDir="/", Labels={},
                                Entrypoint=["sh"], Image=OTHER,
                                Env=["LANG=other" if s == "LANG=C" else s
                                     for s in self.spec["env"]])),
                ("HostConfig", dict(NetworkMode="host", PidMode="host", IpcMode="host",
                                    Init=False, Privileged=True, Devices=[{}], Tmpfs={},
                                    CapAdd=["SYS_ADMIN"], DeviceRequests=[{}],
                                    SecurityOpt=["seccomp=unconfined"]))):
            for key, value in values.items():
                changed = copy.deepcopy(original)
                changed[group][key] = value
                self.assertTrue(self.host.launch_problems(self.spec, changed), key)
        for key, value in (("Image", OTHER), ("Name", "/wrong"), ("Mounts", [])):
            self.assertTrue(self.host.launch_problems(self.spec, original | {key: value}), key)
        changed = copy.deepcopy(original)
        changed["Config"]["Env"].append("HTTP_PROXY=http://proxy.invalid")
        self.assertTrue(self.host.launch_problems(self.spec, changed), "extra variable")
        for i, mount in enumerate(original["Mounts"]):
            for key, value in (("RW", not mount["RW"]), ("Source", "/other")):
                changed = copy.deepcopy(original)
                changed["Mounts"][i][key] = value
                self.assertTrue(self.host.launch_problems(self.spec, changed), (key, i))

    def test_lost_create_reply_removes_only_the_own_container(self):
        for fault in ("lost", "interrupt", "foreign"):
            self.fault = fault
            with mock.patch.object(self.host.time, "sleep"):
                self.assertEqual(self.execute(name=fault), 2)
            self.assertNotIn("start", self.calls)
            self.assertIn("interrupt" if fault == "interrupt" else "create", self.message)
            self.assertEqual("rm" in self.calls, fault != "foreign")
            self.assertEqual(bool(self.containers), fault == "foreign")
            if fault == "interrupt":
                self.assertEqual(read(self.dest / "1/create.json")["id"], CID)

    def test_cleanup_works_after_stop(self):
        self.fault = "interrupt"
        self.assertEqual(self.execute(), 2)
        self.assertEqual(self.calls.count("create"), 1)
        self.assertNotIn("start", self.calls)
        self.assertIn("rm", self.calls, "nothing removed after STOP")
        self.assertIn("inspect", self.calls)
        self.assertEqual(self.containers, {})
        self.fault = "empty"
        with mock.patch.object(self.host.time, "sleep"):
            self.assertEqual(self.execute(name="empty"), 2)
        self.assertIn("cleanup unknown", self.message)
        self.assertGreaterEqual(self.calls.count("ps"), 60)
        self.assertNotIn("start", self.calls)

    def test_endpoint_stays_pinned(self):
        self.fault = "interrupt"
        self.assertEqual(self.execute(), 2)
        self.assertEqual(self.calls.count("context"), 1)
        self.assertIn("interrupt", self.message)
        self.assertIn("rm", self.calls)
        self.assertNotIn("DOCKER_HOST", os.environ)

    def test_invalid_endpoint_makes_no_daemon_call(self):
        for endpoint in ("tcp://example.invalid", "unix://" + str(self.home / "absent")):
            self.context = endpoint
            self.calls.clear()
            self.assertEqual(Control.execute(self, name="bad" + endpoint[:2]), 2)
            self.assertIn("endpoint", self.message)
            self.assertEqual(self.calls, ["context"])
        for i, key in enumerate(OVERRIDES):
            with mock.patch.dict(os.environ, {key: ""}):
                self.assertEqual(self.execute(name=f"bad-{i}"), 2)
                self.assertIn(key, self.message)
                self.assertEqual(self.calls, [])

    def test_image_comes_from_the_present_rule(self):
        for i, image in enumerate((INDEX, IMAGE)):
            self.image = image
            self.assertEqual(self.execute(name=f"good-{i}", image=INDEX), 0, self.message)
            self.assertEqual(self.resolutions, 1)
            plan = read(self.dest / "plan.json")
            self.assertEqual((plan["index"], plan["image"]), (INDEX, image))
        self.assertEqual(self.execute(image=OTHER), 2)
        self.assertIn("pinned", self.message)
        self.assertNotIn("create", self.calls)
        self.fault = "image"
        self.assertEqual(self.execute(name="different"), 2)
        self.assertIn("image", self.message.lower())
        self.assertNotIn("start", self.calls)

    def test_other_platform_is_refused(self):
        self.arch = "x86_64"
        self.assertEqual(self.execute(), 2)
        self.assertIn("linux/arm64", self.message)
        self.assertNotIn("create", self.calls)


class Verdict(Simulation):
    def test_overlap_uses_the_test_interval(self):
        self.assertIsInstance(self.host.APPROVED[MODULE], self.host.Row)
        peak = self.host.peak_overlap
        self.assertEqual(peak([(1, 4), (3, 5)]), {"peak": 2, "ns": 1})
        self.assertEqual(peak([(1, 3), (3, 4)]), {"peak": 1, "ns": 0})
        self.assertEqual(peak([(2, 6), (3, 7), (1, 4)]), {"peak": 3, "ns": 4})
        self.baseline()
        first = self.verdict()
        tests = "evidence/tests.json"
        put(self.folder / tests, self.files[tests] | dict(start_ns=30, end_ns=40))
        second = self.verdict()
        second["slot"] = "2"
        self.assertTrue(first["accepted"] and second["accepted"])
        both = self.host.overlaps([first, second])
        self.assertEqual(both["test_overlap"], {"peak": 1, "ns": 0})
        self.assertEqual(both["container_overlap"]["peak"], 2)
        for key in first["clock"]:
            other = copy.deepcopy(second)
            other["clock"][key] += "x"
            missing = self.host.overlaps([first, other])
            self.assertIsNone(missing["test_overlap"])
            self.assertIsNone(missing["container_overlap"])
            self.assertIn("clock", missing["overlap_reason"])
        self.assertIsNone(self.host.overlaps([first, {}])["test_overlap"])

    def test_invalid_times_are_refused(self):
        self.assertIsInstance(self.host.APPROVED[MODULE], self.host.Row)
        self.baseline()
        self.assertTrue(self.verdict()["accepted"])
        for file, key, changes in (
                ("evidence/tests.json", "start_ns", (None, True, "10", 0, 20, 21)),
                ("evidence/tests.json", "end_ns", (None, True, "20", 0, 9, 51)),
                ("evidence/tests.json", "clock", (None, {}, False)),
                ("evidence/runner.json", "first_ns", (None, True, "50", 0, 61)),
                ("evidence/runner.json", "end_ns", (None, True, "60", 0, 49)),
                ("exit.json", "started", (None, True, "bad", self.files["exit.json"]["finished"])),
                ("exit.json", "finished", (None, 1, "bad", self.files["exit.json"]["started"]))):
            for value in changes:
                data = self.files[file].copy()
                if value is None:
                    del data[key]
                else:
                    data[key] = value
                put(self.folder / file, data)
                self.refuse(key)
            put(self.folder / file, self.files[file])

    def test_docker_times_are_exact(self):
        self.assertIsInstance(self.host.APPROVED[MODULE], self.host.Row)
        parse = self.host.docker_ns
        stamp = "1970-01-01T00:00:01"
        self.assertEqual(parse(stamp + "Z"), 1_000_000_000)
        self.assertEqual(parse(stamp + ".1Z"), 1_100_000_000)
        self.assertEqual(parse(stamp + ".123456789Z"), 1_123_456_789)
        for invalid in (stamp + "+00:00", stamp + ".1234567890Z", stamp + ".Z",
                        "0001-01-01T00:00:00Z", "2026-02-29T00:00:00Z", "bad"):
            with self.assertRaises(ValueError):
                parse(invalid)

    def baseline(self):
        self.assertEqual(self.execute(), 0, self.message)
        self.plan = read(self.dest / "plan.json")
        self.folder = self.dest / "1"
        self.files = records(self.slot)

    def verdict(self):
        return self.host.worker_verdict(self.plan, self.slot, self.folder)

    def refuse(self, reason):
        result = self.verdict()
        self.assertEqual(result["exit"], 2, f"{reason}: {result}")
        self.assertFalse(result["accepted"])
        self.assertIn(reason, result["reason"])

    def test_complete_worker_is_accepted(self):
        self.baseline()
        self.assertTrue(self.verdict()["accepted"])
        report = read(self.dest / "isolated.json")
        self.assertEqual(report["exit"], 0)
        self.assertTrue(report["evidence"])
        self.assertFalse((self.dest / "guard").exists())
        self.assertFalse((self.dest / "source").exists())

    def test_each_missing_or_changed_file_is_refused(self):
        self.baseline()
        extra = self.folder / "evidence/extra"
        extra.write_text("unexpected\n")
        self.refuse("file set")
        extra.unlink()
        for name in self.files:
            path = self.folder / name
            original = path.read_bytes()
            path.unlink()
            self.refuse("file set")
            for damage in (b"", b"{"):
                path.write_bytes(damage)
                self.refuse(name)
            path.write_bytes(original)
        for name, changes in (
                ("evidence/guard/result.json", dict(error="broken", signal=2,
                                                    seal_stop={"kind": "error"},
                                                    seal_difference=True)),
                ("evidence/runner.json", dict(adopted=False, drained=False, pid=99, pgid=99)),
                ("exit.json", dict(id="e" * 64, exit=1))):
            for field, value in changes.items():
                put(self.folder / name, self.files[name] | {field: value})
                self.refuse(field)
                put(self.folder / name, self.files[name])
        self.folder.rename(self.dest / "gone")
        self.refuse("file set")

    def test_records_of_another_worker_are_refused(self):
        self.baseline()
        for key in ("run", "slot", "module"):
            other = self.slot | {key: "other"}
            other["seed"] = self.host.expected_seed(other["run"], other["slot"])
            for path, value in records(other).items():
                if value == self.files[path]:
                    continue
                install(self.folder, {path: value})
                self.refuse(path)
                install(self.folder, {path: self.files[path]})

    def test_wrong_origin_is_refused(self):
        self.baseline()
        path = self.folder / "evidence/tests.json"
        for name in self.slot["origins"]:
            data = copy.deepcopy(self.files["evidence/tests.json"])
            data["origins"][name] = "/guard/tools/fake.py"
            put(path, data)
            self.refuse("origin")

    def test_wrong_seed_is_refused(self):
        self.baseline()
        foreign = self.host.expected_seed("other", "1")
        for change_seed, wrong in ((True, foreign), (False, {"exists": False}), (False, foreign)):
            install(self.folder, self.files)
            for when in ("before", "after"):
                put(self.folder / f"evidence/guard/seal-{when}.json", wrong)
            if change_seed:
                put(self.folder / "evidence/seed.json",
                    self.files["evidence/seed.json"] | {"seal": wrong})
            self.refuse("seed")

    def test_counts_and_ids(self):
        self.baseline()
        path = self.folder / "evidence/tests.json"
        original = read(path)
        for ids in ([*IDS[:2], "another"], [*IDS[:2], IDS[0]], []):
            put(path, original | dict(loaded=ids, outcomes=[[i, "pass"] for i in ids]))
            self.refuse("IDs")
        for ids in (IDS[:2], [*IDS[:2], "another"]):
            put(path, original | dict(outcomes=[[i, "pass"] for i in ids]))
            self.refuse("IDs")
        for status in ("skip", "expected failure"):
            wrong = copy.deepcopy(original)
            wrong["outcomes"][1][1] = status
            put(path, wrong)
            self.refuse("outcome")
        put(path, original)
        self.slot["count"] = 4
        put(self.folder / "input.json", self.slot)
        self.refuse("count")

    def test_exit_two_has_precedence(self):
        self.baseline()
        files = copy.deepcopy(self.files)
        files["evidence/tests.json"]["outcomes"][0][1] = "fail"
        files["evidence/runner.json"].update(test_exit=1, reason="test failure")
        files["evidence/guard/result.json"].update(command_exit=1, exit=1)
        files["exit.json"].update(exit=1)
        install(self.folder, files)
        self.assertEqual(self.verdict()["exit"], 1)
        (self.folder / "exit.json").unlink()
        self.refuse("file set")

    def test_failed_removal_prevents_success(self):
        with mock.patch.object(self.host.shutil, "rmtree", side_effect=OSError("busy")):
            code = self.execute()
        report = read(self.dest / "isolated.json")
        self.assertEqual(report["exit"], 2, "accepted report beside failed removal")
        self.assertFalse(report["evidence"])
        self.assertEqual(code, 2)
        self.assertIn("busy", self.message)

    def test_report_is_last(self):
        self.baseline()
        self.assertFalse(self.early)
        self.assertEqual(self.calls[-1], "ps")
        with mock.patch.object(self.host.os, "replace", side_effect=OSError("report lost")):
            self.assertEqual(self.execute(name="lost"), 2)
        self.assertIn("report lost", self.message)
        self.assertFalse((self.dest / "isolated.json").exists())


# The fixture runs only under the container's private password-database home.
SUBJECT = r'''
import os
from pathlib import Path
import sys
import time

log = Path("/evidence/output.log")
seal = Path("/scratch/.local/share/adt-approval-seal")


def mark(word):
    with log.open("a") as stream:
        print(word, time.monotonic_ns(), file=stream, flush=True)


def prepare():
    mark("imported setup marker")


def barrier(word):
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        if word in log.read_text():
            return
        time.sleep(0.01)
    raise AssertionError(word)


def change():
    path = next((seal / "projects").iterdir())
    os.utime(path, ns=(2000000000, 2000000000))
    mark("changed")


def two_orphans(test):
    import signal
    test.assertNotIn(signal.SIGCHLD, signal.pthread_sigmask(signal.SIG_BLOCK, set()))
    intermediate = os.fork()
    if not intermediate:
        try:
            for _ in range(2):
                pid = os.fork()
                if pid == 0:
                    barrier("first go")
                    os._exit(0)
                mark("created pid " + str(pid))
            os._exit(0)
        finally:
            os._exit(3)
    test.assertEqual(os.waitpid(intermediate, 0), (intermediate, 0))
    pids = {int(line.split()[2]) for line in log.read_text().splitlines()
            if line.startswith("created pid ")}
    test.assertEqual(len(pids), 2)
    for pid in pids:
        os.kill(pid, 0)
        state, parent = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[:2]
        test.assertNotIn(state, ("Z", "X"))
        test.assertEqual(int(parent), os.getppid())
        mark(f"adopted pid {pid} parent {parent}")
    mark("both ready")
    barrier("first go")
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        for pid in tuple(pids):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                pids.remove(pid)
        if not pids:
            mark("orphans gone")
            return
        time.sleep(0.01)
    test.fail("orphan still visible")


def orphan(case):
    os.setsid()
    if os.fork():
        os._exit(0)
    mark("orphan pid " + str(os.getpid()))
    if case == "stays":
        os.execve(sys.executable, [sys.executable, "-B", "-c",
                  "import signal\nwhile True: signal.pause()"], {})
    barrier("drain started")
    if case == "late":
        change()
    elif case == "chain":
        if not os.fork():
            mark("second ready")
            barrier("second go")
            mark("second ended")
            os._exit(0)
        mark("first ended")
    elif case == "brief":
        mark("brief ready " + str(os.getpid()) + " " + str(os.getppid()))
        barrier("first go")
    mark("orphan ended")
    os._exit(0)
'''

FIXTURE = r'''
import multiprocessing
import os
import signal
import unittest
from subject import barrier, change, mark, orphan, seal, two_orphans

class Example(unittest.TestCase):
    def test_fixture(self):
        case = CASE_NAME
        mark("entered")
        if case == "two":
            two_orphans(self)
        elif case == "add":
            (seal / "extra").touch()
        elif case == "time":
            change()
        elif case == "child":
            pid = os.fork()
            if not pid:
                try:
                    change()
                    mark(f"changed by child {os.getpid()}")
                    os._exit(0)
                finally:
                    os._exit(3)
            self.assertEqual(os.waitpid(pid, 0), (pid, 0))
            mark(f"collected child {pid}")
        elif case == "freeze":
            os.kill(os.getppid(), signal.SIGSTOP)
            barrier("never")
        elif case in ("block", "limit"):
            barrier("never")
        elif case == "gate":
            barrier("continue test")
            mark("released")
        elif case in ("stays", "late", "chain", "brief", "both"):
            pid = os.fork()
            if not pid:
                try:
                    orphan(case)
                finally:
                    os._exit(3)
            os.waitpid(pid, 0)
            barrier("orphan pid ")
        if case == "bad":
            with self.subTest("failure inside a subtest"):
                self.fail("fixture subtest failure")
        if case == "both":
            self.fail("fixture failure")
'''


def control_command():
    """A separate foreground process gives C12 a real signal boundary."""
    import release_check_isolated as host
    from test_release_check import rc

    home = Path(sys.argv[1])
    modules = sys.argv[3:]
    approved = {}
    for module in modules:
        test = "tools/kit_tests/" + module + ".py"
        subject = "tools/kit_tests/subject.py"
        origins = ((module, test), ("subject", subject))
        approved[module] = host.Row(test, (test, subject), origins,
                                    (("PYTHONPATH", "/source:/source/tools:/source/tools/kit_tests"),))
    args = options(modules=[m + "=1" for m in modules], cap_seconds=int(sys.argv[2]),
                   image=os.environ.get("ISOLATED_TEST_INDEX"))
    signal.signal(signal.SIGINT, lambda *_: rc.STOP.set())
    with mock.patch.object(rc, "_seal_path", side_effect=AssertionError), \
            mock.patch("relay_engine.approval_seal.production_root", side_effect=AssertionError):
        return host.run(rc, args, home / "repository", os.environ,
                        approved=approved, home=home)


class Waiting(Control):
    def test_every_event_order(self):
        wait = self.runner.await_test
        block = ("mask", ("block", {17}), {9})
        restore = ("mask", ("restore", {9}), {17, 9})
        clock = lambda value: ("time", (), value)
        look = lambda pid: ("look", (5, 0, 7), SimpleNamespace(si_pid=pid) if pid else None)
        reap = lambda pid: ("reap", (pid, 0), (pid, 256))
        wake = lambda left: ("wake", ({17}, left), object())
        done = lambda status: [look(42), ("wait", (), status)]

        def check(events, expected, error=None):
            script = [block, *events]
            if error == "mask":
                script = [block]
            elif error and error != "restore":
                index = next(i for i, row in enumerate(script) if row[0] == error)
                script = script[:index + 1]
            if error != "mask":
                script.append(restore)

            def call(name):
                def step(*args):
                    action, arguments, result = script.pop(0)
                    self.assertEqual((name, args), (action, arguments))
                    if name == error or (error == "restore" and action == "mask"
                                         and args[0] == "restore"):
                        raise OSError(error)
                    return result
                return step

            child = SimpleNamespace(pid=42, wait=call("wait"))
            system = SimpleNamespace(P_ALL=5, WEXITED=1, WNOHANG=2, WNOWAIT=4,
                                     waitid=call("look"), waitpid=call("reap"))
            signals = SimpleNamespace(SIGCHLD=17, SIG_BLOCK="block", SIG_SETMASK="restore",
                                      pthread_sigmask=call("mask"), sigtimedwait=call("wake"))
            with mock.patch.multiple(self.runner, os=system, signal=signals,
                                     time=SimpleNamespace(monotonic=call("time"))):
                if error:
                    with self.assertRaisesRegex(OSError, "^" + error + "$"):
                        wait(child, 100)
                else:
                    self.assertEqual(wait(child, 100), expected)
                self.assertEqual(script, [])

        for code in (0, 1, -15):
            with self.subTest(before_mask=code):
                check([clock(1), *done(code)], code)
        pending = [clock(2), look(None), wake(98)]
        check([*pending, clock(3), *done(0)], 0)
        check([*pending, clock(3), look(8), reap(8), clock(4), *done(1)], 1)
        check([*pending, clock(3), look(None), wake(97), clock(4), *done(0)], 0)
        check([clock(1), look(8), reap(8), clock(2), look(7), reap(7), clock(100)], None)
        check([clock(1), look(None), ("wake", ({17}, 99), None), clock(100)], None)
        # No second clock read before the wait, even if the next reading is too late.
        check([clock(99.5), look(None), wake(0.5), clock(101)], None)
        for name in ("mask", "time", "look", "wake", "reap", "wait", "restore"):
            with self.subTest(error=name):
                check([*pending, clock(3), look(8), reap(8), clock(4), *done(0)], None, name)


class Containers(Control):
    def test_two_workers_are_active_together(self):
        self.assertIsInstance(self.host.APPROVED[MODULE], self.host.Row)
        self.launch("gate", "gate")
        for slot in (1, 2):
            self.until("entered", slot)
        for slot in (1, 2):
            self.send("continue test", slot)
        self.finish(0)
        for slot in (1, 2):
            self.assertIn("released", self.log(slot))
        for key in ("test_overlap", "container_overlap"):
            self.assertEqual(self.report[key]["peak"], 2)
            self.assertGreater(self.report[key]["ns"], 0)

    def test_wrong_ids_start_no_test(self):
        self.assertIsInstance(self.host.APPROVED[MODULE], self.host.Row)
        for case in ("alias", "alias_function", "alias_imported"):
            with self.subTest(case=case):
                self.wrong_ids(case)
        for case in ("function", "imported"):
            with self.subTest(case=case):
                self.launch(case)
                self.assertTrue(self.finish(0)["accepted"])
                log = self.log()
                marker = case + " setup marker"
                self.assertEqual(log.count(marker), 1)
                self.assertLess(log.index(marker), log.index("first test started "))
                self.assertLess(log.index("first test started "), log.index("entered"))

    def wrong_ids(self, case):
        self.launch(case)
        worker = self.finish(2, entered=False)
        self.assertNotIn("first test started ", self.log())
        self.assertNotIn("entered", self.log())
        self.assertNotIn("setup marker", self.log())
        self.assertEqual(worker["reason"], "wrong test IDs")
        record = read(self.evidence() / "tests.json")
        self.assertEqual(record["aborted"], "wrong test IDs")
        self.assertEqual(record["loaded"], ["subject.Other.test_hidden", "fixture_0.Example.test_fixture"])
        self.assertEqual(record["outcomes"], [])
        self.assertNotIn("start_ns", record)
        self.assertNotIn("end_ns", record)

    def launch(self, *cases, cap=180):
        from relay_engine.tests.wait_support import wait_until

        self.wait_for = wait_until
        self.home = self.home / cases[0]
        self.home.mkdir()
        self.repo = self.home / "repository"
        self.repo.mkdir()
        self.dest = self.home / "adt-isolated/sample"
        git(self.repo, "init", "-q")
        folder = self.repo / "tools/kit_tests"
        folder.mkdir(parents=True)
        extra = """
import unittest

class Other(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        mark("setup marker")

    def test_hidden(self):
        mark("entered")
"""
        hidden = any(case.startswith("alias") for case in cases)
        (folder / "subject.py").write_text(SUBJECT + (extra if hidden else ""))
        modules = []
        for i, case in enumerate(cases):
            module = f"fixture_{i}"
            modules.append(module)
            source = FIXTURE.replace("CASE_NAME", repr(case))
            if case.endswith("function"):
                source += "\ndef setUpModule():\n    mark('function setup marker')\n"
            elif case.endswith("imported"):
                source += "\nimport subject as helper\nsetUpModule = helper.prepare\n"
            if case.startswith("alias"):
                source += "\nfrom subject import Other as Alias\n"
            (folder / (module + ".py")).write_text(source)
        commit(self.repo)
        self.proc = subprocess.Popen(
            [sys.executable, "-B", "-c",
             "import test_isolated as t\nraise SystemExit(t.control_command())",
             str(self.home), str(cap), *modules])
        self.addCleanup(self.join)

    def join(self):
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)
            self.proc.wait(timeout=300)

    def evidence(self, slot=1):
        return self.dest / str(slot) / "evidence"

    def log(self, slot=1):
        path = self.evidence(slot) / "output.log"
        return path.read_text() if path.exists() else ""

    def until(self, word, slot=1):
        self.wait_for(lambda: word in self.log(slot) or self.proc.poll() is not None,
                      describe=lambda: self.log(slot), ceiling=180)
        self.assertIn(word, self.log(slot))

    def send(self, text, slot=1):
        with (self.evidence(slot) / "output.log").open("a") as stream:
            print(text, file=stream)

    def finish(self, code, *, entered=True):
        actual = self.proc.wait(timeout=360)
        plan = read(self.dest / "plan.json")
        report = read(self.dest / "isolated.json")
        print("container control", plan["run"], plan["index"], plan["image"], report,
              flush=True)
        for worker in report["workers"]:
            slot = worker["slot"]
            log = self.log(slot)
            print("container output", slot, len(log), flush=True)
            print(log, end="", flush=True)
        docker = self.rc._docker_binary(os.environ)
        result = subprocess.run([docker, "ps", "-aq", "--filter", "label=adt.run=" + plan["run"]],
                                env=dict(os.environ, DOCKER_HOST=plan["endpoint"]),
                                check=True, capture_output=True, timeout=60)
        self.assertEqual(result.stdout.strip(), b"")
        self.assertFalse((self.dest / "source").exists())
        self.assertFalse((self.dest / "guard").exists())
        if actual == 1 and code == 0:
            tests = read(self.evidence() / "tests.json")
            print("unexpected failure", tests["outcomes"], report["workers"][0], flush=True)
        self.assertEqual(actual, code, report)
        self.assertEqual(report["exit"], code)
        if entered:
            self.assertIn("entered", self.log())
        self.report = report
        return report["workers"][0]

    def live_orphan(self):
        runner = read(self.evidence() / "runner.json")
        pid = int(self.log().split("orphan pid ")[1].split()[0])
        matches = [p for p in runner["first"] if p["pid"] == pid]
        print("first look", pid, matches, runner, self.log(), flush=True)
        self.assertEqual(len(matches), 1)
        self.assertNotIn(matches[0]["state"], ("Z", "X"))
        self.assertTrue(matches[0]["name"].startswith("python"))
        return runner

    def check_orphan(self, outcome):
        runner = self.live_orphan()
        self.assertTrue(runner["drained"])
        tests = read(self.evidence() / "tests.json")
        self.assertEqual([s for _, s in tests["outcomes"]], [outcome])
        return runner

    def test_passing_module_during_an_outside_change(self):
        projects = self.outside / "projects"
        projects.mkdir(parents=True)
        self.launch("gate")
        self.until("entered")
        with mock.patch.object(self.rc, "_seal_path", return_value=self.outside):
            before = self.rc.seal_record()
            (projects / "outside-change").mkdir()
            after = self.rc.seal_record()
        self.assertFalse(self.rc.seal_records_equal(before, after))
        self.send("outside changed\ncontinue test")
        self.assertTrue(self.finish(0)["accepted"])
        log = self.log()
        print(log)
        self.assertLess(log.index("entered"), log.index("outside changed"))
        self.assertLess(log.index("outside changed"), log.index("released"))

    def test_private_seal_changes_are_refused(self):
        for case in ("add", "time"):
            self.launch(case)
            self.assertEqual(self.finish(2)["reason"], "seal difference")
            self.assertTrue(read(self.evidence() / "guard/result.json")["seal_difference"])

    def test_seal_change_by_a_child_is_refused(self):
        self.launch("child")
        self.assertEqual(self.finish(2)["reason"], "seal difference")
        self.assertTrue(read(self.evidence() / "guard/result.json")["seal_difference"])
        self.assertEqual(read(self.evidence() / "runner.json")["test_exit"], 0)
        log = self.log()
        pid = int(log.split("changed by child ")[1].split()[0])
        self.assertLess(log.index("changed by child "), log.index(f"collected child {pid} "))
        self.assertLess(log.index(f"collected child {pid} "), log.index("drain started"))

    def test_failure_keeps_the_other_worker(self):
        self.launch("bad", "gate")
        self.until("entered", 2)
        self.wait_for(lambda: (self.evidence() / "guard/result.json").exists(),
                      describe=lambda: self.log(), ceiling=180)
        self.send("continue test", 2)
        self.assertEqual(self.finish(1)["reason"], "test failure")
        self.assertTrue(self.report["workers"][1]["accepted"])
        self.assertIn("released", self.log(2))

    def test_ended_orphans_are_gone_during_the_test(self):
        self.launch("two", cap=240)
        self.until("both ready")
        before = self.log()
        self.assertNotIn("first go", before)
        self.assertNotIn("drain started", before)
        self.send("first go")
        self.assertTrue(self.finish(0)["accepted"])
        runner = read(self.evidence() / "runner.json")
        self.assertTrue(runner["adopted"] and runner["drained"])
        rows = [line.split() for line in before.splitlines() if line.startswith("adopted pid ")]
        self.assertEqual(len(rows), 2)
        self.assertEqual({int(row[4]) for row in rows}, {runner["pid"]})
        pids = {int(row[2]) for row in rows}
        self.assertEqual(len(pids), 2)
        self.assertTrue(pids.isdisjoint(p["pid"] for p in runner["first"]))
        log = self.log()
        start = "first test started fixture_0.Example.test_fixture"
        self.assertIn(start + "\n", before)
        self.assertEqual(log.count("first test started "), 1)
        marks = (start, "entered", "both ready", "first go", "orphans gone", "drain started")
        for word in marks:
            self.assertEqual(log.count(word), 1)
        positions = [log.index(word) for word in marks]
        self.assertEqual(positions, sorted(positions))

    def test_orphan_that_ends_in_time(self):
        self.launch("brief")
        self.until("drain started")

        def ready_lines(log):
            return [line for line in log.splitlines(keepends=True)
                    if line.startswith("brief ready ") and line.endswith("\n")]

        self.wait_for(lambda: bool(ready_lines(self.log())) or self.proc.poll() is not None,
                      describe=lambda: self.log(), ceiling=180)
        before = self.log()
        self.assertIsNone(self.proc.poll())
        lines = ready_lines(before)
        self.assertEqual(len(lines), 1)
        self.assertNotIn("orphan ended", before)
        self.assertNotIn("first go", before)
        self.assertLess(before.index("drain started "), before.index("brief ready "))
        pid, parent, ready = map(int, lines[0].split()[2:])
        self.assertEqual(pid, int(before.split("orphan pid ")[1].split()[0]))
        self.send("first go")
        self.assertTrue(self.finish(0)["accepted"])
        runner = self.check_orphan("pass")
        self.assertEqual(runner["test_exit"], 0)
        self.assertTrue(runner["adopted"])
        self.assertEqual(runner["reason"], "ok")
        self.assertEqual(parent, runner["pid"])
        children = [p["pid"] for p in runner["first"] if p["parent"] == runner["pid"]]
        self.assertEqual(children, [pid])

        log = self.log()
        marks = ("orphan pid ", "drain started ", "brief ready ", "first go", "orphan ended ")
        for mark in marks:
            self.assertEqual(log.count(mark), 1)
        positions = [log.index(mark) for mark in marks]
        self.assertEqual(positions, sorted(positions))
        drain = int(log.split("drain started ")[1].split()[0])
        ended = int(log.split("orphan ended ")[1].split()[0])
        self.assertLessEqual(runner["first_ns"], drain)
        self.assertLessEqual(drain, ready)
        self.assertLessEqual(ready, ended)
        self.assertLess(ended, runner["end_ns"])

    def test_orphan_at_the_limit(self):
        self.launch("stays")
        self.proc.wait(timeout=360)
        self.live_orphan()
        self.assertEqual(self.finish(2)["reason"], "orphan at the limit")
        self.check_orphan("pass")

    def test_orphan_that_starts_a_child(self):
        self.launch("chain")
        self.until("first ended")
        self.until("second ready")
        self.send("second go")
        self.assertTrue(self.finish(0)["accepted"])
        runner = self.check_orphan("pass")
        self.assertIn("second ended", self.log())
        self.assertLess(int(self.log().split("second ended ")[1].split()[0]), runner["end_ns"])

    def test_failure_with_an_orphan(self):
        self.launch("both")
        self.assertEqual(self.finish(1)["reason"], "test failure")
        self.check_orphan("fail")
        self.assertIn("orphan ended", self.log())

    def test_late_seal_change(self):
        self.launch("late")
        self.proc.wait(timeout=360)
        self.live_orphan()
        self.assertEqual(self.finish(2)["reason"], "seal difference")
        runner = self.check_orphan("pass")
        log = self.log()
        times = [runner["first_ns"]] + [int(log.split(mark + " ")[1].split()[0])
                                       for mark in ("drain started", "changed", "orphan ended")]
        self.assertEqual(times, sorted(times))
        self.assertGreater(runner["end_ns"], times[-1])
        self.assertTrue(read(self.evidence() / "guard/result.json")["seal_difference"])

    def test_limits(self):
        for case, reason in (("limit", "test limit"), ("freeze", "runner does not answer")):
            self.launch(case, cap=5)
            self.assertEqual(self.finish(2)["reason"], reason)

    def test_interrupt(self):
        self.launch("block", "block", "block")
        self.until("entered")
        self.until("entered", 2)
        self.proc.send_signal(signal.SIGINT)
        self.finish(2)
        self.assertIn("interrupt", self.report["error"])
        self.assertFalse((self.dest / "3/create.json").exists())
        self.assertEqual(self.log(3), "")
