"""Local Linux development checks. The host never consults the native seal."""

import ast
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple, Sequence
import uuid

from relay_engine.account_layout import store_root

class Row(NamedTuple):
    file: str
    patterns: tuple[str, ...]
    origins: tuple[tuple[str, str], ...]
    env: tuple[tuple[str, str], ...] = ()
    differences: tuple[tuple[str, str], ...] = ()


DELIVERY = "tools.adapters.tests.test_delivery_interface"
SHELL = "tools.adapters.tests.test_shell_lex"
KIT = "test_kit_requirements"
BRIDGE = "relay_engine.tests.test_no_bridge_runtime"
CREATE = "relay_engine.tests.test_store_create_request"
SERVICE = "relay_engine.tests.test_api_service"
JOIN = "relay_engine.tests.test_operator_daemon_join"
JOIN_EXTRA = ("plugins/adt-orchestrator/*", "skills/*", "shared/*", "vendor/*", "LICENSE", "LICENSES/*")
WIDE = {SERVICE: ("tools/*",), JOIN: ("tools/*", *JOIN_EXTRA)}
KIT_PATH = "/source:/source/tools:/source/tools/kit_tests"
ENGINE_INPUTS = ("tools/relay_engine/*", "tools/adapters/*.py", "tools/adt",
                 "tools/adt-operator-check", "tools/relay")
WARNINGS = (("PYTHONWARNINGS", "error::ResourceWarning"),)


def adapter_row(module, subject):
    test = module.replace(".", "/") + ".py"
    source = "tools/adapters/" + subject + ".py"
    patterns = ("tools/adapters/__init__.py", source, "tools/adapters/tests/__init__.py", test)
    return Row(test, patterns, ((module, test), ("tools.adapters." + subject, source)))


def engine_row(module, *dependencies):
    names = (module, *("relay_engine." + name for name in dependencies))
    origins = tuple((name, "tools/" + name.replace(".", "/") + ".py") for name in names)
    return Row(origins[0][1], ENGINE_INPUTS, origins, WARNINGS)


KIT_TEST = "tools/kit_tests/test_kit_requirements.py"
APPROVED = {
    DELIVERY: adapter_row(DELIVERY, "delivery_interface"),
    SHELL: adapter_row(SHELL, "shell_lex"),
    KIT: Row(KIT_TEST, (KIT_TEST, "README.md", "AGENTS.md", "tools/adt"), ((KIT, KIT_TEST),),
             (("PYTHONPATH", KIT_PATH),)),
    BRIDGE: engine_row(BRIDGE, "api_client", "api_service", "lifecycle_paths", "tests.test_api_service"),
    CREATE: engine_row(CREATE, "api_service", "api_writer", "approval_seal", "store_create",
                       "tests.test_api_service", "tests.test_api_writer"),
    "relay_engine.tests.test_store_cli": engine_row(
        "relay_engine.tests.test_store_cli", "adt_cli", "store_backup", "store_layout",
        "store_steps"),
    "relay_engine.tests.test_records_census": engine_row(
        "relay_engine.tests.test_records_census", "approval_seal", "approvals", "claims", "schema",
        "slips", "tests.records_support"),
    "relay_engine.tests.test_seal_secret_messages": engine_row(
        "relay_engine.tests.test_seal_secret_messages"),
    "relay_engine.tests.test_seal_worker": engine_row(
        "relay_engine.tests.test_seal_worker", "approval_seal", "seal_slots", "seal_types",
        "store_layout", "strings", "tests.seal_standins"),
    "relay_engine.tests.test_principal_construction": engine_row(
        "relay_engine.tests.test_principal_construction"),
    "relay_engine.tests.test_draft_shape": engine_row(
        "relay_engine.tests.test_draft_shape", "envelope", "rules"),
    "relay_engine.tests.test_queue_saga": engine_row(
        "relay_engine.tests.test_queue_saga", "merges", "operator_queue.component",
        "operator_queue.saga", "tests.test_api_writer", "tests.test_apply_calls",
        "tests.test_queue_ingest", "tests.records_seal", "tests.test_records_slips"),
    "relay_engine.tests.test_checkout_route": engine_row(
        "relay_engine.tests.test_checkout_route", "api_writer", "checkout_lock", "checkout_store",
        "tests.test_api_writer"),
    "relay_engine.tests.test_xproject_answer_entry": engine_row(
        "relay_engine.tests.test_xproject_answer_entry", "api_xproject", "held_relays", "xproject",
        "tests.records_seal", "tests.test_api_writer", "tests.test_xproject"),
    "relay_engine.tests.test_queue_ingest": engine_row(
        "relay_engine.tests.test_queue_ingest", "operator_queue.ingest", "operator_queue.records",
        "submit", "tests.test_catalogue", "tests.test_submit"),
    "relay_engine.tests.test_provisioning_claim": engine_row(
        "relay_engine.tests.test_provisioning_claim", "api_provisioning_service", "api_writer",
        "provisioning_cli", "tests.test_api_relay_read", "tests.relay_reads_fixtures"),
    SERVICE: engine_row(SERVICE, "api_service", "api_compose", "api_keys", "api_platform")._replace(
        patterns=WIDE[SERVICE],
        differences=(
            (SERVICE + ".EngineServeSealSetupTests.test_isolated_exclusion_and_renderer_follow_writer_lifetime",
             "the tmutil branch is macOS only, on Linux the same test takes the cachedir branch"),
            (SERVICE + ".ApiServiceTests.test_no_2_9_7_paths_touched",
             "the check of the left .adt/run folder is macOS only"),
            (SERVICE + ".ApiServiceTests.test_no_2_9_7_paths_touched_beside_a_neighbour_daemon",
             "the check of the left .adt/run folder is macOS only"),
        )),
    JOIN: engine_row(JOIN, "api_client", "api_operator_bridge", "api_service", "lifecycle_paths",
                     "tests.owner_home", "tests.test_api_service")._replace(
        patterns=WIDE[JOIN],
        differences=(
            (JOIN + ".OperatorDaemonJoinTests.test_real_guarded_reply",
             "without a browser the answer goes by HTTP"),
            (JOIN + ".OperatorDaemonJoinTests.test_projects_without_pending_items_or_folders",
             "the browser half does not run"),
            (JOIN + ".OperatorDaemonJoinTests.test_installed_cli_delivers_and_reaps_held_notifier_on_term",
             "the custodian inventory uses /proc and not lsof"),
            (JOIN + ".OperatorDaemonJoinTests.test_waiver_context_from_real_producer",
             "the browser half does not run"),
        )),
}
GUARD = ("tools/release-check.py", "tools/isolated_runner.py", *(
    f"tools/relay_engine/{name}.py" for name in
    ("__init__", "approval_seal", "seal_slots", "seal_files", "seal_types", "jcs",
     "strings", "api_definitions")))
