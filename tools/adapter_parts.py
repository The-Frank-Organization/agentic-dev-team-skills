"""Plan and verify all parts of test-adapter.sh. Never schedule or repeat a part."""

import argparse
import ast
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import pwd
import re
import secrets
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


@dataclass(frozen=True)
class Split:
    mac: tuple[str, ...]
    files: tuple[str, ...]
    descriptions: dict = field(default_factory=dict)
    stderr: dict = field(default_factory=dict)
    stdout: dict = field(default_factory=dict)


def _rule(name, mac, files=(), **tables):
    paths = [f"tools/adapters/tests/{name}.py"]
    paths.extend(f"tools/adapters/{f}.py" for f in files)
    if name in ("test_authority_hooks", "test_pre_tool_use"):
        paths.append("tools/relay_engine/approval_seal.py")
    return Split(tuple(mac), tuple(paths), **tables)


HOOK_FILES = ("authority_hooks", "authority-hook", "pre_tool_use", "hook_files", "window")
DESCRIPTION = "C2 replaces the former own-folder Read pass with a refusal."
CHAT = "ReturningChatPassTests."
DOORBELL = ("adt connect --doorbell", "adt inbox fixture.implementer",
            "adt read c1234567-89ab-4def-8123-456789abcdef")
MONITOR_MAC = (
    "WindowLockTests.test_leader_record_matches_live_process",
    "WindowDoorbellTests.test_real_window_path_uses_the_host_record",
    "IdleCostTests.test_idle_bound_doorbell_spawns_nothing_per_poll",
    "BoundedStatusTests.test_status_bounded_with_hung_ps",
    "FifoCallersTests.test_each_unreadable_form_is_a_snapshot_error",
    "LandedWindowBindingTests.test_cc_relay_never_rings",
    "LandedWindowBindingTests.test_resumed_codex_seat_gets_one_wake",
    "ReaderCheckTests.test_real_pipes",
    "LocalDoorbellTests.test_holder_results",
    "ArmedLineTests.test_encoded_limit_includes_lf",
    "DoorbellExitTests.test_window_gone_exits_with_one_line",
    "DoorbellExitTests.test_unbound_doorbell_still_exits_when_window_goes",
    "DoorbellExitTests.test_pid_reuse_is_not_alive",
    "DoorbellExitTests.test_sigterm_cleans_up",
    "ApiFollowerProcessTests.test_replaced_follower_preserves_its_exit_with_full_pipe",
    "ApiFollowerProcessTests.test_closed_stdout_records_transport_failure_and_releases_lock",
    "CodexReaderExitTests.test_closed_reader_ends_without_a_relay",
    "CodexReaderExitTests.test_slow_reader_keeps_the_follower",
)
MONITOR_LOG = {
    "DoorbellExitTests.test_sigterm_before_the_imports_finish_stops_cleanly": "before-imports-finish",
    "DoorbellExitTests.test_sigterm_during_startup_prints_one_line": "primary-import-hold",
    "DoorbellExitTests.test_sigterm_inside_the_startup_gap_stops_cleanly": "held-empty-lock",
    "DoorbellExitTests.test_source_order_checks_do_not_load_monitor":
        "A2_SOURCE_ONLY monitor load/exec refused; three actual source-order methods completed",
    "DoorbellExitTests.test_startup_gap_probes_release_only_after_completion": "held-empty-lock",
    "DoorbellExitTests.test_unbound_doorbell_does_not_rewrite_note_each_poll":
        "relay-monitor: follower error: StopLoop",
}
MONITOR_OUTPUT = {
    "BoundedStatusTests.test_combined_worst_case_fits_status_budget": "STATUS_BUDGET_PROBE",
    "BoundedStatusTests.test_root_reads_stay_inside_the_status_deadline": "ROOT_CAP_PROBE",
    "CodexReaderExitTests.test_closed_reader_before_a_session": 1,
    "CodexReaderExitTests.test_closed_reader_during_a_failed_reconnect": 3,
    "CodexReaderExitTests.test_closed_reader_ends_without_a_relay": 2,
    "CodexReaderExitTests.test_exit_never_waits_for_diagnostics": 4,
    "CodexReaderExitTests.test_successor_note_stays": 1,
    "CompletedPageTests.test_queued_read_keeps_first_page_time": "A7",
    "LandedWindowBindingTests.test_resumed_codex_seat_gets_one_wake": 1,
    "LockHomeCensusTests.test_lock_users_run_under_the_scratch_home": "classes",
    "OperatorTests.test_notifier_failure_is_recorded_and_does_not_stall": "d2",
    "OperatorTests.test_operator_fires_once_per_new_row_not_for_backlog_and_not_after_restart": "d3",
    "StatusEvidenceTests.test_plain_status_mismatch_word": "A29",
}
SPLIT = {
    "tools.adapters.tests.test_authority_hooks": _rule("test_authority_hooks", (
        "GitHookTests.test_section_9_git_rows", "GitHookTests.test_reftx_prepared_only",
        "GitHookTests.test_prepush_every_line", "GitHookTests.test_reftx_new_versus_reachable",
        "GitHookTests.test_reftx_new_versus_reachable_detached_head", "GitHookTests.test_one_deadline_git",
    ), HOOK_FILES),
    "tools.adapters.tests.test_pre_tool_use": _rule(
        "test_pre_tool_use", ("KeyFolderTests.test_key_folders_supplied",), HOOK_FILES,
        descriptions={"KeyFolderTests.test_key_folders_supplied": DESCRIPTION,
                      CHAT + "test_key_folders_supplied": DESCRIPTION},
        stdout={CHAT + "test_absent_record_fresh_handoff": "path",
                CHAT + "test_doorbell_inbox_read_classification": "doorbell",
                CHAT + "test_home_limits": "limits",
                CHAT + "test_pass_home_with_space_quoted": "path",
                CHAT + "test_path_shape": "path"}),
    "tools.adapters.tests.test_act_contract": _rule("test_act_contract", ()),
    "tools.adapters.tests.test_relay_monitor": _rule(
        "test_relay_monitor", MONITOR_MAC, ("window", "window_record", "doorbell_note", "relay-monitor"),
        stderr=MONITOR_LOG, stdout=MONITOR_OUTPUT),
}


