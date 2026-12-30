"""Private Linux container entry points for release-check isolated (stdlib only)."""

import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import signal
import socket
import stat
import struct
import subprocess
import sys
import time
import unittest

EVIDENCE = Path("/evidence")
SOURCE = Path("/source")
HOME = Path("/scratch")
SEAL = HOME / ".local/share/adt-approval-seal"
DRAIN_SECONDS = 10


def check(ok, message):
    if not ok:
        raise ValueError(message)


def identity(slot):
    return {k: slot[k] for k in ("run", "slot", "module")}


def record(name, slot, **fields):
    with (EVIDENCE / name).open("x") as file:
        json.dump(dict(identity(slot), **fields), file)


def seed(slot, command):
    check(os.getuid() == 501 and os.getgid() == 20, "wrong user")
    check(Path(pwd.getpwuid(os.getuid()).pw_dir) == HOME, "wrong home")
    check(not os.path.lexists(slot["store"]) and not os.path.lexists(SEAL), "existing account")
    projects = SEAL / "projects"
    projects.mkdir(parents=True)
    for name in slot["seed"]["projects"]:
        check(name == Path(name).name and name.startswith(slot["run"] + "-"), "invalid project")
        (projects / name).mkdir()
    for path in [*projects.iterdir(), projects, SEAL]:
        path.chmod(0o700)
        stamp = slot["seed"]["folder"]["mtime_ns"]
        os.utime(path, ns=(stamp, stamp))

    def fields(path, owner=False, size=False):
        st = path.lstat()
        row = dict(type=stat.S_IFMT(st.st_mode), mode=stat.S_IMODE(st.st_mode), mtime_ns=st.st_mtime_ns)
        if owner:
            row.update(uid=st.st_uid, gid=st.st_gid)
        if size:
            row["size"] = st.st_size
        return row

    actual = dict(exists=True, folder=fields(SEAL, True),
                  entries={p.name: fields(p, True, True) for p in SEAL.iterdir()},
                  projects={p.name: fields(p) for p in projects.iterdir()})
    record("seed.json", slot, seal=actual)
    check(actual == slot["seed"], "wrong initial seal")
    os.execvp(command[0], command)


# The measured device pairs are only one part of the check. A device with
# the right name and type can still have a link, an address or a route.
TUNNEL_TYPES = {"tunl0": 768, "gre0": 778, "gretap0": 1, "erspan0": 1,
                "ip_vti0": 768, "ip6_vti0": 769, "sit0": 776, "ip6tnl0": 769, "ip6gre0": 823}


def observed(read):
    """Keep failed reads distinct from absent entries. Never log an address."""
    try:
        return read()
    except OSError as exc:
        return dict(ok=False, error=type(exc).__name__, errno=exc.errno)
    except (ValueError, IndexError):
        return dict(ok=False, error="parse")


def address4(name):
    # Linux SIOCGIFADDR only queries the interface. The socket sends no data.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            fcntl.ioctl(sock, 0x8915, struct.pack("256s", name.encode()))
        except OSError as exc:
            return dict(error=type(exc).__name__, errno=exc.errno)
    return "present"


def device(path):
    mode = path.stat().st_mode
    if stat.S_ISREG(mode):
        return {"directory": False}
    check(stat.S_ISDIR(mode), "wrong interface entry")
    row = {"directory": True}
    for field in ("type", "flags", "ifindex", "iflink"):
        value = path / field
        base = 16 if field == "flags" else 10
        row[field] = observed(lambda: int(value.read_text(), base))
    row["operstate"] = observed(lambda: dict(ok=True, text=(path / "operstate").read_text()))
    row["address4"] = observed(lambda: address4(path.name))
    return row


