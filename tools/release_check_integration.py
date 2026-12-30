"""Check two-host integration evidence. Do not schedule any test."""

import argparse
import ast
import json
import math
import os
import platform
import pwd
import re
import resource
import runpy
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
import warnings
from hashlib import sha1, sha256
from pathlib import Path

PARTS = ("linux", "mac", "support")
ACTIONS = {'plan': 'reference module linux-out out', 'record': 'plan row commit module part out', 'close': 'plan part out', 'check': 'plan reference linux-close out'}


def _require_row(ok):
    if not ok:
        raise ValueError("invalid coverage row")


def _fields(value, *keys):
    _require_row(type(value) is dict and set(value) == set(keys))


def _word(s):
    return type(s) is str and bool(s.strip()) and not any(c in s for c in "\n\r\0")


def _strings(items, *, empty=False):
    _require_row(type(items) is list and (empty or items) and all(map(_word, items)))
    _require_row(len(set(items)) == len(items))


def _mapping(obj, *, empty=True):
    _require_row(type(obj) is dict and (empty or obj))
    _require_row(all(_word(k) and _word(v) for k, v in obj.items()))


def _shape(row):
    _fields(row, "names", "linux", "env", "mac", "mac_support", "mac_lines", "records", "full_on_mac")
    names, linux = row["names"], row["linux"]
    _fields(names, "count", "sha256")
    _require_row(type(names["count"]) is int and names["count"] > 0)
    _require_row(_word(names["sha256"]) and re.fullmatch("[a-f0-9]{64}", names["sha256"]))
    _fields(linux, "host", "python_min", "lines", "nested_failure", "stdout")
    _require_row(_word(linux["host"]))
    version = linux["python_min"]
    _require_row(type(version) is list and len(version) == 2 and all(type(x) is int and x >= 0 for x in version))
    _mapping(linux["lines"])
    _mapping(linux["nested_failure"])
    _require_row(type(linux["stdout"]) is list)
    for event in linux["stdout"]:
        _fields(event, "test", "keys", "fixed", "times")
        _require_row(_word(event["test"]) and type(event["fixed"]) is dict)
        _strings(event["keys"])
        _strings(event["times"], empty=True)
        fixed, times = set(event["fixed"]), set(event["times"])
        _require_row(not fixed.intersection(times) and fixed | times == set(event["keys"]))
    # A single test can produce multiple events. mac_lines can name a test in mac.
    _fields(row["env"], "PYTHONDONTWRITEBYTECODE", "PYTHONPATH", "PYTHONWARNINGS")
    for name in ("env", "mac", "mac_support", "mac_lines", "records"):
        _mapping(row[name])
    _strings(row["full_on_mac"])
    for name in row["full_on_mac"]:
        _require_row(not name.startswith("/") and all(c not in ("", ".", "..") for c in name.split("/")))


class NoCoverageRow(ValueError):
    """The coverage file is well formed but the requested module has no entry."""


def load_row(raw: bytes, module: str) -> dict:
    import adapter_parts
    doc = adapter_parts._decode(raw)
    _fields(doc, "version", "rows")
    _require_row(type(doc["version"]) is int and doc["version"] == 1)
    rows = doc["rows"]
    _require_row(type(rows) is dict and all(map(_word, rows)))
    for row in rows.values():
        _shape(row)
    if module not in rows:
        raise NoCoverageRow("module has no coverage row")
    return rows[module]


def descriptions(source: bytes, ids: list[str]) -> dict[str, str]:
    """One module at a time. Never load test code to discover its descriptions."""
    tree = ast.parse(source)
    result = {}
    for name in ids:
        _, owner, method = name.rsplit(".", 2)
        classes = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == owner]
        if len(classes) != 1:
            raise ValueError(name)
        methods = [node for node in classes[0].body
                   if isinstance(node, ast.FunctionDef) and node.name == method]
        if len(methods) != 1:
            raise ValueError(name)
        doc = ast.get_docstring(methods[0], clean=False)
        line = doc.strip().split("\n")[0].strip() if doc else ""
        if line:
            if len(line.splitlines()) != 1:
                raise ValueError(name)
            result[name] = line
    return result


def _descriptions(repo, module, approved, ids, support):
    import adapter_parts
    groups = {module: dict.fromkeys(ids)}
    for name in support:
        origin, _, _ = name.rsplit(".", 2)
        groups.setdefault(origin, {})[name] = None
    result = {}
    for origin, names in groups.items():
        if not all(part.isidentifier() for part in origin.split(".")):
            raise ValueError("invalid module")
        path = repo/approved.file if origin == module else repo/"tools"/(origin.replace(".", "/") + ".py")
        result.update(descriptions(adapter_parts._bytes(path), list(names)))
    return result


