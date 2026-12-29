"""Plan and verify all parts of test-adapter.sh. Never schedule or repeat a part."""

import argparse
import hashlib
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


PRIVATE_PARENT = Path("/private/tmp")
SCRIPT = Path("tools/adapters/claude-code/test-adapter.sh")
REFERENCES = {
    "a1f5d34ec7d45242fe4ac4797deb04f46618cb75dcede118d9bb373732b35489": (
        138, "b307a1f525321d2e5f1181ebed1f08ab35cfeea01ccaf2311c7a2b5cae5527d5"),
}
SEAL_MESSAGE = "approval seal metadata changed"
ENV_KEYS = ("PATH", "LANG", "USER", "LOGNAME")
STAGES = ("before", "client", "after")


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _bytes(path):
    _require(stat.S_ISREG(path.lstat().st_mode), f"expected a regular file: {path}")
    return path.read_bytes()


def _unique(items):
    result = {}
    for key, value in items:
        _require(key not in result, f"repeated key: {key}")
        result[key] = value
    return result


def _invalid(word):
    raise ValueError(f"invalid JSON number: {word}")


def _decode(data):
    return json.loads(data.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid)


def _read(path):
    return _decode(_bytes(path))


def _save(path, obj):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(obj, stream, indent=2, sort_keys=True)
        stream.write("\n")


def _fields(obj, *keys):
    _require(isinstance(obj, dict) and set(obj) == set(keys), f"expected fields {keys}")


def _same(left, right):
    # JSON equality must distinguish false, 0 and 0.0, including inside lists.
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def _directory(path):
    info = path.lstat()
    _require(stat.S_ISDIR(info.st_mode), f"expected a real directory: {path}")
    return info


def _identity(path):
    info = _directory(path)
    _require(stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == os.getuid(),
             "private directory permissions")
    return [info.st_dev, info.st_ino]


def _git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
        cwd=repo, env=env, text=True, timeout=60).rstrip("\n")


def _checkout(repo):
    _require(Path(_git(repo, "rev-parse", "--show-toplevel")).resolve() == repo,
             "start at the checkout root")
    _require(not _git(repo, "status", "--porcelain", "--untracked-files=all", "--", "tools"),
             "changes below tools")
    return dict(commit=_git(repo, "rev-parse", "HEAD"), tree=_git(repo, "rev-parse", "HEAD^{tree}"),
                script=_sha(_bytes(repo / SCRIPT)))


def _lines(script):
    rows = []
    for line in _bytes(script).decode("utf-8").splitlines():
        match = re.search(r"\bpython3 (?:-B )?-m unittest (.+?)(?:\s+\d?>|$)", line)
        if match:
            names = match[1].split()
            _require(names and all(re.fullmatch(r"\w+(?:\.\w+)*", n) for n in names),
                     "unrecognized unittest command")
            rows.append(tuple(names))
    _require(len(rows) == 3, "expected three unittest commands")
    flat = sum(rows, ())
    _require(len(flat) == len(set(flat)), "repeated unittest module")
    return rows


def parts(script: Path) -> list[tuple[str, ...]]:
    first, second, last = _lines(script)
    return [(), first, second, *((module,) for module in last)]


def _programs(path):
    _require(all(os.path.isabs(p) for p in path.split(os.pathsep)), "PATH must have absolute entries")
    result = {}
    for name in ("python3", "bash", "git"):
        found = shutil.which(name, path=path)
        _require(found, f"no {name} on PATH")
        result[name] = str(Path(found).resolve(strict=True))
    return result


def _env(plan, tag, python=True):
    root = Path(plan["root"]) / tag
    tmp = str(root / "tmp")
    env = dict(plan["env"], HOME=str(root / "home"), TMPDIR=tmp, TEMP=tmp, TMP=tmp,
               PYTHONDONTWRITEBYTECODE="1")
    if python:
        env["PYTHONPATH"] = str(Path(plan["repo"]) / "tools")
    return env


