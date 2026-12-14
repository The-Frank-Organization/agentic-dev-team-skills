"""Exercise the installed standalone pair inside the disposable Linux account."""
import errno
import hashlib
import json
import os
from pathlib import Path
import pty
import re
import select
import shlex
import signal
import subprocess
import sys
import termios
import time
import uuid

INSTALL = "Install"
ENGINE = "Running the engine"
START = "Start your first project"
USAGE = "Usage"
STEPS = (
    ("Kit", ((INSTALL, "plugins/adt-<tier>/skills/*"), (INSTALL, "~/.claude/skills/"))),
    ("Kit", ((INSTALL, "command -v adt"),)),
    ("Platform", ((ENGINE, "adt operator install-check"),)),
    ("Platform", ((ENGINE, "adt engine run --store-root ROOT --project-id ID"),
                  (ENGINE, "--initialize --project-name NAME"), (ENGINE, "adt engine status"))),
    ("Adapter", ((START, "adt seat claim"), (USAGE, "adt sign-in --host HOST --host-session-id ID --key PATH"))),
    ("Adapter", ((USAGE, "adt lint DRAFT"), (USAGE, "adt submit DRAFT"), (START, "adt seat issue"))),
    ("Engine", ((START, "boot file"), (USAGE, "adt read RELAY_ID"))),
    ("Platform", ((ENGINE, "adt engine stop"), (ENGINE, "adt engine status"))),
)
PLUGIN = "plugins/adt-pair"
ADDRESS = "walk-team.implementer"
PROJECT = "walk-project"
BODY = "Open the pair implementer skill.\nThis relay grants no work authority.\n"
DRAFT = f"KIND: SITREP\nTO: {ADDRESS}\nBUNDLE: walk\nNEEDS: none\nSUBJECT: Boot\n\n{BODY}"


class Failure(Exception):
    def __init__(self, message, owner=None):
        super().__init__(message)
        self.owner = owner


def require(ok, reason, owner=None):
    if not ok:
        raise Failure(reason, owner)


class Instructions:
    def __init__(self, readme):
        self.sections = {}
        section = ""
        for line, text in enumerate(readme.splitlines(), 1):
            if text.startswith("## "):
                section = text[3:].strip()
            self.sections.setdefault(section, []).append((line, text))

    def find(self, section, words, record):
        rows = self.sections.get(section, [])
        for line, text in rows:
            if words in text:
                record["lines"].append(line)
                return text
        if rows:
            record.setdefault("searched", {})[section] = [rows[0][0], rows[-1][0]]
        raise Failure(f"Missing instruction in {section}: {words}", "Kit")

    def text(self, section):
        return "\n".join(text for _, text in self.sections.get(section, []))

    def check(self, step, record):
        for section, anchor in STEPS[step - 1][1]:
            self.find(section, anchor, record)


def save(out, record):
    path = out / f"{record['step']}.json"
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(record, indent=2) + "\n")
    temp.replace(path)


def walk(instructions, runner, out):
    for step, (owner, _) in enumerate(STEPS, 1):
        row = dict(step=step, owner=owner, started=time.time(), commands=[], lines=[], passed=False)
        # Leave an incomplete step if the outer deadline kills the container.
        save(out, row)
        try:
            instructions.check(step, row)
            runner(step, row)
            row["passed"] = True
        except Failure as error:
            row.update(reason=str(error), owner=error.owner or owner)
        except (TimeoutError, subprocess.TimeoutExpired):
            row["reason"] = "Deadline expired"
            if row["commands"]:
                row["commands"][-1]["timeout"] = True
        except Exception as error:
            # Exceptions from parsers can include terminal input or private data.
            row["reason"] = type(error).__name__
        finally:
            row["ended"] = time.time()
            save(out, row)
        if not row["passed"]:
            return 1
    return 0