def network_table(name, text):
    def hexadecimal(value, width=None):
        check((width is None or len(value) == width) and re.fullmatch("[a-fA-F0-9]+", value),
              "invalid hexadecimal field")
        return int(value, 16)

    lines = text.splitlines()
    if name == "route4":
        check(lines and lines.pop(0).split() == [
            "Iface", "Destination", "Gateway", "Flags", "RefCnt", "Use", "Metric", "Mask",
            "MTU", "Window", "IRTT"], "bad IPv4 header")
    rows = []
    for line in lines:
        fields = line.split()
        if name == "route4":
            check(len(fields) == 11, "bad IPv4 route")
            for i in (1, 2, 7):
                hexadecimal(fields[i], 8)
            hexadecimal(fields[3])
            check(all(fields[i].isdecimal() for i in (4, 5, 6, 8, 9, 10)), "bad route counter")
            rows.append(dict(device=fields[0], flags=fields[3],
                             default=int(fields[1], 16) == int(fields[7], 16) == 0))
        elif name == "address6":
            check(len(fields) == 6 and len(fields[0]) == 32, "bad IPv6 address")
            for field in fields[:-1]:
                hexadecimal(field)
            rows.append(dict(device=fields[5], scope=fields[3]))
        else:
            check(len(fields) == 10 and all(len(fields[i]) == 32 for i in (0, 2, 4)),
                  "bad IPv6 route")
            for field in fields[:-1]:
                hexadecimal(field)
            rows.append(dict(device=fields[9], flags=fields[8],
                             default=int(fields[0], 16) == int(fields[1], 16) == 0))
    return dict(ok=True, rows=rows)


def observe_network() -> dict:
    root = Path("/sys/class/net")
    names = observed(lambda: sorted(os.listdir(root)))
    devices = {}
    if isinstance(names, list):
        for name in names:
            devices[name] = observed(lambda: device(root / name))
    data = dict(names=names, indexed=observed(socket.if_nameindex), devices=devices)
    for key, file in (("route4", "route"), ("address6", "if_inet6"), ("route6", "ipv6_route")):
        data[key] = observed(lambda: network_table(key, (Path("/proc/net") / file).read_text()))
    return data


def network_problems(observation) -> list[str]:
    problems = []
    devices = observation.get("devices", {})
    if observation.get("names") != sorted(devices):
        problems.append("interface list unreadable or inconsistent")
    indexed = observation.get("indexed")
    interfaces = {}
    for name, row in devices.items():
        if name == "bonding_masters" and row.get("directory") is False:
            continue
        if row.get("directory") is not True:
            problems.append(f"{name}: not a readable interface directory")
            continue
        interfaces[name] = row.get("ifindex")
        for field in ("type", "flags", "ifindex", "iflink"):
            if type(row.get(field)) is not int or row[field] < 0:
                problems.append(f"{name}: invalid {field}")
        state = row.get("operstate", {})
        if not state.get("ok") or state.get("text", "").strip() not in {
                "unknown", "notpresent", "down", "lowerlayerdown", "testing", "dormant", "up"}:
            problems.append(f"{name}: unreadable operstate")
        addr = row.get("address4")
        # The observation comes from Linux even when evaluated by tests on another host.
        absent = isinstance(addr, dict) and addr.get("errno") == 99 and "ok" not in addr
        if not absent and (name != "lo" or addr != "present"):
            problems.append(f"{name}: IPv4 address present or unknown")
        flags = row.get("flags")
        if name == "lo":
            if row.get("type") != 772 or type(flags) is not int or flags & 9 != 9:
                problems.append("lo: expected loopback and up")
        else:
            if name not in TUNNEL_TYPES or row.get("type") != TUNNEL_TYPES[name]:
                problems.append(f"{name}: unknown device or type")
            if row.get("iflink") != 0:
                problems.append(f"{name}: unexpected iflink")
            if (type(flags) is int and flags & 1) or state.get("text", "").strip() != "down":
                problems.append(f"{name}: interface up")
    if "lo" not in interfaces:
        problems.append("lo: missing")
    if (not isinstance(indexed, list) or len(indexed) != len(interfaces)
            or any(type(i) is not int or i <= 0 or interfaces.get(n) != i for i, n in indexed)
            or len({i for i, n in indexed}) != len(indexed)
            or {n for i, n in indexed} != set(interfaces)):
        problems.append("interface names or indexes disagree")
    for key in ("route4", "address6", "route6"):
        table = observation.get(key, {})
        if table.get("ok") is not True or not isinstance(table.get("rows"), list):
            problems.append(f"{key}: unreadable or malformed")
            continue
        for row in table["rows"]:
            if not isinstance(row, dict) or not row.get("device"):
                problems.append(f"{key}: invalid device")
            elif key == "route4" or row["device"] != "lo":
                problems.append(f"{row['device']}: unexpected {key} entry")
    return problems