def _names(modules):
    """Run in a separate interpreter. A loader error is not a test name."""
    def collect(suite):
        if isinstance(suite, unittest.TestSuite):
            for item in suite:
                yield from collect(item)
        else:
            yield suite.id()

    loader = unittest.TestLoader()
    names = list(collect(loader.loadTestsFromNames(modules)))
    _require(not loader.errors, str(loader.errors))
    for module in modules:
        origin = Path(sys.modules[module].__file__).resolve(strict=True)
        _require(origin.is_relative_to(Path.cwd()), f"foreign module: {origin}")
        _require(any(n.startswith(module + ".") for n in names), f"empty module: {module}")
    _require(len(set(names)) == len(names), "repeated test name")
    print(json.dumps(dict(names=names, executable=sys.executable, version=sys.version)))


def _load(repo, env, modules):
    raw = subprocess.check_output(
        ["python3", "-B", "-m", "tools.adapter_parts", "names", *modules],
        cwd=repo, env=env, stdin=subprocess.DEVNULL, timeout=60)
    record = _decode(raw)
    _fields(record, "names", "executable", "version")
    _require((record["executable"], record["version"]) == (sys.executable, sys.version),
             "python3 differs in the child environment")
    return record["names"]


def commands(plan: dict) -> list[tuple[list[str], list[str]]]:
    """Derive both guarded child vectors independently of the saved command text."""
    result = []
    for i, modules in enumerate(parts(Path(plan["repo"]) / SCRIPT), 1):
        def argv(k):
            tag = f"{i:02}-{k}"
            env = _env(plan, tag, bool(modules))
            cmd = (["python3", "-B", "-m", "tools.adapter_parts", "witness",
                    str(Path(plan["out"]) / tag / "witness"), *modules]
                   if modules else ["bash", str(SCRIPT), "shell"])
            return ["/usr/bin/env", "-i", *(f"{k}={v}" for k, v in sorted(env.items())), *cmd]
        result.append((argv(1), argv(2)))
    return result


def _printed(plan, i, pair):
    lines = []
    for k, argv in enumerate(pair, 1):
        dest = Path(plan["out"]) / f"{i:02}-{k}"
        guard = ["python3", "-B", "tools/release-check.py", "guarded",
                 "--out", str(dest / "guard"), "--", *argv]
        lines.append(f"cd {shlex.quote(plan['repo'])} && {shlex.join(guard)} "
                     f"> {shlex.quote(str(dest / 'log'))} 2>&1")
    return lines


def plan(repo: Path, out: Path) -> None:
    repo = repo.resolve(strict=True)
    _require(not os.path.lexists(out), "OUT already exists")
    out = out.parent.resolve(strict=True) / out.name
    _directory(out.parent)
    _require(not out.is_relative_to(repo) and not out.is_relative_to(Path("/tmp").resolve()),
             "OUT must be outside the checkout and /tmp")
    info = _checkout(repo)
    _require(info["script"] in REFERENCES, "no shell reference for this script, use the complete script")
    groups = parts(repo / SCRIPT)
    env = {key: os.environ[key] for key in ENV_KEYS if key in os.environ}
    programs = _programs(env.get("PATH", ""))
    _directory(PRIVATE_PARENT)
    root = Path(tempfile.mkdtemp(prefix="ap-", dir=PRIVATE_PARENT))
    print(f"private root: {root}", file=sys.stderr)
    spec = dict(info, repo=str(repo), out=str(out), env=env, programs=programs, root=str(root),
                identity=_identity(root), executable=sys.executable, version=sys.version, parts=[])
    out.mkdir(mode=0o700)
    tags = [f"{i:02}-{k}" for i in range(1, len(groups) + 1) for k in (1, 2)]
    for tag in ["loader", *tags]:
        for name in ("home", "tmp"):
            (root / tag / name).mkdir(parents=True, mode=0o700)
        if tag != "loader":
            (out / tag).mkdir(mode=0o700)
    # Check both forms of the child environment from the checkout root.
    # The name loaders below check the form with PYTHONPATH.
    version = subprocess.check_output(
        ["python3", "-B", "-c", "import sys; print(sys.executable); print(sys.version)"],
        cwd=repo, env=_env(spec, "loader", False), stdin=subprocess.DEVNULL, timeout=60, text=True)
    _require(version == f"{sys.executable}\n{sys.version}\n", "different shell interpreter")
    loader = _env(spec, "loader")
    for i, (modules, pair) in enumerate(zip(groups, commands(spec), strict=True), 1):
        names = _load(repo, loader, modules) if modules else []
        spec["parts"].append(dict(modules=list(modules), names=names, commands=_printed(spec, i, pair)))
    spec["lines"] = [_load(repo, loader, modules) for modules in _lines(repo / SCRIPT)]
    _totals(spec)
    _require(_checkout(repo) == info, "checkout changed during planning")
    _require(all(not any((out / tag).iterdir()) for tag in tags), "attempt already started")
    _save(out / "plan.json", spec)
    for part in spec["parts"]:
        print(part["commands"][0])