PLATFORM = "linux/arm64"
NOTICE = ("Linux development check. No macOS, integration or release evidence. "
          "Process identity uses /proc on Linux.")
DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
DOCKER_CHILD = ContextVar("DockerChild")
OVERRIDES = ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_TLS_VERIFY",
             "DOCKER_CERT_PATH", "DOCKER_API_VERSION", "DOCKER_DEFAULT_PLATFORM")
ID = re.compile("[0-9a-f]{64}")


def require(ok, why):
    if not ok:
        raise ValueError(why)


def write(path, data):
    with path.open("x") as stream:
        json.dump(data, stream, indent=2)
        stream.write("\n")


def valid_name(name):
    require(re.fullmatch("[a-z0-9-]{1,40}", name), "invalid result name")


@contextmanager
def directory(path):
    fd = os.open("/", DIRECTORY)
    try:
        for part in Path(path).absolute().parts[1:]:
            require(part != "..", "unsafe directory")
            child = os.open(part, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def result_dir(home_fd, name):
    valid_name(name)
    parent = "adt-isolated"
    try:
        try:
            os.mkdir(parent, 0o700, dir_fd=home_fd)
        except FileExistsError:
            pass
        fd = os.open(parent, DIRECTORY, dir_fd=home_fd)
    except OSError as exc:
        raise ValueError(f"unsafe result parent: {exc}") from exc
    try:
        info = os.fstat(fd)
        require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700,
                "result parent must be private and owned by this user")
        os.mkdir(name, 0o700, dir_fd=fd)
        return os.open(name, DIRECTORY, dir_fd=fd)
    finally:
        os.close(fd)