def _coverage(repo, module, raw, reasons, docs=None):
    import release_check_isolated as isolated
    if raw is None:
        reasons[2] = "invalid coverage row"
        return None, None
    try:
        row = load_row(raw, module)
    except NoCoverageRow:
        reasons[2] = "module has no coverage row"
        return None, None
    except ValueError:
        reasons[2] = "invalid coverage row"
        return None, None
    approved = isolated.APPROVED.get(module)
    if approved is None:
        reasons[3] = "module absent from APPROVED"
        return row, None
    try:
        ids = isolated.expected_ids(module, approved, repo)
    except (ValueError, SyntaxError, FileNotFoundError):
        reasons[3] = "source names unavailable"
        return row, None
    signature = sha256("".join(name + "\n" for name in ids).encode()).hexdigest()
    if row["names"] != dict(count=len(ids), sha256=signature):
        reasons[3] = "source count or digest differs"
    try:
        found = _descriptions(repo, module, approved, ids, row["mac_support"])
        if docs is not None:
            docs.update(found)
    except (ValueError, SyntaxError, FileNotFoundError):
        reasons.setdefault(3, "source description unavailable")
    mac = row["mac"]
    if [name for name in ids if name in mac] != list(mac) or set(ids).intersection(row["mac_support"]):
        reasons[4] = "Mac selection differs"
    return row, ids