def _shared():
    """Load the sibling only on demand. Refuse an earlier foreign import before using it."""
    import importlib
    import importlib.util
    name = "release_check_integration"
    if __package__:
        name = __package__ + "." + name
    expected = Path(__file__).resolve().with_name("release_check_integration.py")
    if name in sys.modules:
        origin = getattr(sys.modules[name], "__file__", None)
    else:
        spec = importlib.util.find_spec(name)
        origin = spec.origin if spec else None
    _require(origin and Path(origin).resolve() == expected, f"foreign PX62 file: {origin}")
    shared = importlib.import_module(name)
    _require(Path(shared.__file__).resolve() == expected, f"foreign PX62 file: {shared.__file__}")
    return shared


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


def _git(repo, *args, stderr=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
        cwd=repo, env=env, text=True, stderr=stderr, timeout=60).rstrip("\n")


def _checkout(repo):
    _require(Path(_git(repo, "rev-parse", "--show-toplevel")).resolve() == repo,
             "start at the checkout root")
    _require(not _git(repo, "status", "--porcelain", "--untracked-files=all", "--", "tools"),
             "changes below tools")
    return dict(commit=_git(repo, "rev-parse", "HEAD"), tree=_git(repo, "rev-parse", "HEAD^{tree}"),
                script=_sha(_bytes(repo / SCRIPT)))


def _tree_entries(repo, commit, paths=()):
    result = {}
    raw = _git(repo, "ls-tree", "-rz", commit, "--", *paths)
    for entry in raw.split("\0"):
        if entry:
            info, path = entry.split("\t", 1)
            result[path] = info.split()
    return result


def _manifest(repo):
    rows = []
    for path, (mode, kind, blob) in sorted(_tree_entries(repo, "HEAD").items()):
        _require(kind == "blob" and mode in ("100644", "100755"), f"unsupported file: {path}")
        rows.append([path, mode, blob])
    return rows


def _matches(repo, manifest):
    actual = _shared().source_list(repo)
    expected = {path: [mode, blob] for path, mode, blob in manifest}
    roots = {path.split("/", 1)[0] for path in expected}
    for want, found in ((expected.keys(), actual["files"].keys()), (roots, set(actual["root"]))):
        for name in sorted(want - found):
            raise ValueError(f"missing file: {name}")
        for name in sorted(found - want):
            raise ValueError(f"extra file: {name}")
    for path, (mode, blob) in expected.items():
        observed = actual["files"][path]
        _require(mode == observed[0], f"mode changed: {path}")
        _require(blob == observed[1], f"blob changed: {path}")


def _absolute(value):
    return isinstance(value, str) and value.startswith("/") and not any(c in value for c in "\r\n\0")


def _selection_fields(obj, tree):
    _fields(obj, "tree", "server", "modules")
    _require(obj["tree"] == tree and re.fullmatch("[0-9a-f]{40}", tree), "wrong tree")
    host = obj["server"]
    _fields(host, "host", "user", "path", "repo", "out")
    _require(host["host"] == "debianHome", "wrong host")
    _require(isinstance(host["user"], str) and host["user"].strip(), "missing user")
    _require(all(_absolute(p) for p in host["path"].split(os.pathsep)), "invalid PATH")
    for field in ("repo", "out"):
        value = host[field]
        _require(_absolute(value) and ".." not in Path(value).parts, f"invalid server {field}")
    source, out = Path(host["repo"]), Path(host["out"])
    _require(not out.is_relative_to(source) and not source.is_relative_to(out), "overlapping repo and out")
    modules = obj["modules"]
    _require(isinstance(modules, dict) and modules, "empty modules")
    for module, row in modules.items():
        _require(module in SPLIT, f"unknown module: {module}")
        _fields(row, "reference", "record")
        _require(re.fullmatch("[0-9a-f]{40}", row["reference"]), "invalid reference commit")
        _require(re.fullmatch("[0-9a-f]{64}", row["record"]), "invalid reference record")


