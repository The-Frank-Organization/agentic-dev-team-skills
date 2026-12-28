"""Opt-in macOS write barrier for a small, reviewed set of guarded tests.

The isolated launcher below imports only the standard library. The guard
supplies the absolute paths. A refusal never falls back to an ordinary run.
"""

import ctypes
from dataclasses import dataclass
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import signal
import stat
import sys
import time
import uuid

CHECKOUT = Path(__file__).resolve().parents[1]
SANDBOX = Path("/usr/bin/sandbox-exec")
START_LIMIT = 10
FIXED = {"launchctl": "/bin/launchctl", "open": "/usr/bin/open", "ssh": "/usr/bin/ssh",
         "osascript": "/usr/bin/osascript", "tmutil": "/usr/bin/tmutil"}


@dataclass(frozen=True)
class Row:
    file: str
    digests: tuple[tuple[str, str], ...]
    starts: tuple[str, ...]


APPROVED = {
    "relay_engine.tests.test_strings_gate": Row(
        "tools/relay_engine/tests/test_strings_gate.py",
        (("tools/relay_engine/tests/test_strings_gate.py",
          "584b15959651766d2a2492a674ff254a815cfbee576ea47daa8ad39811a8d2db"),), ()),
    "relay_engine.tests.test_version": Row(
        "tools/relay_engine/tests/test_version.py",
        (("tools/relay_engine/tests/test_version.py",
          "15ec0f8f5e98e44ac04a3b60986aa5066c40d9efef921ae6802eca788014ddf6"),),
        ("interpreter: relay version", "interpreter: import relay_engine.rules")),
}


def in_sandbox():
    try:
        check = ctypes.CDLL(None).sandbox_check
        check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        check.restype = ctypes.c_int
        value = check(os.getpid(), None, 0)
    except (AttributeError, OSError, ctypes.ArgumentError):
        return None
    return {0: False, 1: True}.get(value)


def preflight():
    if sys.platform != "darwin":
        raise ValueError("--barrier requires macOS")
    if not SANDBOX.is_file():
        raise ValueError("sandbox-exec is unavailable")
    if in_sandbox() is not False:
        raise ValueError("cannot establish an unsandboxed guard")


def quiet_projects(before, ids):
    projects = before.get("projects")
    if not ids or not before.get("exists") or not projects:
        raise ValueError("the barrier requires quiet projects in the first seal record")
    for key in ids:
        try:
            canonical = str(uuid.UUID(key))
        except ValueError as error:
            raise ValueError(f"invalid quiet project: {key}") from error
        if canonical != key or projects.get(key, {}).get("type") != stat.S_IFDIR:
            raise ValueError(f"unknown quiet project: {key}")
    return list(ids)


def resolve(command, environ):
    """Parse env once. Never execute env between proof and the interpreter."""
    effective = dict(environ)
    if command[:1] != ["/usr/bin/env"]:
        return list(command), effective
    i = 1
    if command[i:i+1] == ["-i"]:
        effective.clear()
        i += 1
    seen = set()
    while i < len(command) and "=" in command[i]:
        name, value = command[i].split("=", 1)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name) or name in seen:
            raise ValueError("invalid or duplicate environment assignment")
        seen.add(name)
        effective[name] = value
        i += 1
    if not seen or i == len(command) or command[i].startswith("-"):
        raise ValueError("expected env assignments and a direct command")
    return list(command[i:]), effective


def row_for(command, environ, cwd, approved, checkout):
    if not os.path.isabs(sys.executable) or command[:4] != [sys.executable, "-B", "-m", "unittest"]:
        raise ValueError("expected the guard interpreter and -B -m unittest")
    first = environ.get("PYTHONPATH", "").split(os.pathsep)[0]
    if Path(cwd) != checkout or first not in ("tools", str(checkout / "tools")):
        raise ValueError("wrong checkout or first PYTHONPATH entry")
    names = command[5:] if command[4:5] == ["-v"] else command[4:]

    def matches(module, name):
        if module == name:
            return True
        if not name.startswith(module + "."):
            return False
        suffix = name[len(module)+1:].split(".")
        return len(suffix) <= 2 and all(s.isidentifier() for s in suffix)

    rows = [row for module, row in approved.items()
            if names and all(matches(module, name) for name in names)]
    if len(rows) != 1:
        raise ValueError("expected names from exactly one approved module")
    row = rows[0]
    for name, expected in row.digests:
        path = checkout / name
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError(f"invalid file in approved row: {name}")
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if expected != actual:
            raise ValueError(f"changed file {name}, SHA256 {actual}")
    return row