def verify_files(repo, installed, record, run):
    def git(*args):
        return run("git", "-c", f"safe.directory={repo}", "-C", str(repo), *args).strip()

    record["commit"] = git("rev-parse", "HEAD")
    record["tree"] = git("rev-parse", f"HEAD:{PLUGIN}")
    expected = {}
    for line in git("ls-tree", "-r", f"HEAD:{PLUGIN}").splitlines():
        metadata, path = line.split("\t")
        top, _, rest = path.partition("/")
        if top in ("skills", "tools", "vendor", "LICENSES"):
            expected[rest if top == "skills" else path] = metadata.split()[2]
    paths = sorted(p for p in installed.rglob("*") if not p.is_dir() or p.is_symlink())
    require(expected and not any(p.is_symlink() for p in paths), "Unexpected installation layout")
    hashes = git("hash-object", "--no-filters", *map(str, paths)).splitlines() if paths else []
    actual = dict(zip((str(p.relative_to(installed)) for p in paths), hashes, strict=True))
    record["differences"] = sorted(k for k in expected.keys() | actual.keys()
                                   if expected.get(k) != actual.get(k))
    require(not record["differences"], "Installed files differ from candidate")


def capture(action, name, data):
    action[name] = data.decode(errors="replace")
    action[name + "_sha256"] = hashlib.sha256(data).hexdigest()


def terminal(args, env):
    pid, fd = pty.fork()
    if not pid:
        try:
            os.execvpe(args[0], args, env)
        finally:
            os._exit(127)
    return pid, fd


def drain(fd, timeout):
    if not select.select([fd], [], [], timeout)[0]:
        return b""
    try:
        return os.read(fd, 8192) or None
    except OSError as error:
        if error.errno != errno.EIO:
            raise
        return None


def confirm(args, env, password, action):
    pid, fd = terminal(args, env)
    deadline = time.monotonic() + 120
    buffer = b""
    action["answered"] = False
    try:
        while time.monotonic() < deadline:
            data = drain(fd, 0.1)
            if data is None:
                break
            buffer = (buffer + data)[-8192:]
            if not buffer.endswith(b": "):
                continue
            if args[-1] == "install-check":
                match = re.search(rb"Operator check interpreter: (/[^\r\n]+)", buffer)
                if not match or not buffer.endswith(b"[sudo] password for walker: "):
                    continue
                line = match[0]
            else:
                match = re.search(rb"Password to confirm: ([^\r\n]+): $", buffer)
                if not match or b"stop" not in match[1].lower():
                    continue
                line = match[1]
            require(not action["answered"], "Repeated password request")
            if termios.tcgetattr(fd)[3] & termios.ECHO:
                continue
            action.update(act=line.decode(), answered=True)
            os.write(fd, password + b"\n")
            buffer = b""
        while time.monotonic() < deadline:
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                pid = None
                action["exit"] = os.waitstatus_to_exitcode(status)
                require(action["answered"] and action["exit"] == 0, "Confirmation failed")
                return
            time.sleep(0.05)
        raise TimeoutError
    finally:
        os.close(fd)
        if pid:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)


def status_fields(value, stopped=False):
    keys = ("stopped_at", "stopped_by") if stopped else ("held_causes", "projects")
    require(isinstance(value, dict) and all(k in value for k in ("state", *keys)),
            "Documented status lacks required fields", "Kit")
    if stopped:
        require(value["state"] == "stopped" and value["stopped_at"] and value["stopped_by"],
                "Incomplete stop record")
    return value