def _file_rule(repo, obj):
    references = {}
    for module, row in obj["modules"].items():
        references.setdefault(row["reference"], set()).update(SPLIT[module].files)
    for ref, paths in references.items():
        files = sorted(paths)
        try:
            kind = _git(repo, "cat-file", "-t", ref, stderr=subprocess.PIPE)
        except subprocess.CalledProcessError:
            raise ValueError(f"unknown commit {ref}, use the complete module") from None
        _require(kind == "commit", f"not a commit: {ref}, use the complete module")
        try:
            ancestor = _git(repo, "merge-base", ref, "HEAD", stderr=subprocess.PIPE)
        except subprocess.CalledProcessError:
            ancestor = None
        _require(ancestor == ref, f"{ref} is not an ancestor, use the complete module")
        old = _tree_entries(repo, ref, files)
        new = _tree_entries(repo, "HEAD", files)
        for path in files:
            _require(path in old and old[path] == new.get(path) and old[path][0] in ("100644", "100755"),
                     f"{path} missing or changed, use the complete module")


def _selection(repo, path):
    obj = _read(path)
    _selection_fields(obj, _git(repo, "rev-parse", "HEAD^{tree}"))
    _file_rule(repo, obj)
    _shared()
    return obj


def _mac_names(module, names):
    wanted = {module + "." + name for name in SPLIT[module].mac}
    for name in sorted(wanted - set(names)):
        raise ValueError(f"missing Mac test: {name}")
    return [name for name in names if name in wanted]


def _selected(spec):
    if "selection" not in spec:
        return {}
    chosen = spec["selection"]["modules"]
    return {i: module for i, module in enumerate(SPLIT, 4) if module in chosen}


def _pin(obj, raw, digest):
    if "selection" in obj:
        _require(digest is not None, "plan digest required")
        _require(digest == _sha(raw), "wrong plan digest")
    else:
        _require(digest is None, "--plan without a split")


def _server_command(host, digest, i):
    argv = ["python3", "-B", "tools/adapter_parts.py", "server", "--out", host["out"],
            "--plan", digest, str(i)]
    return f"cd {shlex.quote(host['repo'])} && {shlex.join(argv)}"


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


def commands(plan: dict) -> list[tuple]:
    """Derive guarded child vectors independently of the saved command text."""
    return _commands(plan, parts(Path(plan["repo"]) / SCRIPT))


def _commands(plan, groups):
    result = []
    selected = _selected(plan)
    for i, modules in enumerate(groups, 1):
        if i in selected:
            modules = plan["parts"][i-1]["mac"]
            if not modules:
                result.append(())
                continue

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
        log = shlex.quote(str(dest / "log"))
        redirect = (f"> {shlex.quote(str(dest / 'stdout'))} 2> {log}"
                    if i in _selected(plan) else f"> {log} 2>&1")
        lines.append(f"cd {shlex.quote(plan['repo'])} && {shlex.join(guard)} {redirect}")
    return lines


def plan(repo: Path, out: Path, select=None) -> None:
    repo = repo.resolve(strict=True)
    _require(not os.path.lexists(out), "OUT already exists")
    out = out.parent.resolve(strict=True) / out.name
    _directory(out.parent)
    _require(not out.is_relative_to(repo) and not out.is_relative_to(Path("/tmp").resolve()),
             "OUT must be outside the checkout and /tmp")
    info = _checkout(repo)
    _require(info["script"] in REFERENCES, "no shell reference for this script, use the complete script")
    groups = parts(repo / SCRIPT)
    choice = _selection(repo, select) if select is not None else None
    env = {key: os.environ[key] for key in ENV_KEYS if key in os.environ}
    programs = _programs(env.get("PATH", ""))
    _directory(PRIVATE_PARENT)
    root = Path(tempfile.mkdtemp(prefix="ap-", dir=PRIVATE_PARENT))
    print(f"private root: {root}", file=sys.stderr)
    spec = dict(info, repo=str(repo), out=str(out), env=env, programs=programs, root=str(root),
                identity=_identity(root), executable=sys.executable, version=sys.version, parts=[])
    if choice:
        spec.update(selection=choice, manifest=_manifest(repo))
    selected = _selected(spec)
    for i, module in selected.items():
        _require(i <= len(groups) and groups[i-1] == (module,), f"wrong position for {module}")
    out.mkdir(mode=0o700)
    tags = [f"{i:02}-{k}" for i in range(1, len(groups) + 1)
            if i not in selected or SPLIT[selected[i]].mac for k in (1, 2)]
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
    for i, modules in enumerate(groups, 1):
        names = _load(repo, loader, modules) if modules else []
        part = dict(modules=list(modules), names=names)
        if i in selected:
            part["mac"] = _mac_names(selected[i], names)
        spec["parts"].append(part)
    for i, pair in enumerate(commands(spec), 1):
        spec["parts"][i-1]["commands"] = _printed(spec, i, pair)
    spec["lines"] = [_load(repo, loader, modules) for modules in _lines(repo / SCRIPT)]
    _totals(spec)
    _require(_checkout(repo) == info, "checkout changed during planning")
    _require(all(not any((out / tag).iterdir()) for tag in tags), "attempt already started")
    _save(out / "plan.json", spec)
    if choice:
        digest = _sha(_bytes(out / "plan.json"))
        print(digest)
        for i in selected:
            print(_server_command(choice["server"], digest, i))
    for part in spec["parts"]:
        if part["commands"]:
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