def _totals(spec):
    rows = [p["names"] for p in spec["parts"]]
    _require(spec["lines"] == [rows[1], rows[2], sum(rows[3:], [])], "line and part names differ")
    names = sum(rows, [])
    _require(len(set(names)) == len(names), "duplicate name across parts")


def witness(record: Path, modules: list[str]) -> None:
    """Keep one append descriptor through unittest and its forks."""
    fd = os.open(record, os.O_WRONLY | os.O_APPEND | os.O_EXCL | os.O_CREAT | os.O_CLOEXEC, 0o600)
    write, decode, cwd = os.write, os.fsdecode, os.getcwd
    encode = json.JSONEncoder(ensure_ascii=True, separators=(",", ":")).encode
    failed = []

    def emit(row):
        try:
            block = (encode(row) + "\n").encode("ascii")
            if write(fd, block) != len(block):
                raise OSError("short witness write")
        except BaseException:
            failed.append(True)
            raise

    def observe(event, args):
        if event == "tempfile.mkdtemp":
            name = decode(args[0])
            if not name.startswith("/"):
                name = cwd() + "/" + name
            emit({"path": name})

    emit(dict(pid=os.getpid(), pgid=os.getpgrp(), executable=sys.executable,
              version=sys.version, modules=modules))
    sys.addaudithook(observe)
    probe = tempfile.mkdtemp(prefix="probe-", dir=os.environ["TMPDIR"])
    os.rmdir(probe)
    rows = _bytes(record).splitlines()
    if len(rows) != 2 or _decode(rows[1]) != {"path": probe}:
        print("witness self-test failed", file=sys.stderr)
        raise SystemExit(2)
    emit({"probe": probe})
    sys.argv = [os.path.basename(sys.executable) + " -m unittest", "-v", *modules]
    try:
        unittest.main(module=None)
    finally:
        emit({"end": True})
        if failed:
            raise SystemExit(2)


def _validated_plan(repo, out, raw):
    obj = _decode(raw)
    _fields(obj, "commit", "tree", "script", "repo", "out", "root", "identity", "programs",
            "env", "version", "executable", "parts", "lines")
    _require(obj["repo"] == str(repo) and obj["out"] == str(out), "wrong checkout or OUT")
    _require(all(obj[key] == value for key, value in _checkout(repo).items()), "checkout changed")
    _require(obj["script"] in REFERENCES, "unknown script")
    env = obj["env"]
    _require(isinstance(env, dict) and env.keys() <= set(ENV_KEYS)
             and all(isinstance(v, str) for v in env.values()), "wrong environment")
    _require(obj["programs"] == _programs(env["PATH"]), "program location changed")
    _require(obj["version"] == sys.version and obj["executable"] == sys.executable, "different Python")
    root = Path(obj["root"])
    _require(root.parent == PRIVATE_PARENT and root.name.startswith("ap-")
             and root.resolve(strict=True) == root
             and _same(_identity(root), obj["identity"]), "private root changed")
    groups = parts(repo / SCRIPT)
    _require(isinstance(obj["parts"], list) and len(obj["parts"]) == len(groups), "part count")
    for i, (part, group, pair) in enumerate(zip(obj["parts"], groups, commands(obj), strict=True), 1):
        _fields(part, "modules", "names", "commands")
        _require(part["modules"] == list(group) and part["commands"] == _printed(obj, i, pair),
                 f"changed part {i}")
        names = part["names"]
        _require(isinstance(names, list) and bool(names) == bool(group)
                 and all(isinstance(n, str) and any(n.startswith(m + ".") for m in group)
                         for n in names)
                 and all(any(n.startswith(m + ".") for n in names) for m in group),
                 f"invalid names for part {i}")
        for k in (1, 2):
            _directory(out / f"{i:02}-{k}")
    return obj