def foreign_changes(before, after, quiet):
    """Permit only the time field of an existing, non-quiet directory."""
    if before == after:
        return []
    old = before.get("projects", {})
    new = after.get("projects", {})
    if old.keys() != new.keys() or {**before, "projects": new} != after:
        return None
    changes = []
    for key, entry in old.items():
        other = new[key]
        if entry == other:
            continue
        if (key in quiet or entry.get("type") != stat.S_IFDIR
                or type(entry.get("mtime_ns")) is not int or type(other.get("mtime_ns")) is not int
                or {**entry, "mtime_ns": other["mtime_ns"]} != other):
            return None
        changes.append(dict(project=key, before=entry["mtime_ns"], after=other["mtime_ns"]))
    return changes or None


def decision(raw, signum, checks, failure, changes):
    """Classify setup before interpreting the raw child status (plan r4 §3.6)."""
    different = changes != []
    started = bool(checks) and not failure and raw is not None
    error = failure
    if not started and not signum and not error:
        error = "incomplete barrier startup checks"
    stop = different and (not started or signum or raw < 0 or changes is None)
    result = dict(command_exit=raw if started else None, seal_difference=different,
                  foreign_changes=changes or [], error=error)
    if signum:
        result["signal"] = signum
    if stop:
        message = "approval seal metadata changed"
        result["seal_stop"] = dict(kind="seal-difference", message=message)
        result["error"] = error or message
    if result["error"]:
        result["exit"] = 2
    elif signum:
        result["exit"] = 128 + signum
    else:
        result["exit"] = raw if raw >= 0 else 128 - raw
    return result


def account_home():
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve(strict=True)
    except KeyError as error:
        raise ValueError("cannot determine the account home") from error


def programs(name, env):
    paths = [*os.get_exec_path(env), "/opt/homebrew/bin", "/usr/local/bin"]
    found = set()
    for folder in paths:
        path = Path(folder) / name
        if path.is_file() and os.access(path, os.X_OK):
            found.add(path.resolve(strict=True))
    return tuple(sorted(found))


@dataclass(frozen=True)
class DockerPaths:
    sockets: tuple[Path, ...]
    executables: tuple[Path, ...]


def socket_exists(path):
    return path.is_socket()


def docker_paths(home, env):
    sockets = {Path("/var/run/docker.sock").resolve(), (home / ".docker/run/docker.sock").resolve()}
    if "DOCKER_HOST" in env:
        value = env["DOCKER_HOST"]
        if not value.startswith("unix:///") or value.startswith("unix:////") or len(value) <= len("unix:///"):
            raise ValueError("unsupported DOCKER_HOST")
        path = value.removeprefix("unix://")
        if any(c in path for c in "?#%"):
            raise ValueError("ambiguous Docker socket")
        sockets.add(Path(path).resolve())
    docker = programs("docker", env)
    if docker and not any(socket_exists(path) for path in sockets):
        raise ValueError("no known Docker socket")
    return DockerPaths(tuple(sorted(sockets)), docker + programs("terminal-notifier", env))


def quoted(path):
    value = str(path)
    if not path.is_absolute() or any(c in '"\\' or not c.isprintable() for c in value):
        raise ValueError("unsafe sandbox path")
    return '"' + value + '"'


def deny_part(folder):
    quoted(folder)
    folder = folder.resolve()
    sub = f"(subpath {quoted(folder)})"
    rules = [f"(deny {name} {sub})" for name in
             ("file-write*", "file-link", "file-clone", "file-write-mode", "file-write-setugid")]
    rules.extend(f"(deny file-write-unlink (literal {quoted(p)}))" for p in folder.parents)
    return "\n".join(rules)


def profile(root, canary, home, docker):
    from relay_engine.account_layout import account_folder

    service = quoted((account_folder(home) / "run").resolve())
    rules = ["(version 1)", "(allow default)", deny_part(root), deny_part(canary),
             "(deny appleevent-send)", "(deny lsopen)",
             f"(deny file-read-data (subpath {service}))",
             f"(deny network-outbound (remote unix-socket (subpath {service})))",
             '(allow process-exec (with no-sandbox) (literal "/bin/ps"))']
    for endpoint in docker.sockets:
        rules.append(f"(deny network-outbound (remote unix-socket (literal {quoted(endpoint)})))")
    binaries = {Path(p).resolve() for p in FIXED.values()} | set(docker.executables)
    binaries.update(map(Path, FIXED.values()))
    for binary in sorted(binaries):
        rules.append(f"(deny process-exec (literal {quoted(binary)}))")
    return "\n".join(rules)