def _common_plan(obj, groups):
    keys = ("commit", "tree", "script", "repo", "out", "root", "identity", "programs",
            "env", "version", "executable", "parts", "lines")
    if "selection" in obj:
        _fields(obj, *keys, "selection", "manifest")
        _selection_fields(obj["selection"], obj["tree"])
        manifest = obj["manifest"]
        _require(isinstance(manifest, list) and manifest and manifest == sorted(manifest), "manifest order")
        paths = set()
        for path, mode, blob in manifest:
            _require(path and not Path(path).is_absolute() and ".." not in Path(path).parts
                     and path not in paths and mode in ("100644", "100755")
                     and re.fullmatch("[0-9a-f]{40}", blob), "invalid manifest")
            paths.add(path)
    else:
        _fields(obj, *keys)
    _require(obj["script"] in REFERENCES, "unknown script")
    env = obj["env"]
    _require(isinstance(env, dict) and env.keys() <= set(ENV_KEYS)
             and all(isinstance(v, str) for v in env.values()), "wrong environment")
    _require(isinstance(obj["parts"], list) and len(obj["parts"]) == len(groups), "part count")
    selected = _selected(obj)
    for i, module in selected.items():
        _require(i <= len(groups) and groups[i-1] == (module,), f"wrong position for {module}")
    for i, (part, group) in enumerate(zip(obj["parts"], groups, strict=True), 1):
        keys = ("modules", "names", "commands")
        _fields(part, *keys, *(("mac",) if i in selected else ()))
        _require(part["modules"] == list(group), f"changed part {i}")
        names = part["names"]
        _require(isinstance(names, list) and bool(names) == bool(group)
                 and all(isinstance(n, str) and any(n.startswith(m + ".") for m in group)
                         for n in names)
                 and all(any(n.startswith(m + ".") for n in names) for m in group),
                 f"invalid names for part {i}")
        if i in selected:
            _require(part["mac"] == _mac_names(selected[i], names), f"changed Mac names for {i}")
    for i, pair in enumerate(_commands(obj, groups), 1):
        _require(obj["parts"][i-1]["commands"] == _printed(obj, i, pair), f"changed part {i}")


def _validated_plan(repo, out, raw, digest=None):
    obj = _decode(raw)
    _pin(obj, raw, digest)
    _require(obj["repo"] == str(repo) and obj["out"] == str(out), "wrong checkout or OUT")
    _require(all(obj[key] == value for key, value in _checkout(repo).items()), "checkout changed")
    _common_plan(obj, parts(repo / SCRIPT))
    if "selection" in obj:
        _file_rule(repo, obj["selection"])
        _require(obj["manifest"] == _manifest(repo), "changed manifest")
    _require(obj["programs"] == _programs(obj["env"]["PATH"]), "program location changed")
    _require(obj["version"] == sys.version and obj["executable"] == sys.executable, "different Python")
    root = Path(obj["root"])
    _require(root.parent == PRIVATE_PARENT and root.name.startswith("ap-")
             and root.resolve(strict=True) == root
             and _same(_identity(root), obj["identity"]), "private root changed")
    for i, part in enumerate(obj["parts"], 1):
        if part["commands"]:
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


def _inventory(folder):
    _directory(folder)
    files = {}
    for directory, dirs, names in os.walk(folder, onerror=_walk_error):
        for name in dirs:
            _directory(Path(directory) / name)
        for name in names:
            path = Path(directory) / name
            files[str(path.relative_to(folder))] = _sha(_bytes(path))
    return files


def _files(out, spec, count):
    folders = [out / f"{i:02}-{k}" for i, part in enumerate(spec["parts"][:count], 1)
               if part["commands"] for k in (1, 2)]
    for i in _selected(spec):
        folder = out / f"{i:02}-linux"
        if os.path.lexists(folder):
            folders.append(folder)
    return {f"{p.name}/{name}": value for p in folders for name, value in _inventory(p).items()}


def _layout(out, spec):
    valid = {f"{i:02}-{k}" for i, part in enumerate(spec["parts"], 1) if part["commands"]
             for k in (1, 2)}
    valid.update(f"{i:02}-linux" for i in _selected(spec))
    valid.update(["plan.json", *(stage + ".json" for stage in STAGES)])
    for path in out.iterdir():
        _require(path.name in valid, f"unexpected evidence in OUT: {path.name}")


def _state(out, spec, count, digest):
    if "selection" in spec:
        _layout(out, spec)
        for i in _selected(spec):
            errors = _server_half(spec, out, i, digest)
            _require(not errors, "\n".join(errors))
    for i, part in enumerate(spec["parts"], 1):
        if not part["commands"]:
            continue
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
    return _files(out, spec, count)


