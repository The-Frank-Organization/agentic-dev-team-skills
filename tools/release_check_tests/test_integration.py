"""Two-host integration tests."""

import contextlib
import copy
import hashlib
import io
import json
import os
import platform
import re
import select
import shlex
import subprocess
import sys
import tempfile
import unittest
import uuid
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_TOOLS = str(Path(__file__).resolve().parents[1])
if _TOOLS not in sys.path:
    sys.path.insert(0,_TOOLS)
from relay_engine.tests.wait_support import wait_until
import release_check_integration as subject
import release_check_isolated as isolated
import unittest_timing

ROOT = Path(__file__).resolve().parents[2]
FILE = "tools/host_coverage.json"
SERVICE = "relay_engine.tests.test_api_service"
PLAIN = SERVICE + ".ApiServiceTests.test_act_context_names_alpha_notice_post"
SOURCE = "tools/relay_engine/tests/test_api_service.py"
NATIVE = SERVICE + ".ApiServiceTests.test_clean_sigterm_exits_promptly"
LOST = "child status lost"
ERROR_LINE = b"release-check guarded: child status lost\n"
EXPECTED = {
    11: ("linux", {8}),
    12: ("linux", {8}),
    13: ("linux", {8, 10}),
    14: ("mac", {8}),
    15: ("linux", {3}),
    16: ("linux", {3, 10, 13}),
}


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _encode(data):
    return (json.dumps(data, separators=(",", ":"), allow_nan=False) + "\n").encode()


def row_bytes(change=None):
    original = (ROOT/FILE).read_bytes()
    if change is None:
        return original
    doc = json.loads(original)
    row = doc["rows"][SERVICE]
    if change == "unknown":
        row["unknown"] = 1
    elif change == "missing":
        del row["names"]["sha256"]
    elif change == "twice":
        row["full_on_mac"].append(row["full_on_mac"][0])
    elif change == "key":
        # Keep the two equal members. A dict would erase the fault before decoding.
        # Isolate the service row so another module can have the same count.
        text = json.dumps({"version": doc["version"], "rows": {SERVICE: row}})
        member = '"count": ' + str(row["names"]["count"])
        return text.replace(member, member + ", " + member, 1).encode()
    elif change in ("mac-missing", "mac-order"):
        items = list(row["mac"].items())
        if change == "mac-missing":
            items[0] = (items[0][0]+"_absent", items[0][1])
        else:
            items[0], items[1] = items[1], items[0]
        row["mac"] = dict(items)
    elif change == "support":
        row["mac_support"][PLAIN] = "Deliberate overlap."
    elif change == "unapproved":
        doc["rows"]["relay_engine.tests.test_unapproved"] = doc["rows"].pop(SERVICE)
    else:
        raise AssertionError(change)
    return json.dumps(doc, sort_keys=False).encode()


def service_count():
    return json.loads(row_bytes())["rows"][SERVICE]["names"]["count"]


def original_ids():
    return isolated.expected_ids(SERVICE, isolated.APPROVED[SERVICE], ROOT)


class Row(unittest.TestCase):
    def test_names_match_source(self):
        row = subject.load_row(row_bytes(), SERVICE)
        ids = original_ids()
        self.assertEqual(len(ids), row["names"]["count"])
        self.assertEqual(len(ids),len(set(ids)))
        self.assertEqual(row["names"], dict(count=len(ids), sha256=hashlib.sha256(
            ("\n".join(ids)+"\n").encode()).hexdigest()))
        self.assertIn(PLAIN, ids)
        self.assertNotIn(PLAIN, row["mac"])

    def test_stdout_records_name_real_tests(self):
        row = subject.load_row(row_bytes(), SERVICE)
        linux = row["linux"]
        positions = {name: i for i, name in enumerate(original_ids())}
        records = [entry["test"] for entry in linux["stdout"]]
        self.assertEqual(len(records), 13)
        # The nested_failure keys are the outer tests. The values are nested IDs.
        for field, names in (("stdout", records), ("lines", linux["lines"]),
                             ("nested_failure", linux["nested_failure"])):
            for name in names:
                with self.subTest(field=field, name=name):
                    self.assertIn(name, positions)
        order = [positions[name] for name in records]
        self.assertEqual(order, sorted(order))
        self.assertLess(len(set(records)), len(records))
        for field in ("mac_lines", "records"):
            for name in row[field]:
                with self.subTest(field=field, name=name):
                    self.assertIn(name, row["mac"])
        for forms in (linux["lines"], row["mac_lines"]):
            for name, pattern in forms.items():
                with self.subTest(name=name, pattern=pattern):
                    re.compile(pattern)

    def test_mac_names_in_loader_order(self):
        row = subject.load_row(row_bytes(), SERVICE)
        self.assertEqual([name for name in original_ids() if name in row["mac"]], list(row["mac"]))
        self.assertEqual((len(row["mac"]), len(row["mac_support"])), (12,10))
        self.assertFalse(set(row["mac_support"]).intersection(original_ids()))
        descriptions = subject._descriptions(ROOT, SERVICE, isolated.APPROVED[SERVICE],
                                             original_ids(), row["mac_support"])
        self.assertLessEqual(set(descriptions), set(original_ids()) | set(row["mac_support"]))

    def test_triggers_exist(self):
        paths = subject.load_row(row_bytes(), SERVICE)["full_on_mac"]
        self.assertEqual(len(paths), 20)
        self.assertEqual(len(set(paths)), 20)
        for path in paths:
            self.assertTrue((ROOT/path).is_file() and not (ROOT/path).is_symlink(), path)

    def test_macos_files_are_listed(self):
        root = ROOT/"tools/relay_engine"
        words = ("darwin", "macos", "osascript", "tmutil", "sys.platform", "platform.system")
        exceptions = {"api_writer.py", "lifecycle_lock.py", "operator_check_install.py",
                      "operator_queue/notifier.py"}
        hits = set()
        for path in sorted(root.rglob("*.py")):
            rel = path.relative_to(root)
            if "tests" in rel.parts[:-1]:
                continue
            source = path.read_text(encoding="utf-8").casefold()
            if any(word in source for word in words):
                hits.add(rel.as_posix())
        triggers = set(subject.load_row(row_bytes(), SERVICE)["full_on_mac"])
        self.assertFalse(exceptions - hits, "A listed exception no longer contains a platform term.")
        self.assertEqual({"tools/relay_engine/"+name for name in hits - exceptions} - triggers, set())

    def test_missing_doubled_or_moved_name_is_refused(self):
        for change in ("mac-missing", "duplicate", "mac-order"):
            with self.subTest(change=change):
                if change == "duplicate":
                    # Duplicate a key inside mac, not a legitimate repeated event name.
                    row = json.loads(row_bytes())["rows"][SERVICE]
                    key, value = next(iter(row["mac"].items()))
                    member = json.dumps(key) + ": " + json.dumps(value)
                    text = json.dumps(dict(version=1, rows={SERVICE: row}))
                    self.assertEqual(text.count(member), 1)
                    raw = text.replace(member, member + ", " + member, 1).encode()
                else:
                    raw = row_bytes(change)
                reasons = {}
                subject._coverage(ROOT, SERVICE, raw, reasons)
                self.assertEqual(sorted(reasons), [2] if change == "duplicate" else [4])

    def test_unknown_field_is_refused(self):
        for fault in ("unknown", "missing", "twice"):
            with self.subTest(fault=fault), self.assertRaisesRegex(ValueError, "^invalid coverage row$"):
                subject.load_row(row_bytes(fault), SERVICE)

    def test_repeated_key_is_refused(self):
        with self.assertRaisesRegex(ValueError, "^repeated key: count$"):
            subject.load_row(row_bytes("key"), SERVICE)

    def test_descriptions(self):
        name = "sample.Child.test_method"
        for doc, expected in (("",{}), ("  ",{}), ("   one  \n two", {name:"one"})):
            data = ("class Child:\n    def test_method(self):\n        " + repr(doc) + "\n").encode()
            self.assertEqual(subject.descriptions(data,[name]), expected)
        with self.assertRaises(ValueError) as caught:
            subject.descriptions(b"class Base:\n def test_method(self): pass\nclass Child(Base): pass\n",[name])
        self.assertEqual(caught.exception.args, (name,))


def _source(ids, fault=None):
    classes = {}
    for name in ids:
        _, owner, method = name.rsplit(".",2)
        if name == PLAIN:
            if fault == "removed":
                continue
            if fault == "renamed":
                method += "_renamed"
            if fault == "moved":
                owner = "MovedTests"
        classes.setdefault(owner, []).append((name, method))
    lines = ["import unittest"]
    for owner, methods in classes.items():
        if fault == "inherited" and owner == ids[0].rsplit(".",2)[1]:
            lines += ["class Parent(unittest.TestCase):", f"    def {methods[0][1]}(self): pass",
                      f"class {owner}(Parent):", "    pass"]
            methods = methods[1:]
        else:
            lines.append(f"class {owner}(unittest.TestCase):")
        for name, method in methods:
            if name == PLAIN and fault == "decorator":
                lines.append("    @staticmethod")
            lines.append(f"    def {method}(self):")
            if name == PLAIN and fault in ("description","separator"):
                lines.append("        "+repr("  first line \n second" if fault=="description" else "x\u2028y"))
            lines.append("        return 1" if name == PLAIN and fault == "body" else "        pass")
    if fault == "alias":
        lines.append("Alias = ApiServiceTests")
    if fault == "load_tests":
        lines.append("def load_tests(loader, tests, pattern): return tests")
    if fault == "syntax":
        lines.append("def broken(")
    return ("\n".join(lines)+"\n").encode()


