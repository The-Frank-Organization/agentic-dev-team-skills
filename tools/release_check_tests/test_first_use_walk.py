"""First-use transcript tests. No Docker or real account access."""
import importlib.util
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


def load(name):
    path = Path(__file__).resolve().parents[1] / "release_first_use" / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


w = load("walk")
driver = load("run_walk")
README = """## Install
plugins/adt-<tier>/skills/* ~/.claude/skills/
plugins/adt-<tier>/tools/ plugins/adt-<tier>/vendor/ plugins/adt-<tier>/LICENSES/
python3 KIT/tools/adt engine install
Put ~/.adt/bin on PATH and run command -v adt
Check KIT_VERSION, reported target and Python 3.11
## Usage
adt sign-in --host HOST --host-session-id ID --key PATH
ADT_SESSION_ID from session_id and ADT_KEY_FILE
adt lint DRAFT
adt submit DRAFT
adt read RELAY_ID
## Start your first project
adt seat claim planner --project NAME --team TEAM
By default, adt seat claim, adt connect --key PATH and adt sign-in find it.
adt seat issue SEAT_ADDRESS --skill PLUGIN:SKILL --boot RELAY_ID
Open the boot file.
## Running the engine
adt operator install-check
adt engine run --store-root ROOT --project-id ID
Choose a lowercase UUID. Use ~/.adt/store and add --initialize --project-name NAME
adt engine status --json
adt engine stop
"""