def _gone(group):
    _require(type(group) is int and group > 1, "invalid group")
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return
    raise ValueError(f"group {group} still present")


def _walk_error(error):
    raise error


def _pyc(repo):
    result = []
    for directory, dirs, files in os.walk(repo / "tools", onerror=_walk_error):
        for name in dirs + files:
            if name.endswith(".pyc"):
                result.append(str((Path(directory) / name).relative_to(repo)))
    return sorted(result)


def _files(out, count):
    result = {}
    for i in range(1, count + 1):
        for k in (1, 2):
            dest = out / f"{i:02}-{k}"
            _directory(dest)
            for directory, dirs, files in os.walk(dest, onerror=_walk_error):
                for name in dirs:
                    _directory(Path(directory) / name)
                for name in files:
                    p = Path(directory) / name
                    result[str(p.relative_to(out))] = _sha(_bytes(p))
    return result


def _state(out, total, count):
    for i in range(1, total + 1):
        first, second = (out / f"{i:02}-{k}" for k in (1, 2))
        used = [p for p in (first, second) if any(p.iterdir())]
        if i > count:
            _require(not used, f"part {i} already started")
            continue
        _require(used and used[0] == first, f"missing part {i}")
        for path in used:
            _directory(path / "guard")
            _read(path / "guard/result.json")
            _gone(_read(path / "guard/guarded-child.json")["pgid"])
    return _files(out, count)


def _counts(total):
    return {"before": 0, "client": 2, "after": total}


def bytecode(repo: Path, out: Path, stage: str) -> None:
    repo, out = repo.resolve(strict=True), out.resolve(strict=True)
    path = out / (stage + ".json")
    _require(stage in STAGES and not os.path.lexists(path), "invalid stage or existing record")
    raw = _bytes(out / "plan.json")
    spec = _validated_plan(repo, out, raw)
    _totals(spec)
    total = len(spec["parts"])
    count = _counts(total)[stage]
    files = _state(out, total, count)
    pyc = _pyc(repo)
    _require(_state(out, total, count) == files and _bytes(out / "plan.json") == raw,
             "evidence changed during the walk")
    _save(path, dict(stage=stage, plan=_sha(raw), pyc=pyc, files=files))


def _check_records(out, total, digest):
    for stage, count in _counts(total).items():
        record = _read(out / (stage + ".json"))
        _fields(record, "stage", "plan", "files", "pyc")
        names = record["pyc"]
        _require(isinstance(names, list) and all(isinstance(p, str) and p.startswith("tools/")
                 and p.endswith(".pyc") and ".." not in Path(p).parts for p in names)
                 and names == sorted(set(names)), "invalid bytecode list")
        _require(record["stage"] == stage and record["plan"] == digest
                 and record["files"] == _files(out, count), f"stale {stage} record")
        if stage == "before":
            baseline = set(names)
        else:
            _require(set(names) <= baseline, f"new bytecode at {stage}")


def _metadata(row, extra=()):
    _fields(row, "mode", "mtime_ns", "type", *extra)
    _require(all(type(n) is int for n in row.values()), "invalid metadata type")


def _seal(obj):
    if _same(obj, {"exists": False}):
        return
    projects = "projects" in obj
    _fields(obj, "exists", "folder", "entries", *(["projects"] if projects else []))
    _require(obj["exists"] is True and isinstance(obj["entries"], dict), "bad seal")
    _metadata(obj["folder"], ("uid", "gid"))
    _require(obj["folder"]["type"] == stat.S_IFDIR, "seal folder type")
    for entry in obj["entries"].values():
        _metadata(entry, ("uid", "gid", "size"))
    _require(projects == (obj["entries"].get("projects", {}).get("type") == stat.S_IFDIR),
             "missing or unexpected project records")
    if projects:
        _require(isinstance(obj["projects"], dict), "invalid projects")
        for row in obj["projects"].values():
            _metadata(row)


def _one_time(before, after):
    if "projects" not in before or "projects" not in after:
        return False
    if before["projects"].keys() != after["projects"].keys():
        return False
    changed = [k for k, v in before["projects"].items() if v != after["projects"][k]]
    if len(changed) != 1:
        return False
    key, = changed
    updated = dict(before["projects"])
    updated[key] = dict(updated[key], mtime_ns=after["projects"][key]["mtime_ns"])
    return _same(dict(before, projects=updated), after)


