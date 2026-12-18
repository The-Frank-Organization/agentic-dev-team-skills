"""Exercise the installed standalone pair inside the disposable Linux account."""
import errno
import hashlib
import json
import os
from pathlib import Path
import pty
import re
import runpy
import select
import shlex
import signal
import subprocess
import sys
import termios
import time
import uuid

# The container mounts this script at /walk.py and the checkout at /candidate.
TOOLS = Path("/candidate/tools") if Path(__file__) == Path("/walk.py") else Path(__file__).resolve().parents[1]
LAYOUT = runpy.run_path(str(TOOLS / "relay_engine" / "account_layout.py"))
LAUNCHER = LAYOUT["LAUNCHER"]
LAUNCHER_DIR = Path(LAUNCHER).parent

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


# Approved unfilled shell blocks, with final LF. Execute only the matching sheet text.
TABLE = {
    (1, 1): ("uname -s\nid -Gn | tr ' ' '\\n' | grep -x -e admin -e sudo || echo NONE\ncommand -v claude\n", 'run'),
    (1, 2): ('mkdir -p -m 755 "$HOME/.local/bin"\n', 'run'),
    (1, 3): ('if test -d "$HOME/.local/bin" && test -O "$HOME/.local/bin" && test ! -L "$HOME/.local/bin"; then echo PASS; else echo FAIL; fi\n', 'run'),
    (1, 4): ('xcode-select -p\n', 'Darwin only'),
    (1, 5): ('xcode-select --install\n', 'Darwin only'),
    (2, 1): ('command -v python3\npython3 -c \'import sys; print("PASS" if sys.version_info >= (3, 11) else "FAIL")\'\n', 'run'),
    (2, 2): ('curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh\n"$HOME/.local/bin/uv" python install 3.13 --default\n', 'Darwin only'),
    (2, 3): ('"$HOME/.local/bin/python3" -c \'import sys; print("PASS" if sys.version_info >= (3, 11) else "FAIL")\'\n', 'Darwin only'),
    (2, 4): ('date -u +%Y%m%d-%H%M%S\n', 'run'),
    (2, 5): ('mkdir -p -m 700 "$HOME/.local/state/adt-setup"\nmkdir -m 700 "<RUN>"\nprintf \'%s\\n\' "<PY>" > "<RUN>/python"\n', 'run'),
    (3, 1): ('git -C "<SRC>" status --porcelain\ngit -C "<SRC>" rev-parse HEAD\n', 'run'),
    (3, 2): ('git clone --branch TAG --depth 1 https://github.com/iwnlcern/agentic-dev-team-skills "$HOME/.local/share/adt-kit"\n', 'release only'),
    (3, 3): ('git -C "<SRC>" remote get-url origin\ngit -C "<SRC>" status --porcelain\ngit -C "<SRC>" rev-parse HEAD\ngit -C "<SRC>" ls-remote origin "refs/tags/TAG" "refs/tags/TAG^{}"\n', 'release only'),
    (3, 4): ('claude plugin marketplace add "<SRC>"\nclaude plugin install adt-pair@agentic-dev-team-skills\ndiff -rq -x .in_use "<SRC>/plugins/adt-pair" "<KIT>"\n', 'run'),
    (3, 5): ('if test -e "$HOME/.local/bin/adt" || test -L "$HOME/.local/bin/adt"; then echo PRESENT; else echo ABSENT; fi\n', 'run'),
    (3, 6): (f'ln -s "$HOME/{LAUNCHER}" "$HOME/.local/bin/adt"\n', 'run'),
    (3, 7): ('readlink "$HOME/.local/bin/adt"\n', 'run'),
    (4, 1): ('"<PY>" -c \'import uuid; print(uuid.uuid4())\' > "$HOME/.local/state/adt-setup/project-id"\n', 'run'),
    (4, 2): ('if test -f "$HOME/.local/state/adt-setup/project-id"; then echo PASS; else echo FAIL; fi\n"<PY>" -c \'import re, sys; t = open(sys.argv[1]).read().strip(); ok = re.fullmatch("[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", t); print(t + "\\nPASS" if ok else "FAIL")\' "$HOME/.local/state/adt-setup/project-id"\n', 'run'),
    (4, 3): (f'"<PY>" "<KIT>/tools/adt" engine install > "<RUN>/install.out" 2>&1; echo $? > "<RUN>/install.exit"; if [ "$(cat "<RUN>/install.exit")" = 0 ]; then ~/{LAUNCHER} operator install-check; echo $? > "<RUN>/install-check.exit"; else echo skipped > "<RUN>/install-check.exit"; fi; if [ "$(cat "<RUN>/install-check.exit")" = 0 ]; then ~/{LAUNCHER} engine run --store-root "<STORE>" --project-id <ID> --initialize --project-name <NAME> --bridge-port 0; echo $? > "<RUN>/engine.exit"; else echo skipped > "<RUN>/engine.exit"; fi\n', 'run'),
    (4, 4): ('ls "<RUN>"\n', 'run'),
    (4, 5): ('"<PY>" -c \'import os, sys; print(os.path.realpath(sys.argv[1]))\' "<KIT>/tools/adt"\n', 'run'),
    (4, 6): (f'~/{LAUNCHER} engine status --json > "<RUN>/status.json"; echo $? > "<RUN>/status.exit"\n' '"<PY>" -c \'import json, sys; r = open(sys.argv[1] + "/status.exit").read().strip(); t = open(sys.argv[1] + "/status.json").read().strip(); d = json.loads(t) if r == "0" and t else {}; ps = d.get("projects"); ok = d.get("state") == "running" and d.get("held_causes") == [] and isinstance(ps, list) and any(isinstance(p, dict) and p.get("project_id") == sys.argv[2] and p.get("state") == "served" for p in ps); print(json.dumps(d)); print("FAILED" if r != "0" else "READY" if ok else "WAIT")\' "<RUN>" <ID>\n', 'run'),
    (4, 7): (f'~/{LAUNCHER} console open --print; echo $? > "<RUN>/console.exit"\n', 'run'),
    (4, 8): ('ls "<RUN>"\n', 'run'),
    (5, 1): ('export PATH="$HOME/.local/bin:<PYDIR>:$PATH"; cd "<FOLDER>" && claude --continue\n', 'signed-in Mac'),
    (5, 2): (f'command -v "<PY>"\n"<PY>" --version\ncommand -v adt\nif test -x "$HOME/{LAUNCHER}"; then echo PASS; else echo FAIL; fi\n', 'run'),
    (6, 1): ('adt seat claim planner --project <NAME> --team <NAME>-team\n', 'run'),
    (6, 2): ('adt connect --key "<KEY>"\n', 'run'),
    (6, 3): ('adt lint "<RUN>/r0.md"\nadt submit "<RUN>/r0.md"\nadt seat issue <IMPLEMENTER> --skill adt-pair:pair-implementer --boot <R0>\n', 'run'),
    (7, 1): ('export PATH="$HOME/.local/bin:<PYDIR>:$PATH"; cd "<FOLDER>" && claude "Read <RUN>/implementer.md and follow it."\n', 'signed-in Mac'),
    (7, 2): ('adt read <R1>\n', 'run'),
    (7, 3): ('adt lint "<RUN>/r2.md"\nadt submit "<RUN>/r2.md"\n', 'run'),
    (7, 4): ('adt read <R3>\n', 'run'),
    (8, 1): (f'~/{LAUNCHER} engine stop\n', 'run'),
    (8, 2): (f'ls "<RUN>"\n~/{LAUNCHER} engine status --json > "<RUN>/status.json"; echo $? > "<RUN>/status.exit"\n' '"<PY>" -c \'import json, sys; r = open(sys.argv[1] + "/status.exit").read().strip(); t = open(sys.argv[1] + "/status.json").read().strip(); d = json.loads(t) if r == "0" and t else {}; ok = d.get("state") == "stopped" and bool(d.get("stopped_at")) and bool(d.get("stopped_by")); print(json.dumps(d)); print("FAILED" if r != "0" else "STOPPED" if ok else "WAIT")\' "<RUN>"\n', 'run'),
}
CONDITIONS = {
    (1, 2): "bin already exists",
    (3, 6): "link already exists",
    (4, 1): "project ID exists",
}
SKIPS = {"Darwin only", "release only", "signed-in Mac"}
PLACEHOLDERS = "RUN PY BIN KIT SRC VERSION ID STORE NAME PYDIR FOLDER PLANNER IMPLEMENTER KEY BOOT R0 R1 R2 R3".split()
EXITS = ("install.exit", "install-check.exit", "engine.exit")
REFUSAL = ("adt connect: this Claude Code gives no session id (CLAUDE_CODE_SESSION_ID); "
           "connect is not possible from it\n")