class FirstUse(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.root / "out"
        self.out.mkdir()
        self.docs = w.Instructions(README)

    def row(self, step):
        return json.loads((self.out / f"{step}.json").read_text())

    def test_step_anchors_in_their_sections(self):
        for step in range(1, 9):
            self.docs.check(step, {"lines": []})
        missing = README.replace("command -v adt", "") + "\ncommand -v adt"
        with self.assertRaisesRegex(w.Failure, "Missing instruction in Install"):
            w.Instructions(missing).check(2, {"lines": []})

    def test_walk_stops_at_first_failure(self):
        calls = []

        def run(step, row):
            calls.append(step)
            if step == 3:
                raise w.Failure("failed")

        self.assertEqual(w.walk(self.docs, run, self.out), 1)
        self.assertEqual(calls, [1, 2, 3])
        self.assertFalse(self.row(3)["passed"])
        self.assertEqual(self.row(3)["owner"], "Platform")
        self.assertTrue(self.row(2)["passed"])

    def test_record_has_no_secret(self):
        key = self.root / "key"
        key.write_text("fake-key-contents")
        password = b"fake-password"
        prompt = b"Operator check interpreter: /usr/bin/python3\n[sudo] password for walker: "
        runner = w.Runner(self.root, self.docs, self.out, password)
        runner.row = dict(step=3, commands=[])
        with (mock.patch.object(w, "terminal", return_value=(40, 41)),
              mock.patch.object(w, "drain", side_effect=[prompt, password + b"\n", None]),
              mock.patch.object(w.termios, "tcgetattr", return_value=[0] * 4),
              mock.patch.object(os, "write") as send, mock.patch.object(os, "close"),
              mock.patch.object(os, "waitpid", return_value=(40, 0))):
            runner.check()
            send.assert_called_once_with(41, password + b"\n")
        fake = subprocess.CompletedProcess([], 0, key.read_bytes(), password)
        with mock.patch.object(subprocess, "run", return_value=fake):
            runner.run("adt", "sign-in", "--key", str(key), private=True)
        w.save(self.out, runner.row)
        for path in self.out.iterdir():
            for secret in (password, key.read_bytes(), b"[sudo]"):
                self.assertNotIn(secret, path.read_bytes())

    def simulate(self, outcome):
        calls = []
        active = False

        def fake(*args, **kwargs):
            nonlocal active
            calls.append(args)
            if args[0] == "run":
                active = True
                if outcome:
                    raise outcome
                for step in range(1, 9):
                    w.save(self.out, dict(step=step, passed=True))
            elif args[0] == "rm":
                active = False
            elif args[0] == "ps":
                return "container" if active else ""

        code = driver.launch(self.root, self.out, {"image": "fixture"}, fake)
        self.assertFalse(active)
        self.assertTrue(json.loads((self.out / "driver.json").read_text())["removed"])
        self.assertEqual(calls[2], ("rm", "-f", "-v", calls[0][calls[0].index("--name") + 1]))
        return code, calls[0]

    def test_driver_removes_what_it_made(self):
        for outcome in (None, subprocess.CalledProcessError(1, "docker")):
            code, args = self.simulate(outcome)
            self.assertEqual(code, int(outcome is not None))
            self.assertEqual(args[args.index("--network") + 1], "none")
            self.assertIn("--rm", args)
            self.assertIn(f"{self.root}:/candidate:ro", args)
            self.assertIn(f"{self.out}:/walk-out:rw", args)
        with self.assertRaises(KeyboardInterrupt):
            self.simulate(KeyboardInterrupt())

    def test_image_tag_follows_dockerfile_hash(self):
        self.assertEqual(driver.tag_for(b"a"), driver.tag_for(b"a"))
        self.assertNotEqual(driver.tag_for(b"a"), driver.tag_for(b"b"))

    def test_step4_answers_the_start_confirmation(self):
        secret = b"test-password"
        for scenario, answers in (("start", 1), ("wrong", 0), ("repeat", 1), ("echo", 0)):
            with self.subTest(scenario=scenario):
                runner = w.Runner(self.root, self.docs, self.out, secret)
                act = (f"Initialize Store {self.root}/.adt/store and start project "
                       f"walk-project ({runner.project_id})")
                prompt = f"Password to confirm: {act}: ".encode()
                if scenario == "wrong":
                    prompt = prompt.replace(b"walk-project", b"other-project")
                chunks = [b"private terminal text\r\n" + prompt[:12], prompt[12:]]
                if scenario == "repeat":
                    chunks.append(b"\r\n" + prompt)
                state = dict(state="running", held_causes=[],
                             projects=[dict(project_id=runner.project_id, state="served")])

                def run(step, row):
                    if step == 4:
                        runner(step, row)

                echo = w.termios.ECHO if scenario == "echo" else 0
                with (mock.patch.dict(os.environ, HOME=str(self.root)),
                      mock.patch.object(w, "STEPS", w.STEPS[:4]),
                      mock.patch.object(w, "terminal", return_value=(42, 43)),
                      mock.patch.object(w, "drain", side_effect=lambda *_: chunks.pop(0) if chunks else b""),
                      mock.patch.object(w.termios, "tcgetattr", return_value=[0, 0, 0, echo]),
                      mock.patch.object(os, "write", return_value=len(secret) + 1) as send,
                      mock.patch.object(os, "waitpid", return_value=(0, 0)),
                      mock.patch.object(runner, "status", return_value=state)):
                    result = w.walk(self.docs, run, self.out)
                record = self.row(4)
                self.assertEqual(send.call_count, answers)
                self.assertEqual(result, int(scenario != "start"))
                self.assertEqual(record["owner"], "Platform")
                self.assertNotIn(secret.decode(), json.dumps(record))
                self.assertNotIn("private terminal text", json.dumps(record))
                if answers:
                    send.assert_called_once_with(43, secret + b"\n")
                    action = record["commands"][0]
                    self.assertEqual(action["act"], act)
                    self.assertTrue(action["asked"] and action["echo_off"] and action["answered"])
                    self.assertLessEqual(action["asked_at"], action["answered_at"])

    def test_execution_order(self):
        runner = w.Runner(self.root, self.docs, self.out, b"")
        runner.skills = self.root / "skills"
        skill = runner.skills / "pair-planner/SKILL.md"
        version = runner.skills / "tools/relay_engine/version.py"
        skill.parent.mkdir(parents=True)
        version.parent.mkdir(parents=True)
        skill.write_text("adt seat claim planner --project NAME")
        version.write_text('KIT_VERSION = "3.0.0-alpha.1"')
        boot = self.root / "issued"
        address = "walk-team.implementer@walk-project"
        boot.write_text(f"adt-pair:pair-implementer\n{address}\nadt connect --key second\nadt read r1\n")
        calls = []
        environments = []

        def run(*args, **kwargs):
            calls.append(args)
            environments.append(runner.env.copy())
            if args[0] == "python3":
                return (f"Installed {self.root}/.adt/bin/adt for Kit 3.0.0-alpha.1 "
                        f"with Python 3.13.5. It runs {runner.skills}/tools/adt.")
            if args[0] == "sh":
                return str(self.root / ".adt/bin/adt")
            if args[1] == "sign-in":
                return json.dumps({"session_id": args[-1] + "-session"})
            if args[1] == "read":
                return "to: walk-team.implementer\n\n" + w.BODY
            if args[1] == "submit":
                return '{"relay_id":"r1"}'
            if args[1:3] == ("seat", "claim"):
                return "walk-team.planner@walk-project first"
            if args[1:3] == ("seat", "issue"):
                return f"{address} {boot}"
            if args[1:3] == ("engine", "status"):
                if runner.pid:
                    project = dict(project_id=runner.project_id, state="served")
                    return json.dumps(dict(state="running", projects=[project], held_causes=[]))
                return json.dumps(dict(state="stopped", stopped_by="walker", stopped_at="now"))
            return ""

        def start(args, env):
            calls.append(tuple(args))
            environments.append(env.copy())
            return 42, 43

        start_prompt = (f"Password to confirm: Initialize Store {self.root}/.adt/store "
                        f"and start project walk-project ({runner.project_id}): ").encode()
        runner.env = {"PATH": "/bin"}
        with (mock.patch.dict(os.environ, HOME=str(self.root)),
              mock.patch.object(runner, "install", side_effect=lambda: run("copy", "skills")),
              mock.patch.object(runner, "operator", side_effect=run),
              mock.patch.object(runner, "run", side_effect=run),
              mock.patch.object(w, "terminal", side_effect=start),
              mock.patch.object(w, "drain", side_effect=[start_prompt, b""]),
              mock.patch.object(w.termios, "tcgetattr", return_value=[0, 0, 0, 0]),
              mock.patch.object(os, "write", return_value=1),
              mock.patch.object(os, "close"), mock.patch.object(os, "waitpid", return_value=(42, 0)),
              mock.patch.object(runner, "alive")):
            result = w.walk(self.docs, runner, self.out)
        self.assertEqual(result, 0, calls)
        self.assertEqual([args[1] for args in calls], [
            "skills", str(runner.skills / "tools/adt"), "-c", "operator", "engine", "engine", "seat",
            "sign-in", "lint", "submit", "seat", "sign-in", "read", "engine", "engine"])
        self.assertEqual(calls[4][2], "run")
        self.assertEqual(calls[6][2:4], ("claim", "planner"))
        self.assertNotIn("ADT_KEY_FILE", environments[11])
        for index, key in ((9, "first"), (12, "second")):
            self.assertEqual(environments[index]["ADT_KEY_FILE"], key)
            self.assertEqual(environments[index]["ADT_SESSION_ID"], key + "-session")
        self.assertEqual(self.row(7)["retrieved"], self.row(6)["boot_relay_id"])
        self.assertFalse(self.row(7)["monitor_delivery_tested"])
        self.assertEqual(self.row(8)["engine_exit"], 0)

    def test_failure_record_survives(self):
        docs = w.Instructions(README.replace("command -v adt", ""))
        code = w.walk(docs, lambda *args: None, self.out)
        self.assertEqual(code, 1)
        self.simulate(subprocess.CalledProcessError(code, "docker"))
        self.assertFalse(self.row(2)["passed"])
        self.assertIn("command -v adt", self.row(2)["reason"])
        self.assertFalse((self.out / "3.json").exists())

    def test_deadline_cleans_up(self):
        self.assertEqual(w.walk(self.docs, mock.Mock(side_effect=TimeoutError), self.out), 1)
        self.assertEqual(self.row(1)["reason"], "Deadline expired")
        self.assertEqual(self.simulate(subprocess.TimeoutExpired("docker", 1200))[0], 124)

    def test_engine_stopped_state(self):
        record = dict(state="stopped", stopped_at="now", stopped_by="walker")
        for field in record:
            with self.assertRaises(w.Failure):
                w.status_fields({**record, field: None}, True)
        runner = w.Runner(self.root, self.docs, self.out, b"")
        runner.pid, runner.fd, runner.base_env = 1, 2, {}
        runner.row, runner.start_row, runner.engine = {}, {"step": 4}, {}
        with (mock.patch.object(w, "drain"), mock.patch.object(os, "close"),
              mock.patch.object(os, "waitpid", return_value=(1, 0)),
              mock.patch.object(runner, "operator"),
              mock.patch.object(runner, "run", return_value=json.dumps(record))):
            runner.row["lines"] = []
            runner.stop()
        self.assertEqual(runner.row["engine_exit"], 0)

    def test_image_reuse_checks_identity(self):
        receipt = self.root / "pin.json"
        tag = driver.tag_for(driver.DOCKERFILE.read_bytes())
        pin = "sha256:" + "1" * 64
        source = driver.DOCKERFILE.read_text()
        record = dict(tag=tag, image=pin, base=source.split("FROM ")[1].split()[0],
                      claude_version="2.1.347",
                      claude_sha256="4e4eea994ca6eb684ac161b897e1871aa286d900b57cd7a0a813c96cdc394fb9")
        driver.write(receipt, record)
        fake = mock.Mock(return_value="sha256:" + "2" * 64)
        with self.assertRaises(RuntimeError):
            driver.resolve(receipt, True, fake)
        fake.assert_called_once_with("image", "ls", "--no-trunc", "--quiet", tag)
        fake.return_value = pin
        self.assertEqual(driver.resolve(receipt, False, fake)["image"], pin)

    def test_claude_image_pin(self):
        source = driver.DOCKERFILE.read_text()
        version = "2.1.347"
        digest = "4e4eea994ca6eb684ac161b897e1871aa286d900b57cd7a0a813c96cdc394fb9"
        for key, value in (("VERSION", version), ("SHA256", digest)):
            with self.subTest(pin=key):
                self.assertEqual(re.findall(rf"^ENV CLAUDE_{key}=(.*)$", source, re.M), [value])
        receipt = self.root / "image.json"
        image = "sha256:" + "1" * 64
        record = dict(tag=driver.tag_for(source.encode()), image=image,
                      base=source.split("FROM ")[1].split()[0],
                      claude_version=version, claude_sha256=digest)
        for key, wrong in (("claude_version", "2.1.346"), ("claude_sha256", "0" * 64)):
            for missing in (True, False):
                with self.subTest(key=key, missing=missing):
                    row = dict(record)
                    if missing:
                        del row[key]
                    else:
                        row[key] = wrong
                    driver.write(receipt, row)
                    fake = mock.Mock(return_value=image)
                    with self.assertRaises(RuntimeError):
                        driver.resolve(receipt, False, fake)
                    fake.assert_called_once_with("image", "ls", "--no-trunc", "--quiet", record["tag"])

    def test_installed_files_match_candidate(self):
        repo = self.root / "repo"
        src = repo / w.PLUGIN / "skills/pair-planner"
        src.mkdir(parents=True)
        (src / "SKILL.md").write_text("original")
        run = driver.command
        run("git", "init", "-q", str(repo))
        run("git", "-C", str(repo), "add", ".")
        tree = run("git", "-C", str(repo), "write-tree")
        git = ("git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org")
        commit = run(*git, "commit-tree", tree, "-m", "fixture")
        run(*git, "update-ref", "HEAD", commit)
        installed = self.root / "installed"
        shutil.copytree(src.parent, installed)
        w.verify_files(repo, installed, {}, run)
        file = installed / "pair-planner/SKILL.md"
        for case in ("changed", "missing", "extra"):
            with self.subTest(case=case), self.assertRaises(w.Failure):
                if case == "changed":
                    file.write_text("modified")
                elif case == "missing":
                    file.unlink()
                else:
                    file.write_text("original")
                    (installed / "extra").touch()
                w.verify_files(repo, installed, {}, run)


PID = "12345678-1234-1234-1234-123456789abc"


class SheetRoute(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.text = (Path(__file__).resolve().parents[2] / "llms-install.md").read_text()

    def runner(self):
        r = w.SheetRunner(self.root, w.Sheet(self.text), self.root, b"fixture")
        r.row = dict(commands=[], blocks=[])
        r.values.update(RUN=str(self.root), PY="/bin/python3", KEY="/key", BIN="/bin",
                        IMPLEMENTER="a.implementer@a")
        return r

    def console_start(self, receipt, engine_exit=False, words=("READY",), identity=None):
        r = self.runner()
        r.state = r.run_dir = self.root
        r.values.update(KIT="/kit", VERSION="fixture", STORE=str(self.root / "store"))
        for name in ("install.exit", "install-check.exit"):
            (self.root / name).write_text("0\n")
        (self.root / "install.out").write_text(
            f"Installed {Path.home()}/{w.LAUNCHER} for Kit fixture with Python 3.13.5. It runs /kit/tools/adt.\n")
        now = [0]
        printed = []
        polls = iter(words)
        real_run = subprocess.run
        launcher = self.root / w.LAUNCHER
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_text('#!/bin/sh\necho "$MARKER"\necho "$MARKER" >&2\nexit "$RESULT"\n')
        launcher.chmod(0o700)
        r.env.update(HOME=str(self.root), MARKER="private-console-sentinel", RESULT=str(receipt or 0))

        def command(argv, **kwargs):
            line = argv[-1]
            if "console open --print" in line:
                result = real_run(argv, **kwargs)
                printed.append((r.row.get("served"), result.stdout, result.stderr))
                if receipt is None:
                    (self.root / "console.exit").unlink()
                return result
            if "engine status" in line:
                return self.completed_process()
            if "/status.json" in line:
                state = dict(state="running", held_causes=[], projects=[dict(project_id=PID, state="served")])
                word = next(polls)
                return self.completed_process(out=json.dumps(state if word == "READY" else {}) + "\n" + word)
            if "realpath" in line:
                return self.completed_process(out="/kit/tools/adt")
            if "project-id" in line:
                answers = identity or ("PASS", PID + "\nPASS")
                return self.completed_process(out=answers[int("fullmatch" in line)])
            if line.startswith("ls "):
                return real_run(argv, **kwargs)
            return self.completed_process()

        def step(index, row):
            if index == 4:
                r(index, row)

        def alive():
            if engine_exit and printed:
                raise w.Failure("Step 4 engine exited before stop", "Platform")

        def answer(data):
            r.engine["answered"] = True

        clock = mock.Mock(wraps=w.time)
        clock.monotonic = lambda: now[0]
        clock.sleep = lambda seconds: now.__setitem__(0, now[0] + seconds)
        with mock.patch.object(w, "STEPS", w.STEPS[:4]), mock.patch.object(w, "terminal", return_value=(1, 2)), \
                mock.patch.object(w, "drain", return_value=b"prompt"), mock.patch.object(r, "start_prompt", answer), \
                mock.patch.object(r, "alive", alive), mock.patch.object(subprocess, "run", command), \
                mock.patch.object(w, "time", clock):
            w.walk(r.instructions, step, self.root)
        return json.loads((self.root / "4.json").read_text()), printed, now[0]

    def test_start_visits_console_blocks(self):
        row, printed, _ = self.console_start(0)
        self.assertTrue(row["passed"], row.get("reason"))
        self.assertEqual([item["visits"] for item in row["blocks"][-2:]], [1, 1])
        self.assertEqual([entry[0] for entry in printed], [PID])
        self.assertEqual(row["console_exit"], 0)
        self.assertEqual(row["receipts"], [0, 0, "missing"])

    def test_console_check_failure_fails_start(self):
        for code in (1, None):
            with self.subTest(code=code):
                row, _, elapsed = self.console_start(code)
                self.assertEqual(row.get("reason"), "Console check failed")
                self.assertEqual(row["owner"], "Kit")
                self.assertEqual(next(c["exit"] for c in row["commands"]
                                      if "console open --print" in c["argv"][-1]), 0)
                if code is None:
                    self.assertEqual(elapsed, 120)
                else:
                    self.assertEqual(row["console_exit"], 1)

    def test_engine_exit_during_console_check_keeps_owner(self):
        row, _, _ = self.console_start(0, engine_exit=True)
        self.assertFalse(row["passed"])
        self.assertEqual(row["reason"], "Step 4 engine exited before stop")
        self.assertEqual(row["owner"], "Platform")

    def test_console_output_not_retained(self):
        row, printed, _ = self.console_start(0)
        marker = b"private-console-sentinel\n"
        self.assertEqual(printed, [(PID, marker, marker)])
        self.assertTrue(row["passed"])
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(marker.strip(), path.read_bytes())

    def test_block_set(self):
        sheet = w.Sheet(self.text)
        self.assertEqual(len(sheet.blocks), 36)
        self.assertEqual(set(sheet.blocks), set(w.TABLE))
        for key, (code, reason) in w.TABLE.items():
            self.assertEqual(sheet.blocks[key], code)
            self.assertTrue(reason == "run" or reason in w.SKIPS)
        a, b = sheet.blocks[3, 2], sheet.blocks[3, 3]
        for tag in (None, "v3.0.0-alpha.1"):
            text = self.text.replace("TAG", tag or "TAG")
            w.Sheet(text, tag)
            for bad in (self.text.replace(a, "SWAP").replace(b, a).replace("SWAP", b),
                        self.text.replace("uname -s", "uname -a"),
                        self.text.replace("```sh\n" + a + "```", ""),
                        self.text.replace("uname -s", "true\n```\n```sh\nuname -s")):
                with self.assertRaises(w.Failure):
                    w.Sheet(bad.replace("TAG", tag or "TAG"), tag)
        with self.assertRaises(w.Failure):
            w.Sheet(text)
        for token in ("TAG", "v9"):
            with self.assertRaises(w.Failure):
                w.Sheet(text.replace(tag, token, 1), tag)

    def test_swap(self):
        a, b = w.TABLE[1, 1][0], w.TABLE[1, 2][0]
        swapped = self.text.replace(a, "SWAP").replace(b, a).replace("SWAP", b)
        for tag in (None, "v3"):
            with self.assertRaises(w.Failure):
                w.Sheet(swapped.replace("TAG", tag or "TAG"), tag)

    def test_skip_reason(self):
        runner = self.runner()
        for section, block, reason in [(1, 2, "bin already exists"), (3, 6, "link already exists"),
                                       (4, 1, "project ID exists")]:
            runner.lines(section, block, reason)
            for invalid in ("unknown", "", "link already exists" if section != 3 else "bin already exists"):
                with self.assertRaises(w.Failure):
                    runner.lines(section, block, invalid)
        for reason in ("", "convenience"):
            with mock.patch.dict(w.TABLE, {(1, 4): (w.TABLE[1, 4][0], reason)}):
                with self.assertRaises(w.Failure):
                    w.Sheet(self.text)

    def test_fills(self):
        sheet = w.Sheet(self.text)
        values = dict.fromkeys(w.PLACEHOLDERS, "value")
        for code in sheet.blocks.values():
            self.assertNotRegex(w.fill(code, values), r"<[^>]+>")
        with self.assertRaises(w.Failure):
            w.fill("<UNKNOWN>", values)

    def test_receipts(self):
        for name, value in zip(w.EXITS, ("0", "1", "skipped")):
            (self.root / name).write_text(value + "\n")
        self.assertEqual(w.receipts(self.root), [0, 1, "skipped"])
        with self.assertRaises(w.Failure):
            w.check_exits(w.receipts(self.root), False)
        (self.root / "engine.exit").write_text("invalid")
        self.assertEqual(w.receipts(self.root)[2], "other")

    @mock.patch.object(subprocess, "run")
    def test_link(self, run):
        for code, word in [(0, "ABSENT"), (0, "PRESENT"), (0, ""), (0, "other"), (1, "ABSENT")]:
            for correct in (True, False):
                r = self.runner()
                target = str(Path.home() / ".adt/bin/adt") if correct else "/other"
                link = word == "ABSENT"
                run.side_effect = ([self.completed_process(code, word)] + [self.completed_process()] * link
                                   + [self.completed_process(0, target+"\n")])
                invalid = code or word not in ("ABSENT", "PRESENT")
                if invalid or not correct:
                    with self.assertRaises(w.Failure):
                        r.link()
                else:
                    r.link()
                self.assertEqual(len(r.row["commands"]), 1 if invalid else 2 + link)
                if link and not invalid:
                    self.assertEqual(r.row["commands"][0]["decision"], "expected negative probe")

    def test_service_words(self):
        for word in ("WAIT", "FAILED", "", "unknown"):
            with self.subTest(word=word):
                row, _, _ = self.console_start(0, words=(word, "READY"))
                retry = word in ("WAIT", "FAILED")
                self.assertEqual(row["passed"], retry, row)
                self.assertEqual(row["blocks"][5]["visits"], 2 if retry else 1)

    def test_identity_words(self):
        for pair in [("FAIL", PID+"\nPASS"), ("PASS", PID+"\nFAIL"), ("PASS", PID), ("PASS", "PASS")]:
            with self.subTest(pair=pair):
                row, _, _ = self.console_start(0, identity=pair)
                self.assertFalse(row["passed"])
                self.assertFalse(row["blocks"][2]["visits"])

    def test_stop_words(self):
        for word in ("STOPPED", "WAIT", "FAILED", ""):
            r = self.runner()
            r.pid, r.fd, r.engine, r.base_env, r.start_row = 1, 2, {}, {}, {}
            r.run_dir = self.root
            state = json.dumps(dict(state="stopped", stopped_at=1, stopped_by="operator"))
            with (mock.patch.object(r, "operator"), mock.patch.object(w, "drain"),
                  mock.patch.object(os, "waitpid", return_value=(1, 0)), mock.patch.object(os, "close"),
                  mock.patch.object(w, "save"), mock.patch.object(w, "receipts", return_value=[0]*3),
                  mock.patch.object(r, "block", return_value=["", "", state+"\n"+word])):
                if word == "STOPPED":
                    r.stop_sheet()
                    self.assertEqual(r.row["stopped_at"], 1)
                else:
                    with self.assertRaises(w.Failure):
                        r.stop_sheet()

    def test_host_words(self):
        for word in ("PASS", "FAIL", ""):
            for method in ("python", "restart", "computer"):
                with self.subTest(method=method, word=word):
                    r = self.runner()
                    r.values["PYDIR"] = "/bin"
                    results = {"python": [["/bin/python3", word], ["stamp"], []],
                               "restart": [["/bin/python3", "Python 3.13", "/bin/adt", word]],
                               "computer": [["Linux", "admin\nsudo", "/bin/claude"], [word]]}
                    with (mock.patch.object(r, "block", side_effect=results[method]),
                          mock.patch.object(Path, "mkdir"), mock.patch.object(os, "chdir")):
                        if word == "PASS":
                            getattr(r, method)()
                        else:
                            with self.assertRaises(w.Failure):
                                getattr(r, method)()
        for groups in ("NONE", "", "admin sudo"):
            r = self.runner()
            with (mock.patch.object(Path, "mkdir"), mock.patch.object(os, "chdir"),
                  mock.patch.object(r, "block", return_value=["Linux", groups, "claude"]),
                  self.assertRaises(w.Failure)):
                r.computer()

    def test_sheet_controls(self):
        # Parse the Kit sheet independently of the reader's TABLE.
        def check(section, index, line, expected):
            source = self.text.split(f"\n## {section}.", 1)[1]
            code = source.split("```sh\n")[index].splitlines()[line]
            command = w.fill(code, dict(PY=sys.executable, RUN=str(self.root), ID=PID))
            result = subprocess.run(["bash", "-c", command], env=dict(os.environ, HOME=str(self.root)),
                                    capture_output=True, text=True)
            if expected is None:
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
            else:
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), expected)

        binary = self.root / ".local/bin"
        project = self.root / ".local/state/adt-setup/project-id"
        launcher = self.root / ".adt/bin/adt"
        check(1, 3, 0, ["FAIL"])
        binary.mkdir(parents=True)
        check(1, 3, 0, ["PASS"])
        check(3, 5, 0, ["ABSENT"])
        (binary / "adt").symlink_to(launcher)
        check(3, 5, 0, ["PRESENT"])
        check(4, 2, 0, ["FAIL"])
        project.parent.mkdir(parents=True)
        project.write_text(PID)
        check(4, 2, 0, ["PASS"])
        check(4, 2, 1, [PID, "PASS"])
        project.write_text("invalid")
        check(4, 2, 1, ["FAIL"])
        check(5, 2, 3, ["FAIL"])
        launcher.parent.mkdir(parents=True)
        launcher.touch(mode=0o700)
        check(5, 2, 3, ["PASS"])
        (binary / "python3").symlink_to(sys.executable)
        check(2, 1, 1, ["PASS"])
        check(2, 3, 0, ["PASS"])
        (self.root / "sitecustomize.py").write_text("import sys\nsys.version_info = (3, 10)\n")
        with mock.patch.dict(os.environ, PYTHONPATH=str(self.root)):
            check(2, 1, 1, ["FAIL"])
            check(2, 3, 0, ["FAIL"])

        def status(raw, word, exit_code=0, stop=False):
            (self.root / "status.json").write_text(raw)
            (self.root / "status.exit").write_text(str(exit_code))
            output = None if not word else [json.dumps(json.loads(raw) if raw and not exit_code else {}), word]
            check(8 if stop else 4, 2 if stop else 6, 2 if stop else 1, output)

        running = dict(state="running", held_causes=[], projects=[dict(project_id=PID, state="served")])
        for options in ({}, dict(indent=2), dict(separators=(",", ":"))):
            status(json.dumps(running, **options), "READY")
        for change in (dict(held_causes=["hold"]), dict(projects={}),
                       dict(projects=[dict(project_id="other", state="served")])):
            status(json.dumps(dict(running, **change)), "WAIT")
        status(json.dumps(running), "FAILED", 2)
        status("", "WAIT")
        for raw in ("broken", '{"state":\nREADY', "plain text"):
            status(raw, None)
        stopped = json.dumps(dict(state="stopped", stopped_at=1, stopped_by="operator"))
        status(stopped, "STOPPED", stop=True)
        status(stopped, "FAILED", 2, True)
        status(json.dumps(running), "WAIT", stop=True)
        status("broken", None, stop=True)

    def completed_process(self, code=0, out="", err=""):
        return subprocess.CompletedProcess([], code, out, err)

    @mock.patch.object(subprocess, "run")
    def test_lines(self, run):
        r = self.runner()
        run.side_effect = [self.completed_process(1), self.completed_process()]
        with self.assertRaises(w.Failure):
            r.block(1, 1)
        self.assertEqual([c["exit"] for c in r.row["commands"]], [1])
        run.side_effect = [self.completed_process(), self.completed_process(0, '{"relay_id":"sample-id"}'), self.completed_process()]
        r.block(6, 3)
        lines = [call.args[0][-1] for call in run.call_args_list]
        self.assertEqual(sum(line.startswith("adt submit ") for line in lines), 1)
        self.assertTrue(lines[-1].endswith("--boot sample-id"))
        self.assertEqual(len(r.instructions.blocks[4, 3].splitlines()), 1)

    @mock.patch.object(subprocess, "run")
    def test_connect(self, run):
        refusal = "adt connect: this Claude Code gives no session id (CLAUDE_CODE_SESSION_ID); connect is not possible from it\n"
        for code, out, err in [(0, "", refusal), (1, "text", refusal), (1, "", refusal+"more"), (2, "", refusal)]:
            run.return_value = self.completed_process(code, out, err)
            with self.assertRaises(w.Failure):
                self.runner().connect("planner", 'adt connect --key "/key"')
        r = self.runner()
        run.side_effect = [self.completed_process(1, "", refusal), self.completed_process(0, '{"session_id":"test"}')]
        r.connect("planner", 'adt connect --key "/key"')
        self.assertEqual(r.row["commands"][-1]["argv"][1], "sign-in")
        self.assertEqual(r.row["commands"][-2]["exit"], 1)
        w.check_offline(r.row)
        r.row["commands"][-2]["passed"] = True
        with self.assertRaises(w.Failure):
            w.check_offline(r.row)

    def test_planner_checks_recorded_python(self):
        new = 'command -v "<PY>"\n"<PY>" --version'
        old = "command -v python3\npython3 --version"
        text = self.text.replace(old, new)
        self.assertTrue(w.Sheet(text).blocks[5, 2].startswith(new + "\ncommand -v adt\n"))
        with self.assertRaisesRegex(w.Failure, "Changed block"):
            w.Sheet(text.replace(new, old))

    def test_implementer_checks_recorded_python(self):
        r = self.runner()
        r.base_env = r.env.copy()
        r.run_dir = self.root
        path = self.root / "implementer.md"
        old = "command -v python3\n   python3 --version"
        new = 'command -v "/bin/python3"\n   "/bin/python3" --version'
        steps = r.instructions.draft(9).replace("<PY>", r.values["PY"]).replace(old, new)
        path.write_text(steps)
        results = ["/bin/python3", "Python 3.13.5", "/bin/adt"]
        with mock.patch.object(r, "command", side_effect=[mock.Mock(stdout=x) for x in results]) as command:
            with mock.patch.object(r, "resolution", side_effect=StopIteration) as resolution:
                with self.assertRaises(StopIteration):
                    r.exchange()
                resolution.assert_called_once_with(results)
                self.assertEqual(command.call_args_list, [mock.call(line) for line in
                                 ['command -v "/bin/python3"', '"/bin/python3" --version', "command -v adt"]])
            path.write_text(steps.replace(new, old))
            with self.assertRaisesRegex(w.Failure, "Unexpected implementer checks"):
                r.exchange()

    def test_resolution(self):
        r = self.runner()
        good = ["/bin/python3", "Python 3.13.5", "/bin/adt"]
        r.resolution(good)
        for i in range(3):
            bad = good.copy()
            bad[i] = "Python 3.10.0" if i == 1 else "/other"
            with self.assertRaises(w.Failure):
                r.resolution(bad)

    @mock.patch.object(subprocess, "run")
    def test_plugin_diff(self, run):
        r = self.runner()
        r.values.update(SRC="/src", KIT="/kit")
        for result in (self.completed_process(1), self.completed_process(0, "Only in source")):
            run.side_effect = [self.completed_process(), self.completed_process(), result]
            with self.assertRaises(w.Failure):
                r.block(3, 4)

    def test_retrieval(self):
        w.check_offline({"commands": [], "arrival": False})
        with self.assertRaises(w.Failure):
            w.check_offline({"commands": [], "arrival": True})
        w.check_r3("id2 was read by retrieval. This walk does not prove arrival.\nThis relay grants no work authority.\n", "id2")
        with self.assertRaises(w.Failure):
            w.check_r3("id2 arrived before I read it.", "id2")

    def test_stop(self):
        w.check_exits([0, 0, "missing"], False)
        w.check_exits([0, 0, 0], True)
        for stopped, code in [(False, 0), (True, "missing"), (True, 1)]:
            with self.assertRaises(w.Failure):
                w.check_exits([0, 0, code], stopped)
        with self.assertRaises(w.Failure):
            w.status_fields(dict(state="stopped", stopped_at=1, stopped_by=""), True)