class Runner:
    def __init__(self, repo, instructions, out, password):
        self.repo, self.instructions, self.out = repo, instructions, out
        self.password = password
        self.skills = Path.home() / ".claude/skills"
        self.env = dict(os.environ)
        self.project_id = str(uuid.uuid4())
        self.pid = None

    def __call__(self, step, row):
        methods = (self.install, self.launcher, self.check, self.start,
                   self.claim, self.issue, self.retrieve, self.stop)
        self.row = row
        if self.pid:
            self.alive()
        try:
            methods[step - 1]()
        except (TimeoutError, subprocess.TimeoutExpired):
            if step == 4 and self.pid:
                self.engine["timeout"] = True
            raise
        finally:
            if self.pid and step < 8:
                self.alive()

    def find(self, section, words):
        return self.instructions.find(section, words, self.row)

    def action(self, args):
        action = dict(argv=list(args), started=time.time(), exit=None)
        self.row["commands"].append(action)
        return action

    def run(self, *args, private=False, timeout=120, retry=False):
        action = self.action(args)
        try:
            result = subprocess.run(args, env=self.env, stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=timeout)
            action["exit"] = result.returncode
            if not private:
                capture(action, "stdout", result.stdout)
                capture(action, "stderr", result.stderr)
            if result.returncode and retry:
                return ""
            require(result.returncode == 0, f"Command failed at index {len(self.row['commands'])}")
            return result.stdout.decode()
        finally:
            action["ended"] = time.time()

    def install(self):
        for name in ("tools", "vendor", "LICENSES"):
            self.find(INSTALL, f"plugins/adt-<tier>/{name}/")
        plugin = self.repo / PLUGIN
        self.row["hooks_omitted"] = sorted(str(p.relative_to(plugin)) for name in ("hooks", "monitors")
                                           for p in (plugin / name).rglob("*") if p.is_file())
        self.row["tier"] = "adt-pair"
        self.skills.mkdir(parents=True)
        sources = [*sorted((plugin / "skills").glob("*")), *(plugin / p for p in ("tools", "vendor", "LICENSES"))]
        self.run("cp", "-R", *map(str, sources), str(self.skills))
        verify_files(self.repo, self.skills, self.row, self.run)

    def launcher(self):
        text = self.instructions.text(INSTALL)
        folder = re.search(r"~/[.a-zA-Z0-9_-]+/bin\b", text)
        require(folder and ".." not in folder[0], "Missing launcher folder", "Kit")
        self.find(INSTALL, folder[0])
        line = self.find(INSTALL, "tools/adt engine install")
        require(any(word in line for word in ("~/.claude/skills/tools/adt", "KIT/tools/adt")),
                "Unknown launcher instruction")
        prefix = ["python3"] if "python3 " in line else []
        report = self.run(*prefix, str(self.skills / "tools/adt"), "engine", "install")
        self.find(INSTALL, "PATH")
        directory = Path(folder[0]).expanduser()
        self.env["PATH"] = str(directory) + ":" + self.env["PATH"]
        path = self.run("sh", "-c", "command -v adt").strip()
        require(path == str(directory / "adt"), "Wrong launcher")
        version = (self.skills / "tools/relay_engine/version.py").read_text()
        expected = re.search(r'^KIT_VERSION = "([^"]+)"', version, re.M)
        require(expected, "Missing candidate version")
        self.find(INSTALL, "KIT_VERSION")
        self.find(INSTALL, "reported target")
        self.find(INSTALL, "Python 3.11")
        first = report.splitlines()[0] if report else ""
        require(first.startswith(f"Installed {path} for Kit {expected[1]} with Python "),
                "Launcher or Kit version differs from candidate")
        require(first.endswith(f"It runs {self.skills / 'tools/adt'}."),
                "Launcher points to a different copy")
        python = re.search(r"with Python (\d+)\.(\d+)", first)
        require(python and tuple(map(int, python.groups())) >= (3, 11), "Wrong interpreter")
        self.row["version"] = expected[1]

    def operator(self, *args):
        action = self.action(args)
        try:
            confirm(args, self.env, self.password, action)
        finally:
            action["ended"] = time.time()

    def check(self):
        self.operator("adt", "operator", "install-check")

    def status(self, stopped=False, timeout=120):
        args = ["adt", "engine", "status"]
        if "adt engine status --json" in self.instructions.text(ENGINE):
            self.find(ENGINE, "adt engine status --json")
            args.append("--json")
        raw = self.run(*args, timeout=timeout, retry=not stopped)
        if not raw and not stopped:
            return None
        try:
            return status_fields(json.loads(raw), stopped)
        except json.JSONDecodeError:
            raise Failure("Documented status lacks machine fields", "Kit") from None

    def start_prompt(self, data):
        # Keep only a partial line in memory. Never copy terminal bytes into a record.
        marker = b"Password to confirm: "
        if self.engine["answered"]:
            require(marker not in self.pending + data,
                    "Repeated start confirmation", "Platform")
            self.pending = (self.pending + data)[-len(marker):]
            return
        self.pending = (self.pending + data)[-8192:]
        if marker not in self.pending:
            return
        if not self.pending.endswith(b": ") or self.pending.endswith(marker):
            return
        self.engine.update(asked=True, asked_at=time.time())
        expected = marker + self.start_act.encode() + b": "
        require(self.pending.splitlines()[-1] == expected and self.pending.count(marker) == 1,
                "Unexpected start confirmation", "Platform")
        self.engine["act"] = self.start_act
        self.engine["echo_off"] = not (termios.tcgetattr(self.fd)[3] & termios.ECHO)
        require(self.engine["echo_off"], "Start confirmation would echo input", "Platform")
        self.pending = b""
        sent = os.write(self.fd, self.password + b"\n")
        require(sent == len(self.password) + 1, "Incomplete start confirmation", "Platform")
        self.engine.update(answered=True, answered_at=time.time())
        save(self.out, self.start_row)

    def alive(self):
        for _ in range(32):
            data = drain(self.fd, 0)
            if not data:
                break
            if self.row is self.start_row:
                self.start_prompt(data)
        done, status = os.waitpid(self.pid, os.WNOHANG)
        if done:
            self.pid = None
            os.close(self.fd)
            self.engine.update(exit=os.waitstatus_to_exitcode(status), ended=time.time())
            self.start_row.update(passed=False, reason="Engine exited before stop")
            save(self.out, self.start_row)
            raise Failure("Step 4 engine exited before stop", "Platform")

    def start(self):
        text = self.instructions.text(ENGINE)
        location = re.search(r"~/[.a-zA-Z0-9_-]+/store\b", text)
        if location:
            self.find(ENGINE, location[0])
            root = location[0]
        else:
            home = re.search(r"home folder's [`]([.a-zA-Z0-9_-]+)[`] directory for", text)
            require(home, "Missing store location", "Kit")
            self.find(ENGINE, home[0])
            root = "~/" + home[1]
        require(".." not in root, "Invalid store location", "Kit")
        self.find(ENGINE, "lowercase UUID")
        args = ["adt", "engine", "run", "--store-root", os.path.expanduser(root),
                "--project-id", self.project_id, "--initialize", "--project-name", PROJECT]
        self.start_row = self.row
        self.engine = self.action(args)
        self.engine.update(asked=False, answered=False, echo_off=False)
        self.start_act = f"Initialize Store {args[4]} and start project {PROJECT} ({self.project_id})"
        self.pending = b""
        deadline = time.monotonic() + 60
        self.pid, self.fd = terminal(args, self.env)
        while time.monotonic() < deadline:
            self.alive()
            if not self.engine["answered"]:
                data = drain(self.fd, 0.1)
                if data:
                    self.start_prompt(data)
                continue
            state = self.status(timeout=max(0.01, deadline - time.monotonic()))
            if state and state["state"] == "running":
                require(state["held_causes"] == [], "Engine reports a hold")
                if any(p["project_id"] == self.project_id and p["state"] == "served"
                       for p in state["projects"]):
                    self.pending = b""
                    return
            time.sleep(0.25)
        raise TimeoutError

    def run_sign_in_command(self, seat, key):
        self.env = self.base_env.copy()
        response = self.run("adt", "sign-in", "--host", "claude-code", "--host-session-id",
                            "walk-" + seat, "--key", key, private=True)
        session = json.loads(response)["session_id"]
        self.row["session_method"] = "sign-in without connect"
        self.find(USAGE, "ADT_KEY_FILE")
        self.find(USAGE, "ADT_SESSION_ID")
        self.find(USAGE, "session_id")
        require(isinstance(session, str) and session, "No session id in sign-in result")
        self.env.update(ADT_KEY_FILE=key, ADT_SESSION_ID=session)

    def claim(self):
        skill = (self.skills / "pair-planner/SKILL.md").read_text()
        role = re.search(r"adt seat claim ([\w-]+) --project", skill)
        documented = re.search(r"adt seat claim ([\w-]+) --project", self.instructions.text(START))
        require(role and role[1] == "planner" and documented and documented[1] in ("ROLE", role[1]),
                "Standalone role mismatch", "Kit")
        if documented[1] == "ROLE":
            line = self.find(START, "for `ROLE`")
            require(re.search(r"(?<![-\w])planner(?![-\w])", line), "Missing pair role", "Kit")
        self.find(START, "adt sign-in find it")
        self.base_env = self.env.copy()
        address, key = self.run("adt", "seat", "claim", role[1], "--project", PROJECT,
                                "--team", "walk-team").strip().split(maxsplit=1)
        require(address == "walk-team.planner@" + PROJECT, "Wrong planner")
        self.run_sign_in_command("planner", key)

    def issue(self):
        path = Path.home() / "boot.md"
        path.write_text(DRAFT)
        self.row["draft"] = DRAFT
        self.run("adt", "lint", str(path))
        self.relay = json.loads(self.run("adt", "submit", str(path), private=True))["relay_id"]
        self.row["relay_id"] = self.relay
        issued = self.run("adt", "seat", "issue", ADDRESS + "@" + PROJECT, "--skill",
                          "adt-pair:pair-implementer", "--boot", self.relay, private=True)
        address, path = issued.strip().split(maxsplit=1)
        lines = Path(path).read_text().splitlines()
        require(address == ADDRESS + "@" + PROJECT and lines[:2] == ["adt-pair:pair-implementer", address]
                and shlex.split(lines[3]) == ["adt", "read", self.relay], "Boot mismatch")
        connect = shlex.split(lines[2])
        require(len(connect) == 4 and connect[:3] == ["adt", "connect", "--key"], "Invalid boot command")
        self.row["boot_relay_id"] = self.relay
        self.key = connect[3]

    def retrieve(self):
        self.run_sign_in_command("implementer", self.key)
        answer = self.run("adt", "read", self.relay, private=True)
        header, separator, body = answer.partition("\n\n")
        require(separator and body == BODY and any(line in ("to: " + ADDRESS, "to: " + ADDRESS + "@" + PROJECT)
                                                   for line in header.splitlines()), "Wrong relay")
        self.row.update(retrieved=self.relay, to=ADDRESS, body_sha256=hashlib.sha256(body.encode()).hexdigest(),
                        monitor_delivery_tested=False)

    def stop(self):
        self.env = self.base_env.copy()
        self.operator("adt", "engine", "stop")
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            drain(self.fd, 0.1)
            done, status = os.waitpid(self.pid, os.WNOHANG)
            if done:
                self.pid = None
                os.close(self.fd)
                code = os.waitstatus_to_exitcode(status)
                self.engine.update(exit=code, ended=time.time())
                save(self.out, self.start_row)
                self.row["engine_exit"] = code
                require(code == 0, "Engine failed at stop")
                self.status(stopped=True)
                return
        raise TimeoutError


def main():
    repo, out = Path("/candidate"), Path("/walk-out")
    require(os.getuid() != 0 and Path.home() == Path("/home/walker"), "Wrong walk account")
    password = sys.stdin.buffer.readline().rstrip(b"\n")
    require(password, "No temporary password")
    versions = subprocess.check_output(["dpkg-query", "-W", "sudo", "git", "python3"],
                                       timeout=120, text=True)
    (out / "packages.txt").write_text(versions)
    instructions = Instructions((repo / "README.md").read_text())
    return walk(instructions, Runner(repo, instructions, out, password), out)


if __name__ == "__main__":
    raise SystemExit(main())