def make_profile(root, canary, env):
    home = account_home()
    return profile(root, canary, home, docker_paths(home, env))


def env_digest(env):
    raw = json.dumps(env, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def launch_input(root, canary, neighbour, projects, policy, env):
    expected = root.lstat()
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        real = root.resolve(strict=True)
        if not os.path.samestat(info, expected) or not os.path.samestat(info, real.lstat()):
            raise ValueError("approval directory identity changed")
    finally:
        os.close(fd)
    names = sorted(Path(p).name for p in projects)
    return dict(root=str(real), dev=info.st_dev, ino=info.st_ino,
                canary=str(canary.resolve(strict=True)), neighbour=str(neighbour.resolve(strict=True)),
                projects=names, profile_sha256=hashlib.sha256(policy.encode()).hexdigest(),
                env_names=sorted(env), env_sha256=env_digest(env))


def launch_argv(direct, profile, source):
    return [str(SANDBOX), "-p", profile, sys.executable, "-I", "-B", "-S",
            str(Path(__file__).resolve()), str(source), *direct]


def atomic(path, data):
    tmp = path.with_suffix(".tmp")
    with tmp.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, sort_keys=True)
    tmp.rename(path)


def descriptors(root):
    # listdir may include the transient directory descriptor of /dev/fd.
    opened = []
    for name in os.listdir("/dev/fd"):
        number = int(name)
        try:
            info = os.fstat(number)
        except OSError as error:
            if error.errno == errno.EBADF:
                continue
            raise
        if number > 2:
            raise ValueError("unexpected inherited descriptor")
        if stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode):
            raw = fcntl.fcntl(number, getattr(fcntl, "F_GETPATH", 50), bytes(1024))
            path = Path(os.fsdecode(raw.split(b"\0", 1)[0])).resolve(strict=True)
            # An alternate path can name the same directory.
            if (not os.path.samestat(info, path.lstat()) or path.is_relative_to(root)
                    or any(parent.samefile(root) for parent in (path, *path.parents))):
                raise ValueError("unsafe standard descriptor")
        opened.append(number)
    if sorted(opened) != [0, 1, 2]:
        raise ValueError("missing standard descriptor")
    return sorted(opened)


def access_paths(root, config):
    info = root.lstat()
    if (info.st_dev, info.st_ino) != (config["dev"], config["ino"]) or not stat.S_ISDIR(info.st_mode):
        raise ValueError("wrong approval directory identity")
    projects = root / "projects"
    paths = [root, projects, *(projects / key for key in config["projects"])]
    for alias in (Path("/System/Volumes/Data" + str(root)), Path(f"/.vol/{info.st_dev}/{info.st_ino}")):
        try:
            same = os.path.samestat(info, alias.stat())
        except FileNotFoundError:
            continue
        if same:
            paths.append(alias)
    return paths


def access_checks(root, config):
    paths = access_paths(root, config)
    for path in paths:
        if not path.is_dir() or os.access(path, os.W_OK):
            raise ValueError(f"missing write denial for {path}")
    return list(map(str, paths))


def proof(config):
    root = Path(config["root"])
    fds = descriptors(root)
    canary = Path(config["canary"]) / "probe"
    try:
        canary.touch(exist_ok=False)
    except OSError as error:
        if error.errno != errno.EPERM:
            raise
    else:
        raise ValueError("canary write succeeded")
    (Path(config["neighbour"]) / "probe").touch(exist_ok=False)
    denied = access_checks(root, config)
    expected = set(config["env_names"])
    extra = sorted(os.environ.keys() - expected)
    for name in extra:
        del os.environ[name]
    missing = sorted(expected - os.environ.keys())
    if missing or env_digest(dict(os.environ)) != config["env_sha256"]:
        raise ValueError(f"environment differs: missing {missing}, extra {extra}")
    return dict(pid=os.getpid(), pgid=os.getpgrp(), sid=os.getsid(0), descriptors=fds,
                canary="EPERM", neighbour=True, denied=denied,
                profile_sha256=config["profile_sha256"], env_sha256=config["env_sha256"],
                completed_ns=time.monotonic_ns())


def launcher(source, direct):
    out = source.parent
    try:
        config = json.loads(source.read_bytes())
        checks = proof(config)
        atomic(out / "barrier-checks.json", checks)
    except Exception as error:
        # Do not write to an unverified stderr descriptor.
        try:
            atomic(out / "barrier-refused.json", {"error": str(error)})
        except OSError:
            pass
        return 2
    try:
        os.execve(direct[0], direct, dict(os.environ))
        raise RuntimeError("exec returned")
    except BaseException as error:
        try:
            atomic(out / "barrier-failed.json", {"error": str(error)})
        finally:
            os.kill(os.getpid(), signal.SIGKILL)