RETRIEVAL = " was read by retrieval. This walk does not prove arrival."


def fill(text, values):
    def replace(match):
        key = match[1]
        value = values.get(key, "")
        require(key in PLACEHOLDERS and re.fullmatch(r"[-+@a-zA-Z0-9_./:]+", value),
                "Invalid sheet value for " + key)
        return value
    line = re.sub(r"<([^<>\n]+)>", replace, text)
    require(not re.search(r"<[^<>]+>", line), "Unfilled sheet value")
    return line


def receipts(folder):
    def read(path):
        if not path.exists():
            return "missing"
        text = path.read_text().strip()
        if text.isdecimal():
            return int(text)
        return "skipped" if text == "skipped" else "other"
    return [read(folder / name) for name in EXITS]


def check_exits(states, stopped):
    require(states == [0, 0, 0 if stopped else "missing"], "Unexpected Terminal A receipts")


def check_offline(row):
    require(not row.get("arrival"), "Offline record claims delivery")
    for item in row["commands"]:
        if item.get("connect"):
            require(item["exit"] == 1 and item.get("refusal") == REFUSAL and not item.get("passed"),
                    "Invalid offline connect record", "Adapter")


def check_r3(body, relay):
    require(body.splitlines() == [relay + RETRIEVAL, "This relay grants no work authority."],
            "Wrong retrieval statement")