def isolation(slot):
    paths = {p.relative_to(SOURCE).as_posix(): p for p in SOURCE.rglob("*")}
    files = {f["path"]: f for f in slot["files"]}
    dirs = {str(parent) for name in files for parent in Path(name).parents if str(parent) != "."}
    check(paths.keys() == files.keys() | dirs, "unexpected source files")
    for name, path in paths.items():
        mode = path.lstat().st_mode
        if name in dirs:
            check(stat.S_ISDIR(mode), "wrong directory")
        else:
            check(stat.S_ISREG(mode) and stat.S_IMODE(mode) == files[name]["mode"], "wrong mode")
            check(hashlib.sha256(path.read_bytes()).hexdigest() == files[name]["sha256"], "wrong blob")
    check(os.statvfs(SOURCE).f_flag & os.ST_RDONLY, "source not mounted read-only")
    try:
        (SOURCE / ".write-test").touch(exist_ok=False)
    except PermissionError:
        pass
    except OSError as exc:
        import errno
        check(exc.errno == errno.EROFS, "unexpected write error")
    else:
        raise ValueError("source writable")
    observation = observe_network()
    print(json.dumps({"network": observation}, sort_keys=True), flush=True)
    problems = network_problems(observation)
    check(not problems, ", ".join(problems))
    for path in ("/var/run/docker.sock", "/run/docker.sock", "/run/user/501/docker.sock",
                 "/scratch/.docker/run/docker.sock"):
        check(not os.path.lexists(path), "Docker socket present")