def git(repo, *args, stdin=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0")
    command = ["git", "-C", repo, *args]
    result = subprocess.run(command, env=env, input=stdin, capture_output=True, timeout=60)
    require(result.returncode == 0, "git failed: " + result.stderr.decode(errors="replace"))
    return result.stdout


def source_tree(repo, args):
    for kind in ("commit", "tree"):
        oid = getattr(args, kind)
        if oid is not None:
            require(re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", oid), "invalid " + kind)
            try:
                actual = git(repo, "cat-file", "-t", oid).strip().decode()
            except ValueError as exc:
                raise ValueError("unknown " + kind) from exc
            require(actual == kind, "expected " + kind)
            break
    else:
        require(not git(repo, "status", "--porcelain", "--untracked-files=no"),
                "changed tracked files need --commit or --tree")
        oid = "HEAD"
    return git(repo, "rev-parse", "--verify", oid + "^{tree}").strip().decode()


def save(target, path, mode, data):
    require(not path.startswith("/") and not {"", ".", "..", ".git"}.intersection(path.split("/")),
            "unsafe input path")
    dest = target / path
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("xb") as stream:
        stream.write(data)
        os.fchmod(stream.fileno(), mode)
    return dict(path=path, mode=mode, sha256=hashlib.sha256(data).hexdigest())


def read_blobs(repo, oids: Sequence[str]) -> dict[str, bytes]:
    distinct = dict.fromkeys(oids)
    request = b"".join(oid.encode("ascii") + b"\n" for oid in distinct)
    reply = git(repo, "cat-file", "--batch", stdin=request)
    pos = 0
    blobs = {}
    for oid in distinct:
        require(pos < len(reply), "short batch reply")
        newline = reply.find(b"\n", pos)
        require(newline >= 0, "missing batch header line end")
        header = reply[pos:newline].split(b" ")
        require(header[0] == oid.encode("ascii"), "wrong batch ID")
        require(header[1:] != [b"missing"], "missing batch object")
        require(len(header) == 3, "invalid batch header")
        require(header[1] == b"blob", "wrong batch type")
        require(re.fullmatch(rb"0|[1-9][0-9]*", header[2]), "wrong batch size")
        start = newline + 1
        end = start + int(header[2])
        require(end <= len(reply), "short batch reply")
        require(reply[end:end + 1] == b"\n", "missing batch line end")
        blobs[oid] = reply[start:end]
        pos = end + 1
    require(pos == len(reply), "additional batch data")
    return blobs


def stage(repo, tree, patterns, target):
    target.mkdir()
    entries = {}
    for line in git(repo, "ls-tree", "-rz", tree).split(b"\0"):
        if line:
            meta, path = line.split(b"\t", 1)
            entries[os.fsdecode(path)] = meta.decode().split()
    selected = set()
    for pattern in patterns:
        require(pattern, "empty pattern")
        matches = fnmatch.filter(entries, pattern)
        require(matches, f"missing input: {pattern}")
        selected.update(matches)
    paths = sorted(selected)
    for path in paths:
        mode, kind, oid = entries[path]
        require(kind == "blob" and mode in ("100644", "100755"), f"invalid mode: {path}")
    blobs = read_blobs(repo, [entries[path][2] for path in paths])
    files = []
    for path in paths:
        mode, _, oid = entries[path]
        data = blobs[oid]
        digest = hashlib.new("sha1" if len(oid) == 40 else "sha256")
        digest.update(f"blob {len(data)}\0".encode() + data)
        require(oid == digest.hexdigest(), "blob mismatch")
        files.append(dict(save(target, path, int(mode, 8) & 0o777, data), blob=oid))
    return files


def copy_guard(target):
    target.mkdir()
    rows = []
    root = Path(__file__).resolve().parents[1]
    for path in GUARD:
        file = root / path
        with directory(file.parent) as parent:
            fd = os.open(file.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                require(stat.S_ISREG(info.st_mode), "guard input must be a regular file")
                rows.append(save(target, path, info.st_mode & 0o755, stream.read()))
    return rows


def check_row(module, row):
    """Check the allowlist before looking up a Git tree."""
    roots = ("tools/relay_engine/", "tools/adapters/", "tools/kit_tests/")
    singles = {"tools/adt", "tools/adt-operator-check", "tools/relay", "README.md", "AGENTS.md"}

    def valid(path, pattern=False):
        if not isinstance(path, str) or "\\" in path or "\0" in path:
            return False
        parts = path.split("/")
        if any(part in ("", ".", "..") for part in parts):
            return False
        if any(ch in part for part in (parts[:-1] if pattern else parts) for ch in "*?["):
            return False
        if pattern and path in WIDE.get(module, ()):
            return True
        return path in singles or path.startswith(roots)

    require(isinstance(row, Row) and valid(row.file), "bad row path")
    require(row.patterns and all(valid(p, True) for p in row.patterns), "bad pattern")
    require(all(valid(p) for _, p in row.origins), "bad origin path")
    origins = dict(row.origins)
    require(len(origins) == len(row.origins) and origins.get(module) == row.file, "wrong origins")
    allowed = {("PYTHONPATH", "/source:/source/tools"), ("PYTHONPATH", KIT_PATH), *WARNINGS}
    require(len(dict(row.env)) == len(row.env) and all(pair in allowed for pair in row.env),
            "invalid environment")


def check_files(row, selected):
    require(row.file in selected and all(path in selected for _, path in row.origins),
            "file or origin outside expanded row")


def bindings(body, *, top=False):
    """Collect declarations without importing the staged code on the host."""
    names = {}

    def bind(name, node):
        require(name not in names, f"test definition: duplicate {name}")
        names[name] = node

    for node in body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        if not top and isinstance(node, ast.Pass):
            continue
        if (top and isinstance(node, ast.If) and not node.orelse
                and ast.unparse(node.test) == "__name__ == '__main__'"):
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bind(node.name, node)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                require(alias.name != "*", "test definition: star import")
                bind(alias.asname or alias.name.split(".")[0], node)
        elif (not top and isinstance(node, ast.AnnAssign) and node.simple == 1
              and isinstance(node.target, ast.Name)):
            bind(node.target.id, node)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                require(isinstance(target, ast.Name), "test definition: assignment")
                bind(target.id, node)
        else:
            raise ValueError(f"test definition: unsupported statement on line {node.lineno}")
    return names


def imported_file(statement, alias, source):
    if not isinstance(statement, (ast.Import, ast.ImportFrom)):
        return None
    if isinstance(statement, ast.ImportFrom) and (statement.level or not statement.module):
        return None
    target = next(a for a in statement.names if (a.asname or a.name.split(".")[0]) == alias)
    name = target.name
    if isinstance(statement, ast.ImportFrom):
        name = statement.module + "." + name
    elif not target.asname:
        name = alias
    path = Path(*name.split(".")).with_suffix(".py")
    candidates = [folder / path for folder in (source, source / "tools", source / "tools/kit_tests")
                  if (folder / path).is_file()]
    require(len(candidates) <= 1, "test definition: ambiguous base or module")
    return candidates[0] if candidates else None


def test_base(base, names, source, chain=(), *, local=None):
    """Check the reachable bases before deciding which classes are inert helpers."""
    if isinstance(base, ast.Name) and local is not None:
        cls = names.get(base.id)
        if not isinstance(cls, ast.ClassDef):
            return False
        local.add(base.id)
        key = (None, base.id)
        parents = names
    elif isinstance(base, ast.Attribute) and isinstance(base.value, ast.Name):
        alias = base.value.id
        statement = names.get(alias)
        if alias == "unittest" and base.attr == "TestCase":
            return isinstance(statement, ast.Import) and any(
                a.name == "unittest" and (a.asname or a.name) == alias for a in statement.names)
        if not isinstance(statement, ast.ImportFrom):
            return False
        file = imported_file(statement, alias, source)
        if file is None:
            return False
        key = (file, base.attr)
        parents = bindings(ast.parse(file.read_bytes()).body, top=True)
        cls = parents.get(base.attr)
        local = None
    else:
        return False
    require(key not in chain, "test definition: base cycle")
    require(len(chain) < 3, "test definition: base depth")
    if not isinstance(cls, ast.ClassDef) or not cls.bases:
        return False
    require(not cls.decorator_list and not cls.keywords and len(cls.bases) == 1,
            "test definition: unsupported base")
    members = bindings(cls.body)
    require(not any(n.startswith("test") or n == "runTest" for n in members),
            "test definition: base member")
    return test_base(cls.bases[0], parents, source, (*chain, key), local=local)


def expected_ids(module, row, source):
    names = bindings(ast.parse((source / row.file).read_bytes()).body, top=True)
    classes = {name: node for name, node in names.items() if isinstance(node, ast.ClassDef)}
    for name, node in names.items():
        if name == "setUpModule":
            if isinstance(node, ast.FunctionDef):
                continue
            require(isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.value, ast.Attribute) and isinstance(node.value.value, ast.Name),
                    "test definition: setUpModule")
            alias = node.value.value.id
            require(imported_file(names.get(alias), alias, source) is not None,
                    "test definition: setUpModule source")
        require(name not in ("load_tests", "tearDownModule"),
                f"test definition: {name}")
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Name):
            require(node.value.id not in classes, "test definition: class alias")
    ids = []
    local = set()
    helpers = {}
    for name, cls in sorted(classes.items()):
        members = bindings(cls.body)
        require("runTest" not in members, "test definition: runTest")
        methods = sorted(n for n in members if n.startswith("test"))
        if not methods:
            helpers[name] = cls
            continue
        require(not cls.decorator_list and not cls.keywords, "test definition: decorated class")
        require(len(cls.bases) == 1 and test_base(cls.bases[0], names, source, local=local),
                "test definition: unknown base")
        for method in methods:
            fn = members[method]
            require(isinstance(fn, ast.FunctionDef) and not fn.decorator_list,
                    f"test definition: unsupported method {method}")
            ids.append(f"{module}.{name}.{method}")
    for name, cls in helpers.items():
        if name not in local:
            for base in cls.bases:
                require(not (isinstance(base, ast.Name) and base.id in classes)
                        and not test_base(base, names, source), "test definition: helper base")
    require(ids, "empty test definition")
    for test, _ in row.differences:
        require(test in ids, f"unknown difference: {test}")
    return ids


def expected_seed(run, slot):
    # Linux tmpfs directories use 40 bytes for the directory and 20 per child.
    directory_fields = dict(type=stat.S_IFDIR, mode=0o700, mtime_ns=1_700_000_000_000_000_000)
    owned = dict(directory_fields, uid=501, gid=20)
    return dict(exists=True, folder=owned, entries={"projects": dict(owned, size=80)},
                projects={f"{run}-{slot}-{i}": directory_fields for i in range(2)})


def modules(args, approved):
    valid_name(args.name)
    require(1 <= args.workers <= 4 and args.cap_seconds > 0, "invalid workers or cap")
    chosen = {}
    for arg in args.modules:
        name, sep, value = arg.partition("=")
        require(name in approved and name not in chosen, "select once from approved modules: "
                + ", ".join(approved))
        require(not sep or re.fullmatch("[1-9][0-9]*", value), "invalid count")
        check_row(name, approved[name])
        chosen[name] = int(value) if sep else None
    require(chosen, "no modules")
    return chosen


def docker_call(argv, seconds):
    """Cleanup remains available when the signal handler closes admission."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        with subprocess.Popen(argv, start_new_session=True, stdout=out, stderr=err) as child:
            expired = False
            try:
                child.wait(timeout=seconds)
            except subprocess.TimeoutExpired:
                expired = True
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()
            out.seek(0)
            err.seek(0)
            return DOCKER_CHILD.get()(child.returncode, out.read(), err.read(), timed_out=expired)


def output(response, operation):
    require(not response.timed_out and response.exit == 0,
            f"Docker {operation} failed: {response.stderr.decode(errors='replace')[:400]}")
    return response.stdout.decode().strip()


def one(data):
    rows = json.loads(data)
    require(isinstance(rows, list) and len(rows) == 1, "expected one inspect record")
    return rows[0]


def local_endpoint(docker, environ):
    for key in OVERRIDES:
        require(key not in environ, f"unset {key} for the local endpoint")
    info = one(output(docker_call([docker, "context", "inspect"], 15), "context"))
    endpoint = info["Endpoints"]["docker"]["Host"]
    require(endpoint.startswith("unix:///") and Path(endpoint[7:]).is_socket(),
            "Docker endpoint must be an existing local Unix socket")
    return endpoint


def call(plan, seconds, *args):
    require(os.environ.get("DOCKER_HOST") == plan["endpoint"], "changed Docker endpoint")
    return output(docker_call([plan["docker"], *args], seconds), args[0])


def resolve(release, plan, args):
    docker = plan["docker"]
    require(os.environ.get("DOCKER_HOST") == plan["endpoint"], "changed Docker endpoint")
    platform = release.native_platform(docker)
    require(platform == PLATFORM, f"isolated requires {PLATFORM}")
    require(os.environ.get("DOCKER_HOST") == plan["endpoint"], "changed Docker endpoint")
    record = release.resolve_image(docker, platform)
    index = release.pinned(record, args.image)
    image = one(call(plan, 15, "image", "inspect", "--platform", platform, index))
    require(image["Os"] + "/" + image["Architecture"] == platform and
            re.fullmatch("sha256:[0-9a-f]{64}", image["Id"]), "wrong platform image")
    config = image["Config"]
    require(not config.get("Entrypoint") and not config.get("Volumes"), "unexpected image defaults")
    plan.update(index=index, image=image["Id"], platform=platform, image_env=config["Env"],
                image_labels=config.get("Labels") or {})


def runner_argv(slot):
    return ["python3", "-B", "-P", "/guard/tools/isolated_runner.py", "run",
            slot["run"], slot["slot"], slot["module"]]


def launch_spec(plan, slot):
    base = Path(plan["folder"])
    worker = base / slot["slot"]
    cmd = ["python3", "-B", "-P", "/guard/tools/isolated_runner.py", "seed", "/input.json",
           "--", "python3", "-B", "/guard/tools/release-check.py", "guarded", "--out",
           "/evidence/guard", "--", *runner_argv(slot)]
    return dict(name=slot["name"], image=plan["image"], index=plan["index"], cmd=cmd,
                labels=plan["image_labels"] | slot["labels"],
                env=[*plan["image_env"], "HOME=/scratch", "TMPDIR=/scratch"],
                tmpfs={"/scratch": "rw,uid=501,gid=20,mode=0700"},
                mounts={"/source": (str(base / "source"), False),
                        "/guard": (str(base / "guard"), False),
                        "/input.json": (str(worker / "input.json"), False),
                        "/evidence": (str(worker / "evidence"), True)})


def create_args(spec):
    args = ["create", "--pull=never", "--platform", PLATFORM, "--name", spec["name"],
            "--network", "none", "--ipc", "private", "--user", "501:20", "--init",
            "--workdir", "/source", "--tmpfs", "/scratch:" + spec["tmpfs"]["/scratch"]]
    for key, value in spec["labels"].items():
        args.extend(["--label", f"{key}={value}"])
    for variable in spec["env"][-2:]:
        args.extend(["--env", variable])
    for dest, (source, writable) in spec["mounts"].items():
        require("," not in source, "unsupported mount path")
        mount = f"type=bind,source={source},target={dest}"
        args.extend(["--mount", mount if writable else mount + ",readonly"])
    return [*args, spec["index"], *spec["cmd"]]


def platform_field(spec, inspected):
    if inspected.get("Image") == spec["image"]:
        return "Image"
    descriptor = inspected.get("ImageManifestDescriptor") or {}
    if inspected.get("Image") == spec["index"] and descriptor.get("digest") == spec["image"]:
        return "ImageManifestDescriptor.digest"
    return None


def launch_problems(spec, inspected):
    problems = []
    config = inspected["Config"]
    host = inspected["HostConfig"]
    if inspected["Name"] != "/" + spec["name"]:
        problems.append("name")
    if not platform_field(spec, inspected):
        problems.append("image")
    for data, expected in [
            (config, dict(User="501:20", WorkingDir="/source", Labels=spec["labels"],
                          Image=spec["index"], Cmd=spec["cmd"])),
            (host, dict(NetworkMode="none", PidMode="", IpcMode="private", Init=True,
                        Privileged=False, Tmpfs=spec["tmpfs"]))]:
        problems.extend(key for key, value in expected.items() if data.get(key) != value)
    for key in ("Devices", "DeviceRequests", "DeviceCgroupRules", "CapAdd", "SecurityOpt",
                "VolumesFrom", "Binds", "Links", "UTSMode"):
        if host.get(key):
            problems.append(key)
    if config.get("Entrypoint") or sorted(config["Env"]) != sorted(spec["env"]):
        problems.append("entrypoint or environment")
    actual = sorted((m["Destination"], m["Source"], m["RW"], m["Type"])
                    for m in inspected["Mounts"])
    expected = sorted((dst, src, rw, "bind") for dst, (src, rw) in spec["mounts"].items())
    if actual != expected:
        problems.append("mounts")
    return problems


WORKER_FILES = ("input.json", "create.json", "exit.json", "evidence/seed.json",
                "evidence/runner.json", "evidence/tests.json", "evidence/output.log",
                "evidence/guard/guarded-child.json", "evidence/guard/result.json",
                "evidence/guard/seal-before.json", "evidence/guard/seal-after.json")


def identity(slot):
    return {key: slot[key] for key in ("run", "slot", "module")}


def evidence_files(folder):
    paths = {str(p.relative_to(folder)): p.lstat().st_mode for p in folder.rglob("*")}
    dirs = {"evidence", "evidence/guard"}
    require(not folder.is_symlink() and set(paths) == set(WORKER_FILES) | dirs and
            all((stat.S_ISDIR(mode) if name in dirs else stat.S_ISREG(mode))
                for name, mode in paths.items()), "wrong file set")
    records = {}
    for name in WORKER_FILES:
        try:
            data = (folder / name).read_text()
            if name.endswith(".log"):
                records[name] = data.partition("\n")[0]
                require("\n" in data, "incomplete log")
            else:
                records[name] = json.loads(data)
                require(isinstance(records[name], dict), "not an object")
        except (OSError, ValueError) as error:
            raise ValueError(f"{name}: {error}") from error
    return records


def test_result(slot, tests):
    require(tests["origins"] == slot["origins"], "wrong origin")
    ids = slot["ids"]
    outcomes = tests["outcomes"]
    executed = [name for name, status in outcomes]
    require(ids and ids == tests["loaded"] == executed and len(set(ids)) == len(ids),
            "wrong test IDs")
    require(slot["count"] in (None, len(ids)), "wrong count")
    statuses = [status for name, status in outcomes]
    require(all(s in ("pass", "fail") for s in statuses), "invalid test outcome")
    return int("fail" in statuses)


def docker_ns(text):
    """Parse UTC inspect timestamps without rounding through floating point."""
    if isinstance(text, str):
        match = re.fullmatch(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]{1,9}))?Z", text)
        if match:
            stamp = datetime.fromisoformat(match[1])
            require(stamp.year != 1, "unset Docker time")
            delta = stamp - datetime(1970, 1, 1)
            return (delta.days * 86400 + delta.seconds) * 10**9 + int((match[2] or "").ljust(9, "0"))
    raise ValueError("invalid Docker time")


def peak_overlap(intervals):
    """Sum half-open spans covered by two or more workers, once per span."""
    events = [(start, 1) for start, _ in intervals] + [(end, -1) for _, end in intervals]
    previous = active = peak = ns = 0
    for point, change in sorted(events):
        if active >= 2:
            ns += point - previous
        active += change
        peak = max(peak, active)
        previous = point
    return dict(peak=peak, ns=ns)


def intervals(tests, runner, ended):
    start, end = tests.get("start_ns"), tests.get("end_ns")
    require(type(start) is int and start > 0, "invalid start_ns")
    require(type(end) is int and start < end <= runner["first_ns"], "invalid start_ns or end_ns")
    clock = tests.get("clock")
    require(isinstance(clock, dict) and set(clock) == {"boot", "time"}
            and all(isinstance(v, str) and v for v in clock.values()), "invalid clock")
    try:
        created, finished = docker_ns(ended.get("started")), docker_ns(ended.get("finished"))
    except ValueError as exc:
        raise ValueError("invalid started or finished") from exc
    require(created < finished, "invalid started or finished order")
    return dict(start_ns=start, end_ns=end, clock=clock,
                started_ns=created, finished_ns=finished)


def overlaps(workers):
    reason = None
    if not workers or any("clock" not in w for w in workers):
        reason = "missing worker interval"
    elif any(w["clock"] != workers[0]["clock"] for w in workers):
        reason = "different test clocks"
    if reason:
        return dict(test_overlap=None, container_overlap=None, overlap_reason=reason)
    return dict(test_overlap=peak_overlap([(w["start_ns"], w["end_ns"]) for w in workers]),
                container_overlap=peak_overlap([(w["started_ns"], w["finished_ns"]) for w in workers]),
                overlap_reason=None)


def check_evidence(slot, records):
    who = identity(slot)
    require(records["input.json"] == slot, "input.json mismatch")
    for name in ("create.json", "exit.json", "evidence/seed.json", "evidence/tests.json",
                 "evidence/runner.json"):
        require(all(records[name].get(k) == v for k, v in who.items()), name + " identity")
    require(records["evidence/output.log"] == " ".join(who.values()), "evidence/output.log identity")
    created, ended = records["create.json"], records["exit.json"]
    require(ID.fullmatch(created["id"]) and created["id"] == ended["id"], "exit.json id")
    child = records["evidence/guard/guarded-child.json"]
    result = records["evidence/guard/result.json"]
    for name, data in (("guarded-child", child), ("result", result)):
        require(data["argv"] == runner_argv(slot), f"evidence/guard/{name}.json argv")
    runner = records["evidence/runner.json"]
    for key in ("pid", "pgid"):
        require(type(child[key]) is int and child[key] > 0 and runner[key] == child[key], key)
    require(child["pid"] == child["pgid"], "wrong child group")
    before = records["evidence/guard/seal-before.json"]
    after = records["evidence/guard/seal-after.json"]
    seed = records["evidence/seed.json"]["seal"]
    require(seed == slot["seed"], "evidence/seed.json wrong seed")
    require(before == seed, "evidence/guard/seal-before.json wrong seed")
    if after != before and result["seal_difference"] is True:
        raise ValueError("seal difference")
    require(after == before, "evidence/guard/seal-after.json mismatch")
    require(result["error"] is None, "guard error")
    for field in ("signal", "seal_stop"):
        require(field not in result, "guard " + field)
    require(result["seal_difference"] is False, "guard seal_difference")
    for field in ("adopted", "drained"):
        require(runner[field] is True, "runner " + field)
    first, end = runner.get("first_ns"), runner.get("end_ns")
    require(type(first) is int and type(end) is int and 0 < first <= end, "invalid first_ns or end_ns")
    require(isinstance(runner["first"], list), "invalid drain record")
    if runner["reason"] not in ("ok", "test failure"):
        raise ValueError(runner["reason"])
    code = test_result(slot, records["evidence/tests.json"])
    require(runner["reason"] == ("test failure" if code else "ok"), "runner reason")
    for value in (ended["exit"], result["command_exit"], result["exit"], runner["test_exit"]):
        require(type(value) is int and value == code, "inconsistent exit")
    return code, runner["reason"], intervals(records["evidence/tests.json"], runner, ended)


def verdict(slot, code, reason):
    worker = dict(identity(slot), accepted=code == 0, exit=code, reason=reason)
    if code == 0 and slot.get("differences"):
        worker["differences"] = slot["differences"]
    return worker


def worker_verdict(plan, slot, folder):
    try:
        require(plan["run"] == slot["run"], "wrong run")
        code, why, timing = check_evidence(slot, evidence_files(folder))
        return verdict(slot, code, why) | timing
    except (ValueError, OSError, TypeError, KeyError, IndexError) as exc:
        return verdict(slot, 2, str(exc))


def prepare(plan, repo, chosen, approved):
    root = Path(plan["folder"])
    files = stage(repo, plan["tree"], [pat for m in chosen for pat in approved[m].patterns], root / "source")
    plan.update(files=files, guard=copy_guard(root / "guard"))
    for i, (module, count) in enumerate(chosen.items(), 1):
        number = str(i)
        run = plan["run"]
        row = approved[module]
        paths = {f["path"] for f in files}
        selected = {path for pattern in row.patterns for path in fnmatch.filter(paths, pattern)}
        check_files(row, selected)
        ids = expected_ids(module, row, root / "source")
        origins = {key: "/source/" + path for key, path in row.origins}
        slot = dict(run=run, slot=number, module=module, ids=ids, count=count, origins=origins,
                    env=dict(row.env), differences=[list(pair) for pair in row.differences],
                    name=f"adt-isolated-{run}-{number}", labels={"adt.run": run, "adt.slot": number},
                    files=files, cap=plan["cap"], seed=expected_seed(run, number),
                    store=str(store_root("/scratch")))
        plan["slots"].append(slot)
        folder = root / number
        (folder / "evidence").mkdir(parents=True)
        write(folder / "input.json", slot)
    write(root / "plan.json", plan)


def inspect(plan, receipt, cid):
    require(ID.fullmatch(cid), "invalid container id")
    obj = one(call(plan, 15, "inspect", "--type", "container", cid))
    slot = receipt["slot"]
    labels = obj["Config"]["Labels"]
    require(obj["Id"] == cid and obj["Name"] == "/" + slot["name"] and
            all(labels.get(k) == v for k, v in slot["labels"].items()), "unknown container owner")
    return obj


def recover(plan, receipt):
    # A timed-out client can leave a create pending in the daemon.
    slot = receipt["slot"]
    filters = ["--filter", "name=^/" + slot["name"] + "$"]
    for k, v in slot["labels"].items():
        filters.extend(["--filter", f"label={k}={v}"])
    deadline = time.monotonic() + 60
    for _ in range(60):
        if time.monotonic() >= deadline:
            break
        ids = call(plan, 15, "ps", "-aq", "--no-trunc", *filters)
        if ids:
            obj = inspect(plan, receipt, ids)
            require(platform_field(launch_spec(plan, slot), obj), "unknown container image")
            receipt["id"] = ids
            return
        time.sleep(1)
    raise ValueError("create may still complete")


def remove(plan, receipt):
    if not receipt.get("id"):
        recover(plan, receipt)
    cid = receipt["id"]
    obj = inspect(plan, receipt, cid)
    if obj["State"]["Running"]:
        call(plan, 30, "stop", "--time", "10", cid)
        obj = inspect(plan, receipt, cid)
    require(not obj["State"]["Running"], "container still running")
    if receipt.get("started") and not (receipt["folder"] / "exit.json").exists():
        write(receipt["folder"] / "exit.json",
              dict(identity(receipt["slot"]), id=cid, exit=obj["State"]["ExitCode"]))
    call(plan, 60, "rm", cid)
    receipt["removed"] = True


def cleanup(plan, receipts):
    problems = []
    for receipt in receipts:
        if not receipt.get("removed"):
            try:
                remove(plan, receipt)
            except Exception as error:
                problems.append(f"cleanup unknown: {error}")
    if receipts:
        try:
            remaining = call(plan, 15, "ps", "-aq", "--no-trunc", "--filter", "label=adt.run=" + plan["run"])
            require(not remaining, "container remains")
        except Exception as error:
            problems.append(f"cleanup unknown: {error}")
    for name in ("source", "guard"):
        folder = Path(plan["folder"]) / name
        try:
            if os.path.lexists(folder):
                shutil.rmtree(folder)
            require(not os.path.lexists(folder), f"retained {name}")
        except Exception as error:
            problems.append(f"cleanup failed: {error}")
    return problems


def admit(release, plan, slot, receipts):
    folder = Path(plan["folder"]) / slot["slot"]
    spec = launch_spec(plan, slot)
    receipt = dict(slot=slot, folder=folder)
    args = create_args(spec)
    require(not release.STOP.is_set(), "interrupted before create")
    receipts.append(receipt)
    cid = call(plan, 60, *args)
    require(ID.fullmatch(cid), "create returned no valid id")
    receipt["id"] = cid
    write(folder / "create.json", dict(identity(slot), id=cid))
    require(not release.STOP.is_set(), "interrupted during create")
    actual = inspect(plan, receipt, cid)
    problems = launch_problems(spec, actual)
    field = platform_field(spec, actual)
    print(f"isolated {slot['name']} platform image field {field} "
          f"Image={actual.get('Image')} descriptor={actual.get('ImageManifestDescriptor')}",
          flush=True)
    require(not problems, "launch mismatch: " + ", ".join(problems))
    require(actual["State"]["Status"] == "created", "unexpected state before start")
    receipt["image_field"] = field
    receipt["deadline"] = time.monotonic() + slot["cap"] + 60
    require(not release.STOP.is_set(), "interrupted before start")
    call(plan, 30, "start", cid)
    receipt["started"] = True
    return receipt


def supervise(release, plan, receipts, completed):
    queue = list(plan["slots"])
    active = []
    while queue or active:
        require(not release.STOP.is_set(), "interrupted")
        while queue and len(active) < plan["workers"]:
            active.append(admit(release, plan, queue.pop(0), receipts))
        for receipt in active.copy():
            require(not release.STOP.is_set(), "interrupted")
            cid, slot = receipt["id"], receipt["slot"]
            obj = inspect(plan, receipt, cid)
            if obj["State"]["Running"]:
                if time.monotonic() < receipt["deadline"]:
                    continue
                call(plan, 30, "stop", "--time", "10", cid)
                obj = inspect(plan, receipt, cid)
                decision = verdict(slot, 2, "runner does not answer")
            else:
                decision = None
            state = obj["State"]
            require(state["Status"] == "exited", "unexpected final container state")
            write(receipt["folder"] / "exit.json",
                  dict(identity(slot), id=cid, exit=state["ExitCode"],
                       started=state.get("StartedAt"), finished=state.get("FinishedAt")))
            remove(plan, receipt)
            if decision is None:
                decision = worker_verdict(plan, slot, receipt["folder"])
            completed[slot["slot"]] = dict(decision, image_field=receipt["image_field"])
            active.remove(receipt)
        if active and (not queue or len(active) == plan["workers"]):
            release.STOP.wait(1)


def report(plan, completed, errors):
    why = "; ".join(errors)
    decisions = [completed.get(s["slot"], verdict(s, 2, why or "no record")) for s in plan["slots"]]
    code = max((w["exit"] for w in decisions), default=2)
    if errors:
        code = 2
    report = dict(run=plan["run"], start=plan["start"], end=time.time_ns(), workers=decisions,
                  files=plan.get("files", []), guard=plan.get("guard", []), tree=plan.get("tree"),
                  evidence=code == 0 and all(s["count"] is not None for s in plan["slots"]),
                  error=why or None, exit=code, notice=NOTICE, **overlaps(decisions))
    root = Path(plan["folder"])
    temp = root / ".isolated.json"
    write(temp, report)
    os.replace(temp, root / "isolated.json")
    require(json.loads((root / "isolated.json").read_bytes()) == report, "missing report")
    for error in errors:
        print("isolated:", error, file=sys.stderr)
    for worker in decisions:
        print(worker["module"], worker["reason"], file=sys.stderr)
        for name, difference in worker.get("differences", ()):
            print(name, difference, file=sys.stderr)
    print(root / "isolated.json", NOTICE)
    return code


def run(release, args, repo, environ, *, approved=APPROVED, home=None):
    token = DOCKER_CHILD.set(release.DockerChild)
    pinned_host = False
    try:
        chosen = modules(args, approved)
        if home is None:
            home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        with directory(home) as home_fd:
            os.close(result_dir(home_fd, args.name))
        plan = dict(run=uuid.uuid4().hex, start=time.time_ns(), workers=args.workers,
                    cap=args.cap_seconds, folder=str(home / "adt-isolated" / args.name), slots=[])
        receipts, completed, errors = [], {}, []
        try:
            plan["tree"] = source_tree(repo, args)
            plan["docker"] = release._docker_binary(environ)
            endpoint = local_endpoint(plan["docker"], os.environ.copy() | environ)
            plan["endpoint"] = os.environ["DOCKER_HOST"] = endpoint
            pinned_host = True
            resolve(release, plan, args)
            prepare(plan, repo, chosen, approved)
            supervise(release, plan, receipts, completed)
        except Exception as exc:
            errors.append(str(exc))
        finally:
            errors.extend(cleanup(plan, receipts))
        if release.STOP.is_set():
            errors.append("interrupted")
        return report(plan, completed, errors)
    except Exception as exc:
        print("isolated:", exc, file=sys.stderr)
        return 2
    finally:
        if pinned_host:
            os.environ.pop("DOCKER_HOST", None)
        DOCKER_CHILD.reset(token)