class Sheet:
    def __init__(self, text, tag=None):
        self.blocks, self.above, self.sections, self.digests = {}, {}, {}, {}
        sections = re.split(r"^## (?=\d+\.)", text, flags=re.M)[1:]
        require([part.split(".", 1)[0] for part in sections] == list("123456789"),
                "Unexpected numbered sections", "Kit")
        for section, part in enumerate(sections, 1):
            self.sections[section] = part
            for index, match in enumerate(re.finditer(r"^\x60{3}sh\n(.*?)^\x60{3}$", part, re.M | re.S), 1):
                key = section, index
                self.blocks[key] = match[1]
                self.above[key] = part[:match.start()].splitlines()[-1]
        require(self.blocks.keys() == TABLE.keys(), "Unexpected sheet block set", "Kit")
        for key, (code, route) in TABLE.items():
            require(route == "run" or route in SKIPS, "Unknown skip reason")
            if tag and key in ((3, 2), (3, 3)):
                require(re.fullmatch(r"[-.a-zA-Z0-9_]+", tag), "Invalid tag")
                code = code.replace("TAG", tag)
            digest = hashlib.sha256(self.blocks[key].encode()).hexdigest()
            require(digest == hashlib.sha256(code.encode()).hexdigest(), "Changed block " + str(key), "Kit")
            self.digests[key] = digest

    def check(self, step, row):
        row.update(blocks=[], arrival=False)
        for key, (_, route) in TABLE.items():
            if key[0] == step:
                row["blocks"].append(dict(index=key[1], sha256=self.digests[key],
                                          above=self.above[key], route=route, visits=0))

    def draft(self, section):
        return re.search(r"^\x60{3}text\n(.*?)^\x60{3}$", self.sections[section], re.M | re.S)[1]


def status_result(output, allowed):
    lines = output.splitlines()
    require(len(lines) == 2 and lines[1] in allowed, "Unexpected status word", "Kit")
    try:
        state = json.loads(lines[0])
    except ValueError:
        raise Failure("Invalid status JSON", "Kit") from None
    require(isinstance(state, dict), "Expected status object", "Kit")
    return state, lines[1]