def _result(argv, refused):
    if refused:
        return dict(argv=argv, exit=2, command_exit=0, error=SEAL_MESSAGE, seal_difference=True,
                    seal_stop=dict(kind="seal-difference", message=SEAL_MESSAGE))
    return dict(argv=argv, exit=0, command_exit=0, error=None, seal_difference=False)


def _retry_allowed(dest, argv):
    guard = dest / "guard"
    before, after = (_read(guard / f"seal-{key}.json") for key in ("before", "after"))
    _seal(before)
    _seal(after)
    return (_same(_read(guard / "result.json"), _result(argv, True))
            and _one_time(before, after)
            and b"release-check guarded: approval seal metadata changed" in _bytes(dest / "log").split(b"\n"))


def _receipts(dest, argv, refused):
    guard = dest / "guard"
    _directory(guard)
    child = _read(guard / "guarded-child.json")
    _fields(child, "pid", "pgid", "argv")
    _require(type(child["pid"]) is int and type(child["pgid"]) is int
             and child["pid"] == child["pgid"] > 1 and child["argv"] == argv, "wrong child")
    _require(_same(_read(guard / "result.json"), _result(argv, refused)), "wrong guard result")
    before, after = (_read(guard / f"seal-{key}.json") for key in ("before", "after"))
    _seal(before)
    _seal(after)
    _require(_one_time(before, after) if refused else _same(before, after), "wrong seal comparison")
    return child


def _folders(dest, child, spec, part):
    data = _bytes(dest / "witness")
    _require(data.endswith(b"\n"), "unfinished witness line")
    rows = [_decode(line) for line in data[:-1].split(b"\n")]
    _require(len(rows) >= 4, "incomplete witness")
    header = dict(pid=child["pid"], pgid=child["pgid"], executable=spec["executable"],
                  version=spec["version"], modules=part["modules"])
    _require(_same(rows[0], header) and _same(rows[-1], {"end": True}), "witness identity or end")
    root = Path(spec["root"])
    _fields(rows[1], "path")
    probe = rows[1]["path"]
    _require(Path(probe).parent == root / dest.name / "tmp"
             and Path(probe).name.startswith("probe") and rows[2] == {"probe": probe},
             "missing witness self-test")
    for row in rows[3:-1]:
        _fields(row, "path")
        path = Path(row["path"])
        _require(path.is_absolute(), "relative witness path")
        if not Path(os.path.normpath(path)).is_relative_to(root):
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            raise ValueError(f"folder remains: {path}")


def _shell(raw, reference):
    # Only LF terminates a line. A CR participates in the digest.
    pieces = raw.split(b"\n")
    passed = [line + b"\n" for line in pieces[:-1] if line.startswith(b"PASS ")]
    _require((len(passed), _sha(b"".join(passed))) == reference, "wrong shell PASS lines")
    _require(not any(s.startswith(b"FAIL") or re.match(rb"Ran \d+ tests? in ", s)
                     for s in pieces), "shell failure or unittest summary")


START = re.compile(r"^(test\w*) \(([\w.]+)\)(?= \.\.\. |$)", re.M)
SUMMARY = re.compile(r"^Ran (\d+) (tests?) in \d+(?:\.\d+)?s$", re.M)
BAD = re.compile(r"(?m)(?:^|\.\.\. )(?:skipped\b|expected failure\b|unexpected success\b|"
                 r"ERROR\b|FAIL\b|UNEXPECTED SUCCESS:)|unittest\.loader\._FailedTest|"
                 r"^OK \(.*(?:skipped|expected failures|unexpected successes)=")


def _log_reasons(log, names):
    starts = list(START.finditer(log))
    reported = [full if full.endswith("." + short) else full + "." + short
                for short, full in (m.groups() for m in starts)]
    if reported != names:
        yield 6, "wrong name or order"
    summaries = list(SUMMARY.finditer(log))
    count = len(names)
    good = len(summaries) == 1 and len(re.findall(r"^Ran ", log, re.M)) == 1
    if good:
        summary = summaries[0]
        tail = [s for s in log[summary.end():].split("\n") if s.strip()]
        good = (summary.groups() == (str(count), "test" if count == 1 else "tests")
                and (not starts or starts[-1].start() < summary.start())
                and tail and tail[0] == "OK"
                and re.findall(r"^(?:OK|FAILED|NO TESTS RAN).*$", log, re.M) == ["OK"])
    if not good:
        yield 7, "missing or incorrect summary"
    if BAD.search(log):
        yield 8, "unsuccessful test or load error"