def _git(repo, *args, allowed=(0,)):
    p = subprocess.run(["git", "--no-optional-locks", "--no-lazy-fetch", "--no-replace-objects", *args],
                       env={k:v for k,v in os.environ.items() if not k.startswith("GIT_")},
                       cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    if p.returncode not in allowed:
        raise RuntimeError("Git read failed")
    return p


def _commit(repo, name, *, candidate=False):
    if not candidate and not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", name):
        return None
    result = _git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", name+"^{commit}", allowed=(0,1))
    if result.returncode:
        return None
    oid = result.stdout.decode("ascii").strip()
    if not candidate and name != oid:
        return None
    return oid, _git(repo, "rev-parse", oid+"^{tree}").stdout.decode("ascii").strip()


def _triggers(repo, commit, paths):
    stream = _git(repo, "--literal-pathspecs", "ls-tree", "-z", "-r", commit, "--", *paths).stdout
    entries = {}
    for item in stream.split(b"\0"):
        if not item:
            continue
        meta, name = item.split(b"\t", 1)
        mode, kind, blob = meta.split()
        if mode not in (b"100644", b"100755") or kind != b"blob":
            return None
        entries[name.decode("utf-8")] = (mode, kind, blob)
    return entries if set(entries) == set(paths) else None


def _common(repo, reference, module, docs=None):
    import adapter_parts
    reasons = {}
    head = _commit(repo, "HEAD", candidate=True)
    if not head or _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout:
        reasons[1] = "candidate missing or not clean"
    try:
        raw = adapter_parts._bytes(repo/"tools/host_coverage.json")
    except (FileNotFoundError, ValueError):
        raw = None
    row, ids = _coverage(repo, module, raw, reasons, docs)
    ref = _commit(repo, reference)
    if not ref or (head and (head[0] == ref[0] or head[1] == ref[1] or
                            _git(repo, "merge-base", "--is-ancestor", ref[0], head[0], allowed=(0,1)).returncode)):
        reasons[5] = "invalid reference"
    if row is not None and head and ref:
        paths = row["full_on_mac"]
        previous = _triggers(repo, ref[0], paths)
        current = _triggers(repo, head[0], paths)
        if previous is None or current is None or previous != current:
            reasons[6] = "trigger absent or changed"
    return reasons, head, row, ids, raw


def _plan_inputs(repo, reference, module, linux_out, out):
    repo = Path(repo).resolve(strict=True)
    out = Path(out)
    reasons, head, row, ids, raw = _common(repo, reference, module)
    if os.path.lexists(out) or out.resolve().is_relative_to(repo) or not Path(linux_out).is_absolute():
        reasons[7] = "invalid output path"
    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    if hard != resource.RLIM_INFINITY and hard < 2048:
        reasons[8] = "open-file limit below 2048"
    return reasons, head, row, ids, raw


class PlanRefusal(Exception):
    def __init__(self, reasons):
        self.lines = [f"{n}: {reasons[n]}" for n in sorted(reasons)]
        super().__init__("\n".join(self.lines))


def plan(repo, reference, module, linux_out, out):
    reasons, head, row, ids, raw = _plan_inputs(repo, reference, module, linux_out, out)
    if reasons:
        raise PlanRefusal(reasons)
    return _write_plan(head, reference, module, linux_out, out, row, ids, sha256(raw).hexdigest())


def _selection(ids, row):
    return dict(linux=list(ids), mac=list(row["mac"]), support=list(row["mac_support"]))


def _write_plan(head, reference, module, linux_out, out, row, ids, digest):
    import adapter_parts
    out = Path(out).resolve()
    spec = dict(commit=head[0], tree=head[1], reference=reference, module=module, row=digest,
                names=_selection(ids, row), linux_out=str(linux_out), out=str(out),
                host=platform.node(), interpreter=sys.executable, PATH=os.environ["PATH"],
                LANG=os.getenv("LANG"), LC_ALL=os.getenv("LC_ALL"))
    if any(not _word(v) for v in spec.values() if isinstance(v,str) and v):
        raise ValueError("unsupported command text")
    out.mkdir(mode=0o700)
    adapter_parts._save(out/"plan.json", spec)
    return sha256(adapter_parts._bytes(out/"plan.json")).hexdigest()


def _folder(spec, part):
    return Path(spec["linux_out"]) if part == "linux" else Path(spec["out"])/part


def _settings(spec, part):
    fields = dict(PATH="/usr/bin:/bin", LANG="C.UTF-8", LC_ALL="C.UTF-8") if part == "linux" else spec
    return {**spec["env"], **{k:fields[k] for k in ("PATH","LANG","LC_ALL") if fields[k] is not None},
            "PYTHONNOUSERSITE":"1"}


def _command(spec, digest, part):
    folder = _folder(spec, part)
    python = "/usr/bin/python3" if part == "linux" else spec["interpreter"]
    base = [python, "-s", "-B"]
    program = [*base, "tools/release_check_integration.py"]
    argv = ["/usr/bin/env", "-i", *(f"{k}={v}" for k,v in _settings(spec,part).items()),
            *program, "record", "--plan", digest, "--row", spec["row"], "--commit", spec["commit"],
            "--module", spec["module"], "--part", part, "--out", str(folder)]
    guard = [*base, "tools/release-check.py", "guarded", "--out", str(folder/"guard"), "--", *argv]
    close_cmd = [*program, "close", "--plan", digest, "--part", part, "--out", str(folder)]
    limit = "" if part == "linux" else "ulimit -S -n 256 && "
    q = lambda p: shlex.quote(str(p))
    line = (f"(umask 022 && mkdir -m 700 {q(folder)} && {{ if {limit}{shlex.join(guard)} "
            f"</dev/null >{q(folder/'stdout')} 2>{q(folder/'stderr')}; then code=0; else code=$?; fi; "
            f"lost=0; printf '%s\\n' \"$code\" >{q(folder/'exit')} || lost=1; "
            f"{shlex.join(close_cmd)} && exit \"$lost\"; }})")
    return line, argv


def derive_commands(plan: dict, digest: str) -> list[str]:
    if "env" not in plan:
        row = load_row(Path("tools/host_coverage.json").read_bytes(), plan["module"])
        plan = dict(plan, env=row["env"])
    return [_command(plan, digest, part)[0] for part in PARTS]


def _plan_action(repo, reference, module, linux_out, out):
    import adapter_parts
    try:
        digest = plan(repo, reference, module, linux_out, out)
    except PlanRefusal as refusal:
        for line in refusal.lines:
            print(line, file=sys.stderr)
        return 1
    spec = adapter_parts._read(Path(out)/"plan.json")
    row = load_row(adapter_parts._bytes(Path(repo)/"tools/host_coverage.json"), module)
    print(digest, reference, *derive_commands(dict(spec, env=row["env"]), digest), sep="\n")
    return 0


def _walk(folder):
    for path in sorted(folder.iterdir()):
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            yield from _walk(path)
        elif stat.S_ISREG(mode):
            yield path
        else:
            raise ValueError("unsupported file type")


def source_list(root: Path, folders=None) -> dict:
    """Record regular files and the root names, without following links."""
    root = Path(root)
    names = sorted(p.name for p in root.iterdir() if p.name not in {".git",".remote-run-stamp"})
    files = {}
    for folder in names if folders is None else folders:
        if Path(folder).is_absolute() or ".." in Path(folder).parts or not Path(folder).parts:
            raise ValueError("invalid folder")
        path = root
        for component in Path(folder).parts:
            path /= component
            if path.is_symlink():
                raise ValueError("link in source")
        for p in _walk(path) if path.is_dir() else [path]:
            mode = p.lstat().st_mode
            if not stat.S_ISREG(mode):
                raise ValueError("unsupported source")
            data = p.read_bytes()
            oid = sha1(b"blob %d\0" % len(data)+data).hexdigest()
            files[p.relative_to(root).as_posix()] = [format(mode,"06o"),oid]
    return dict(root=names, files=files)


def host_fields() -> dict:
    python = shutil.which("python3")
    return dict(host=platform.node(),system=platform.system(),machine=platform.machine(),
                release=platform.release(),interpreter=sys.executable,version=list(sys.version_info[:3]),
                python3=os.path.realpath(python) if python else None,
                executable=os.path.realpath(sys.executable))


def _filters():
    return [[action, getattr(message,"pattern",None), category.__module__+"."+category.__qualname__,
             getattr(module,"pattern",None), line] for action,message,category,module,line in warnings.filters]


def _resource_error():
    with warnings.catch_warnings():
        try:
            warnings.warn("filter probe",ResourceWarning)
        except ResourceWarning:
            return True
        return False


def _snapshot(names, part):
    extras = os.environ.keys()-names
    permitted = {"__CF_USER_TEXT_ENCODING","LC_CTYPE"} if part != "linux" else set()
    values = {key:os.environ[key] for key in names | (extras & permitted) if key in os.environ}
    return dict(source=source_list(Path.cwd(),["tools"]), host=host_fields(),
                settings=values, extra=sorted(extras-permitted), filters=_filters(),
                resource_error=_resource_error(), limits=list(resource.getrlimit(resource.RLIMIT_NOFILE)))


def _no_cache(root):
    def visit(folder):
        for path in folder.iterdir():
            if path.is_symlink() or path.name.endswith(".pyc") or path.name=="__pycache__":
                raise ValueError("unclean tools directory")
            if path.is_dir():
                visit(path)
    visit(root)


def _private_fields(folder, out, marker, run, user):
    return dict(HOME=str(folder/"home"), TMPDIR=str(folder/"tmp"), USER=user, LOGNAME=user,
                RELAY_ENGINE_RESULTS_ROOT=str(out/"results"), RELAY_ENGINE_MATRIX_RUN=run,
                ADT_RELEASE_STEP=marker)


def _directory_id(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("unexpected private directory")
    return info.st_dev, info.st_ino


def _undo_setup(folder, owned):
    # An unverified parent makes every path through it unsafe.
    failed = False
    for path in reversed(owned):
        try:
            if _directory_id(folder) != owned[folder]:
                return False
            if _directory_id(path) != owned[path]:
                failed = True
                continue
            path.rmdir()
        except (OSError, ValueError):
            failed = True
    return bool(owned) and not failed


def record(args) -> int:
    try:
        _no_cache(Path("tools"))
    except ValueError:
        print("old bytecode or link below tools",file=sys.stderr)
        return 2
    if not sys.dont_write_bytecode:
        print("bytecode writing is enabled", file=sys.stderr)
        return 2
    if not sys.flags.no_user_site:
        print("user site is enabled", file=sys.stderr)
        return 2
    raw = Path("tools/host_coverage.json").read_bytes()
    if sha256(raw).hexdigest() != args.row:
        print("coverage digest differs",file=sys.stderr)
        return 2
    out = Path(args.out)
    parent = "/private/tmp" if sys.platform == "darwin" else "/tmp"
    owned = {}
    transferred = False
    folder = Path(tempfile.mkdtemp(dir=parent))
    try:
        owned[folder] = _directory_id(folder)
        for path in (folder/"home", folder/"tmp"):
            path.mkdir(mode=0o700)
            owned[path] = _directory_id(path)
        (out/"results").mkdir(mode=0o700)
        marker = uuid.uuid4().hex
        private = _private_fields(folder,out,marker,str(uuid.uuid4()),pwd.getpwuid(os.getuid()).pw_name)
        os.environ.update(private)
        tempfile.tempdir = None
        if tempfile.gettempdir() != private["TMPDIR"]:
            print("private temporary directory is inactive", file=sys.stderr)
            return 2
        import adapter_parts
        import unittest_timing
        row = load_row(raw,args.module)
        names = set(private) | set(row["env"]) | {"PATH","PYTHONNOUSERSITE","LANG","LC_ALL"}
        start = dict(plan=args.plan, row=args.row, commit=args.commit, module=args.module, part=args.part,
                     pid=os.getpid(), pgid=os.getpgrp(), marker=marker, private=str(folder),
                     **_snapshot(names,args.part))
        adapter_parts._save(out/"start.json",start)
        transferred = True
    finally:
        if not transferred and not _undo_setup(folder, owned):
            print("private folder remains", folder, file=sys.stderr)
    soft, hard = start["limits"]
    if sys.platform=="darwin" and (soft != 256 or hard < 2048):
        print("invalid macOS file limits", file=sys.stderr)
        return 2
    created = []
    def note(event, values):
        if event == "tempfile.mkdtemp":
            created.append(os.path.abspath(os.fsdecode(values[0])))
    sys.addaudithook(note)
    tests = {"linux":[args.module],"mac":list(row["mac"]),"support":list(row["mac_support"])}
    # The timing header retains sys.argv. Keep the actual process arguments out of it.
    saved = sys.argv
    try:
        sys.argv = ["unittest"]
        code = unittest_timing.main(["--record",str(out/"timing.jsonl"),"--run",args.plan,
            "--step",args.part,"--worker","1","--revision",args.commit,"--","python3","-m","unittest",
            "-v",*tests[args.part]])
    finally:
        sys.argv = saved
    leftovers = [name for name in created if os.path.lexists(name)]
    if all(p.is_dir() and not p.is_symlink() and not any(p.iterdir()) for p in (folder/"home",folder/"tmp")):
        (folder/"home").rmdir()
        (folder/"tmp").rmdir()
        if not any(folder.iterdir()):
            folder.rmdir()
    if os.path.lexists(folder):
        leftovers.append(str(folder))
    adapter_parts._save(out/"end.json",dict(exit=code,folders=created,findings=leftovers,
                                             **_snapshot(names,args.part)))
    if leftovers:
        print("temporary directories remain", file=sys.stderr)
        return 2
    if code == 2:
        print("test runner returned exit 2", file=sys.stderr)
    return code


def marked(marker: str) -> list[int]:
    """Only exec-time environments are visible. Fork alone and record itself can be invisible."""
    if not _word(marker):
        raise ValueError("missing marker")
    listing = runpy.run_path(str(Path(__file__).with_name("release-check.py")))["_listing"]
    return sorted(pid for pid, _, values in listing() if marker.encode() in values)


def _members(group):
    try:
        result = subprocess.run(["/bin/ps","-axww","-o","pid=,pgid=,stat="],capture_output=True,
                                stdin=subprocess.DEVNULL,timeout=10)
        if result.returncode or result.stderr:
            return None
        entries = {}
        for line in result.stdout.decode("ascii").splitlines():
            pid, pgid, status = line.split()
            if not (pid.isdecimal() and pgid.isdecimal() and int(pid)>0 and int(pid) not in entries
                    and re.fullmatch(r"[RSDITUZXW][A-Za-z0-9+<=>-]*",status)):
                return None
            entries[int(pid)] = (int(pgid),status)
        if 1 not in entries or entries[os.getpid()][0] != os.getpgrp():
            return None
        return [[pid,s] for pid,(g,s) in sorted(entries.items()) if g == group]
    except (KeyError,OSError,ValueError,subprocess.SubprocessError):
        return None


def group_state(group: int) -> dict:
    """Darwin can deny a query for an unreaped child. ps can omit live members."""
    if type(group) is not int or group <= 1:
        raise ValueError("invalid process group")
    first,state,members = "exists","present",None
    try:
        os.killpg(group,0)
    except ProcessLookupError:
        first,state = "no-such-group","gone"
    except PermissionError:
        first,state = "permission-denied","error"
        if sys.platform == "darwin":
            members = _members(group)
    except (OSError,OverflowError):
        first,state = "other","error"
    return dict(first=first,state=state,members=members)


def _files(folder):
    import adapter_parts
    return {p.relative_to(folder).as_posix(): sha256(adapter_parts._bytes(p)).hexdigest()
            for p in _walk(folder) if p != folder/"close.json"}


def close(part_dir, digest, part) -> int:
    import adapter_parts
    folder = Path(part_dir)
    target = folder/"close.json"
    if os.path.lexists(target):
        return 1
    findings = []
    def read(name):
        try:
            obj = adapter_parts._read(folder/name)
            if isinstance(obj,dict):
                return obj
        except (OSError,ValueError):
            pass
        findings.append("missing or invalid "+name)
        return {}
    child = read("guard/guarded-child.json")
    start, end = read("start.json"), read("end.json")
    try:
        stored = adapter_parts._bytes(folder/"exit")
        if stored != b"0\n":
            findings.append("nonzero or invalid exit")
    except (OSError,ValueError):
        findings.append("missing exit")
    group = child.get("pgid")
    try:
        answer = group_state(group)
    except ValueError:
        answer = dict(state="error",first="other",members=None)
    if answer["state"] != "gone":
        findings.append("group not gone")
    marker = start.get("marker")
    if not _word(marker):
        findings.append("missing marker")
    else:
        try:
            findings.extend(f"marked process {pid}" for pid in marked(marker))
        except (OSError,ValueError,subprocess.SubprocessError):
            findings.append("process list failed")
    if start.get("plan")!=digest or start.get("part")!=part:
        findings.append("wrong start")
    if (start.get("pid"),start.get("pgid")) != (child.get("pid"),group):
        findings.append("wrong child")
    if not _word(start.get("private")) or os.path.lexists(start["private"]):
        findings.append("private folder")
    if end.get("findings") != [] or not isinstance(end.get("folders"),list) or any(
            not _word(name) or os.path.lexists(name) for name in end["folders"]):
        findings.append("temporary folders")
    try:
        files = _files(folder)
    except (ValueError,OSError):
        files = {}
        findings.append("invalid files")
    adapter_parts._save(target,dict(plan=digest,part=part,host=platform.node(),marker=marker,
        pid=child.get("pid"),group=dict(group=group,**answer),findings=findings,files=files))
    print(*findings,sha256(target.read_bytes()).hexdigest(),sep="\n")
    return int(bool(findings))


def _cohort(ids):
    raw = (json.dumps(list(ids), separators=(",", ":"), allow_nan=False) + "\n").encode()
    return f"{len(ids)}:{sha256(raw).hexdigest()}"


def _tested_names_match(lines, expected):
    """The name and occurrence checks of requirement 8, after structural checks."""
    expected = tuple(expected)
    digest = _cohort(expected)
    if not lines or lines[0]["kind"] != "header" or lines[-1]["kind"] != "footer":
        return False
    if lines[0]["cohort"] != digest or lines[-1]["executed"] != digest:
        return False
    if any(event["cohort"] != digest for event in lines):
        return False
    outer = [r for r in lines if r["kind"] == "test" and r["role"] == "outer"]
    return (tuple(r["id"] for r in outer) == expected
            and all(type(r["occurrence"]) is int and r["occurrence"] == 1
                    and r["outcome"] == "ok" for r in outer))


def _guard_status_matches(result, stored, end_exit):
    """The status subset of requirement 3. Keep the full guard shape and seal checks."""
    return (stored == b"0\n" and "error" in result and result["error"] is None
            and all(type(value) is int and value == 0
                    for value in (result.get("exit"),result.get("command_exit"),end_exit)))


def _expected_stderr(raw, expected, descriptions, forms):
    """Requirement 10 for stderr. The expected list is never taken from timing rows."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    lines = iter(text.split("\n"))
    for name in expected:
        prefix = name.rsplit(".", 1)[1] + " (" + name + ")"
        if name in descriptions:
            if next(lines, None) != prefix:
                return False
            prefix = descriptions[name]
        prefix += " ... "
        line = next(lines, None)
        if line is None or not line.startswith(prefix):
            return False
        result = line[len(prefix):]
        if name in forms:
            if re.fullmatch(forms[name], result) is None or next(lines, None) != "ok":
                return False
        elif result != "ok":
            return False
    if next(lines, None) != "" or next(lines, None) != "-" * 70:
        return False
    count = len(expected)
    noun = "test" if count == 1 else "tests"
    summary = next(lines, "")
    if not re.fullmatch(rf"Ran {count} {noun} in [0-9]+(?:\.[0-9]+)?s", summary):
        return False
    return list(lines) == ["", "OK", ""]


def _no_findings(end_findings, close_findings):
    """Requirement 13, after validating the end and close records."""
    return end_findings == [] and close_findings == []


def _tree(repo,commit):
    raw = _git(repo,"ls-tree","-rz",commit).stdout
    files, root = {}, set()
    for line in raw.split(b"\0"):
        if not line:
            continue
        spec, name = line.split(b"\t",1)
        mode, kind, oid = spec.decode("ascii").split()
        name = name.decode("utf-8")
        root.add(name.split("/",1)[0])
        if name.startswith("tools/"):
            if kind!="blob" or mode not in ("100644","100755"):
                raise ValueError("unsupported mode")
            files[name]=[mode,oid]
    return dict(root=sorted(root),files=files)


def _seconds(value):
    return type(value) in (float,int) and value>=0 and (type(value) is int or math.isfinite(value))


def _events(raw):
    import adapter_parts
    return [adapter_parts._decode(line) for line in raw.removesuffix(b"\n").split(b"\n")] if raw else []


def _stdout(raw, spec):
    import adapter_parts
    events = _events(raw)
    if len(events)!=len(spec):
        return False
    for event,want in zip(events,spec):
        if (type(event) is not dict or set(event)!=set(want["keys"])
                or not adapter_parts._same({k:event[k] for k in want["fixed"]},want["fixed"])
                or not all(_seconds(event[k]) for k in want["times"])):
            return False
    return True


def _signals(raw):
    rows = _events(raw)
    return len(rows)==2 and all(set(obj)=={"first","seconds","timed_out"} and obj["first"]==name
        and obj["timed_out"] is False and _seconds(obj["seconds"])
        for obj,name in zip(rows,("SIGTERM","SIGINT")))


def _limits(start,end,err,part):
    values = start["limits"]
    if values!=end["limits"] or not all(type(i) is int for i in values+end["limits"]):
        return False
    soft,hard = values
    if part!="linux" and (soft!=256 or hard<2048):
        return False
    if part=="support":
        return True
    # A missing or misplaced diagnostic belongs to 10. Check the numbers when present.
    found = re.findall(rb"test_connection_bound: soft=(-?\d+) hard=(-?\d+) open=(-?\d+) needed=(-?\d+) effective=(-?\d+)(?=\n)",err)
    if not found:
        return True
    for fields in found:
        a,b,opened,needed,effective = map(int,fields)
        if (a,b)!=(soft,hard) or opened<0 or needed!=opened+288:
            return False
        if part=="mac":
            if effective!=needed:
                return False
        elif soft==-1:
            if hard!=-1 or effective!=-1:
                return False
        elif soft<0 or effective!=max(soft,needed) or hard!=-1 and hard<effective:
            return False
    return True


def _host(spec,part,row,start,end):
    host = start["host"]
    if host!=end["host"] or not host["python3"] or host["python3"]!=host["executable"]:
        return False
    if not all(_word(host[key]) for key in ("system","host","machine","release","interpreter")):
        return False
    version = host["version"]
    if len(version)!=3 or any(type(n) is not int or n<0 for n in version):
        return False
    if part=="linux":
        return (host["host"]==row["linux"]["host"] and host["system"]=="Linux"
                and host["interpreter"]=="/usr/bin/python3" and version[:2]>=row["linux"]["python_min"])
    return (host["host"]==spec["host"] and host["system"]=="Darwin"
            and host["interpreter"]==spec["interpreter"])


def _environment(spec,part,start,end):
    folder = Path(start["private"])
    parent = Path("/tmp" if part=="linux" else "/private/tmp")
    if folder.parent!=parent or folder.name in ("",".",".."):
        return False
    settings = start["settings"]
    run,user = settings["RELAY_ENGINE_MATRIX_RUN"],settings["USER"]
    if str(uuid.UUID(run))!=run or not _word(user):
        return False
    want = {**_settings(spec,part),**_private_fields(folder,_folder(spec,part),start["marker"],run,user)}
    allowed = set()
    if part!="linux":
        allowed.add("__CF_USER_TEXT_ENCODING")
        if spec["LANG"] is None and spec["LC_ALL"] is None:
            allowed.add("LC_CTYPE")
    for snap in (start,end):
        got = snap["settings"]
        if snap["extra"]!=[] or got.keys()-allowed != want.keys() or any(got[k]!=v for k,v in want.items()):
            return False
        if snap["resource_error"] is not True or not snap["filters"]:
            return False
        for action,message,category,module,line in snap["filters"]:
            if category in ("builtins.ResourceWarning","builtins.Warning","builtins.Exception","builtins.BaseException"):
                if action!="error":
                    return False
                if message is None and module is None and line==0:
                    break
        else:
            return False
    return True


def _structure(folder,lines,digest,part,commit,pid):
    import unittest_timing
    path = folder/"timing.jsonl"
    identity = dict(run=digest,step=part,revision=commit,pid=pid,worker="1")
    return (not os.path.lexists(str(path)+".partial") and unittest_timing.read(path).verdict=="complete"
            and lines[0]["kind"]=="header" and lines[-1]["kind"]=="footer"
            and lines[-1]["status"]=="ok"
            and all(r["kind"] in ("test","between","subtest") for r in lines[1:-1])
            and all(type(r["pid"]) is int and all(r[k]==v for k,v in identity.items()) for r in lines))


def _names(lines,expected):
    if not _tested_names_match(lines,expected):
        return False
    previous = (0,-1)
    seen = {}
    for r in lines:
        if r["kind"] in ("missing","fixture-error"):
            return False
        if r["kind"]=="subtest":
            k = (r["case"],r["id"],r["occurrence"])
            if type(r["index"]) is not int or r["outcome"]!="ok":
                return False
            seen.setdefault(k,[]).append(r["index"])
        if r["kind"]=="test":
            key = (r["case"],r["id"],r["occurrence"])
            subs = r["subtests"]
            if (type(subs["count"]) is not int or subs["count"]<0 or subs["failed"]!=0
                    or sorted(seen.pop(key,[]))!=list(range(1,subs["count"]+1))):
                return False
            if r["role"]=="outer":
                if (type(r["case"]) is not int or type(r["start_ns"]) is not int
                        or previous[0]>=r["case"] or previous[1]>=r["start_ns"]):
                    return False
                previous = r["case"],r["start_ns"]
    return not seen


def _nested(lines,want):
    cases = {}
    inner = []
    for r in lines:
        if r["kind"]!="test":
            continue
        nested = r["nested"]
        if r["role"]=="outer":
            if r["parent"] is not None or r["depth"]!=0:
                return False
            cases[r["id"]] = {k:r[k] for k in ("case","id","occurrence")}
            if r["id"] in want:
                if nested!=dict(count=1,expected=None):
                    return False
            elif nested["count"]!=0:
                return False
        elif (r["role"]!="nested" or r["depth"]!=1 or r["outcome"]!="fail"
                or r["occurrence"]!=1 or nested["count"]!=0):
            return False
        else:
            inner.append((r["id"],r["parent"]))
    return inner==[(child,cases[parent]) for parent,child in want.items()]


def _expected_files(records):
    return {"start.json","end.json","stdout","stderr","exit","timing.jsonl","timing.jsonl.top30.json",
            "guard/guarded-child.json","guard/result.json","guard/seal-before.json","guard/seal-after.json",
            *("results/"+name for name in records)}


def _guard(folder,argv,child,start,end):
    import adapter_parts
    accepted = adapter_parts._receipts(folder,argv,False)
    return (child==accepted and (child["pid"],child["pgid"])==(start["pid"],start["pgid"])
            and _guard_status_matches(adapter_parts._read(folder/"guard/result.json"),
                                      adapter_parts._bytes(folder/"exit"),end["exit"]))


def _clean(receipt,start,end,part,digest,expected_host):
    marker = start["marker"]
    return (_word(marker) and re.fullmatch("[0-9a-f]{32}",marker) and receipt["marker"]==marker
            and receipt["plan"]==digest and receipt["part"]==part and receipt["host"]==expected_host
            and receipt["pid"]==start["pid"] and receipt["group"]==dict(group=start["pgid"],
                state="gone",first="no-such-group",members=None)
            and isinstance(end["folders"],list) and all(_word(p) for p in end["folders"])
            and _no_findings(end["findings"],receipt["findings"]))


def _part(folder,part,spec,row,digest,linux_close,tree,docs):
    import adapter_parts
    bad = set()
    def require(n,fn):
        try:
            if fn():
                return
        except (OSError,ValueError,KeyError,IndexError,TypeError,AttributeError,OverflowError):
            pass
        bad.add(n)
    files = _files(folder)
    records = list(row["records"].values()) if part!="support" else []
    receipt = adapter_parts._read(folder/"close.json")
    require(2,lambda: files==receipt["files"] and set(files)==_expected_files(records)
            and (part!="linux" or sha256(adapter_parts._bytes(folder/"close.json")).hexdigest()==linux_close))
    def raw(name):
        return adapter_parts._bytes(folder/name) if name in files else b""
    def obj(name):
        return adapter_parts._decode(raw(name))
    start,end,child = map(obj,("start.json","end.json","guard/guarded-child.json"))
    _,argv = _command(spec,digest,part)
    require(1,lambda: all(start[k]==spec[k] for k in ("row","module","commit"))
            and start["plan"]==digest and start["part"]==part)
    require(3,lambda: _guard(folder,argv,child,start,end))
    require(4,lambda: start["source"]==end["source"]==tree)
    require(5,lambda: _host(spec,part,row,start,end))
    require(6,lambda: _environment(spec,part,start,end))
    try:
        lines = _events(raw("timing.jsonl"))
    except ValueError:
        lines = []
    require(7,lambda: _structure(folder,lines,digest,part,spec["commit"],child["pid"]))
    require(8,lambda: _names(lines,spec["names"][part]))
    require(9,lambda: _nested(lines,row["linux"]["nested_failure"] if part=="linux" else {}))
    forms = dict(linux=row["linux"]["lines"],mac=row["mac_lines"],support={})[part]
    require(10,lambda: _expected_stderr(raw("stderr"),spec["names"][part],docs,forms)
            and _stdout(raw("stdout"),row["linux"]["stdout"] if part=="linux" else []))
    require(11,lambda: _limits(start,end,raw("stderr"),part))
    require(12,lambda: all(_signals(raw("results/"+name)) for name in records)
            and (part!="support" or not any(k.startswith("results/") for k in files)))
    expected_host = row["linux"]["host"] if part=="linux" else spec["host"]
    require(13,lambda: _clean(receipt,start,end,part,digest,expected_host))
    return bad


def check(repo, out, digest, reference, linux_close) -> list[str]:
    import adapter_parts
    repo,out = Path(repo),Path(out).resolve()
    refused = {}
    def note(n,part):
        refused.setdefault(n,[]).append(part)
    def lines():
        return [f"{n}: {', '.join(refused[n])} failed requirement {n}" for n in sorted(refused)]
    try:
        if {p.name for p in out.iterdir()}!={"plan.json",*PARTS}:
            note(2,"order")
        data = adapter_parts._bytes(out/"plan.json")
        spec = adapter_parts._decode(data)
        module = spec["module"]
        docs = {}
        reasons,head,row,ids,raw = _common(repo,reference,module,docs)
        if (sha256(data).hexdigest()!=digest or spec["reference"]!=reference):
            note(1,"order")
            return lines()
        if (reasons
                or spec["out"]!=str(out) or not Path(spec["linux_out"]).is_absolute()
                or spec["commit"]!=head[0] or spec["tree"]!=head[1]
                or spec["row"]!=sha256(raw).hexdigest() or spec["names"]!=_selection(ids,row)
                or set(spec)!={"reference","out","linux_out","commit","tree","module","row","names",
                              "host","interpreter","PATH","LANG","LC_ALL"}):
            note(1,"order")
        if not head or reasons or not ids:
            return lines()
        tree = _tree(repo,head[0])
        spec.update(env=row["env"],names=_selection(ids,row))
    except (ValueError,KeyError,TypeError,AttributeError,OSError):
        note(1,"order")
        return lines()
    for part in PARTS:
        try:
            adapter_parts._directory(out/part)
            bad = _part(out/part,part,spec,row,digest,linux_close,tree,docs)
        except (ValueError,KeyError,TypeError,AttributeError,OSError):
            bad = {2}
        for n in bad:
            note(n,part)
    return lines()


def parser():
    root = argparse.ArgumentParser(allow_abbrev=False)
    actions = root.add_subparsers(required=True, dest="action")
    for action, names in ACTIONS.items():
        sub = actions.add_parser(action, allow_abbrev=False)
        for name in names.split():
            sub.add_argument("--"+name, required=True, choices=PARTS if name=="part" else None)
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        out = Path(args.out)
        if args.action == "plan":
            return _plan_action(Path.cwd(),args.reference,args.module,args.linux_out,out)
        if args.action == "record":
            return record(args)
        if args.action == "close":
            return close(out,args.plan,args.part)
        reasons = check(Path.cwd(),out,args.plan,args.reference,args.linux_close)
        if reasons:
            print(*reasons,sep="\n",file=sys.stderr)
            return 1
        print(args.plan,args.reference,sep="\n")
        return 0
    except Exception as exc:
        print("integration action failed", type(exc).__name__, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