def _counts(total):
    return {"before": 0, "client": 2, "after": total}


def bytecode(repo: Path, out: Path, stage: str, digest=None) -> None:
    repo, out = repo.resolve(strict=True), out.resolve(strict=True)
    raw = _bytes(out / "plan.json")
    spec = _validated_plan(repo, out, raw, digest)
    path = out / (stage + ".json")
    _require(stage in STAGES and not os.path.lexists(path), "invalid stage or existing record")
    _totals(spec)
    total = len(spec["parts"])
    count = _counts(total)[stage]
    files = _state(out, spec, count, digest)
    pyc = _pyc(repo)
    _require(_state(out, spec, count, digest) == files and _bytes(out / "plan.json") == raw,
             "evidence changed during the walk")
    _save(path, dict(stage=stage, plan=_sha(raw), pyc=pyc, files=files))


def _check_records(out, spec, digest):
    total = len(spec["parts"])
    for stage, count in _counts(total).items():
        record = _read(out / (stage + ".json"))
        _fields(record, "stage", "plan", "files", "pyc")
        names = record["pyc"]
        _require(isinstance(names, list) and all(isinstance(p, str) and p.startswith("tools/")
                 and p.endswith(".pyc") and ".." not in Path(p).parts for p in names)
                 and names == sorted(set(names)), "invalid bytecode list")
        _require(record["stage"] == stage and record["plan"] == digest
                 and record["files"] == _files(out, spec, count), f"stale {stage} record")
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


def _folders(dest, child, spec, part, *, copied=False):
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
    expected_tmp = Path(spec.get("tmpdir", root / dest.name / "tmp"))
    _require(Path(probe).parent == expected_tmp
             and Path(probe).name.startswith("probe") and rows[2] == {"probe": probe},
             "missing witness self-test")
    for row in rows[3:-1]:
        _fields(row, "path")
        path = Path(row["path"])
        _require(path.is_absolute(), "relative witness path")
        if not copied and not Path(os.path.normpath(path)).is_relative_to(root):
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


LABELS = ("answer-A callback claim-relay-1 partial flush-1 ack-relay-1 answer-B "
          "claim-relay-2 flush-2 ack-relay-2 saved claim-relay-3 flush-3 ack-relay-3 saved next").split()
NUMBER = r"[0-9]+(?:\.[0-9]+)?(?:[Ee][+-]?[0-9]+)?"


def _number(value):
    return type(value) in (int, float) and value >= 0 and math.isfinite(value)


def _phase(text, phase):
    match = re.fullmatch(rf"A2_PHASE {phase} spawn=([0-9]+\.[0-9]{{9}}) "
                         r"signal=([0-9]+\.[0-9]{9}) hold=2\.0", text)
    if not match:
        return False
    spawn, signal = (int(value.replace(".", "")) for value in match.groups())
    return 0 <= signal - spawn <= 2_000_000_000


def _log_lines(row, names, refused):
    for name in names:
        suffix = ".".join(name.split(".")[-2:])
        header = f"{name.split('.')[-1]} ({name})"
        if suffix in row.descriptions:
            yield name, header
            header = row.descriptions[suffix]
        header += " ... "
        diagnostic = row.stderr.get(suffix)
        if diagnostic is None:
            yield name, header + "ok"
        else:
            if " " in diagnostic:
                yield name, header + diagnostic
            else:
                yield name, lambda line, h=header, d=diagnostic: line.startswith(h) and _phase(line[len(h):], d)
            yield name, "ok"
    count = len(names)
    unit = "test" if count == 1 else "tests"
    yield names[-1], ""
    yield names[-1], "-" * 70
    yield names[-1], lambda line: re.fullmatch(rf"Ran {count} {unit} in [0-9]+(?:\.[0-9]+)?s", line)
    yield names[-1], ""
    yield names[-1], "OK"
    if refused:
        yield names[-1], "release-check guarded: " + SEAL_MESSAGE


def _ordinary(line, method, host, command):
    label, key = (("claude-code Bash", "command") if host == "claude-code"
                  else ("codex exec_command", "cmd"))
    prefix = f"ReturningChatPassTests ordinary pass: {method} {label} "
    if not line.startswith(prefix):
        return False
    literal = line[len(prefix):]
    value = ast.parse(literal, mode="eval").body
    if not isinstance(value, ast.Dict) or len(value.keys) != 1:
        return False
    obj = ast.literal_eval(value)
    # The parser discards comments. Require exactly the text printed by Python.
    if literal != repr(obj):
        return False
    _fields(obj, key)
    text = obj[key]
    if command in DOORBELL:
        return text == command
    if not isinstance(text, str) or not text.startswith("adt connect --key "):
        return False
    path = text.removeprefix("adt connect --key ")
    if command == "quoted":
        return path.startswith("'") and path.endswith("'") and _absolute(path[1:-1])
    return _absolute(path)


def _prefixed(line, prefix):
    _require(line.startswith(prefix + " "), "missing prefix")
    payload = line[len(prefix)+1:]
    _require(payload == payload.strip(), "unexpected whitespace")
    return payload