class SheetRunner(Runner):
    def __init__(self, repo, instructions, out, password):
        super().__init__(repo, instructions, out, password)
        self.env.pop("CLAUDE_CODE_SESSION_ID", None)
        self.seat = "planner"
        self.folder = Path.home() / "adt-first"
        self.state = Path.home() / ".local/state/adt-setup"
        self.values = dict(SRC=str(repo), BIN=str(Path.home() / ".local/bin"),
                           FOLDER=str(self.folder), NAME=self.folder.name,
                           STORE=str(LAYOUT["store_root"](Path.home())),
                           PLANNER="adt-first-team.planner@adt-first",
                           IMPLEMENTER="adt-first-team.implementer@adt-first")

    def __call__(self, step, row):
        self.row = row
        row["owner"] = ("Kit", "Kit", "Kit", "Platform", "Kit", "Adapter", "Engine", "Platform")[step-1]
        if self.pid:
            self.alive()
        try:
            (self.computer, self.python, self.plugin, self.start_sheet, self.restart,
             self.planner, self.exchange, self.stop_sheet)[step-1]()
            check_offline(row)
            require(all(b["visits"] or b["route"] != "run" for b in row["blocks"]),
                    "Unvisited sheet block")
        finally:
            if step in (4, 8):
                row["receipts"] = receipts(self.run_dir)

    def lines(self, section, index, skip=None):
        if skip is not None:
            require(skip == CONDITIONS.get((section, index)), "Unknown condition for sheet block")
        for item in self.row["blocks"]:
            if item["index"] == index:
                if skip:
                    item["route"] = skip
                else:
                    require(item["route"] == "run", "Attempt to run skipped block")
                    item["visits"] += 1
        return self.instructions.blocks[section, index].splitlines()

    def command(self, line, allowed=(0,), timeout=120):
        action = self.action(["bash", "-c", line] if isinstance(line, str) else line)
        action["seat"] = self.seat
        result = subprocess.run(action["argv"], env=self.env, capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, timeout=timeout)
        action.update(exit=result.returncode, ended=time.time())
        require(result.returncode in allowed, "Unexpected command exit")
        return result

    def block(self, section, index, timeout=120):
        outputs = []
        for raw in self.lines(section, index):
            line = fill(raw, self.values)
            result = self.command(line, timeout=timeout)
            text = result.stdout.strip()
            if line.startswith("adt submit "):
                key = "R" + re.search(r"/r([0-3])\.md", line)[1]
                self.values[key] = json.loads(text)["relay_id"]
                self.row.setdefault("filed", {})[key] = self.values[key]
            if line.startswith("diff "):
                require(not result.stdout and not result.stderr, "Installed copy differs", "Kit")
            if line.startswith("git ") and line.endswith(" status --porcelain"):
                require(not result.stdout, "Candidate not clean")
            outputs.append(text)
        return outputs

    def computer(self):
        self.folder.mkdir()
        os.chdir(self.folder)
        system, groups, claude = self.block(1, 1)
        require(system == "Linux" and "sudo" in groups.splitlines() and claude, "Wrong walk host")
        if Path(self.values["BIN"]).exists():
            self.lines(1, 2, CONDITIONS[1, 2])
        else:
            self.block(1, 2)
        require(self.block(1, 3) == ["PASS"], "Invalid bin folder")

    def python(self):
        py, word = self.block(2, 1)
        require(py and word == "PASS", "Old Python")
        stamp = self.block(2, 4)[0]
        self.run_dir = self.state / ("run-" + stamp)
        self.values.update(PY=py, PYDIR=str(Path(py).parent), RUN=str(self.run_dir))
        self.block(2, 5)
        self.row.update(python=py, run=str(self.run_dir))

    def link(self):
        probe = self.command(self.lines(3, 5)[0]).stdout.strip()
        require(probe in ("ABSENT", "PRESENT"), "Unexpected link probe", "Kit")
        if probe == "ABSENT":
            self.row["commands"][-1]["decision"] = "expected negative probe"
            self.block(3, 6)
        else:
            self.lines(3, 6, CONDITIONS[3, 6])
        require(self.block(3, 7) == [str(Path.home() / LAUNCHER)], "Wrong link")

    def plugin(self):
        commit = self.block(3, 1)[1]
        require(commit == self.env["WALK_COMMIT"], "Wrong candidate")
        version = re.search(r'^KIT_VERSION = "([^"]+)"', (self.repo / "tools/relay_engine/version.py").read_text(), re.M)[1]
        self.values.update(VERSION=version, KIT=str(Path.home() / ".claude/plugins/cache/agentic-dev-team-skills/adt-pair" / version))
        self.row.update(commit=commit, version=version)
        self.block(3, 4)
        self.link()

    def start_prompt(self, data):
        if not self.engine.get("sudo"):
            self.pending = (self.pending + data)[-8192:]
            if not self.pending.endswith(b"[sudo] password for walker: "):
                return
            require(b"Operator check interpreter: /" in self.pending and
                    not termios.tcgetattr(self.fd)[3] & termios.ECHO, "Unexpected installation prompt")
            os.write(self.fd, self.password + b"\n")
            self.pending = b""
            self.engine["sudo"] = True
        else:
            super().start_prompt(data)

    def start_sheet(self):
        path = self.state / "project-id"
        require(not path.is_symlink() and not Path(self.values["STORE"]).exists(), "Existing setup")
        if not path.exists():
            self.block(4, 1)
        else:
            self.lines(4, 1, CONDITIONS[4, 1])
        check_file, check_id = self.lines(4, 2)
        require(self.command(fill(check_file, self.values)).stdout.strip() == "PASS", "Missing project ID")
        identity = self.command(fill(check_id, self.values)).stdout.splitlines()
        require(len(identity) == 2 and identity[1] == "PASS" and
                re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", identity[0]), "Invalid project ID")
        self.project_id = identity[0]
        self.values["ID"] = self.project_id
        self.start_row = self.row
        line, = self.lines(4, 3)
        args = ["bash", "-c", fill(line, self.values)]
        self.engine = self.action(args)
        self.engine.update(asked=False, answered=False, echo_off=False)
        self.start_act = "Initialize Store {STORE} and start project {NAME} ({ID})".format(**self.values)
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
            self.block(4, 4, max(0.01, deadline - time.monotonic()))
            states = receipts(self.run_dir)
            check_exits(states, False)
            target, = self.block(4, 5, max(0.01, deadline - time.monotonic()))
            report = (self.run_dir / "install.out").read_text().splitlines()
            expected = f"Installed {Path.home()}/{LAUNCHER} for Kit {self.values['VERSION']} with Python "
            version = re.search(r"with Python (\d+)\.(\d+)", report[0])
            require(report[0].startswith(expected) and report[0].endswith(f"It runs {target}.")
                    and version and tuple(map(int, version.groups())) >= (3, 11), "Wrong launcher report")
            require(len(report) == 1 or len(report) == 2 and report[1].startswith("Add ")
                    and report[1].endswith(f"/{LAUNCHER_DIR} to PATH before you run adt."), "Unexpected install output")
            self.row["install"] = report
            run, check = self.lines(4, 6)
            self.command(fill(run, self.values), timeout=max(0.01, deadline-time.monotonic()))
            result = self.command(fill(check, self.values), timeout=max(0.01, deadline-time.monotonic()))
            state, word = status_result(result.stdout, ("READY", "WAIT", "FAILED"))
            if word == "READY":
                status_fields(state)
                require(state["state"] == "running" and state["held_causes"] == [] and
                        isinstance(state["projects"], list) and any(
                            isinstance(p, dict) and p.get("project_id") == self.project_id and
                            p.get("state") == "served" for p in state["projects"]), "Unhealthy service", "Kit")
                require(time.monotonic() < deadline, "Late service")
                self.row["served"] = self.project_id
                self.console_check()
                return
            time.sleep(min(5, max(0, deadline - time.monotonic())))
        raise TimeoutError

    def console_check(self):
        line, = self.lines(4, 7)
        deadline = time.monotonic() + 120
        try:
            self.run("bash", "-c", fill(line, self.values), private=True, timeout=120)
            while (remaining := deadline - time.monotonic()) > 0:
                self.alive()
                listing, = self.block(4, 8, remaining)
                if "console.exit" in listing.splitlines():
                    value = (self.run_dir / "console.exit").read_text().strip()
                    self.row["console_exit"] = int(value) if re.fullmatch(r"[0-9]{1,3}", value) else "other"
                    if value == "0" and time.monotonic() <= deadline:
                        return
                    break
                time.sleep(min(5, max(0, deadline - time.monotonic())))
        except (OSError, UnicodeError, subprocess.TimeoutExpired):
            raise Failure("Console check failed", "Kit") from None
        raise Failure("Console check failed", "Kit")

    def resolution(self, results):
        py, version, adt = results[:3]
        match = re.match(r"Python (\d+)\.(\d+)", version)
        require(py == self.values["PY"] and match and tuple(map(int, match.groups())) >= (3, 11)
                and adt == self.values["BIN"] + "/adt", "Wrong seat executables")
        self.row["resolution"] = results[:3]

    def restart(self):
        self.env["PATH"] = self.values["BIN"] + ":" + self.values["PYDIR"] + ":" + self.env["PATH"]
        self.base_env = self.env.copy()
        results = self.block(5, 2)
        self.resolution(results[:3])
        require(results[3:] == ["PASS"], "Launcher is not executable")

    def connect(self, seat, line):
        self.env.pop("CLAUDE_CODE_SESSION_ID", None)
        result = self.command(line, range(256))
        action = self.row["commands"][-1]
        action.update(connect=True, passed=False)
        require(result.returncode == 1 and not result.stdout and result.stderr == REFUSAL,
                "Unexpected offline connect outcome", "Adapter")
        action.update(refusal=REFUSAL, decision="offline sign-in in place of connect")
        response = self.command(["adt", "sign-in", "--host", "claude-code", "--host-session-id",
                                 "walk-" + seat, "--key", self.values["KEY"]])
        session = json.loads(response.stdout)["session_id"]
        require(isinstance(session, str) and session, "Missing offline session")
        self.env.update(ADT_KEY_FILE=self.values["KEY"], ADT_SESSION_ID=session)

    def planner(self):
        address, key = self.block(6, 1)[0].split(maxsplit=1)
        require(address == self.values["PLANNER"], "Wrong planner")
        self.values["KEY"] = key
        self.connect("planner", fill(self.lines(6, 2)[0], self.values))
        self.planner_env = self.env.copy()
        (self.run_dir / "r0.md").write_text(fill(self.instructions.draft(6), self.values))
        issued = self.block(6, 3)[2]
        address, boot = issued.split(maxsplit=1)
        require(address == self.values["IMPLEMENTER"], "Unexpected implementer")
        self.values["BOOT"] = boot
        (self.run_dir / "implementer.md").write_text(fill(self.instructions.draft(9), self.values))

    def read_relay(self, key, output, sender, recipient, subject):
        header, sep, body = output.partition("\n\n")
        fields = header.splitlines()
        for name, value in (("sender", sender), ("to", recipient), ("subject", subject)):
            require(sep and name + ": " + value in fields, "Wrong relay " + name)
        if key == "R2":
            require(self.values["R1"] in body, "Missing R1 reference")
        if key == "R3":
            check_r3(body, self.values["R2"])
        self.row.setdefault("retrieved", {})[key] = self.values[key]

    def exchange(self):
        self.seat = "implementer"
        self.env = self.base_env.copy()
        steps = (self.run_dir / "implementer.md").read_text().splitlines()
        checks = steps[steps.index("1. Run:") + 1:][:3]
        expected = ['command -v "<PY>"', '"<PY>" --version', "command -v adt"]
        require([s.strip() for s in checks] == [fill(line, self.values) for line in expected],
                "Unexpected implementer checks")
        self.resolution([self.command(line.strip()).stdout.strip() for line in checks])
        boot = Path(self.values["BOOT"]).read_text().splitlines()
        impl, plan = self.values["IMPLEMENTER"], self.values["PLANNER"]
        require(boot[:2] == ["adt-pair:pair-implementer", impl] and boot[3] == "adt read " + self.values["R0"],
                "Unexpected boot")
        cmd = shlex.split(boot[2])
        require(len(cmd) == 4 and cmd[:3] == ["adt", "connect", "--key"] and
                re.fullmatch(r"[-./a-zA-Z0-9_@]+", cmd[3]) and
                boot[2] in ("adt connect --key " + cmd[3], 'adt connect --key "' + cmd[3] + '"'),
                "Wrong boot connect")
        self.values["KEY"] = cmd[3]
        self.connect("implementer", boot[2])
        self.read_relay("R0", self.command(boot[3]).stdout, plan, impl, "Boot")
        self.impl_draft(steps, 1)
        implementer_env = self.env
        self.seat, self.env = "planner", self.planner_env
        self.read_relay("R1", self.block(7, 2)[0], impl, plan, "Connected")
        (self.run_dir / "r2.md").write_text(fill(self.instructions.draft(7), self.values))
        self.block(7, 3)
        self.seat, self.env = "implementer", implementer_env
        require("   adt read R2" in steps, "Missing implementer read")
        result = self.command(fill("adt read <R2>", self.values))
        self.read_relay("R2", result.stdout, plan, impl, "Reply")
        self.impl_draft(steps, 3)
        self.seat, self.env = "planner", self.planner_env
        self.read_relay("R3", self.block(7, 4)[0], impl, plan, "Done")

    def impl_draft(self, steps, number):
        path = self.run_dir / f"r{number}.md"
        start = next(i for i, line in enumerate(steps) if line.startswith(f"{number+2}. Write this draft to {path}"))
        end = steps.index("   Then run:", start)
        draft = "\n".join(s.removeprefix("   ") for s in steps[start+1:end]) + "\n"
        if number == 3:
            draft = draft.replace("R2 arrived before I read it.", self.values["R2"] + RETRIEVAL)
            check_r3(draft.partition("\n\n")[2], self.values["R2"])
        path.write_text(draft)
        for i, verb in enumerate(("lint", "submit"), 1):
            line = steps[end+i].strip()
            require(line == f'adt {verb} "{path}"', "Unexpected implementer command")
            result = self.command(line)
        key = f"R{number}"
        self.values[key] = json.loads(result.stdout)["relay_id"]
        self.row.setdefault("filed", {})[key] = self.values[key]

    def stop_sheet(self):
        self.env = self.base_env.copy()
        self.operator("bash", "-c", self.lines(8, 1)[0])
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            drain(self.fd, 0.1)
            done, status = os.waitpid(self.pid, os.WNOHANG)
            if done:
                self.pid = None
                os.close(self.fd)
                self.engine.update(exit=os.waitstatus_to_exitcode(status), ended=time.time())
                save(self.out, self.start_row)
                require(self.engine["exit"] == 0, "Terminal A failed")
                state, _ = status_result(self.block(8, 2)[2], ("STOPPED",))
                status_fields(state, True)
                check_exits(receipts(self.run_dir), True)
                self.row.update(stopped_at=state["stopped_at"], stopped_by=state["stopped_by"])
                return
            time.sleep(2)
        raise TimeoutError

def main():
    repo, out = Path("/candidate"), Path("/walk-out")
    require(os.getuid() != 0 and Path.home() == Path("/home/walker"), "Wrong walk account")
    password = sys.stdin.buffer.readline().rstrip(b"\n")
    require(password, "No temporary password")
    versions = subprocess.check_output(["dpkg-query", "-W", "sudo", "git", "python3"],
                                       timeout=120, text=True)
    (out / "packages.txt").write_text(versions)
    if os.environ.get("WALK_COMMIT"):
        sheet = Sheet((repo / "llms-install.md").read_text(), os.environ.get("WALK_TAG"))
        return walk(sheet, SheetRunner(repo, sheet, out, password), out)
    instructions = Instructions((repo / "README.md").read_text())
    return walk(instructions, Runner(repo, instructions, out, password), out)


if __name__ == "__main__":
    raise SystemExit(main())