INVALID = (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
           RecursionError, subprocess.SubprocessError)


def _attempt(spec, dest, part, argv, refused, report):
    try:
        child = _receipts(dest, argv, refused)
    except INVALID as exc:
        report(3, exc)
        return
    try:
        _gone(child["pgid"])
    except INVALID as exc:
        report(4, exc)
    try:
        raw = _bytes(dest / "log")
        if not part["modules"]:
            _shell(raw, REFERENCES[spec["script"]])
            return
        for rule, reason in _log_reasons(raw.decode("utf-8"), part["names"]):
            report(rule, reason)
    except INVALID as exc:
        report(6 if part["modules"] else 5, exc)
    if part["modules"]:
        try:
            _folders(dest, child, spec, part)
        except INVALID as exc:
            report(11, exc)


def _verify(repo, out, refused):
    errors = []
    try:
        raw = _bytes(out / "plan.json")
        spec = _validated_plan(repo, out, raw)
        pairs = commands(spec)
    except INVALID as exc:
        return [f"1: {exc}"]
    try:
        _totals(spec)
    except INVALID as exc:
        errors.append(f"9: {exc}")
    try:
        valid = {f"{i:02}-{k}" for i in range(1, len(pairs) + 1) for k in (1, 2)}
        valid.update(["plan.json", *(stage + ".json" for stage in STAGES)])
        _require(all(p.name in valid for p in out.iterdir()), "unexpected evidence in OUT")
    except INVALID as exc:
        errors.append(f"2: {exc}")
    for i, (part, pair) in enumerate(zip(spec["parts"], pairs, strict=True), 1):
        first, second = (out / f"{i:02}-{k}" for k in (1, 2))
        try:
            _require(any(first.iterdir()), "missing first attempt")
            retry = any(second.iterdir())
            if retry:
                _require(_retry_allowed(first, pair[0]), "second attempt without exact seal refusal")
                refused.append(first.name)
        except INVALID as exc:
            errors.append(f"2: part {i}: {exc}")
            continue
        for k, dest in enumerate((first, second) if retry else (first,)):
            def report(rule, message):
                errors.append(f"{rule}: {dest.name}: {message}")
            _attempt(spec, dest, part, pair[k], retry and k == 0, report)
    try:
        _check_records(out, len(pairs), _sha(raw))
    except INVALID as exc:
        errors.append(f"10: {exc}")
    return errors


def check(repo: Path, out: Path) -> list[str]:
    return _verify(repo.resolve(), out.resolve(), [])


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="command", required=True)
    for name in ("plan", "bytecode", "check"):
        action = sub.add_parser(name)
        action.add_argument("--out", type=Path, required=True)
        if name == "bytecode":
            action.add_argument("stage", choices=STAGES)
    sub.add_parser("names").add_argument("modules", nargs="+")
    child = sub.add_parser("witness")
    child.add_argument("record", type=Path)
    child.add_argument("modules", nargs="+")
    return cli


def main(argv=None):
    args = parser().parse_args(argv)
    repo = Path.cwd()
    try:
        if args.command == "plan":
            plan(repo, args.out)
        elif args.command == "names":
            _names(args.modules)
        elif args.command == "witness":
            witness(args.record, args.modules)
        elif args.command == "bytecode":
            bytecode(repo, args.out, args.stage)
        else:
            out = args.out.resolve()
            refused = []
            reasons = _verify(repo, out, refused)
            for reason in reasons:
                print(reason, file=sys.stderr)
            raw = _bytes(out / "plan.json")
            print("plan.json", _sha(raw))
            print("refused first attempts", *refused)
            print("private root", _decode(raw)["root"])
            return int(bool(reasons))
    except INVALID as exc:
        print(f"adapter_parts: {exc}", file=sys.stderr)
        return 1 if args.command == "check" else 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