def _probe(line, kind, mode):
    data = _decode(_prefixed(line, kind).encode())
    _fields(data, "mode", "elapsed", "waits")
    waits = [["ps", 0.25], ["run", "version", 1.0]]
    if kind == "ROOT_CAP_PROBE":
        limit = data["waits"][2][1]
        if not _number(limit):
            return False
        waits.append(["root", limit])
    return data["mode"] == mode and _number(data["elapsed"]) and _same(data["waits"], waits)


def _monitor_line(line, kind, param):
    if kind in ("STATUS_BUDGET_PROBE", "ROOT_CAP_PROBE"):
        return _probe(line, kind, param)
    if kind == "reader":
        m = re.fullmatch(rf"reader exit observation [1-9][0-9]* 1 ({NUMBER})", line)
        return m and _number(float(m[1]))
    if kind == "A29":
        m = re.fullmatch(rf"A29_COLD_STATUS host={param} elapsed_s=({NUMBER})", line)
        return m and _number(float(m[1]))
    if kind == "A7":
        literal = _prefixed(line, "A7 completed writes 2 elapsed_ns")
        items = ast.literal_eval(literal)
        if literal != repr(items):
            return False
        return (isinstance(items, list) and len(items) == len(LABELS)
                and all(type(pair) is tuple and len(pair) == 2 and pair[0] == label
                        and type(pair[1]) is int and pair[1] >= 0 for pair, label in zip(items, LABELS)))
    if kind == "classes":
        obj = _decode(_prefixed(line, "LOCK_HOME_HELPER_USERS").encode())
        return (isinstance(obj, dict) and bool(obj)
                and all(k and isinstance(v, list) and v and all(
                    isinstance(c, str) and c.isidentifier() for c in v) for k, v in obj.items()))
    if kind in ("d2", "d3"):
        obj = _decode(line.encode())
        suffix = kind[-1]
        return _absolute(obj["root"]) and _same(obj, {
            "cc": None, "dispatch": kind, "file": f"lane/r{suffix}.md", "from": "a.planner",
            "parent": None, "phase": "SITREP", "role": "Pair Planner", "root": obj["root"],
            "status": None, "time": "20260912-00000" + suffix, "to": "operator",
        })
    return False


def _stdout_lines(row, names):
    for name in names:
        suffix = ".".join(name.split(".")[-2:])
        if suffix not in row.stdout:
            continue
        kind = row.stdout[suffix]
        if suffix.startswith(CHAT):
            method = name.split(".")[-1]
            batches = (DOORBELL,) if kind == "doorbell" else (("path",),)
            if kind == "limits":
                batches += (("quoted",),)
            for batch in batches:
                for host in ("claude-code", "codex"):
                    for command in batch:
                        yield name, lambda line, m=method, h=host, c=command: _ordinary(line, m, h, c)
            continue
        if isinstance(kind, int):
            params, kind = range(kind), "reader"
        elif kind in ("STATUS_BUDGET_PROBE", "ROOT_CAP_PROBE"):
            params = ("status", "session-start")
        elif kind == "A29":
            params = ("codex", "claude-code")
        else:
            params = (None,)
        for param in params:
            yield name, lambda line, k=kind, p=param: _monitor_line(line, k, p)


def _stream_error(stream, raw, expected):
    """Split on LF only. Never echo an untrusted diagnostic or command."""
    lines = raw.split(b"\n")
    used = 0
    for index, (owner, rule) in enumerate(expected):
        used = index + 1
        if index < len(lines) - 1:
            try:
                line = lines[index].decode("utf-8")
                if line == line.strip() and (line == rule if isinstance(rule, str) else rule(line)):
                    continue
            except INVALID + (SyntaxError, OverflowError):
                pass
        return f"{stream} line {index+1}: expected {owner}"
    count = len(lines) - 1
    # A final unterminated fragment is also an unexpected line.
    if used != count or lines[-1]:
        return f"{stream} line {used+1}: expected end of file"
    return None


def _split_output(dest, module, names, log, refused):
    row = SPLIT[module]
    problem = _stream_error("log", log, _log_lines(row, names, refused))
    if problem:
        return problem
    try:
        stdout = _bytes(dest / "stdout")
    except INVALID:
        return f"stdout line 1: expected regular file for {names[0]}"
    return _stream_error("stdout", stdout, _stdout_lines(row, names))


def _attempt(spec, dest, part, argv, refused, report, *, module=None, copied=False):
    try:
        child = _receipts(dest, argv, refused)
    except INVALID as exc:
        report(3, exc)
        return
    if not copied:
        try:
            _gone(child["pgid"])
        except INVALID as exc:
            report(4, exc)
    try:
        raw = _bytes(dest / "log")
        if not part["modules"]:
            _shell(raw, REFERENCES[spec["script"]])
            return
        prior = list(_log_reasons(raw.decode("utf-8"), part["names"]))
        for rule, reason in prior:
            report(rule, reason)
        if module and not prior:
            error = _split_output(dest, module, part["names"], raw, refused)
            if error:
                report(8, error)
    except INVALID as exc:
        report(6 if part["modules"] else 5, exc)
    if part["modules"]:
        try:
            _folders(dest, child, spec, part, copied=copied)
        except INVALID as exc:
            report(11, exc)