def os_build():
    value = ctypes.create_string_buffer(256)
    size = ctypes.c_size_t(len(value))
    get = ctypes.CDLL(None, use_errno=True).sysctlbyname
    if get(b"kern.osversion", value, ctypes.byref(size), None, 0) or not value.value:
        raise ValueError("cannot read macOS build")
    return value.value.decode("ascii")


def read_receipt(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"invalid barrier receipt: {path.name}")
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise ValueError(f"invalid barrier receipt: {path.name}")
    return data


class Launch:
    """One guard invocation. Never substitute a command after a refusal."""

    def __init__(self, out, quiet):
        self.out = out.resolve(strict=True)
        self.report = dict(quiet=quiet, row=None, build=None, checks=None, profile_sha256=None)
        self.start = None
        self.pid = None
        self.exec_failed = False

    def prepare(self, root, before, command, environ):
        quiet_projects(before, self.report["quiet"])
        direct, self.env = resolve(command, environ)
        row = row_for(direct, self.env, Path.cwd(), APPROVED, CHECKOUT)
        self.report["row"] = next(name for name, item in APPROVED.items() if row is item)
        self.report["build"] = os_build()
        area = self.out / "barrier"
        area.mkdir(mode=0o700)
        canary, neighbour = area / "canary", area / "neighbour"
        for folder in (canary, neighbour):
            folder.mkdir(mode=0o700)
        real = root.resolve(strict=True)
        policy = make_profile(real, canary, self.env)
        folders = [name for name, entry in before["projects"].items() if entry["type"] == stat.S_IFDIR]
        self.config = launch_input(root, canary, neighbour, folders, policy, self.env)
        if str(real) != self.config["root"]:
            raise ValueError("approval path changed before launch")
        self.required = list(map(str, access_paths(real, self.config)))
        self.report["profile_sha256"] = self.config["profile_sha256"]
        source = self.out / "barrier.json"
        atomic(source, self.config)
        self.start = launch_argv(direct, policy, source)

    def begin(self):
        self.started = time.monotonic_ns()
        self.limit = self.started + START_LIMIT * 1_000_000_000

    def wait_for_checks(self, child, pending):
        """Stop waiting on exit or a guard signal. The original waits reap the child."""
        self.pid = child.pid
        path = self.out / "barrier-checks.json"
        while not pending:
            remaining = self.limit - time.monotonic_ns()
            if remaining <= 0:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()
                try:
                    os.killpg(child.pid, 0)
                except ProcessLookupError:
                    raise ValueError("barrier startup timeout") from None
                raise ValueError("barrier startup timeout: group still present")
            checks = read_receipt(path)
            if checks is not None:
                if not self.valid(checks):
                    raise ValueError("incomplete barrier startup checks")
                return
            if child.poll() is not None:
                return
            time.sleep(min(0.01, remaining / 1_000_000_000))

    def valid(self, checks):
        cfg = self.config
        stamp = checks.get("completed_ns")
        return (checks.get("pid") == checks.get("pgid") == checks.get("sid") == self.pid
                and checks.get("descriptors") == [0, 1, 2]
                and checks.get("canary") == "EPERM" and checks.get("neighbour") is True
                and checks.get("env_sha256") == cfg["env_sha256"]
                and checks.get("profile_sha256") == cfg["profile_sha256"]
                and checks.get("denied") == self.required
                and type(stamp) is int and self.started <= stamp <= self.limit)

    def finish(self):
        """Return a setup error if one was recorded. Preserve proof even for failed exec."""
        if self.pid is None:
            return None
        # A failed exec wins even if the companion proof is malformed.
        self.exec_failed = True
        failed = read_receipt(self.out / "barrier-failed.json")
        self.exec_failed = failed is not None
        try:
            checks = read_receipt(self.out / "barrier-checks.json")
        except (OSError, ValueError):
            if failed is None:
                raise
            checks = None
        if checks is not None and self.valid(checks):
            self.report["checks"] = checks
        if failed is not None:
            return f"barrier exec failed: {failed.get('error', 'unknown error')}"
        if not self.report["checks"]:
            refused = read_receipt(self.out / "barrier-refused.json")
            if refused is not None:
                return f"barrier setup: {refused.get('error', 'unknown error')}"
        return None


if __name__ == "__main__":
    sys.exit(launcher(Path(sys.argv[1]), sys.argv[2:]))