def _fixture_git(repo, *args):
    env = {k:v for k,v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    return subprocess.run(["git", "--no-optional-locks", "-C", str(repo), "-c", "maintenance.auto=false",
                           "-c", "user.name=sample", "-c", "user.email=sample@example.invalid", *args],
                          env=env, check=True, capture_output=True, timeout=60).stdout.decode().strip()


def _put(root, name, data):
    path = root/name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _fixture(repo, fault, row_change):
    repo.mkdir()
    _fixture_git(repo, "init","-q")
    row = json.loads(row_bytes())["rows"][SERVICE]
    for path in row["full_on_mac"]:
        _put(repo, path, b"# same in both commits\n")
    ids = original_ids()
    _put(repo, SOURCE, _source(ids, None if fault in ("body", "inherited") else fault))
    groups = {}
    for name in row["mac_support"]:
        groups.setdefault(name.rsplit(".",2)[0],[]).append(name)
    for i,(module, support) in enumerate(groups.items()):
        _put(repo, "tools/"+module.replace(".","/")+".py",
             _source(support, "inherited" if not i and fault == "inherited" else None))
    _put(repo, FILE, row_bytes(row_change))
    other = next(path for path in row["full_on_mac"] if path != SOURCE)
    if fault == "missing-both":
        (repo/other).unlink()
    _put(repo, "marker", b"reference\n")
    _fixture_git(repo, "add",".")
    _fixture_git(repo, "commit","-qm","reference")
    _fixture_git(repo,"commit","--allow-empty","-qm","same trigger paths")
    reference = _fixture_git(repo, "rev-parse","HEAD")
    _put(repo,"marker",b"candidate\n")
    if fault == "same-tree":
        _put(repo,"marker",b"reference\n")
    elif fault == "mode":
        (repo/other).chmod(0o755)
    elif fault == "remove-trigger":
        (repo/other).unlink()
    elif fault == "rename-trigger":
        (repo/other).rename(repo/"renamed-trigger")
    elif fault == "other":
        _put(repo,other,b"# changed\n")
    if fault == "body":
        _put(repo,SOURCE,_source(ids, "body"))
    if fault == "delete":
        (repo/SOURCE).unlink()
    _fixture_git(repo,"add","-A")
    if fault == "mode":
        _fixture_git(repo,"update-index","--chmod=+x","--",other)
    _fixture_git(repo,"commit","--allow-empty","-qm","candidate")
    if fault == "tracked":
        _put(repo,"marker",b"unsaved candidate\n")
    elif fault == "unborn":
        _fixture_git(repo,"symbolic-ref","HEAD","refs/heads/unborn")
    elif fault == "candidate":
        reference = _fixture_git(repo,"rev-parse","HEAD")
    elif fault == "nonancestor":
        tree = _fixture_git(repo,"rev-parse",reference+"^{tree}")
        reference = _fixture_git(repo,"commit-tree",tree,"-m","independent root")
    elif fault == "unknown-id":
        reference = "f"*len(reference)
    elif fault == "short-id":
        reference = reference[:8]
    elif fault == "tag-id":
        _fixture_git(repo,"tag","-a","-m","tag","sample",reference)
        reference = _fixture_git(repo,"rev-parse","refs/tags/sample")
    elif fault == "dirty":
        _put(repo,"untracked",b"extra\n")
    return reference


class Plan(unittest.TestCase):
    def compare(self, numbers, *, module=SERVICE, fault=None, row_change=None, known=None):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            repo, out = base/"candidate", base/"result"
            reference = _fixture(repo, fault, row_change)
            if row_change == "unapproved":
                self.assertNotIn(module,isolated.APPROVED)
            linux = Path("relative") if fault == "relative-linux" else base/"linux"
            hard = 2047 if fault == "limit" else 2048
            if fault == "out-inside":
                out = repo/"fresh"
            if fault == "out-exists":
                out.mkdir()
                _put(out, "marker", b"preserved\n")
                original = (out.stat().st_ino, out.stat().st_mtime_ns)
            args = (repo, reference, module, linux, out)
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.object(subject.resource, "getrlimit", return_value=(1024,hard)), \
                 patch.object(subject, "_write_plan", return_value="mock-digest") as writer, \
                 contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                if numbers:
                    def unexpected_write(*args, **kwargs):
                        self.fail(f"unexpected plan write, expected refusals {numbers}")
                    writer.side_effect = unexpected_write
                    code = subject._plan_action(*args)
                else:
                    print(subject.plan(*args))
                    code = 0
            if numbers:
                self.assertEqual(code,1)
                self.assertEqual(stdout.getvalue(), "")
                lines = stderr.getvalue().splitlines(keepends=True)
                self.assertEqual([int(line.partition(":")[0]) for line in lines], numbers)
                for line in lines:
                    self.assertRegex(line, r"^[1-8]: [^\n]+\n\Z")
                if 2 in numbers:
                    expected = "invalid coverage row" if row_change else "module has no coverage row"
                    self.assertEqual(lines[numbers.index(2)], f"2: {expected}\n")
                writer.assert_not_called()
                if fault == "out-exists":
                    self.assertEqual(original,(out.stat().st_ino,out.stat().st_mtime_ns))
                    self.assertEqual(list(out.iterdir()),[out/"marker"])
                    self.assertEqual((out/"marker").read_bytes(), b"preserved\n")
                else:
                    self.assertFalse(os.path.lexists(out))
            else:
                self.assertEqual((code,stderr.getvalue(),stdout.getvalue()),(0,"","mock-digest\n"))
                writer.assert_called_once()
                self.assertEqual(writer.call_args.args[6],original_ids())
            if known is not None:
                reasons, _, _, ids, _ = subject._common(repo, reference, module)
                self.assertEqual(sorted(reasons),numbers)
                if known is False:
                    self.assertIsNone(ids)
                else:
                    self.assertEqual(len(ids),known)

    def test_plan_refusals(self):
        self.compare([])
        # 1. Select an approved module without a coverage row on this tree.
        uncovered = sorted(isolated.APPROVED.keys() - json.loads(row_bytes())["rows"].keys())
        self.assertTrue(uncovered, "Every APPROVED module has a row. Define a new case 1 fixture.")
        missing = uncovered[0]
        self.compare([2], module=missing)
        for fault in ("unknown","missing","key","twice"):                  # 2
            with self.subTest(row=fault):
                self.compare([2], row_change=fault)
        self.compare([3], module="relay_engine.tests.test_unapproved",      # 3
                     row_change="unapproved",known=False)
        for fault in ("removed","renamed","moved"):                        # 4-6
            with self.subTest(source=fault):
                self.compare([3],fault=fault,known=service_count() - int(fault=="removed"))
        for fault in ("load_tests","decorator","alias","syntax"):          # 7
            with self.subTest(unknown=fault):
                self.compare([3],fault=fault,known=False)
        for fault in ("mac-missing","mac-order","support"):               # 8-9
            with self.subTest(selection=fault):
                self.compare([4],row_change=fault)
        for fault in ("other","body"):                                    # 10a and 10b
            with self.subTest(trigger=fault):
                self.compare([6],fault=fault,known=service_count())
        for fault in ("tracked", "unborn"):
            with self.subTest(candidate=fault):
                self.compare([1],fault=fault)
        for fault in ("mode", "remove-trigger", "rename-trigger", "missing-both"):
            with self.subTest(other_trigger=fault):
                self.compare([6],fault=fault)
        self.compare([1,2],module=missing,fault="dirty")
        self.compare([3,6],fault="delete",known=False)

    def test_reference_refusals(self):
        for fault in ("candidate", "same-tree", "nonancestor", "unknown-id", "short-id", "tag-id"):
            with self.subTest(reference=fault):
                self.compare([5],fault=fault)

    def test_creation_conditions(self):
        for fault in ("out-exists", "out-inside", "relative-linux"):
            with self.subTest(output=fault):
                self.compare([7],fault=fault)
        self.compare([8],fault="limit")
        self.compare([])  # The 2048 boundary is sufficient.

    def test_plan_leaves_the_index(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            repo = base/"candidate"
            reference = _fixture(repo,None,None)
            index = repo/".git/index"
            tracked = repo/"marker"
            before = index.read_bytes(), index.stat().st_mtime_ns
            stamp = tracked.stat()
            contents = tracked.read_bytes()
            os.utime(tracked, ns=(stamp.st_atime_ns, stamp.st_mtime_ns - 10_000_000_000))
            self.assertNotEqual(tracked.stat().st_mtime_ns, stamp.st_mtime_ns)
            self.assertEqual(tracked.read_bytes(), contents)
            with patch.object(subject.resource, "getrlimit", return_value=(1024,2048)), \
                 patch.object(subject, "_write_plan", return_value="mock-digest") as writer, \
                 patch.object(subject.subprocess, "run", wraps=subprocess.run) as calls:
                digest = subject.plan(repo,reference,SERVICE,base/"linux",base/"result")
            self.assertEqual(digest,"mock-digest")
            writer.assert_called_once()
            commands = [call.args[0] for call in calls.call_args_list]
            self.assertTrue(any("status" in argv for argv in commands))
            for argv in commands:
                self.assertEqual(argv[:2],["git","--no-optional-locks"])
            self.assertEqual((index.read_bytes(),index.stat().st_mtime_ns),before)

    def test_plan_descriptions(self):
        self.compare([],fault="description")
        self.compare([3],fault="separator",known=service_count())
        self.compare([3],fault="inherited",known=service_count())

    def test_other_program_error_is_not_a_refusal(self):
        with patch.object(isolated, "expected_ids", side_effect=RuntimeError("control")):
            with self.assertRaisesRegex(RuntimeError, "^control$"):
                subject._coverage(ROOT,SERVICE,row_bytes(),{})
        stderr = io.StringIO()
        with patch.object(subject, "_plan_action", side_effect=RuntimeError("private message")), contextlib.redirect_stderr(stderr):
            code = subject.main(["plan", "--module", SERVICE, "--reference", "private reference",
                                 "--linux-out", "/example", "--out", "/private/output"])
        self.assertEqual(code, 2)
        self.assertEqual(stderr.getvalue(), "integration action failed RuntimeError\n")


    @contextlib.contextmanager
    def written(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            repo,out,linux = root/"candidate",root/"Mac 'out",root/"Linux 'out"
            ref = _fixture(repo,None,None)
            stdout = io.StringIO()
            with patch.object(subject.resource,"getrlimit",return_value=(256,2048)), \
                 contextlib.redirect_stdout(stdout):
                self.assertEqual(subject._plan_action(repo,ref,SERVICE,linux,out),0)
            digest,reference,*commands = stdout.getvalue().splitlines()
            self.assertEqual(reference,ref)
            self.assertEqual(len(commands),3)
            raw = (out/"plan.json").read_bytes()
            self.assertEqual(digest,hashlib.sha256(raw).hexdigest())
            yield repo,out,linux,ref,json.loads(raw),digest,commands

    def test_plan_file_and_digest(self):
        with self.written() as (repo,out,linux,ref,spec,digest,commands):
            row = json.loads(row_bytes())["rows"][SERVICE]
            self.assertEqual(spec,dict(commit=_fixture_git(repo,"rev-parse","HEAD"),
                tree=_fixture_git(repo,"rev-parse","HEAD^{tree}"),module=SERVICE,
                reference=ref,out=str(out),linux_out=str(linux),row=hashlib.sha256(row_bytes()).hexdigest(),
                names=dict(linux=original_ids(),mac=list(row["mac"]),support=list(row["mac_support"])),
                host=platform.node(),interpreter=sys.executable,PATH=os.environ["PATH"],
                LANG=os.getenv("LANG"),LC_ALL=os.getenv("LC_ALL")))
            self.assertEqual(commands,subject.derive_commands(spec,digest))

    def test_commands_are_exact(self):
        with self.written() as (_,out,linux,ref,spec,digest,commands):
            for part,folder,line in zip(("linux","mac","support"),(linux,out/"mac",out/"support"),commands):
                python = "/usr/bin/python3" if part=="linux" else sys.executable
                env = dict(json.loads(row_bytes())["rows"][SERVICE]["env"])
                if part=="linux":
                    env.update(PATH="/usr/bin:/bin",LANG="C.UTF-8",LC_ALL="C.UTF-8")
                else:
                    env.update({k:os.environ[k] for k in ("PATH","LANG","LC_ALL") if k in os.environ})
                env["PYTHONNOUSERSITE"]="1"
                prefix = shlex.quote(python)+" -s -B tools/"
                q = lambda path: shlex.quote(str(path))
                child = ("/usr/bin/env -i "+shlex.join([f"{k}={v}" for k,v in env.items()])+" "
                         +prefix+"release_check_integration.py record --plan "+digest+" --row "+spec["row"]
                         +" --commit "+spec["commit"]+" --module "+SERVICE)
                tail = f" --part {part} --out {q(folder)}"
                limit = "" if part=="linux" else "ulimit -S -n 256 && "
                self.assertEqual(line,
                    f"(umask 022 && mkdir -m 700 {q(folder)} && {{ if {limit}{prefix}release-check.py "
                    f"guarded --out {q(folder/'guard')} -- {child}{tail} </dev/null >{q(folder/'stdout')} "
                    f"2>{q(folder/'stderr')}; then code=0; else code=$?; fi; lost=0; "
                    f"printf '%s\\n' \"$code\" >{q(folder/'exit')} || lost=1; "
                    f"{prefix}release_check_integration.py close --plan {digest}{tail} && exit \"$lost\"; }})")

    def test_arguments_are_quoted(self):
        with self.written() as (_,out,linux,ref,spec,digest,commands):
            for folder,line in zip((linux,out/"mac",out/"support"),commands):
                tokens = shlex.split(line)
                self.assertEqual(tokens[tokens.index("700")+1],str(folder))
                self.assertEqual(tokens[tokens.index("guarded")+2],str(folder/"guard"))
                self.assertIn("2>"+str(folder/"stderr")+";",tokens)


def _state(tree):
    return {p.relative_to(tree): (p.lstat().st_mode,p.lstat().st_mtime_ns,p.lstat().st_ino,
                p.read_bytes() if p.is_file() else None) for p in [tree,*tree.rglob("*")]}


class Run(unittest.TestCase):
    shells = ("/bin/zsh" if sys.platform=="darwin" else "/bin/sh","/bin/bash")
    parts = ("mac","support") if sys.platform=="darwin" else ("linux","mac")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base/"checkout"
        self.repo.mkdir()
        _fixture_git(self.repo,"init","-q")
        self.seal = self.base/"private-seal"
        self.seal.mkdir(mode=0o700)
        self.unique = uuid.uuid4().hex
        (self.seal/self.unique).touch(mode=0o600)
        for name in ("release_check_integration.py","adapter_parts.py","unittest_timing.py"):
            _put(self.repo,"tools/"+name,(ROOT/"tools"/name).read_bytes())
        wrapper = f"""import sys,runpy
from pathlib import Path
sys.path.insert(0,{str(ROOT/"tools")!r})
from relay_engine import approval_seal
approval_seal.production_root = lambda: Path({str(self.seal)!r})
runner = runpy.run_path({str(ROOT/"tools/release-check.py")!r})
_listing = runner["_listing"]
if __name__ == "__main__":
    raise SystemExit(runner["main"](sys.argv[1:]))
"""
        _put(self.repo,"tools/release-check.py",wrapper.encode())
        self.row = json.loads(row_bytes())["rows"][SERVICE]
        self.row["mac"] = {"sample.Case.test_example":"sample"}
        self.row["mac_support"] = {"sample.Other.test_helper":"support"}
        self.setrow()
        self.sample()
        _fixture_git(self.repo,"add",".")
        _fixture_git(self.repo,"commit","-qm","sample")

    def setrow(self):
        self.raw = json.dumps(dict(version=1,rows=dict(sample=self.row))).encode()
        _put(self.repo,FILE,self.raw)

    def sample(self,body="pass"):
        prefix = """import os,sys,subprocess,tempfile,unittest
from pathlib import Path
out = Path(os.environ["RELAY_ENGINE_RESULTS_ROOT"]).parent
(out/"imported").write_text(str([Path.home().stat().st_mode & 511,
    Path(tempfile.gettempdir()).stat().st_mode & 511, (out/"start.json").exists()]))
class Case(unittest.TestCase):
    def test_example(self):
        """
        _put(self.repo,"tools/sample.py",(prefix+body.replace("\n","\n        ")+"""
class Other(unittest.TestCase):
    def test_helper(self):
        Case.test_example(self)
""").encode())

    def prepare(self,part="mac"):
        out = self.base/("private 'result "+uuid.uuid4().hex)
        out.mkdir()
        spec = dict(commit=_fixture_git(self.repo,"rev-parse","HEAD"),module="sample",
            row=hashlib.sha256(self.raw).hexdigest(),interpreter=sys.executable,env=self.row["env"],
            PATH=os.environ["PATH"],LANG=None,LC_ALL=None,out=str(out),linux_out=str(out/"linux"))
        line = subject.derive_commands(spec,"a"*64)[("linux","mac","support").index(part)]
        return out/part,line

    def shell(self,line,shell="/bin/bash",errexit=True):
        return subprocess.run([shell,"-ec" if errexit else "-c",line],cwd=self.repo,
            stdin=subprocess.DEVNULL,capture_output=True,timeout=120,
            env=dict(os.environ,OUTER_ONLY="never-save-my-value",PYTHONDONTWRITEBYTECODE="1"))

    def combinations(self):
        for part in self.parts:
            for shell in self.shells:
                for flag in (True,False):
                    yield part,shell,flag

    def test_complete_part(self):
        for part,shell,flag in self.combinations():
            with self.subTest(part=part,shell=shell,errexit=flag):
                folder,line = self.prepare(part)
                result = self.shell(line,shell,flag)
                self.assertEqual(result.returncode,0,result.stderr)
                self.assertEqual((folder/"exit").read_bytes(),b"0\n")
                self.assertEqual(json.loads((folder/"end.json").read_bytes())["exit"],0)
                self.assertEqual(json.loads((folder/"close.json").read_bytes())["findings"],[])
                self.assertEqual({str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file()},
                    {"start.json","end.json","close.json","timing.jsonl","timing.jsonl.top30.json",
                     "guard/result.json","guard/guarded-child.json","guard/seal-before.json",
                     "guard/seal-after.json","stdout","stderr","exit","imported"})
                before,after = [json.loads((folder/f"guard/seal-{s}.json").read_bytes()) for s in ("before","after")]
                self.assertEqual(before,after)
                entry = before["entries"][self.unique]
                self.assertEqual((entry["mode"],entry["size"]),(0o600,0))
                self.assertEqual(json.loads((folder/"timing.jsonl").read_bytes().splitlines()[0])["argv"],["unittest"])
                start = json.loads((folder/"start.json").read_bytes())
                guard = json.loads((folder/"guard/result.json").read_bytes())
                self.assertFalse(any(arg.startswith("ADT_RELEASE_STEP=") for arg in guard["argv"]))
                self.assertEqual(start["marker"],start["settings"]["ADT_RELEASE_STEP"])
                self.assertEqual((folder/"stdout").read_bytes(),b"")
                count = 2 if part=="linux" else 1
                self.assertIn(f"Ran {count} test", (folder/"stderr").read_text())
                self.assertTrue((folder/"stderr").read_bytes().endswith(b"\nOK\n"))
                self.assertEqual((folder/"imported").read_text(),"[448, 448, True]")

    def test_failure_keeps_exit_and_closes(self):
        self.sample("self.fail('expected failure')")
        for part,shell,flag in self.combinations():
            with self.subTest(part=part,shell=shell,errexit=flag):
                folder,line = self.prepare(part)
                self.assertNotEqual(self.shell(line,shell,flag).returncode,0)
                self.assertEqual((folder/"exit").read_bytes(),b"1\n")
                self.assertTrue(json.loads((folder/"close.json").read_bytes())["findings"])

    def test_second_start_changes_nothing(self):
        folder,line = self.prepare()
        self.assertEqual(self.shell(line).returncode,0)
        before = _state(folder)
        self.assertNotEqual(self.shell(line).returncode,0)
        self.assertEqual(_state(folder),before)

    def test_exit_file_not_written(self):
        self.sample("(out/'exit').mkdir()")
        for flag in (True,False):
            folder,line = self.prepare()
            self.assertNotEqual(self.shell(line,errexit=flag).returncode,0)
            self.assertTrue((folder/"exit").is_dir())
            self.assertIn("missing exit",json.loads((folder/"close.json").read_bytes())["findings"])

    def early_exit(self, fault):
        out = self.base/fault
        out.mkdir()
        script = """import builtins,json,os,sys,tempfile
from pathlib import Path
sys.path.insert(0,"tools")
import release_check_integration as program
fault,out = sys.argv[1],Path(sys.argv[2])
create,make,original = tempfile.mkdtemp,Path.mkdir,builtins.__import__
def remember(path):
    info = path.lstat()
    with (out/"created").open("a") as stream:
        print(json.dumps([str(path),info.st_dev,info.st_ino]),file=stream)
def start(**kwargs):
    global folder
    folder = Path(create(**kwargs))
    remember(folder)
    return str(folder)
def mkdir(path,*args,**kwargs):
    if path == folder/"tmp" and fault=="partial":
        raise PermissionError
    make(path,*args,**kwargs)
    if path.parent == folder:
        remember(path)
def interrupt(name,*args,**kwargs):
    if name=="adapter_parts":
        home = folder/"home"
        if fault=="content":
            (home/"left").write_bytes(b"keep")
            remember(home/"left")
        if fault=="identity":
            home.rename(folder/"saved")
            remember(folder/"saved")
            home.mkdir(mode=0o700)
        raise ImportError
    return original(name,*args,**kwargs)
tempfile.mkdtemp,Path.mkdir,builtins.__import__ = start,mkdir,interrupt
if fault=="return":
    tempfile.gettempdir = lambda: str(out)
sys.exit(program.main(sys.argv[3:]))
"""
        result = subprocess.run([sys.executable,"-B","-s","-c",script,fault,str(out),
            "record","--out",str(out),"--plan","a"*64,"--row",hashlib.sha256(self.raw).hexdigest(),
            "--commit","b"*40,"--module","sample","--part","mac"],cwd=self.repo,
            capture_output=True,stdin=subprocess.DEVNULL,timeout=60)
        created = {}
        for line in (out/"created").read_text().splitlines():
            name,dev,ino = json.loads(line)
            created[Path(name)] = (dev,ino)
        folder = next(iter(created))
        self.assertEqual(folder.parent,Path("/private/tmp" if sys.platform=="darwin" else "/tmp"))
        home = folder/"home"
        def same(path):
            info = path.lstat()
            self.assertFalse(path.is_symlink())
            self.assertEqual(info.st_uid,os.getuid())
            self.assertEqual((info.st_dev,info.st_ino),created[path])
        try:
            self.assertEqual(result.returncode,2,result.stderr)
            self.assertFalse(os.path.lexists(out/"start.json"))
            self.assertEqual((out/"results").is_dir(),fault!="partial")
            error = {"partial":b"integration action failed PermissionError\n",
                     "return":b"private temporary directory is inactive\n"}.get(
                         fault,b"integration action failed ImportError\n")
            if fault in ("identity","content"):
                same(folder)
                self.assertTrue(os.path.lexists(home))
                same(home)
                self.assertFalse(os.path.lexists(folder/"tmp"))
                if fault=="identity":
                    same(folder/"saved")
                else:
                    same(home/"left")
                    self.assertEqual((home/"left").read_bytes(),b"keep")
                error = f"private folder remains {folder}\n".encode()+error
            else:
                self.assertFalse(os.path.lexists(folder))
            self.assertEqual(result.stderr,error)
        finally:
            if os.path.lexists(folder):
                same(folder)
                for path in (folder/"tmp",home,folder/"saved"):
                    if os.path.lexists(path):
                        same(path)
                        if path==home and os.path.lexists(home/"left"):
                            same(home/"left")
                            (home/"left").unlink()
                        path.rmdir()
                folder.rmdir()

    def test_private_folder(self):
        for fault in ("partial","return","import","content","identity"):
            with self.subTest(fault=fault):
                self.early_exit(fault)
        with self.subTest(fault="transfer"):
            folder,line = self.prepare()
            self.assertEqual(self.shell(line).returncode,0)
            private = Path(json.loads((folder/"start.json").read_bytes())["private"])
            self.assertFalse(os.path.lexists(private))
            self.assertEqual(json.loads((folder/"end.json").read_bytes())["findings"],[])
            self.assertEqual((folder/"imported").read_text(),"[448, 448, True]")
        self.sample("Path.home().joinpath('left').touch()")
        folder,line = self.prepare()
        self.assertNotEqual(self.shell(line).returncode,0)
        self.assertEqual((folder/"imported").read_text(),"[448, 448, True]")
        private = Path(json.loads((folder/"start.json").read_bytes())["private"])
        self.assertIn(str(private),json.loads((folder/"end.json").read_bytes())["findings"])
        self.assertTrue((folder/"stderr").read_bytes().endswith(b"temporary directories remain\n"))
        self.assertIn("private folder",json.loads((folder/"close.json").read_bytes())["findings"])
        self.remove_owned(private)

    def remove_owned(self,private):
        self.assertEqual(private.parent,Path("/private/tmp" if sys.platform=="darwin" else "/tmp"))
        self.assertEqual(private.stat().st_uid,os.getuid())
        self.assertFalse(private.is_symlink())
        (private/"home/left").unlink(missing_ok=True)
        (private/"home").rmdir()
        (private/"tmp").rmdir()
        private.rmdir()

    def test_wrong_row_digest_stops_before_load(self):
        folder,line = self.prepare()
        _put(self.repo,FILE,self.raw+b"\n")
        self.assertNotEqual(self.shell(line).returncode,0)
        self.assertFalse((folder/"imported").exists())
        self.assertIn(b"coverage digest differs",(folder/"stderr").read_bytes())

    def test_old_bytecode_stops_before_load(self):
        for name in ("stray.pyc","__pycache__"):
            with self.subTest(name=name):
                folder,line = self.prepare()
                for module in ("adapter_parts","unittest_timing"):
                    path = self.repo/"tools"/(module+".py")
                    path.write_bytes(b"from __future__ import annotations\nimport sys\nif 'record' in sys.argv: raise AssertionError('imported helper')\n"
                                     +(ROOT/"tools"/path.name).read_bytes().replace(b"from __future__ import annotations",b""))
                path = self.repo/"tools"/name
                path.mkdir() if name=="__pycache__" else path.write_bytes(b"not Python")
                before = _state(path)
                self.assertNotEqual(self.shell(line).returncode,0)
                self.assertEqual((folder/"stderr").read_bytes(),b"old bytecode or link below tools\n")
                self.assertFalse((folder/"imported").exists())
                self.assertEqual(_state(path),before)
                path.rmdir() if path.is_dir() else path.unlink()

    def test_nothing_secret_is_written(self):
        folder,line = self.prepare()
        self.assertEqual(self.shell(line).returncode,0)
        for path in folder.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"never-save-my-value",path.read_bytes())

    def test_additional_settings(self):
        folder,line = self.prepare()
        code = ("import os,runpy,sys; os.environ.update(LC_CTYPE='C',__CF_USER_TEXT_ENCODING='example',"
                "UNPLANNED=''.join(map(chr,[120,121,122,120,121,122]))); "
                "sys.argv=sys.argv[1:]; runpy.run_path(sys.argv[0],run_name='__main__')")
        line = line.replace("-B tools/release_check_integration.py record",
                            "-B -c "+shlex.quote(code)+" tools/release_check_integration.py record")
        self.assertEqual(self.shell(line).returncode,0)
        for key in ("start","end"):
            snap = json.loads((folder/f"{key}.json").read_bytes())
            self.assertEqual(snap["extra"],["UNPLANNED"])
            self.assertEqual(snap["settings"]["__CF_USER_TEXT_ENCODING"],"example")
            self.assertEqual(snap["settings"]["LC_CTYPE"],"C")
        for path in folder.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"xyzxyz",path.read_bytes())

    def detached(self,crash):
        release,proof = self.base/"release", self.base/"proof"
        os.mkfifo(release)
        os.mkfifo(proof)
        child = f"""import os
os.setsid()
with open({str(release)!r},"rb",buffering=0) as reader, open({str(proof)!r},"wb",buffering=0) as writer:
    assert os.getpid()==os.getsid(0)
    writer.write(b"ready")
    print(os.getpid(),flush=True)
    reader.read()
"""
        code = f"""reader,writer = os.pipe()
devnull = os.open(os.devnull,os.O_RDWR)
actions = [(os.POSIX_SPAWN_DUP2,src,dst) for src,dst in [(devnull,0),(writer,1),(devnull,2)]]
pid = os.posix_spawn(sys.executable,[sys.executable,"-B","-c",{child!r}],os.environ,file_actions=actions)
os.close(devnull)
os.close(writer)
with os.fdopen(reader) as stream:
    assert int(stream.readline()) == pid
(out/"detached").write_text(str(pid))
"""
        self.sample(code+("os._exit(7)" if crash else ""))
        folder,line = self.prepare()
        read = os.open(proof,os.O_RDONLY|os.O_NONBLOCK)
        hold = os.open(release,os.O_RDWR|os.O_NONBLOCK)
        try:
            result = self.shell(line)
            self.assertEqual(os.read(read,5),b"ready")
            self.assertNotEqual(result.returncode,0)
            start = json.loads((folder/"start.json").read_bytes())
            pid = int((folder/"detached").read_text())
            self.assertEqual(subject.marked(start["marker"]),[pid])
            findings = json.loads((folder/"close.json").read_bytes())["findings"]
            self.assertIn(f"marked process {pid}",findings)
            self.assertEqual((folder/"end.json").exists(),not crash)
            if crash:
                self.assertIn("missing or invalid end.json",findings)
            else:
                self.assertEqual(findings,[f"marked process {pid}"])
        finally:
            os.close(hold)
            try:
                self.assertEqual(select.select([read],[],[],60)[0],[read])
                self.assertEqual(os.read(read,1),b"")
            finally:
                os.close(read)
            start = json.loads((folder/"start.json").read_bytes())
            wait_until(lambda: not subject.marked(start["marker"]),describe=lambda: subject.marked(start["marker"]),ceiling=60)
            self.assertEqual(subject.marked(start["marker"]),[])
            if crash:
                self.remove_owned(Path(start["private"]))

    def test_detached_child_is_found(self):
        folder,line = self.prepare()
        self.assertEqual(self.shell(line).returncode,0)
        self.assertEqual(json.loads((folder/"close.json").read_bytes())["findings"],[])
        self.detached(False)

    def test_crash_leaves_start_record(self):
        self.detached(True)

    def receipts(self,group):
        folder = self.base/uuid.uuid4().hex
        folder.mkdir()
        _put(folder,"guard/guarded-child.json",json.dumps(dict(pid=group,pgid=group,argv=[])).encode())
        _put(folder,"start.json",json.dumps(dict(plan="d",part="mac",pid=group,pgid=group,
            private=str(folder/"absent"),marker=uuid.uuid4().hex)).encode())
        _put(folder,"end.json",b'{"folders":[],"findings":[]}')
        _put(folder,"exit",b"0\n")
        return folder

    def refuse(self,folder):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(subject.close(folder,"d","mac"),1)
        return json.loads((folder/"close.json").read_bytes())["findings"]

    def test_group_without_marker_is_found(self):
        with subprocess.Popen([sys.executable,"-B","-c","import sys; sys.stdin.read()"],
                start_new_session=True,stdin=subprocess.PIPE,env={}) as child:
            try:
                folder = self.receipts(child.pid)
                self.assertEqual(self.refuse(folder),["group not gone"])
                self.assertIsNone(child.poll())
            finally:
                child.communicate(timeout=60)

    def test_close_refusals(self):
        for fault in ("missing","invalid","marker","listing","existing"):
            with self.subTest(fault=fault), patch.object(subject,"group_state",return_value=dict(
                    first="no-such-group",state="gone",members=None)), patch.object(subject,"marked",return_value=[]) as search:
                folder = self.receipts(23)
                if fault=="missing":
                    (folder/"exit").unlink()
                elif fault=="invalid":
                    (folder/"exit").write_bytes(b"0")
                elif fault=="marker":
                    start = folder/"start.json"
                    obj = json.loads(start.read_bytes())
                    del obj["marker"]
                    start.write_text(json.dumps(obj))
                elif fault=="listing":
                    search.side_effect = OSError("failed")
                else:
                    _put(folder,"close.json",b'{"findings":["old"]}')
                    before = _state(folder)
                self.assertEqual(self.refuse(folder),[dict(missing="missing exit",invalid="nonzero or invalid exit",
                    marker="missing marker",listing="process list failed",existing="old")[fault]])
                if fault=="existing":
                    self.assertEqual(before,_state(folder))
                    search.assert_not_called()

    def test_group_state(self):
        normal = b"1 1 Ss\n33 8 S+\n81 7 Z\n79 7 Z\n"
        for host in ("linux","darwin"):
            for answer,first,state in [(ProcessLookupError(),"no-such-group","gone"),
                    (None,"exists","present"),(PermissionError(),"permission-denied","error"),
                    (OSError(),"other","error")]:
                listing = host=="darwin" and first=="permission-denied"
                with self.subTest(host=host,first=first), patch.object(sys,"platform",host), \
                     patch.object(os,"killpg",side_effect=[answer,ProcessLookupError()]) as probe, \
                     patch.object(os,"getpid",return_value=33),patch.object(os,"getpgrp",return_value=8), \
                     patch.object(subprocess,"run",return_value=subprocess.CompletedProcess([],0,normal,b"")) as ps:
                    self.assertEqual(subject.group_state(7),dict(state=state,first=first,
                        members=[[79,"Z"],[81,"Z"]] if listing else None))
                    probe.assert_called_once_with(7,0)
                    self.assertEqual(ps.call_count,int(listing))
                    if listing:
                        self.assertEqual(ps.call_args.args[0],["/bin/ps","-axww","-o","pid=,pgid=,stat="])
                        self.assertEqual(ps.call_args.kwargs["timeout"],10)
        for code,out,err,expected in [(0,normal[:normal.index(b"81")],b"",[]),(1,normal,b"",None),
                (0,normal,b"error",None),(0,normal+b"1 1 S\n",b"",None),(0,normal+b"bad\n",b"",None),
                (0,normal.replace(b"33 8",b"33 6"),b"",None),(0,normal[7:],b"",None),
                (0,b"1 1 Ss\n",b"",None),(0,normal+b"bad 3 S\n",b"",None),(0,normal+b"9 8 ?\n",b"",None)]:
            with self.subTest(output=out),patch.object(sys,"platform","darwin"), \
                 patch.object(os,"killpg",side_effect=PermissionError),patch.object(os,"getpid",return_value=33), \
                 patch.object(os,"getpgrp",return_value=8),patch.object(subprocess,"run",
                     return_value=subprocess.CompletedProcess([],code,out,err)):
                self.assertEqual(subject.group_state(7),dict(first="permission-denied",state="error",members=expected))
        with patch.object(os,"killpg") as probe:
            for bad in (True,False,None,1,0,-1,"7",7.0):
                with self.assertRaises(ValueError):
                    subject.group_state(bad)
            probe.assert_not_called()

    def test_source_list_folders(self):
        for folders in (["a"],["a","b"],None):
            with self.subTest(folders=folders):
                root = self.base/uuid.uuid4().hex
                for path in ("a/file","b/file","c/file",".git/info",".remote-run-stamp"):
                    _put(root,path,b"sample")
                before = subject.source_list(root,folders)
                self.assertEqual(before["root"],["a","b","c"])
                self.assertEqual(set(before["files"]),{name+"/file" for name in folders or "abc"})
                path = root/"a/file"
                path.write_bytes(b"changed")
                self.assertNotEqual(before,subject.source_list(root,folders))
                path.write_bytes(b"sample")
                path.chmod(0o755)
                self.assertNotEqual(before,subject.source_list(root,folders))
                path.chmod(0o644)
                _put(root,"a/extra",b"data")
                self.assertNotEqual(before,subject.source_list(root,folders))
                (root/"a/link").symlink_to(path)
                with self.assertRaises(ValueError):
                    subject.source_list(root,folders)


def _timing(part,ids,row,digest,revision,pid):
    common = dict(schema=1,run=digest,revision=revision,worker="1",step=part,pid=pid)
    rows = [dict(common,kind="header")]
    nested = row["linux"]["nested_failure"] if part=="linux" else {}
    number = 0
    for i,name in enumerate(ids):
        if i:
            rows.append(dict(common,kind="between",elapsed_ns=1))
        number += 1
        key = dict(case=number,id=name,occurrence=1)
        count = 2 if i==len(ids)-1 and name not in (PLAIN,NATIVE) else 0
        for index in range(1,count+1):
            rows.append(dict(common,**key,kind="subtest",index=index,outcome="ok",elapsed_ns=1))
        outer = dict(common,**key,kind="test",role="outer",outcome="ok",parent=None,
            depth=0,elapsed_ns=8,start_ns=number*10,subtests=dict(count=count,failed=0),
            nested=dict(count=int(name in nested),expected=None))
        if name in nested:
            number += 1
            rows.append(dict(common,kind="test",case=number,id=nested[name],occurrence=1,
                role="nested",depth=1,outcome="fail",parent=key,elapsed_ns=1,start_ns=outer["start_ns"]+1,
                subtests=dict(count=0,failed=0),nested=dict(count=0,expected=None)))
        rows.append(outer)
    rows.append(dict(common,kind="footer",status="ok",wall_ns=number*10+20))
    return rows


def _logs(part,ids,row,docs):
    stderr = []
    for name in ids:
        prefix = name.split(".")[-1]+" ("+name+")"
        if name in docs:
            prefix += "\n"+docs[name]
        result = "ok"
        if name.endswith(".test_connection_bound"):
            limits = "1024 hard=2048 open=12 needed=300 effective=1024" if part=="linux" else \
                     "256 hard=2048 open=12 needed=300 effective=300"
            result = "test_connection_bound: soft="+limits+"\nok"
        elif name in row["linux"]["lines"] and part=="linux":
            result = "adt engine: run "+"a"*32+" stopped, exit 0, 0 abandoned, stop record none\nok"
        stderr.append(prefix+" ... "+result)
    stderr.extend(["","-"*70,f"Ran {len(ids)} tests in 0.500s","","OK",""])
    stdout = b""
    if part=="linux":
        for event in row["linux"]["stdout"]:
            stdout += _encode(dict(event["fixed"],**dict.fromkeys(event["times"],0.5)))
    return stdout,"\n".join(stderr).encode()


def _part_files(sample,part,docs):
    spec,row = sample.spec,sample.row
    folder = sample.out/part
    folder.mkdir()
    (folder/"results").mkdir()
    linux = part=="linux"
    pid = 301
    base = Path(spec["linux_out"]) if linux else folder
    interpreter = "/usr/bin/python3" if linux else spec["interpreter"]
    host = dict(host="debianHome" if linux else spec["host"],system="Linux" if linux else "Darwin",
        release="1.0",machine="x86_64" if linux else "arm64",version=[3,13,2],interpreter=interpreter,
        executable=interpreter,python3=interpreter)
    private = "/tmp/example" if linux else "/private/tmp/example"
    env = dict(row["env"],PYTHONNOUSERSITE="1",HOME=private+"/home",TMPDIR=private+"/tmp",
        USER="test",LOGNAME="test",ADT_RELEASE_STEP="a"*32,RELAY_ENGINE_MATRIX_RUN=str(uuid.uuid4()),
        RELAY_ENGINE_RESULTS_ROOT=str(base/"results"))
    if linux:
        env.update(PATH="/usr/bin:/bin",LANG="C.UTF-8",LC_ALL="C.UTF-8")
    else:
        env.update({k:spec[k] for k in ("PATH","LANG","LC_ALL") if spec[k] is not None})
    snap = dict(host=host,settings=env,filters=[["error",None,"builtins.ResourceWarning",None,0]],
        resource_error=True,limits=[1024 if linux else 256,2048],extra=[],
        source=subject.source_list(sample.repo,["tools"]))
    start = dict(snap,marker=env["ADT_RELEASE_STEP"],private=private,plan=sample.digest,part=part,
        module=SERVICE,commit=spec["commit"],row=spec["row"],pid=pid,pgid=pid)
    argv = subject._command(dict(spec,env=row["env"]),sample.digest,part)[1]
    objects = {"start.json":start,"end.json":dict(snap,exit=0,folders=[],findings=[]),
        "guard/guarded-child.json":dict(pid=pid,pgid=pid,argv=argv),
        "guard/result.json":dict(argv=argv,exit=0,command_exit=0,error=None,seal_difference=False),
        "guard/seal-before.json":dict(exists=False),"guard/seal-after.json":dict(exists=False)}
    for path,obj in objects.items():
        _put(folder,path,_encode(obj))
    _put(folder,"exit",b"0\n")
    ids = sample.ids[part]
    stdout,stderr = _logs(part,ids,row,docs)
    _put(folder,"stdout",stdout)
    _put(folder,"stderr",stderr)
    if part!="support":
        _put(folder,"results/second-signal-timings.jsonl",b"".join(
            _encode(dict(first=s,seconds=0.5,timed_out=False)) for s in ("SIGTERM","SIGINT")))
    for name in ("timing.jsonl","timing.jsonl.top30.json"):
        _put(folder,name,b"")
    _rebuild_timing(folder/"timing.jsonl",_timing(part,ids,row,sample.digest,spec["commit"],pid))
    _put(folder,"close.json",_encode(dict(host=host["host"],part=part,plan=sample.digest,
         marker=start["marker"],pid=pid,group=dict(group=pid,first="no-such-group",state="gone",members=None),
         findings=[],files=_inventory(folder))))


def _update(path,fn):
    obj = _read(path)
    fn(obj)
    _replace(path,_encode(obj))


def _refresh(folder):
    files = _inventory(folder)
    del files["close.json"]
    _update(folder/"close.json",lambda obj: obj.update(files=files))


def _read(path):
    return json.loads(path.read_bytes())


def _replace(path, raw):
    # Only a private synthetic fixture can be handed to these helpers.
    if not path.is_file() or path.is_symlink() or path.stat().st_nlink != 1:
        raise AssertionError(f"not an independent synthetic file: {path}")
    path.write_bytes(raw)


def sub(rows):
    return next(r for r in rows if r["kind"]=="subtest")


def _outer(rows):
    return [r for r in rows if r["kind"] == "test" and r["role"] == "outer"]


def _case_ids(rows):
    return [r["id"] for r in _outer(rows)]


def _inventory(folder):
    files = {}
    for p in sorted(folder.rglob("*")):
        if p.is_symlink():
            raise AssertionError("synthetic link")
        if p.is_file():
            files[p.relative_to(folder).as_posix()] = _sha(p.read_bytes())
    return files


def _rebuild_timing(path, rows):
    # Compute all dependent fields from the changed rows, independently of the checker.
    outer = _outer(rows)
    ids = _case_ids(rows)
    cohort = f"{len(ids)}:{_sha(_encode(ids))}"
    counts = {"outer": Counter(), "nested": Counter()}
    by_case = sorted(row["case"] for row in rows if row["kind"] == "test")
    remap = {case: i for i,case in enumerate(by_case, 1)}
    for seq, row in enumerate(rows, 1):
        row.update(seq=seq, cohort=cohort)
        if row["kind"] in ("test", "subtest"):
            row["case"] = remap[row["case"]]
        if row["kind"] == "test":
            counts[row["role"]][row["outcome"]] += 1
            if row["parent"] is not None:
                row["parent"]["case"] = remap[row["parent"]["case"]]
    rows[-1].update(counts=counts, executed=cohort,
                    repeated=[name for name,n in Counter(ids).items() if n > 1])
    raw = b"".join(_encode(row) for row in rows)
    slowest = sorted(outer, key=lambda r: (-r["elapsed_ns"],r["id"],r["occurrence"]))[:30]
    top = dict(size=len(raw), sha256=_sha(raw), slowest=slowest)
    _replace(path,raw)
    _replace(Path(str(path)+".top30.json"),_encode(top))


def _remove_result(path, name, count):
    raw = path.read_bytes()
    label = f"{name.rsplit('.', 1)[1]} ({name}) ... ok\n".encode()
    lines = raw.splitlines(keepends=True)
    if lines.count(label) != 1:
        raise AssertionError("need exactly one single-line result")
    lines.remove(label)
    summary = f"Ran {count} tests in ".encode()
    hits = [i for i,line in enumerate(lines) if line.startswith(summary)]
    index, = hits
    lines[index] = f"Ran {count-1} tests in ".encode() + lines[index][len(summary):]
    _replace(path,b"".join(lines))


def _change_timing(test, folder, number, expected):
    path = folder/"timing.jsonl"
    original = unittest_timing.read(path)
    test.assertEqual(original.verdict,"complete")
    rows = original.lines
    test.assertEqual(_case_ids(rows),list(expected))
    name = NATIVE if number == 14 else PLAIN
    row, = [item for item in _outer(rows) if item["id"] == name]
    test.assertEqual(row["subtests"],dict(count=0, failed=0))
    test.assertEqual(row["nested"]["count"],0)
    test.assertIsNone(row["parent"])
    test.assertEqual(row["occurrence"],1)
    wanted = list(expected)
    where = wanted.index(name)
    if number == 12:
        renamed = name+"_renamed"
        test.assertNotIn(renamed,expected)
        row["id"] = wanted[where] = renamed
    else:
        del wanted[where]
        index = rows.index(row)
        # The sample method has no children or subtests. Remove one adjacent gap.
        gap = index-1 if where else index+1
        test.assertEqual(rows[gap]["kind"],"between")
        for position in sorted([index,gap],reverse=True):
            del rows[position]
    _rebuild_timing(path,rows)
    changed = unittest_timing.read(path)
    test.assertEqual((changed.verdict, changed.failed_checks),("complete", ()))
    test.assertEqual(_case_ids(changed.lines),wanted)
    row = json.loads(row_bytes())["rows"][SERVICE]
    total = len(row["mac"]) if number == 14 else row["names"]["count"]
    test.assertEqual(len(wanted), total - int(number != 12))
    test.assertEqual(changed.lines[0]["cohort"],changed.lines[-1]["executed"])
    if number == 13:
        _remove_result(folder/"stderr", name, len(expected))


def _change_guard(test, folder, number, close):
    path = folder/"guard/result.json"
    record = _read(path)
    test.assertIsNone(record["error"])
    test.assertEqual((record["exit"],record["command_exit"]),(0,0))
    test.assertEqual((folder/"exit").read_bytes(),b"0\n")
    test.assertEqual(close["findings"],[])
    record["error"] = LOST
    if number == 16:
        record.update(exit=2,command_exit=None)
        _replace(folder/"exit",b"2\n")
        err = folder/"stderr"
        test.assertTrue(err.read_bytes().endswith(b"\n"))
        _replace(err,err.read_bytes()+ERROR_LINE)
        close["findings"].append("stored exit 2")
    _replace(path,_encode(record))


def _mutate(test, out, number, ids, linux_close):
    part, _ = EXPECTED[number]
    before = _inventory(out)
    folder = out/part
    close_path = folder/"close.json"
    close = _read(close_path)
    if number <= 14:
        _change_timing(test, folder, number, ids[part])
        affected = {"timing.jsonl", "timing.jsonl.top30.json"}
        if number == 13:
            affected.add("stderr")
    else:
        _change_guard(test, folder, number, close)
        affected = {"guard/result.json"}
        if number == 16:
            affected.update(("exit","stderr"))
    digests = _inventory(folder)
    del digests["close.json"]
    test.assertEqual(set(close["files"]), set(digests))
    close["files"] = digests
    _replace(close_path, _encode(close))
    after = _inventory(out)
    test.assertEqual(set(before),set(after))
    changed = {name for name in before if before[name] != after[name]}
    test.assertEqual(changed, {part+"/"+name for name in affected | {"close.json"}})
    fresh = after["linux/close.json"]
    test.assertEqual(fresh == linux_close, number == 14)
    return fresh


class Check(unittest.TestCase):
    def _assert_result(self, sample, linux_close, part, expected):
        before = _inventory(sample.out)
        reasons = subject.check(sample.repo, sample.out, sample.digest, sample.reference, linux_close)
        self.assertEqual(_inventory(sample.out),before)
        numbers = set()
        for line in reasons:
            number, marker, detail = line.partition(": ")
            self.assertEqual(marker,": ")
            self.assertRegex(number, r"^[1-9][0-9]*$")
            self.assertRegex(detail,rf"\b{re.escape(part)}\b")
            numbers.add(int(number))
        self.assertEqual(numbers,expected,reasons)

    def test_complete_set_is_accepted(self):
        with self.complete_set() as sample:
            self._assert_result(sample,sample.linux_close,"",set())

        self.reversed_subtests()

    def _coverage_fault(self, number):
        part, expected = EXPECTED[number]
        with self.complete_set() as sample:
            root = Path(sample.private_root).resolve(strict=True)
            self.assertEqual(sample.out.resolve(strict=True), sample.out)
            self.assertTrue(sample.out != root and sample.out.is_relative_to(root))
            self.assertEqual([len(sample.ids[k]) for k in ("linux","mac","support")],
                             [sample.row["names"]["count"], len(sample.row["mac"]), len(sample.row["mac_support"])])
            self.assertIn(PLAIN,sample.ids["linux"])
            self.assertNotIn(PLAIN,sample.ids["mac"])
            self.assertIn(NATIVE,sample.ids["linux"])
            self.assertIn(NATIVE,sample.ids["mac"])
            self._assert_result(sample,sample.linux_close,"",set())
            self.assertEqual(sample.linux_close,_sha((sample.out/"linux/close.json").read_bytes()))
            pin = _mutate(self,sample.out,number,sample.ids,sample.linux_close)
            self._assert_result(sample,pin,part,expected)

    def test_names(self):
        for number in (11,12,13,14):
            with self.subTest(number=number):
                self._coverage_fault(number)
        self.more_names()

    def test_custody(self):
        for number in (15,16):
            with self.subTest(number=number):
                self._coverage_fault(number)
        self.more_custody()

    @contextlib.contextmanager
    def complete_set(self,fault=None,lang=None,lc=None,described=False):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            repo,out = base/"candidate",base/"result"
            ref = _fixture(repo,fault,None)
            docs = {}
            if described:
                name = next(iter(json.loads(row_bytes())["rows"][SERVICE]["mac_lines"]))
                docs = {PLAIN:"first",name:"diagnostic"}
                source = (repo/SOURCE).read_text()
                for method,doc in [*docs.items(),(NATIVE,"")]:
                    signature = "def "+method.split(".")[-1]+"(self):"
                    source = source.replace(signature,signature+"\n        "+repr(doc+"\n second" if doc else ""))
                (repo/SOURCE).write_text(source)
                _fixture_git(repo,"commit","-qam","descriptions")
                ref = _fixture_git(repo,"rev-parse","HEAD")
                _put(repo,"marker",b"doc control\n")
                _fixture_git(repo,"commit","-qam","next")
            with patch.dict(os.environ):
                for name,value in (("LANG",lang),("LC_ALL",lc)):
                    os.environ.pop(name,None)
                    if value is not None:
                        os.environ[name] = value
                with patch.object(subject.resource,"getrlimit",return_value=(256,2048)):
                    digest = subject.plan(repo,ref,SERVICE,"/home/private/run",out)
            spec = _read(out/"plan.json")
            sample = SimpleNamespace(out=out,repo=repo,private_root=base,digest=digest,reference=ref,
                spec=spec,ids=spec["names"],row=json.loads(row_bytes())["rows"][SERVICE])
            for part in ("linux","mac","support"):
                _part_files(sample,part,docs)
            sample.linux_close = _sha((out/"linux/close.json").read_bytes())
            yield sample

    def change(self,expected,fn,part="linux",refresh=True,**options):
        with self.complete_set(**options) as sample:
            self._assert_result(sample,sample.linux_close,"",set())
            folder = sample.out/part
            fn(folder)
            if refresh:
                _refresh(folder)
            pin = _sha((sample.out/"linux/close.json").read_bytes()) if refresh else sample.linux_close
            self._assert_result(sample,pin,part,expected)

    def timing(self,expected,fn,part="linux"):
        def edit(folder):
            path = folder/"timing.jsonl"
            rows = unittest_timing.read(path).lines
            fn(rows)
            _rebuild_timing(path,rows)
        self.change(expected,edit,part)

    def test_order_and_reference(self):
        for fault in ("other","mode","remove-trigger","rename-trigger","missing-both","same-tree",
                      "candidate","nonancestor","order","digest","row","plan"):
            with self.subTest(fault=fault), self.complete_set() as s:
                if fault=="order":
                    s.reference = _fixture_git(s.repo,"rev-parse",s.reference+"^")
                elif fault=="digest":
                    s.digest = "b"*64
                elif fault=="row":
                    _put(s.repo,FILE,row_bytes()+b"\n")
                elif fault=="plan":
                    _update(s.out/"plan.json",lambda p:p.update(host="other"))
                else:
                    other = s.private_root/"other"
                    s.reference = _fixture(other,fault,None)
                    s.repo = other
                    # Bind the order to the fault so an argument mismatch cannot mask it.
                    s.spec.update(reference=s.reference,commit=_fixture_git(other,"rev-parse","HEAD"),
                                  tree=_fixture_git(other,"rev-parse","HEAD^{tree}"))
                    _replace(s.out/"plan.json",_encode(s.spec))
                    s.digest = _sha((s.out/"plan.json").read_bytes())
                reasons = subject.check(s.repo,s.out,s.digest,s.reference,s.linux_close)
                self.assertEqual({int(line.split(":")[0]) for line in reasons},{1})
        self.change({6},lambda folder:_update(folder/"end.json",lambda r:
            r["settings"].update(RELAY_ENGINE_RESULTS_ROOT=str(folder/"results"))))
        for key in ("LANG","LC_ALL"):
            self.change({6},lambda folder:_update(folder/"start.json",lambda r:
                r["settings"].update({key:"other"})),"mac",lang="C")

    def more_names(self):
        def extra(rows):
            obj = copy.deepcopy(_outer(rows)[2])
            obj.update(case=max(r["case"] for r in rows if r["kind"]=="test")+1,
                       id=PLAIN+"_added",start_ns=_outer(rows)[-1]["start_ns"]+10,subtests=dict(count=0,failed=0))
            rows.insert(-1,obj)
        def fewer(rows):
            row = json.loads(row_bytes())["rows"][SERVICE]
            drop = {r["case"] for r in _outer(rows) if r["id"] in row["mac"]}
            rows[:] = [r for r in rows if r.get("case") not in drop]
            self.assertEqual(len(_outer(rows)), row["names"]["count"] - len(row["mac"]))
        def swap(rows):
            a,b = _outer(rows)[2:4]
            a["id"],b["id"] = b["id"],a["id"]
        for fn in (extra,fewer,swap,lambda rows:_outer(rows)[2].update(id=_outer(rows)[3]["id"],occurrence=2)):
            self.timing({8},fn)
        support = next(iter(json.loads(row_bytes())["rows"][SERVICE]["mac_support"]))
        self.timing({8},lambda rows:_outer(rows)[1].update(id=support),"mac")

    def test_outcomes(self):
        for status in ("skip","expected-failure","unexpected-success","fail","error","interrupted"):
            with self.subTest(status=status):
                self.timing({7,8} if status=="interrupted" else {8},
                            lambda rows:_outer(rows)[0].update(outcome=status))
        self.timing({7,8},lambda rows:rows.insert(-1,dict(rows[0],kind="fixture-error",id="fixture")))
        self.change({2,7},lambda folder:_put(folder,"timing.jsonl.partial",b""))
        def add(rows):
            parent = _outer(rows)[0]
            child = dict(parent,case=900,role="nested",id="other",depth=1,outcome="fail",
                         parent={k:parent[k] for k in ("id","occurrence","case")})
            parent["nested"] = dict(expected=None,count=1)
            rows.insert(1,child)
        for part in ("linux","mac"):
            self.timing({9},add,part)
        def move(rows):
            child = next(r for r in rows if r.get("role")=="nested")
            child["parent"] = {k:_outer(rows)[0][k] for k in child["parent"]}
        self.timing({9},move)
        self.timing({9},lambda rows:next(r for r in _outer(rows) if r["nested"]["count"])["nested"].update(expected=1))

    def test_timing_rows(self):
        for field in ("start_ns","case"):
            def swap(rows):
                a,b = _outer(rows)[2:4]
                a[field],b[field] = b[field],a[field]
            self.timing({8},swap)
        for key,value in (("pid",333),("worker","2"),("step","other"),("revision","1"*40)):
            self.timing({7},lambda rows:_outer(rows)[0].update({key:value}))
        self.timing({7},lambda rows:rows.insert(1,rows[0].copy()))
        self.timing({8},lambda rows:rows.remove(sub(rows)))
        self.timing({8},lambda rows:sub(rows).update(index=2))
        self.timing({8},lambda rows:sub(rows).update({k:_outer(rows)[0][k] for k in ("case","id","occurrence")}))

    def reversed_subtests(self):
        def reverse(rows):
            i = rows.index(sub(rows))
            rows[i],rows[i+1] = rows[i+1],rows[i]
        self.timing(set(),reverse)

    def test_host_and_settings(self):
        for where in ("start","end"):
            for field,value in (("host","container"),("host","other"),("version",[3,12,9]),("python3","/other")):
                self.change({5},lambda f:_update(f/(where+".json"),lambda r:r["host"].update({field:value})))
            self.change({6},lambda f:_update(f/(where+".json"),lambda r:r["filters"][0].__setitem__(0,"ignore")))
            for part,key,options in (("mac","LC_CTYPE",dict(lang="C")),("support","LC_CTYPE",dict(lc="C")),
                    ("linux","LC_CTYPE",{}),("linux","__CF_USER_TEXT_ENCODING",{}),("mac","OTHER",{})):
                self.change({6},lambda f:_update(f/(where+".json"),lambda r:r["settings"].update({key:"C"})),
                            part,**options)
            with self.subTest(extra=where):
                self.change({6},lambda f:_update(f/(where+".json"),lambda r:r.update(extra=["OTHER"])))
            self.change(set(),lambda f:_update(f/(where+".json"),lambda r:r["settings"].update(
                __CF_USER_TEXT_ENCODING="C",LC_CTYPE="C")),"mac")
        for part in ("linux","mac","support"):
            with self.subTest(close_host=part):
                self.change({13},lambda f:_update(f/"close.json",lambda r:r.update(host=r["host"]+".wrong")),part)
        for name in ("private","barrier"):
            self.change({3},lambda f:_update(f/"guard/result.json",lambda r:r.update({name:True})))

    def test_source(self):
        for fault in ("mode","blob","cache","module","root","end"):
            def change(f):
                def edit(r):
                    src = r["source"]
                    if fault=="root":
                        src["root"].append("new")
                    elif fault in ("cache","module"):
                        src["files"]["tools/other."+("pyc" if fault=="cache" else "py")] = ["100644","f"*40]
                    elif fault=="mode":
                        src["files"][SOURCE][0] = "100755"
                    else:
                        src["files"][SOURCE][1] = "0"*40
                for name in (["end"] if fault=="end" else ["start","end"]):
                    _update(f/(name+".json"),edit)
            self.change({4},change)

    def test_output(self):
        def error(fn,described=False):
            def edit(f):
                path = f/"stderr"
                before = path.read_bytes()
                after = fn(before)
                self.assertNotEqual(before,after)
                _replace(path,after)
            self.change({10},edit,described=described)
        for extra in (b"warning\n",b"Exception ignored\n",b"unexplained\n",f"\nRan {service_count()} tests in 0.500s\n\nOK\n".encode()):
            error(lambda data:data+extra)
        diagnostic = b"test_connection_bound: soft=1024 hard=2048 open=12 needed=300 effective=1024\n"
        error(lambda data:data.replace(diagnostic,b""))
        error(lambda data:data.replace(diagnostic,b"").replace(b" ... ok\n",b" ... "+diagnostic+b"ok\n",1))
        with self.complete_set(described=True) as s:
            self._assert_result(s,s.linux_close,"",set())
        for old,new in ((b"\nfirst ... ",b"\nwrong ... "),(b"\nfirst ... ",b" ... "),
                        (b") ... ok\n",b")\nextra ... ok\n"),(b" ... ok\n",b" ... ok\nok\n"),
                        (diagnostic+b"ok\n",diagnostic+b"ok\nok\n"),(b" ... ok\n",b" ... \n"),
                        (b"\nfirst ... ok\n",b"\nfirst ... ok\nok\n"),(b"\nfirst ... ok\n",b"\nfirst ... \n")):
            error(lambda data:data.replace(old,new,1),True)
        def balance(data):
            lines = data.splitlines(keepends=True)
            i,j = [i for i,v in enumerate(lines) if v.endswith(b" ... ok\n")][:2]
            lines[i] += b"ok\n"
            lines[j] = lines[j][:-3]+b"\n"
            return b"".join(lines)
        error(balance)
        for fault in ("empty","extra","warning","missing","changed","repeat","swap","infinity","mac","duplicate-key"):
            def edit(folder):
                path = folder/"stdout"
                lines = path.read_bytes().splitlines(keepends=True)
                if fault=="empty":
                    lines.clear()
                elif fault in ("extra","mac"):
                    lines.append(b"{}\n")
                elif fault=="warning":
                    lines[0] = b'{"warning":"unexpected"}\n'
                elif fault=="missing":
                    del lines[0]
                elif fault=="changed":
                    lines[0] = lines[0].replace(b"cleanup",b"other")
                elif fault=="repeat":
                    lines.insert(0,lines[0])
                elif fault=="swap":
                    lines[0],lines[1] = lines[1],lines[0]
                elif fault=="duplicate-key":
                    lines[0] = b'{"status":75,'+lines[0][1:]
                else:
                    lines[0] = lines[0].replace(b"0.5",b"1e999")
                _replace(path,b"".join(lines))
            self.change({10},edit,"mac" if fault=="mac" else "linux")

    def test_limits(self):
        for part,values,expected in [
                ("linux",(1024,2048,12,300,1024),set()),("linux",(100,-1,12,300,300),set()),
                ("linux",(-1,-1,12,300,-1),set()),("mac",(256,2048,12,300,300),set()),
                ("mac",(255,2048,12,300,300),{11}),("mac",(256,1024,12,300,300),{11}),
                ("mac",(256,2048,12,300,256),{11}),("linux",(100,299,12,300,300),{11}),
                ("linux",(100,500,12,300,100),{11}),("linux",(1000,2048,12,300,300),{11}),
                ("linux",(-1,2048,12,300,-1),{11}),("linux",(-1,-1,12,300,300),{11}),
                ("linux",(100,2048,11,300,300),{11}),("linux",(-2,-1,12,300,300),{10,11}),
                ("linux",(100,-2,12,300,300),{10,11}),("linux",(100,-1,-1,287,287),{10,11})]:
            def edit(f):
                for key in ("start","end"):
                    _update(f/(key+".json"),lambda obj:obj.update(limits=list(values[:2])))
                path = f/"stderr"
                line = "test_connection_bound: soft=%d hard=%d open=%d needed=%d effective=%d"%values
                _replace(path,re.sub(b"test_connection_bound: [^\n]+",line.encode(),path.read_bytes()))
            with self.subTest(values=values):
                self.change(expected,edit,part)
        self.change({11},lambda f:_update(f/"end.json",lambda obj:obj.update(limits=[100,2048])))
        self.change({11},lambda f:_update(f/"start.json",lambda obj:obj.update(limits=[100,2048])))

    def more_custody(self):
        for finding in ("marked process 9","group not gone","private folder","missing marker","process list failed"):
            self.change({13},lambda f:_update(f/"close.json",lambda r:r["findings"].append(finding)))
        self.change({13},lambda f:_update(f/"close.json",lambda r:r["group"].update(state="present",first="exists")))
        self.change({13},lambda f:_update(f/"end.json",lambda r:r["findings"].append("leftover")))
        self.change({13},lambda f:_update(f/"close.json",lambda r:r.update(part="support")))
        self.change({2},lambda f:(f/"close.json").write_bytes((f/"close.json").read_bytes()+b"\n"),refresh=False)
        self.change({2},lambda f:(f/"start.json").write_bytes((f/"start.json").read_bytes()+b"\n"),refresh=False)
        self.change({2},lambda f:(f/"end.json").unlink(),refresh=False)
        self.change({2},lambda f:_put(f,"extra",b""))
        self.change({3},lambda f:_update(f/"guard/result.json",lambda r:r.update(signal=9)))
        self.change({3},lambda f:_update(f/"guard/guarded-child.json",lambda r:r.update(argv=[])))
        self.change({3},lambda f:_update(f/"guard/seal-after.json",lambda r:r.update(exists=True)))

        self.change({13},lambda f:_update(f/"close.json",lambda r:r.update(marker="")))
        self.change({3},lambda f:_update(f/"guard/result.json",lambda r:r.update(argv=["wrong"])))

    def test_signal_record(self):
        for fault in ("exchange","repeat","missing","infinity","timeout","absent","support"):
            def edit(f):
                path = f/"results/second-signal-timings.jsonl"
                if fault=="support":
                    path.write_bytes(b"")
                    return
                if fault=="absent":
                    path.unlink()
                    return
                lines = path.read_bytes().splitlines(keepends=True)
                if fault=="exchange":
                    lines.reverse()
                elif fault=="repeat":
                    lines[1] = lines[0]
                elif fault=="missing":
                    lines.pop()
                elif fault=="infinity":
                    lines[0] = lines[0].replace(b"0.5",b"1e999")
                else:
                    lines[0] = lines[0].replace(b"false",b"true")
                _replace(path,b"".join(lines))
            self.change({2,12} if fault in ("support","absent") else {12},edit,
                        "support" if fault=="support" else "linux")

    def test_check_changes_nothing(self):
        with self.complete_set() as s:
            path = s.repo/"marker"
            stamp = path.stat()
            os.utime(path,ns=(stamp.st_atime_ns,stamp.st_mtime_ns-10_000_000_000))
            before = _state(s.private_root)
            with patch.object(subject.subprocess,"run",wraps=subprocess.run) as calls:
                self._assert_result(s,s.linux_close,"",set())
            self.assertEqual(_state(s.private_root),before)
            self.assertTrue(calls.called)
            for call in calls.call_args_list:
                self.assertEqual(call.args[0][:2],["git","--no-optional-locks"])

    def test_guide_commands_parse(self):
        text = (ROOT/"tools/TESTING.md").read_text()
        commands = re.findall(r"\x60python3 -B tools/release_check_integration\.py ([^\x60\n]+)\x60",text)
        self.assertEqual([subject.parser().parse_args(shlex.split(line)).action for line in commands],
                         ["plan","check"])