def _host_identity(host, expected, version):
    _fields(host, "host", "system", "machine", "release", "interpreter", "version", "python3", "executable")
    _require(host["system"] == "Linux", "wrong system")
    _require(host["host"] == expected["host"], "wrong host")
    numbers = host["version"]
    _require(isinstance(numbers, list) and len(numbers) == 3 and all(type(n) is int for n in numbers)
             and numbers >= [3, 13, 0] and version.split()[0] == ".".join(map(str, numbers))
             and _absolute(host["interpreter"]) and _absolute(host["executable"])
             and host["python3"] == host["executable"], "wrong server Python")


def _server_env(host, home, tmp):
    return dict(HOME=str(home), TMPDIR=str(tmp), TMP=str(tmp), TEMP=str(tmp),
                PATH=host["path"], USER=host["user"], LOGNAME=host["user"], LANG="C.UTF-8",
                PYTHON_COLORS="0", PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1",
                PYTHONPATH=str(Path(host["repo"]) / "tools"))


SHORT_TMP = re.compile(r"/tmp/adt\.[a-zA-Z0-9]{6}")


def _short_tmp():
    # The run owner can supply a fresh short TMPDIR after measuring the socket limit.
    tmp = os.environ.get("TMPDIR", "")
    if not SHORT_TMP.fullmatch(tmp):
        return None
    path = Path(tmp)
    _identity(path)
    _require(path.resolve(strict=True) == path and not any(path.iterdir()), "invalid short TMPDIR")
    return tmp


def _server_argv(host, tag, root, marker, module, tmp=None):
    folder = root / tag
    env = _server_env(host, folder / "home", tmp or folder / "tmp")
    env["ADT_RELEASE_STEP"] = marker
    return ["/usr/bin/env", "-i", *(f"{k}={v}" for k, v in sorted(env.items())),
            "python3", "-B", "-m", "tools.adapter_parts", "witness",
            str(Path(host["out"]) / tag / "witness"), module]


def _server_raw(spec, dest, i, record, *, copied):
    """Use the same raw readers on both hosts. Only the producer can probe live resources."""
    host = spec["selection"]["server"]
    part = spec["parts"][i-1]
    module, = part["modules"]
    identity = dict(root=record["root"], executable=record["host"]["interpreter"], version=record["version"])
    if "tmpdir" in record:
        identity["tmpdir"] = record["tmpdir"]
    argv = _server_argv(host, dest.name, Path(record["root"]), record["marker"], module, record.get("tmpdir"))
    errors = []

    def report(rule, message):
        errors.append(f"{rule}: {dest.name}: {message}")

    _attempt(identity, dest, part, argv, False, report, module=module, copied=copied)
    return errors


def _server_half(spec, out, i, digest):
    dest = out / f"{i:02}-linux"
    if not os.path.lexists(dest):
        return [f"2: {dest.name}: missing server half"]
    try:
        _directory(dest)
        row = _read(dest / "host.json")
        keys = ("plan", "host", "version", "root", "marker", "exit", "errors", "files")
        if "tmpdir" in row:
            _require(SHORT_TMP.fullmatch(row["tmpdir"]), "wrong short TMPDIR")
            keys += ("tmpdir",)
        _fields(row, *keys)
        _require(row["plan"] == digest and _absolute(row["root"])
                 and re.fullmatch("[0-9a-f]{32}", row["marker"]), "wrong identity")
        _host_identity(row["host"], spec["selection"]["server"], row["version"])
        _require(_same(row["exit"], 0) and row["errors"] == [], "failed server checks")
        files = _inventory(dest)
        del files["host.json"]
        _require(_same(row["files"], files), "stale file digests")
    except INVALID as exc:
        return [f"12: {dest.name}: host.json: {exc}"]
    return _server_raw(spec, dest, i, row, copied=True)


def _server_loader(repo, parent, host, part):
    folders = []
    try:
        for prefix in ("lh-", "lt-"):
            folders.append(Path(tempfile.mkdtemp(prefix=prefix, dir=parent)))
        names = _load(repo, _server_env(host, *folders), part["modules"])
        _require(names == part["names"], "server loader names or order differ")
    finally:
        remaining = []
        for path in folders:
            try:
                shutil.rmtree(path)
            except OSError:
                remaining.append(str(path))
            else:
                if os.path.lexists(path):
                    remaining.append(str(path))
        _require(not remaining, f"loader cleanup failed: {remaining}")


def _run_guard(repo, dest, argv, env):
    cmd = ["python3", "-B", "tools/release-check.py", "guarded", "--out", str(dest / "guard"), "--", *argv]
    with (dest / "stdout").open("xb") as stdout, (dest / "log").open("xb") as log:
        return subprocess.run(cmd, cwd=repo, env=env, stdin=subprocess.DEVNULL,
                              stdout=stdout, stderr=log).returncode


