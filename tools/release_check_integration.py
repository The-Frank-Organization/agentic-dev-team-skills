"""Check two-host integration evidence. Do not schedule any test."""

import argparse
import ast
import os
import platform
import re
import resource
import shlex
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

PARTS = ("linux", "mac", "support")
ACTIONS = {'plan': 'reference module linux-out out'}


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
        
    except Exception as exc:
        print("integration action failed", type(exc).__name__, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