class Results(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.outcomes = []

    def startTest(self, test):
        super().startTest(test)
        if not self.outcomes:
            print("first test started", test.id(), flush=True)
        self.outcomes.append([test.id(), "incomplete"])

    def addSuccess(self, test):
        super().addSuccess(test)
        self.outcomes[-1][1] = "pass"

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.outcomes[-1][1] = "fail"

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            self.outcomes[-1][1] = "fail"

    def addError(self, test, err):
        super().addError(test, err)
        if self.outcomes and self.outcomes[-1][0] == test.id():
            self.outcomes[-1][1] = "fail"


def ids(suite):
    for child in suite:
        if isinstance(child, unittest.TestSuite):
            yield from ids(child)
        else:
            yield child.id()


def test_environment(slot):
    env = dict(os.environ, PYTHONPATH="/source:/source/tools")
    env.update(slot["env"])
    return env


def guard_modules(modules):
    """Return guard imports, excluding the running script and its multiprocessing alias."""
    main = modules.get("__main__")
    found = []
    for name, module in tuple(modules.items()):
        file = getattr(module, "__file__", None)
        if (name in ("__main__", "__mp_main__") and module is main
                and file == "/guard/tools/isolated_runner.py"):
            continue
        if file and Path(file).resolve().is_relative_to("/guard"):
            found.append(name)
    return found


def test(slot):
    main = sys.modules["__main__"]
    check(Path.cwd() == SOURCE and all(not Path(p).resolve().is_relative_to("/guard")
                                      for p in sys.path), "wrong import roots")
    suite = unittest.defaultTestLoader.loadTestsFromName(slot["module"])
    loaded = list(ids(suite))
    origins = {name: sys.modules[name].__file__ for name in slot["origins"]}
    if loaded != slot["ids"]:
        record("tests.json", slot, origins=origins, loaded=loaded, outcomes=[], aborted="wrong test IDs")
        return 2
    check(origins == slot["origins"], "wrong origins")
    check(sys.modules.get("__main__") is main and main.__file__ == "/guard/tools/isolated_runner.py",
          "wrong running script")
    forbidden = guard_modules(sys.modules)
    check(not forbidden, "import from guard: " + ", ".join(forbidden))
    clock = dict(boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                 time=os.readlink("/proc/self/ns/time"))
    result = Results()
    start_ns = time.monotonic_ns()
    suite.run(result)
    end_ns = time.monotonic_ns()
    record("tests.json", slot, origins=origins, loaded=loaded, outcomes=result.outcomes,
           start_ns=start_ns, end_ns=end_ns, clock=clock)
    for _, message in result.errors + result.failures:
        print(message, flush=True)
    check(not result.skipped and not result.expectedFailures and not result.unexpectedSuccesses,
          "unsupported outcome")
    return int(not result.wasSuccessful())


def processes():
    rows = []
    for directory in Path("/proc").iterdir():
        if not directory.name.isdecimal():
            continue
        try:
            data = (directory / "stat").read_text()
        except (FileNotFoundError, ProcessLookupError):
            continue
        prefix, fields = data.rsplit(")", 1)
        parts = fields.split()
        rows.append(dict(pid=int(directory.name), name=prefix.split("(", 1)[1], state=parts[0],
                         parent=int(parts[1]), start=int(parts[19])))
    return rows


def adopt():
    libc = ctypes.CDLL(None, use_errno=True)
    pr_set_child_subreaper, pr_get_child_subreaper = 36, 37
    check(libc.prctl(pr_set_child_subreaper, 1, 0, 0, 0) == 0, "cannot adopt orphans")
    value = ctypes.c_int()
    return libc.prctl(pr_get_child_subreaper, ctypes.byref(value), 0, 0, 0) == 0 and value.value == 1


def drain(deadline, kill=False):
    """Reap to ECHILD. A /proc snapshot alone cannot prove that a child did not fork."""
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return True
        if pid:
            continue
        if time.monotonic() >= deadline:
            return False
        if kill:
            # A child that exits stays a zombie until we reap it. Its PID cannot be reused.
            for row in processes():
                if row["parent"] == os.getpid():
                    try:
                        os.kill(row["pid"], signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        time.sleep(0.01)


def validate(slot, code):
    data = json.loads((EVIDENCE / "tests.json").read_bytes())
    outcomes = data["outcomes"]
    check(data["loaded"] == slot["ids"] == [i for i, _ in outcomes], "wrong test IDs")
    check(len(set(slot["ids"])) == len(outcomes) and slot["count"] in (None, len(outcomes)),
          "wrong test count")
    check(slot["origins"] == data["origins"], "wrong origins")
    statuses = [s for _, s in outcomes]
    check(statuses and all(s in ("pass", "fail") for s in statuses)
          and code == int("fail" in statuses), "wrong test outcome")
    return "test failure" if code else "ok"


def await_test(child: subprocess.Popen, end: float) -> int | None:
    """Reap ended orphans without taking the test process's status from Popen."""
    signals = {signal.SIGCHLD}
    old = signal.pthread_sigmask(signal.SIG_BLOCK, signals)
    try:
        while True:
            now = time.monotonic()
            if now >= end:
                return None
            info = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            if info is None:
                # A signal may be stale or cover several exits. Always look again.
                signal.sigtimedwait(signals, end - now)
            elif info.si_pid == child.pid:
                return child.wait()
            else:
                os.waitpid(info.si_pid, 0)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def run(slot):
    isolation(slot)
    adopted = adopt()
    check(adopted, "not a subreaper")
    end = time.monotonic() + slot["cap"]
    env = test_environment(slot)
    cmd = ["python3", "-B", "-P", "/guard/tools/isolated_runner.py", "test", slot["module"]]
    child = subprocess.Popen(cmd, cwd=SOURCE, env=env)
    code = await_test(child, end)
    reason = None
    if code is None:
        reason = "test limit"
        child.kill()
        code = child.wait()
        # A killed test cannot finish its record. Never infer any outcomes.
        if not (EVIDENCE / "tests.json").exists():
            record("tests.json", slot, origins={}, loaded=[], outcomes=[], aborted=reason)
    first = processes()
    first_ns = time.monotonic_ns()
    print("drain started", time.monotonic_ns(), flush=True)
    drained = drain(min(end, time.monotonic() + DRAIN_SECONDS), kill=reason is not None)
    if not drained:
        reason = reason or "orphan at the limit"
        drained = drain(time.monotonic() + DRAIN_SECONDS, kill=True)
    end_ns = time.monotonic_ns()
    if reason is None:
        try:
            reason = validate(slot, code)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            reason = str(exc)
    record("runner.json", slot, pid=os.getpid(), pgid=os.getpgrp(), adopted=adopted,
           first=first, first_ns=first_ns, end_ns=end_ns, drained=drained, test_exit=code, reason=reason)
    return code if reason in ("ok", "test failure") and drained else 2


def main(role, *args):
    slot = json.loads(Path("/input.json").read_bytes())
    if role == "seed":
        check(args[:2] == ("/input.json", "--"), "seed arguments")
        with (EVIDENCE / "output.log").open("x") as stream:
            print(*identity(slot).values(), file=stream)
        fd = os.open(EVIDENCE / "output.log", os.O_WRONLY | os.O_APPEND)
        os.dup2(fd, 1)
        os.dup2(fd, 2)
        os.close(fd)
        seed(slot, args[2:])
    if role == "test":
        check(args == (slot["module"],), "wrong test argument")
        return test(slot)
    check(role == "run" and args == tuple(identity(slot).values()), "wrong runner arguments")
    return run(slot)


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