def server(repo, out, i, digest):
    repo, out = repo.resolve(strict=True), out.resolve(strict=True)
    raw = _bytes(out / "plan.json")
    spec = _decode(raw)
    _pin(spec, raw, digest)
    _require("selection" in spec, "server without a split")
    _common_plan(spec, parts(repo / SCRIPT))
    _totals(spec)
    _require(i in _selected(spec), "part not selected")
    module = _selected(spec)[i]
    host = spec["selection"]["server"]
    fields = _shared().host_fields()
    _host_identity(fields, host, sys.version)
    _require(host["user"] == pwd.getpwuid(os.getuid()).pw_name, "wrong user")
    _require(host["path"] == os.environ.get("PATH"), "wrong PATH")
    _require(host["repo"] == str(repo), "wrong server repo")
    _require(host["out"] == str(out), "wrong server out")
    _require("ADT_RELEASE_STEP" not in os.environ, "inherited marker")
    dest = out / f"{i:02}-linux"
    _require(not os.path.lexists(dest), f"{dest.name} already exists")
    _matches(repo, spec["manifest"])
    _require(_sha(_bytes(repo / SCRIPT)) == spec["script"], "wrong server script")
    _server_loader(repo, out.parent, host, spec["parts"][i-1])
    _matches(repo, spec["manifest"])
    _require(_bytes(out / "plan.json") == raw, "plan changed during admission")
    baseline = _pyc(repo)
    tmp = _short_tmp()
    dest.mkdir(mode=0o700)
    marker = secrets.token_hex(16)
    errors = []
    row = dict(plan=digest, host=fields, version=sys.version, root=None, marker=marker, errors=errors)
    if tmp:
        row["tmpdir"] = tmp
    try:
        root = Path(tempfile.mkdtemp(prefix="ap-", dir=out.parent))
        row["root"] = str(root)
        for leaf in ("tmp", "home"):
            (root / dest.name / leaf).mkdir(mode=0o700, parents=True)
        argv = _server_argv(host, dest.name, root, marker, module, tmp)
        code = _run_guard(repo, dest, argv, os.environ.copy())
        if code != 0:
            errors.append(f"guard exit {code}")
        child = _read(dest / "guard" / "guarded-child.json")
        _require(f"ADT_RELEASE_STEP={marker}" in child["argv"], "missing marker")
        errors.extend(_server_raw(spec, dest, i, row, copied=False))
    except INVALID as exc:
        errors.append(str(exc))
    try:
        if _shared().marked(marker):
            errors.append("marked process remains")
    except INVALID as exc:
        errors.append(f"process list: {exc}")
    try:
        if tmp and any(Path(tmp).iterdir()):
            errors.append("folder remains in short TMPDIR")
        if _pyc(repo) != baseline:
            errors.append("changed bytecode")
        _matches(repo, spec["manifest"])
        _require(_bytes(out / "plan.json") == raw, "plan changed during run")
    except INVALID as exc:
        errors.append(str(exc))
    try:
        row["files"] = _inventory(dest)
    except INVALID as exc:
        errors.append(f"inventory: {exc}")
        row["files"] = {}
    row["exit"] = int(bool(errors))
    _save(dest / "host.json", row)
    for message in errors:
        print(message, file=sys.stderr)
    return row["exit"]


def _verify(repo, out, refused, digest=None):
    errors = []
    try:
        raw = _bytes(out / "plan.json")
        spec = _validated_plan(repo, out, raw, digest)
        pairs = commands(spec)
    except INVALID as exc:
        return [f"1: {exc}"]
    try:
        _totals(spec)
    except INVALID as exc:
        errors.append(f"9: {exc}")
    try:
        _layout(out, spec)
    except INVALID as exc:
        errors.append(f"2: {exc}")
    selected = _selected(spec)
    for i, (part, pair) in enumerate(zip(spec["parts"], pairs, strict=True), 1):
        if i in selected:
            errors.extend(_server_half(spec, out, i, digest))
            if not pair:
                continue
            part = dict(part, names=part["mac"], modules=part["mac"])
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
            _attempt(spec, dest, part, pair[k], retry and k == 0, report, module=selected.get(i))
    try:
        _check_records(out, spec, _sha(raw))
    except INVALID as exc:
        errors.append(f"10: {exc}")
    return errors


def check(repo: Path, out: Path, digest=None) -> list[str]:
    return _verify(repo.resolve(), out.resolve(), [], digest)


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="command", required=True)
    for name in ("plan", "bytecode", "check", "server"):
        action = sub.add_parser(name)
        action.add_argument("--out", type=Path, required=True)
        if name == "plan":
            action.add_argument("--select", type=Path)
        else:
            action.add_argument("--plan")
        if name == "server":
            action.add_argument("part", type=int)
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
            plan(repo, args.out, args.select)
        elif args.command == "server":
            return server(repo, args.out, args.part, args.plan)
        elif args.command == "names":
            _names(args.modules)
        elif args.command == "witness":
            witness(args.record, args.modules)
        elif args.command == "bytecode":
            bytecode(repo, args.out, args.stage, args.plan)
        else:
            out = args.out.resolve()
            refused = []
            reasons = _verify(repo, out, refused, args.plan)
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
