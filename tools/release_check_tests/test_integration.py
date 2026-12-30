"""Two-host integration tests."""

import contextlib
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
from pathlib import Path
from unittest.mock import patch

_TOOLS = str(Path(__file__).resolve().parents[1])
if _TOOLS not in sys.path:
    sys.path.insert(0,_TOOLS)
from relay_engine.tests.wait_support import wait_until
import release_check_integration as subject
import release_check_isolated as isolated

ROOT = Path(__file__).resolve().parents[2]
FILE = "tools/host_coverage.json"
SERVICE = "relay_engine.tests.test_api_service"
PLAIN = SERVICE + ".ApiServiceTests.test_act_context_names_alpha_notice_post"
SOURCE = "tools/relay_engine/tests/test_api_service.py"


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
