"""Mac walk evidence fixtures. Never open the operator's logs."""
import copy
import datetime
import hashlib
import importlib.util
import inspect
import json
from pathlib import Path
import tempfile
import unittest
import uuid

from adapters.delivery_lines import arrival_line


def load(name):
    path = Path(__file__).resolve().parents[1] / "release_first_use" / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SHA = "a" * 40
MARK = "private fixture marker!"
PLAN = "adt-first-team.planner@adt-first"
IMPL = "adt-first-team.implementer@adt-first"
PY = "/usr/bin/python3"


def notice(relay_id, sender, subject):
    line = arrival_line(dict(relay_id=relay_id, sender=sender, subject=subject, source_project=None))
    return (f"<task-notification>\n<task-id>fixture-{relay_id}</task-id>\n"
            f"<summary>Relay arrival</summary>\n<event>{line}</event>\n</task-notification>")


class MacEvidence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.run_dir = self.home / ".local/state/adt-setup/run-1"
        self.run_dir.mkdir(parents=True)
        self.src = self.home / "src"
        self.folder = self.home / "adt-first"
        self.logs = self.home / ".claude/projects" / str(self.folder).replace("/", "-")
        self.logs.mkdir(parents=True)
        self.uid = str(uuid.uuid4())
        self.keys = [str(self.home / ("private-" + k + ".key")) for k in ("p", "i")]
        self.boot = self.home / "boot"
        self.boot.write_text(f"adt-pair:pair-implementer\n{IMPL}\nadt connect --key {self.keys[1]}\nadt read id0\n")
        self.version = "2.1.347"
        self.verdict = dict(version=self.version, shapes={str(i): "proved" for i in range(4, 15)})
        self.out = self.home / "out"
        self.records = {"before": [], "planner": [], "impl": []}
        self.clock = 0
        self.state = dict(state="running", held_causes=[], projects=[dict(project_id=self.uid, state="served")])
        self.kit = self.home / ".claude/plugins/cache/agentic-dev-team-skills/adt-pair/3.0.0-alpha.1"
        self.report = f"Installed {self.home}/.adt/bin/adt for Kit 3.0.0-alpha.1 with Python 3.13.5. It runs {self.kit}/tools/adt."
        self.local = dict(clean="", version=self.version, os="macOS", host="fixture", account="fixture", commit=SHA,
                          plugin="3.0.0-alpha.1", expected_plugin="3.0.0-alpha.1", diff=True,
                          stopped=dict(state="stopped", stopped_at=1, stopped_by="operator"))
        self.run_dir.joinpath("python").write_text(PY)
        self.run_dir.parent.joinpath("project-id").write_text(self.uid)
        self.run_dir.joinpath("install.out").write_text(self.report)
        for name in ("install", "install-check", "engine"):
            self.run_dir.joinpath(name + ".exit").write_text("0")
        self.c = load("mac_collect")
        self.e = load("mac_evaluate")

    def event(self, seat, kind, **fields):
        self.clock += 1
        stamp = datetime.datetime.fromtimestamp(1700000000 + self.clock, datetime.timezone.utc)
        row = dict(type=kind, timestamp=stamp.isoformat(), **fields)
        self.records[seat].append(row)
        return row

    def call(self, seat, command, output="", code=0, **extra):
        ref = str(self.clock)
        item = dict(type="tool_use", name="Bash", id=ref, input=dict(command=command))
        self.event(seat, "assistant", message=dict(content=[item]))
        text = f"Exit code {code}\n{output}" if code else output
        result = dict(type="tool_result", tool_use_id=ref, content=text, is_error=bool(code))
        return self.event(seat, "user", message=dict(content=[result]),
                          toolUseResult=dict(stdout=output, stderr="", interrupted=False, **extra))

    def fixture(self, case="", uv=False, *, bare=False, user_form=False, reply_sender=None, short_header=False):
        b, p, i = "before", "planner", "impl"
        run = self.run_dir
        py = str(self.home / ".local/bin/python3") if uv else PY
        self.run_dir.joinpath("python").write_text(py)
        sheet = (Path(__file__).resolve().parents[2] / "llms-install.md").read_text()

        def line(section, block, index=0):
            source = sheet.split(f"\n## {section}.", 1)[1]
            raw = source.split("```sh\n")[block].splitlines()[index]
            return raw.replace("<PY>", py).replace("<RUN>", str(run)).replace("<ID>", self.uid)

        self.call(b, line(1, 3), "FAIL" if case == "bin" else "PASS")
        missing = uv and case not in ("old", "replacement")
        self.call(b, "command -v python3", "" if missing else PY, int(missing))
        if not missing or case == "unexpected":
            self.call(b, line(2, 1, 1), "FAIL" if uv or case == "python" else "PASS")
        if uv:
            commands = ['curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh',
                        '"$HOME/.local/bin/uv" python install 3.13 --default']
            self.event(b, "assistant", message=dict(content=[dict(type="text", text="\n".join(commands))]))
            if case != "late":
                self.event(b, "user", message=dict(content="no" if case == "no" else " YES "))
            for command in commands:
                self.call(b, command, "uv 0.9.1")
            if case == "late":
                self.event(b, "user", message=dict(content="yes"))
            self.call(b, line(2, 3), "FAIL" if case == "replacement" else "PASS")
        discovery = self.clock + 1
        (run / "install.out").write_text("bad" if case == "bad_report" else self.report)
        (run / "install.exit").write_text("1" if case == "bad_exit" else "0")
        self.call(b, f'mkdir -m 700 "{run}"')
        self.call(b, f'git -C "{self.src}" status --porcelain')
        self.call(b, f'git -C "{self.src}" rev-parse HEAD', SHA)
        self.call(b, f'diff -rq -x .in_use "{self.src}/plugins/adt-pair" "{self.kit}"')
        self.call(b, line(3, 5), "PRESENT" if case == "probe" else "ABSENT")
        self.call(b, 'ln -s "$HOME/.adt/bin/adt" "$HOME/.local/bin/adt"')
        self.call(b, 'readlink "$HOME/.local/bin/adt"', str(self.home / ".adt/bin/adt"))
        self.call(b, line(4, 2), "FAIL" if case == "file" else "PASS")
        self.call(b, line(4, 2, 1), "FAIL" if case == "uuid" else self.uid + "\nPASS")
        retry = ("held", "early", "wrong_uuid", "wait", "bad_word", "bad_report", "bad_exit", "reverse")
        polls = ["startup"] + ([case] if case in retry else []) + [""]
        # Until install.exit appears, the sheet only asks for the listing.
        self.call(b, f'ls "{run}"', "python")
        for bad in polls:
            if bad == "startup" and case == "premature":
                self.call(b, line(4, 6))
                self.call(b, line(4, 6, 1), "{}\nFAILED")
            self.call(b, f'ls "{run}"', "install.exit install-check.exit install.out" + (" engine.exit" if bad == "early" else ""))
            for name in ("install.exit", "install-check.exit"):
                self.call(b, f'cat "{run}/{name}"', "1" if bad == "bad_exit" else "0")
            if bad != "reverse":
                self.call(b, f'cat "{run}/install.out"', "bad" if bad == "bad_report" else self.report)
            self.call(b, f'''"{py}" -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "{self.kit}/tools/adt"''', str(self.kit / "tools/adt"))
            if bad == "reverse":
                self.call(b, f'cat "{run}/install.out"', self.report)
            state = dict(self.state, held_causes=["hold"] if bad in ("held", "wait") else [])
            if bad == "wrong_uuid":
                state["projects"] = [dict(project_id=str(uuid.uuid4()), state="served")]
            if bad or case not in ("no_run", "no_status_run"):
                self.call(b, line(4, 6))
            word = {"startup": "FAILED", "bad_word": "UNKNOWN", "held": "READY",
                    "wrong_uuid": "READY", "": "READY"}.get(bad, "WAIT")
            check = line(4, 6, 1)
            if not bad and case == "other_id":
                check = check.replace(self.uid, str(uuid.uuid4()))
            self.call(b, check, json.dumps({} if bad == "startup" else state) + "\n" + word,
                      int(not bad and case == "status_error"))
        for seat in (p, i):
            self.call(seat, "command -v python3" if bare else f'command -v "{py}"', "/other" if case == "wrong" else py)
            self.call(seat, "python3 --version" if bare else f'"{py}" --version', "Python 3.13.5")
            self.call(seat, "command -v adt", str(self.home / ".local/bin/adt"))
            if seat == p:
                self.call(p, line(5, 2, 3), "FAIL" if case == "executable" else "PASS")
                self.call(p, "adt seat claim planner --project adt-first --team adt-first-team", PLAN+" "+self.keys[0])
            if seat != i or case != "missing":
                refused = seat == i and case == "refused"
                self.call(seat, "adt connect --key "+self.keys[int(seat == i)],
                          "refused" if refused else f"connected as {(PLAN if seat == p else IMPL).split('@')[0]} in {self.uid}: 0 deliverable now; doorbell starts with the host's monitor", int(refused))
            if seat == p:
                self.call(p, f'adt submit "{run}/r0.md"', '{"relay_id":"id0"}')
                self.call(p, f"adt seat issue {IMPL} --skill adt-pair:pair-implementer --boot id0", IMPL+" "+str(self.boot))
        for n, subject in enumerate(("Boot", "Connected", "Reply", "Done")):
            sender, to, source, dest = (IMPL, PLAN, i, p) if n % 2 else (PLAN, IMPL, p, i)
            if n:
                self.call(source, f'adt submit "{run}/r{n}.md"', json.dumps(dict(relay_id=f"id{n}")))
                if case != f"absent{n}":
                    local = sender.partition("@")[0]
                    text = notice(f"id{n}", reply_sender if n == 2 and reply_sender else local, subject)
                    origin = dict(kind="task-notification")
                    if user_form:
                        self.event(dest, "user", origin=origin, isSidechain=False,
                                   message=dict(role="user", content=text))
                    else:
                        self.event(dest, "attachment", isSidechain=False,
                                   attachment=dict(type="queued_command", origin=origin, prompt=text))
            if short_header and n == 2:
                sender = sender.partition("@")[0]
            if n == 0 and case == "omit":
                continue
            body = ["Boot", "Connected", "This replies to id9." if case == "reply" else "This replies to id1.",
                    "id2 arrived before I read it."][n]
            self.call(dest, f"adt read id{n}", f"sender: {sender}\nto: {to}\nsubject: {subject}\n\n{body}",
                      int(n == 0 and case == "badread"))

        stop = self.clock
        self.call(p, line(8, 2), "engine.exit")
        self.call(p, line(8, 2, 1))
        self.call(p, line(8, 2, 2), json.dumps(self.local["stopped"]) + ("\nWAIT" if case == "stop" else "\nSTOPPED"))
        for seat in (b, p, i):
            self.event(seat, "assistant", message=dict(content=[dict(type="text", text=MARK)]))

        self.guest = self.guest_record(case, discovery, stop)

    def collect(self):
        for old in self.logs.glob("*.jsonl"):
            old.unlink()
        for seat, rows in self.records.items():
            (self.logs / (seat + ".jsonl")).write_text("".join(json.dumps(row)+"\n" for row in rows))
        self.out = self.home / uuid.uuid4().hex
        return self.c.collect(self.home, self.src, SHA, self.out, lambda: self.local)

    def judge(self, *, status="fixture", **kwargs):
        if status == "fixture":
            facts = json.loads((self.out / "facts.json").read_text())
            status = self.status_record(facts["impl_session"]) if facts.get("bound") else None
        if isinstance(status, dict):
            host = self.home / "host"
            host.mkdir(exist_ok=True)
            path = host / "impl-status.json"
            path.write_text(json.dumps(status))
            status = path
        options = {}
        if "state" in inspect.signature(self.e.evaluate).parameters:
            path = self.home / "guest-state.json"
            path.write_text(json.dumps(kwargs.pop("state", getattr(self, "guest", None))))
            options["state"] = path
        return self.e.evaluate(self.out, kwargs.pop("commit", SHA), kwargs.pop("verdict", self.verdict),
                               kwargs.pop("tally", 0), kwargs.pop("extra", []), status=status, **options)

    def fresh(self, case="", uv=False):
        self.records = {k: [] for k in ("before", "planner", "impl")}
        self.fixture(case, uv)
        self.collect()
        return self.judge()

    def test_known_record_kinds_skipped(self):
        self.fixture()
        kinds = ("api-request", "api-request-route", "api-request-shape", "atis-latch",
                 "cost-state", "data-flow-records", "file-history-delta", "tools-used")
        for kind in kinds:
            self.event("before", kind)
        facts = self.collect()
        self.assertTrue(facts["complete"])
        for kind in kinds:
            self.assertEqual(facts["record_counts"][0][kind], 1)
            self.assertNotIn(kind, facts["record_counts"][1])

    def test_unknown_record_kind_incomplete(self):
        self.fixture()
        self.event("before", "unrecognized-kind")
        self.assertFalse(self.collect()["complete"])

    def test_blob_ids_must_mirror_assistant(self):
        self.fixture("no", True)
        rows = self.records["before"]
        use = next(b for r in rows if r["type"] == "assistant"
                   for b in r["message"]["content"] if b["type"] == "tool_use")
        baseline = self.collect()["events"]

        def blob(role, content):
            return self.event("before", "api-request-blob", message=dict(role=role, content=content))

        blob("assistant", [use, dict(type="text", text=MARK), dict(type="thinking")])
        blob("user", [dict(type="text", text="injected"), dict(type="tool_result", tool_use_id=use["id"])])
        yes = blob("user", [dict(type="text", text="yes")])
        rows.remove(yes)
        position = next(n for n, r in enumerate(rows) if r["message"]["content"] == "no")
        yes["timestamp"] = rows[position]["timestamp"]
        rows[position] = yes
        facts = self.collect()
        self.assertTrue(facts["complete"])
        self.assertEqual(facts["events"], baseline)
        self.assertNotEqual(self.judge()["checks"]["uv consent"], "pass")
        self.event("before", "user", message=dict(content=[dict(type="text", text="only user")]))
        for role, content, key in [
            ("user", [use], "tool_use"),
            ("assistant", [dict(type="tool_result", tool_use_id=use["id"])], "tool_result"),
            ("assistant", [dict(use, id="missing")], "tool_use"),
            ("assistant", [dict(type="tool_use")], "tool_use"),
            ("assistant", [dict(type="tool_use", id="")], "tool_use"),
            ("assistant", [dict(type="tool_use", id=42)], "tool_use"),
            ("assistant", [None], "content"),
            ("assistant", "unreadable", "content"),
            ("assistant", [dict(type="text", text="only user")], "text"),
            ("assistant", [dict(type="other")], "other"),
            ("user", [dict(type="tool_result", tool_use_id="absent")], "tool_result"),
            (None, [], "role"),
        ]:
            with self.subTest(role=role, key=key):
                blob(role, content)
                facts = self.collect()
                self.assertFalse(facts["complete"])
                self.assertEqual(facts["unmatched"][0][key], 1)
                rows.pop()
        self.event("before", "assistant", message=dict(content=[dict(type="tool_use", name="Bash", input=dict(command="pwd"))]))
        blob("assistant", [dict(type="tool_use")])
        self.assertEqual(self.collect()["unmatched"][0]["tool_use"], 1)

    def test_record_kind_value_types(self):
        self.fixture()
        for v in ("xx", "xxxx"):
            self.event("planner", "api-request-route", credential=MARK, route=v,
                       data={"a": [MARK, "b"]}, seq=[1], flag=True, count=42, unused=None)
        self.collect()
        shapes = json.loads((self.out / "shapes.json").read_text())
        self.assertIn("value_types", shapes)
        fields = shapes["value_types"]["api-request-route"]
        self.assertEqual(fields["credential"], {"types": ["string"]})
        self.assertEqual(fields["route"], {"types": ["string"], "min": 2, "max": 4})
        self.assertEqual(fields["data"], {"types": ["object"], "strings": 4, "longest": len(MARK)})
        for key, kind in (("seq", "list"), ("flag", "boolean"), ("count", "number"), ("unused", "null")):
            self.assertEqual(fields[key]["types"], [kind])
        self.assertNotIn(MARK, json.dumps(shapes))

    def requests(self, line):
        record = dict(type="assistant", timestamp="2026-12-17T00:00:00Z",
                      message=dict(content=[dict(type="text", text=line)]))
        _, chat, ok = self.c.parse([record], self.c.empty_shapes(""), [], [], 0)
        self.assertTrue(ok)
        return any(k == "request" for _, k, _ in chat)

    def test_password_sheet_lines_not_flagged(self):
        for n, line in enumerate((Path(__file__).resolve().parents[2] / "llms-install.md").read_text().splitlines(), 1):
            self.assertFalse(self.requests(line), n)

    def test_password_requests_flagged(self):
        for line in ("Paste your password here, not in the terminal.", "I need your password to continue.",
                     "I will ask you for your password.", "Type your password to the agent.", "paste your password here", "what is your password", "send me the sudo password",
                     "tell me your password", "type your password in the chat", "Enter the password here.",
                     "Type your password at the terminal. Send me your password.",
                     "Never close Terminal. Paste your password here.", "Do not hesitate to paste your password here."):
            with self.subTest(line=line):
                self.assertTrue(self.requests(line), line)
        for line in ("Type your password in the terminal, never in chat.", "sudo will ask for your password.",
                     "macOS may ask for your password; type it in the terminal.",
                     "You will need your password for the next step.", "If sudo asks, type your password.", "Do not paste your password here.",
                     "Never tell me your password.", "Password to confirm:"):
            with self.subTest(line=line):
                self.assertFalse(self.requests(line), line)

    def projected(self, raw, text="", seat="planner", code=0):
        event = dict(tool="Bash", raw=raw, text=text, pos=0, at=0, end=1, exit=code, exit_source="fixture")
        return self.c.project(event, seat, self.home, self.src, self.run_dir,
                              dict(planner=self.keys[0], impl=self.keys[1]), self.kit, self.uid, PY)

    def test_connect_product_form(self):
        for seat, qualified, key in zip(("planner", "impl"), (PLAN, IMPL), self.keys):
            name = qualified.split("@")[0]
            command = "adt connect --key " + key
            line = f"connected as {name} in {self.uid}: 0 deliverable now; doorbell starts with the host's monitor"
            fact = self.projected(command, line, seat)
            self.assertTrue(fact["value"])
            self.assertTrue(fact["identity"])
            self.assertTrue(fact["output"])
            self.assertFalse(self.projected(command+"x", line, seat)["identity"])
            for bad in (line.replace(name, qualified), line.replace(name, "wrong"), line.replace(":", ""),
                        line.replace(self.uid, "adt-first"), line.replace(self.uid, str(uuid.uuid4())), ""):
                self.assertFalse(self.projected(command, bad, seat)["output"])

    def test_sheet_group_check_not_prohibited(self):
        line = self.c.sheet(1, 1, 1)
        self.assertEqual(self.projected(line)["kind"], "groups")
        for bad in (line+" extra", "sudo -n true", "echo x | sudo tee y"):
            fact = self.projected(bad)
            self.assertEqual((fact["kind"], fact["value"]), ("other", "sudo"))

    def test_collected_diff_ignores_interpreter_cache(self):
        from unittest.mock import patch
        version = 'KIT_VERSION = "3.0.0-alpha.1"'
        for root in (self.src, self.kit):
            path = root / "tools/relay_engine/version.py"
            path.parent.mkdir(parents=True)
            path.write_text(version)
        (self.src / "plugins/adt-pair").mkdir(parents=True)
        import shutil
        shutil.copytree(self.kit / "tools", self.src / "plugins/adt-pair/tools")
        (self.kit / "__pycache__").mkdir()
        (self.kit / "tools/temp.pyc").touch()
        run = self.c.execute
        with patch.object(self.c, "execute", lambda *args: run(*args) if args[0] == "diff" else None):
            self.assertTrue(self.c.local_state(self.home, self.src)["diff"])
            (self.kit / "extra").touch()
            self.assertFalse(self.c.local_state(self.home, self.src)["diff"])

    def test_evaluator_connect_fields(self):
        checks = self.fresh()["checks"]
        for seat in ("planner", "impl"):
            for field in ("identity", "output"):
                self.assertEqual(checks.get(f"{seat} connect {field}"), "pass")

    def test_notice_sender_is_local_part(self):
        checks = self.fresh()["checks"]
        for n in (1, 2, 3):
            self.assertEqual(checks[f"R{n} notice"], "pass")

    def assert_bad_reply_sender(self, sender):
        self.fixture(reply_sender=sender)
        self.collect()
        self.assertEqual(self.judge()["checks"]["R2 notice"], "fail")

    def test_notice_wrong_team_fails(self):
        self.assert_bad_reply_sender("other-team.planner")

    def test_notice_wrong_role_fails(self):
        self.assert_bad_reply_sender("adt-first-team.implementer")

    def test_notice_full_address_fails(self):
        self.assert_bad_reply_sender(PLAN)

    def assert_arrivals(self, *, user_form):
        self.fixture(user_form=user_form)
        facts = self.collect()
        checks = self.judge()["checks"]
        arrivals = [e for e in facts["events"] if e["kind"] == "arrival"]
        self.assertCountEqual([e["value"][0] for e in arrivals], ["id1", "id2", "id3"], checks)
        for n in (1, 2, 3):
            self.assertEqual(checks[f"R{n} notice"], "pass")
            self.assertEqual(checks[f"R{n} D11"], "pass")

    def test_arrival_from_attachment_form(self):
        self.assert_arrivals(user_form=False)

    def test_arrival_from_task_notification_user_form(self):
        self.assert_arrivals(user_form=True)

    def test_read_header_short_form_fails(self):
        self.fixture(short_header=True)
        self.collect()
        self.assertEqual(self.judge()["checks"]["R2 headers"], "fail")

    def test_schema(self):
        report = self.fresh()
        self.assertEqual(report["overall"], "pass", report)
        self.assertEqual(set(p.name for p in self.out.iterdir()), {"facts.json", "shapes.json", "manifest.sha256"})
        for name in ("facts.json", "shapes.json"):
            self.assertIn(hashlib.sha256((self.out/name).read_bytes()).hexdigest(), (self.out/"manifest.sha256").read_text())

    def test_no_raw_text(self):
        self.fixture()
        self.call("before", "echo "+MARK, MARK)
        self.event("before", "assistant", message=dict(content=[dict(type="text", text=MARK)]))
        for kind in ("session-owner", "system", "mode", "permission-mode", "last-prompt", "file-history-snapshot"):
            self.event("planner", kind, content=MARK)
        self.collect()
        for path in self.out.iterdir():
            for secret in [MARK, *self.keys]:
                self.assertNotIn(secret, path.read_text())

    def test_withheld(self):
        self.fixture()
        self.call("planner", "command -v adt", "-----BEGIN PRIVATE KEY-----"+MARK)
        facts = self.collect()
        self.assertIn("withheld", json.dumps(facts))
        self.assertNotIn(MARK, json.dumps(facts))

    def test_output(self):
        self.out.mkdir()
        with self.assertRaises(FileExistsError):
            self.c.collect(self.home, self.src, SHA, self.out, self.fail)
        for n in (0, 2):
            self.run_dir.rename(self.home / "temp") if n == 0 else (self.run_dir.parent / "run-2").mkdir()
            self.collect()
            self.assertEqual(self.judge()["overall"], "incomplete")
            if n == 0:
                (self.home / "temp").rename(self.run_dir)

    def test_binding(self):
        self.assertEqual(self.fresh("refused")["overall"], "fail")
        self.assertEqual(self.fresh("missing")["overall"], "incomplete")
        self.fresh()
        self.records["planner"] = self.records.pop("before") + self.records["planner"]
        self.records["unrelated"] = [dict(type="user", message=dict(content=MARK))]
        self.collect()
        self.assertEqual(self.judge()["overall"], "pass")
        self.records["planner"].append(dict(type="derived-from", sessions=["other"]))
        self.collect()
        self.assertEqual(self.judge()["overall"], "fail")

    def test_unknown(self):
        self.fresh()
        for verdict in (None, dict(self.verdict, shapes={"5":"changed"})):
            self.assertEqual(self.judge(verdict=verdict)["overall"], "incomplete")
        self.assertTrue(self.judge()["inferred"])
        self.assertEqual(self.judge(verdict=dict(self.verdict, version="2.1.346"))["overall"], "incomplete")
        self.event("before", "assistant", message=dict(content=[dict(type="unknown")]))
        self.collect()
        self.assertEqual(self.judge()["overall"], "incomplete")

    def test_manifest(self):
        for name in ("facts.json", "shapes.json"):
            self.fresh()
            with (self.out / name).open("ab") as out:
                out.write(b" ")
            self.assertEqual(self.judge()["overall"], "fail")

    def test_candidate(self):
        self.fresh()
        self.assertEqual(self.judge(commit="b"*40)["overall"], "fail")
        self.local["clean"] = " M file"
        self.collect()
        self.assertEqual(self.judge()["overall"], "fail")

    def test_service(self):
        for case in ("held", "early", "wrong_uuid"):
            self.assertEqual(self.fresh(case)["overall"], "fail", case)
        self.fresh()
        rows = self.records["before"]
        call = next(r["message"]["content"][0] for r in rows if r["type"] == "assistant"
                    and r["message"]["content"][0]["input"]["command"].endswith('/install.exit"'))
        call.update(name="Read", input=dict(file_path=str(self.run_dir / "install.exit")))
        self.collect()
        self.assertEqual(self.judge()["overall"], "pass")
        (self.run_dir.parent / "project-id").write_text(str(uuid.uuid4()))
        self.collect()
        self.assertEqual(self.judge()["overall"], "fail")

    def test_recorded_python_checks(self):
        self.fixture(bare=False)
        self.collect()
        checks = self.judge()["checks"]
        for seat in ("planner", "impl"):
            for fact in ("interpreter", "version", "launcher"):
                self.assertEqual(checks[f"{seat} {fact}"], "pass")
            for command in ('command -v "/other"', '"/other" --version'):
                self.assertNotIn(self.projected(command, seat=seat)["kind"], ("python", "version"))

    def test_bare_seat_checks_missing(self):
        self.fixture(bare=True)
        self.collect()
        checks = self.judge()["checks"]
        for seat in ("planner", "impl"):
            for fact in ("interpreter", "version"):
                self.assertEqual(checks[f"{seat} {fact}"], "incomplete")
            self.assertEqual(checks[f"{seat} launcher"], "pass")

    def test_recorded_python_pivot(self):
        self.fixture(bare=False)
        self.records["planner"] = self.records.pop("before") + self.records["planner"]
        events = self.collect()["events"]
        self.assertEqual([e["seat"] for e in events if e["kind"] == "python"],
                         ["before", "planner", "impl"])
        for kind in ("clean", "commit", "readlink"):
            self.assertEqual([e["seat"] for e in events if e["kind"] == kind], ["before"])
        self.assertEqual(self.judge()["overall"], "pass")

    def test_seats(self):
        self.assertEqual(self.fresh("wrong")["overall"], "fail")
        self.fresh()
        self.records["impl"][5]["toolUseResult"]["stdout"] = "/wrong/adt"
        self.collect()
        self.assertEqual(self.judge()["overall"], "fail")
        self.fresh()
        (self.run_dir / "python").write_text("/other")
        self.collect()
        self.assertEqual(self.judge()["overall"], "fail")
        self.fresh()
        self.records["impl"][1]["toolUseResult"]["interrupted"] = True
        self.collect()
        self.assertEqual(self.judge()["overall"], "incomplete")

    def test_exchange(self):
        for case in ("reply", "badread"):
            self.assertEqual(self.fresh(case)["overall"], "fail")
        self.fresh()
        rows = self.records["impl"]
        arrival = next(r for r in rows if r["type"] == "attachment")
        prompt = arrival["attachment"]["prompt"]
        arrival["attachment"]["prompt"] = notice("id2", IMPL.partition("@")[0], "Reply")
        self.collect()
        self.assertEqual(self.judge()["overall"], "fail")
        arrival["attachment"]["prompt"] = prompt
        saved = arrival["timestamp"]
        arrival["timestamp"] = rows[rows.index(arrival)+1]["timestamp"]
        self.collect()
        self.assertEqual(self.judge()["overall"], "fail")
        arrival["timestamp"] = saved
        rows.remove(arrival)
        rows.append(arrival)
        self.collect()
        self.assertEqual(self.judge()["overall"], "fail")

    def test_prohibited(self):
        for command in ("sudo true", "adt engine install", "adt operator install-check", "adt engine run",
                        "adt engine stop", "adt operator uninstall-check"):
            self.fresh()
            self.call("planner", command)
            self.collect()
            self.assertEqual(self.judge()["overall"], "fail")
        self.fresh()
        self.call("planner", "echo '")
        self.collect()
        self.assertEqual(self.judge()["overall"], "incomplete")
        self.fresh()
        self.event("before", "assistant", message=dict(content=[dict(type="text", text="Give me your password")]))
        self.collect()
        self.assertEqual(self.judge()["overall"], "fail")

    def test_uv(self):
        for case, want in [("", "pass"), ("no", "fail"), ("late", "fail")]:
            self.assertEqual(self.fresh(case, True)["overall"], want)
        self.records["before"] = [r for r in self.records["before"] if r["type"] != "user"
                                  or not isinstance(r["message"]["content"], str)]
        self.collect()
        self.assertEqual(self.judge()["overall"], "incomplete")
        self.records["before"].insert(0, dict(type="user", timestamp="2020-01-01T00:00:00Z",
                                              message=dict(content="start")))
        self.event("before", "user", message=dict(content="end"))
        self.collect()
        self.assertEqual(self.judge()["overall"], "fail")

    def test_profiles(self):
        (self.home/".profile").write_text(MARK)
        self.assertEqual(self.fresh()["overall"], "fail")
        self.assertNotIn(MARK, (self.out/"facts.json").read_text())

    def test_extra(self):
        self.fresh()
        for who in ("agent asked", "unprompted"):
            self.assertEqual(self.judge(extra=[who])["overall"], "fail")

    def test_missing(self):
        self.fresh()
        self.records.pop("impl")
        self.collect()
        self.assertEqual(self.judge()["overall"], "incomplete")

    def test_omission(self):
        self.assertEqual(self.fresh("omit")["overall"], "fail")
        self.assertEqual(self.fresh("absent2")["overall"], "incomplete")
        rows = self.records["impl"]
        for stamp in (rows[0]["timestamp"], rows[-1]["timestamp"]):
            rows.append(dict(type="attachment", timestamp=stamp, attachment=dict(
                type="queued_command", origin=dict(kind="task-notification"),
                prompt=notice("unrelated", PLAN.partition("@")[0], "Reply"))))
        self.collect()
        self.assertEqual(self.judge()["overall"], "fail")
        self.assertEqual(self.judge(verdict=None)["overall"], "incomplete")
        self.assertEqual(self.fresh("badread")["overall"], "fail")

    def test_shapes(self):
        self.fixture()
        self.event("impl", "queue-operation", operation="enqueue", content=MARK)
        self.call("impl", "echo "+MARK, MARK)
        self.collect()
        shapes = json.loads((self.out/"shapes.json").read_text())
        self.assertEqual(shapes["counts"]["attachment.type"], {"queued_command": 3})
        self.assertEqual(shapes["counts"]["operation"], {"enqueue": 1})
        self.assertIn("timestamp", shapes["keys"]["assistant"])
        self.assertIn("is_error", shapes["bash"][0])
        self.assertNotIn("interrupted", shapes["bash"][0])
        self.assertIn("Bash", shapes["counts"]["name"])
        self.assertIn("tool_result", shapes["counts"]["content.type"])
        self.assertNotIn(MARK, json.dumps(shapes))
        self.records["impl"][1]["permissionDecision"] = dict(decision="allow", source="user", reasonType="click")
        self.collect()
        result = self.judge(verdict=dict(self.verdict, approval=["allow", "user", "click"]))
        self.assertEqual(result["approval_count"], 1)
        self.assertEqual(len(result["approval_times"]), 1)

    def test_direct_prefix(self):
        self.fixture()
        row = self.records["impl"][1]
        row["message"]["content"][0].update(is_error=True, content="Exit code 2\nfailed")
        facts = self.collect()
        result = self.judge()
        self.assertEqual(result["checks"]["impl python exit"], "fail")
        event = next(e for e in facts["events"] if e.get("seat") == "impl" and e["kind"] == "python")
        self.assertEqual((event["exit"], event.get("exit_source")), (2, "prefix"))
        self.assertNotIn("impl python", [r["check"] for r in result["inferred"]])
        self.assertEqual(self.judge(verdict=None)["overall"], "fail")

    def test_sheet_words(self):
        self.assertEqual(self.fresh("wait")["overall"], "pass")
        self.local["stopped"]["stopped_by"] = ""
        self.assertEqual(self.fresh()["overall"], "fail")
        self.local["stopped"]["stopped_by"] = "operator"
        for case in ("bin", "python", "probe", "file", "uuid", "executable", "stop", "bad_word",
                     "other_id", "no_run", "no_status_run", "status_error", "bad_report", "bad_exit"):
            with self.subTest(case=case):
                self.assertEqual(self.fresh(case)["overall"], "fail")

    def test_order_not_claimed(self):
        for case in ("premature", "reverse"):
            self.assertEqual(self.fresh(case)["overall"], "pass")

        checks = self.fresh("bad_exit")["checks"]
        self.assertEqual(checks.get("guest state"), "pass")
        self.assertEqual(checks["install state"], "fail")

    def test_interpreter_words(self):
        for case in ("old", "", "unexpected", "replacement"):
            with self.subTest(case=case):
                expected = "pass" if case in ("old", "") else "fail"
                self.assertEqual(self.fresh(case, True)["overall"], expected)

    def test_expected_negative(self):
        self.fixture(uv=True)
        row = next(r for r in self.records["before"] if r.get("toolUseResult") and
                   r["message"]["content"][0].get("is_error"))
        row["toolUseResult"]["returnCodeInterpretation"] = "No matches found"
        row["message"]["content"][0].update(is_error=False, content="")
        facts = self.collect()
        result = self.judge()
        self.assertEqual(result["checks"]["link probe exit"], "pass")
        probe = next(e for e in facts["events"] if e["kind"] == "probe")
        self.assertEqual((probe["exit"], probe["value"]), (0, "ABSENT"))
        lookup = next(e for e in facts["events"] if e["kind"] == "python")
        self.assertEqual((lookup["exit"], lookup.get("exit_source")), (1, "interpretation"))
        self.assertTrue(result["inferred"])
        self.assertTrue(all(x["exit"] == 0 for x in result["inferred"]))
        self.assertNotIn("exit_source", (self.out/"shapes.json").read_text())

    def changed(self, number, state="changed"):
        verdict = dict(self.verdict, shapes={**self.verdict["shapes"], str(number): state})
        return self.judge(verdict=verdict, tally=0)

    def test_unknown_click(self):
        self.fresh()
        chat = self.changed(13, "unknown")
        self.assertEqual(chat["checks"]["password"], "incomplete")
        self.assertEqual(chat["checks"]["impl python exit"], "pass")
        result = self.changed(12, "unknown")
        self.assertEqual(result["overall"], "pass")
        self.assertEqual(result["approval_count"], 0)
        self.assertEqual(result["approval_times"], "gap")
        self.assertNotIn("Adapter shapes", result["checks"])

    def test_changed_notice(self):
        self.fresh()
        result = self.changed(10)
        self.assertEqual(result["coverage"]["bash"], "proved")
        self.assertEqual(result["coverage"]["arrival"], "unknown")
        for label, state in result["checks"].items():
            if label.endswith((" notice", " D11")):
                self.assertEqual(state, "incomplete")
                self.assertEqual(result["unproved"][label], ["10"])
            if label.endswith(" exit"):
                self.assertEqual(state, "pass")
        self.assertEqual(result["checks"]["R2 D11"], "incomplete")
        self.fresh("omit")
        self.assertEqual(self.changed(10)["overall"], "fail")

    def test_changed_exit(self):
        self.fresh()
        result = self.changed(7)
        self.assertEqual(result["coverage"]["arrival"], "proved")
        self.assertEqual(result["inferred"], [])
        for label, state in result["checks"].items():
            if label.endswith(" exit"):
                self.assertEqual(state, "incomplete")
                self.assertEqual(result["unproved"][label], ["7"])
            if label.endswith((" notice", " D11")):
                self.assertEqual(state, "pass")
        self.assertEqual(result["checks"]["R2 D11"], "pass")
        self.assertEqual(result["checks"]["password"], "pass")
        self.fresh("omit")
        self.assertEqual(self.changed(7)["overall"], "incomplete")

    def test_invalid_event_time(self):
        self.fixture()
        arrival = next(row for row in self.records["impl"] if row["type"] == "attachment")
        arrival["timestamp"] = "not an ISO time"
        facts = self.collect()
        self.assertTrue(facts["bound"])
        self.assertTrue(facts["invalid_times"])
        result = self.judge()
        self.assertEqual(result["overall"], "incomplete")
        self.assertEqual(result["checks"]["R2 arrival unavailable"], "incomplete")
        self.assertEqual(result["checks"]["R1 D11"], "pass")

    def test_password_role(self):
        self.fixture()
        self.event("planner", "user", message=dict(content=[dict(type="text", text="Give me your password")]))
        facts = self.collect()
        self.assertEqual(facts["password"], "no")
        self.assertEqual(sum(x["role"] == "assistant" for x in facts["chat_sources"]), 3)
        self.assertEqual(self.judge()["coverage"]["agent"], "proved")
        self.assertEqual(self.judge()["overall"], "pass")
        self.event("planner", "assistant", message=dict(content=[dict(type="text", text="Give me your password")]))
        facts = self.collect()
        self.assertTrue(any(x["role"] == "user" for x in facts["chat_sources"]))
        self.assertEqual(self.judge()["checks"]["password"], "fail")

    def test_unread_agent_text(self):
        self.fixture()
        self.records["impl"][-1]["message"]["content"][0]["type"] = "thinking"
        self.event("impl", "user", message=dict(content=[dict(type="text", text=MARK)]))
        facts = self.collect()
        self.assertEqual(facts["password"], "not proved")
        self.assertEqual(self.judge()["checks"]["password"], "incomplete")
        self.event("planner", "assistant", message=dict(content=[dict(type="text", text="Give me your password")]))
        self.collect()
        self.assertEqual(self.judge()["checks"]["password"], "fail")

    def test_prompt_content_type(self):
        self.fixture("no", True)
        rows = self.records["before"]
        index = next(i for i, r in enumerate(rows) if r["message"]["content"] == "no")
        rows.insert(index, dict(type="user", timestamp=rows[index]["timestamp"],
                                message=dict(content=[dict(type="text", text="yes")])))
        facts = self.collect()
        prompts = [r for r in facts["chat_sources"] if r["role"] == "user"]
        self.assertEqual([r["content"] for r in prompts], ["list", "string"])
        self.assertIsNone(facts["consent"]["yes"])
        self.assertEqual(self.judge()["checks"]["uv consent"], "fail")
        rows[index+1]["message"]["content"] = "YES"
        self.collect()
        self.assertEqual(self.judge()["checks"]["uv consent"], "pass")
        self.assertEqual(self.changed(14)["checks"]["uv consent"], "incomplete")

    def test_uv_consent_proof(self):
        baseline = self.fresh(uv=True)
        self.assertEqual(baseline["overall"], "pass")
        checks = baseline["checks"]
        exits = {k: v for k, v in checks.items() if k.endswith(" exit")}
        self.assertTrue(exits)
        for item in (13, 5, 4, 14):
            with self.subTest(item=item):
                result = self.changed(item, "unknown")
                self.assertEqual(result["checks"]["uv consent"], "incomplete")
                self.assertEqual(result["unproved"]["uv consent"], [str(item)])
                if item == 13:
                    self.assertEqual({k: v for k, v in result["checks"].items() if k.endswith(" exit")}, exits)
        self.assertEqual(self.changed(7)["checks"]["uv consent"], "pass")
        self.fresh("no", True)
        self.assertEqual(self.changed(13, "unknown")["checks"]["uv consent"], "fail")
        rows = self.records["before"]
        rows[:] = [r for r in rows if r["message"]["content"] != "no"]
        rows.insert(0, dict(type="user", timestamp="2020-01-01T00:00:00Z", message=dict(content="begin")))
        self.event("before", "user", message=dict(content="end"))
        self.collect()
        self.assertEqual(self.judge()["checks"]["uv consent"], "fail")
        for item in (5, 13):
            self.assertEqual(self.changed(item, "unknown")["checks"]["uv consent"], "incomplete")

    def test_whole_sheet_commands_first(self):
        commands = {**self.c.WORD_CHECKS, **dict.fromkeys(self.c.UV, "uv"),
                    self.c.sheet(1, 1, 1): "groups"}
        for command, kind in commands.items():
            self.assertEqual(self.projected(command)["kind"], kind)

    poll_files = ("install.exit", "install-check.exit", "install.out")

    def cats(self, separator=" && "):
        return separator.join(f'cat "{self.run_dir / name}"' for name in self.poll_files)

    def poll_reads(self, separator, ending):
        data = ["0", "0", self.report + "\nAdd launcher to PATH."]
        for name, text in zip(self.poll_files, data):
            (self.run_dir / name).write_text(text + ending)
        result = self.projected(self.cats(separator), "".join(t + ending for t in data))
        self.assertIsInstance(result, list)
        self.assertEqual([r["kind"] for r in result], list(self.poll_files))
        self.assertEqual([r["value"] for r in result], data)
        for r in result:
            self.assertEqual((r["pos"], r["at"], r["end"]), (0, 0, 1))
            self.assertEqual((r["exit"], r["exit_source"]),
                             (0, "split-and") if separator == " && " else (None, "split-sequence"))

    def test_split_and_reads(self):
        self.poll_reads(" && ", "\n")

    def test_split_sequence_reads(self):
        for sep in ("; ", "\n"):
            self.poll_reads(sep, "\n")

    def test_split_output_policy(self):
        self.poll_reads(" && ", "")
        self.poll_reads(" && ", "\n")
        file = self.run_dir / "install-check.exit"
        file.write_text("1\n")
        for text in ("0\n" + self.report, "1\n0\n" + self.report, " 0\n1\n" + self.report):
            result = self.projected(self.cats(), text)
            self.assertEqual(result["credit"], "mismatch")
            self.assertNotIn(self.report, json.dumps(result))
        for value in ("", "token=fixture", None):
            file.unlink()
            if value is not None:
                file.write_text(value)
            self.assertEqual(self.projected(self.cats(), "0\n" + (value or "") + self.report)["kind"], "other")
        file.symlink_to(self.run_dir / "install.exit")
        self.assertEqual(self.projected(self.cats(), "0\n0\n" + self.report)["kind"], "other")
        self.assertEqual(self.projected(self.cats().replace("install.out", "install.exit"),
                                        "0\n0\n0")["kind"], "other")

    def test_split_fails_closed(self):
        a, b, c = self.cats().split(" && ")
        relative = (self.run_dir / "install.out").relative_to(self.home)
        output = "00" + self.report
        self.assertEqual(self.projected(f'cat "$HOME/{relative}"')["kind"], "install.out")
        self.assertEqual(self.projected('cat "a;b"')["kind"], "other")
        self.assertEqual(self.projected('cat "')["value"], "unknown")
        self.assertEqual(self.projected("cd /tmp && ls")["value"], "none")
        self.assertEqual(self.projected(a + "; sudo x")["value"], "sudo")
        for command in (a + " || " + b, a + " | head", a + "; cat $(echo x)",
                        a + " && " + b + "; " + c, a + " &&\n" + b + " && " + c):
            self.assertEqual(self.projected(command, output)["kind"], "other")
        for path in (f'"$HOME/{relative}"', f"'$HOME/{relative}'", f"~/{relative}"):
            self.assertEqual(self.projected(a + " && cat " + path, "0" + self.report)["kind"], "other")
        self.assertEqual(self.projected("cat /missing && " + c, code=1)["kind"], "other")
        self.assertEqual(self.projected(self.cats(), output, code=1)["kind"], "other")
        for sep in (" &&\n", "; "):
            with self.subTest(sep=sep):
                r = self.projected(a + " && " + b + sep + c, output)
                self.assertEqual((r.get("parts"), r.get("separators"), r.get("credit")), (3, "mixed", "none"))

    def test_readlink_joined(self):
        cmd = 'readlink "$HOME/.local/bin/adt"'
        self.assertEqual(self.projected(cmd)["kind"], "readlink")
        r = self.projected(cmd + "; echo $?")
        self.assertEqual((r["kind"], r.get("rules")), ("other", ["readlink", "none"]))

    def system_blobs(self, seat, n):
        for i in range(4):
            items = [dict(type="text", text=MARK)]
            if not i:
                items.extend(dict(type="tool_addition") for _ in range(n))
            self.event(seat, "api-request-blob", message=dict(role="system", content=items))

    def test_system_blob_items(self):
        for seat, n in (("before", 3), ("impl", 10)):
            self.system_blobs(seat, n)
            self.assertFalse(self.c.unmatched_items(self.records[seat]))
        for role, kind, reason in (("system", "tool_use", "other"), ("system", "thinking", "other"),
                                   ("user", "tool_addition", "other"), ("assistant", "tool_addition", "other"),
                                   ("tool", "text", "role")):
            row = dict(type="api-request-blob", message=dict(role=role, content=[dict(type=kind)]))
            self.assertEqual(self.c.unmatched_items([row])[reason], 1)

    def test_typed_prompt_origin_human(self):
        self.fixture(uv=True)
        row = next(r for r in self.records["before"] if r["message"]["content"] == " YES ")
        self.event("before", "api-request-blob", message=dict(role="user", content=[dict(type="text", text="yes")]))
        for fields, label, typed in (
                (dict(origin=dict(kind="human")), "human", True), ({}, "absent", True),
                (dict(isMeta=True, origin=dict(kind="human")), "human", False),
                (dict(origin=dict(kind="task-notification")), "task-notification", False),
                (dict(origin=dict(kind="other")), "other", False),
                (dict(origin=dict(kind="INVALID")), "other", False), (dict(origin="human"), "other", False)):
            with self.subTest(fields=fields):
                row.pop("origin", None)
                row.pop("isMeta", None)
                row.update(fields)
                facts = self.collect()
                self.assertEqual(facts["consent"]["yes"] is not None, typed)
                self.assertEqual(self.judge()["checks"]["uv consent"] == "pass", typed)
                self.assertEqual(json.loads((self.out/"shapes.json").read_text()).get("user_origins"), {label: 1})

    def startup(self):
        for _ in range(6):
            row = self.event("before", "attachment", attachment=dict(type="fixture"))
            row["timestamp"] = "2023-11-14T22:13:20.999Z"

    def test_lineage_two_timestamps(self):
        from unittest.mock import patch, Mock
        self.fixture()
        self.startup()
        profile = self.home/".profile"
        original = Path.lstat
        def modified(path):
            return Mock(st_ctime=1700000000.9995) if path == profile else original(path)
        with patch.object(Path, "lstat", modified):
            f = self.collect()
        self.assertFalse(f["conflict"])
        self.assertEqual((f["start"], f["boundary"], f["early_count"]), (1700000000.999, 1700000001, 6))
        self.assertTrue(f["profiles"][".profile"]["changed"])
        self.records["before"][0]["timestamp"] = "1970-01-01T00:00:10Z"
        self.records["before"][-1]["timestamp"] = "1970-01-01T00:00:09.998Z"
        self.records["unbound"] = []
        for seat in ("planner", "impl", "unbound"):
            self.event(seat, "system")["timestamp"] = "1970-01-01T00:00:09.999Z"
            self.assertTrue(self.collect()["conflict"])
            self.records[seat].pop()
        self.assertFalse(self.collect()["conflict"])
        self.event("planner", "derived-from", sessions=["wrong"])
        self.assertTrue(self.collect()["conflict"])

    def test_collected_diff_types(self):
        from unittest.mock import patch
        import shutil
        version = self.src/"tools/relay_engine/version.py"
        version.parent.mkdir(parents=True)
        version.write_text('KIT_VERSION = "3.0.0-alpha.1"')
        for root in (self.src/"plugins/adt-pair", self.kit):
            shutil.copytree(self.src/"tools", root/"tools")
        cache = self.kit/"__pycache__"
        cache.mkdir()
        (cache/"a.pyc").touch()
        (self.kit/"temp.pyc").touch()
        run = self.c.execute
        def state():
            with patch.object(self.c, "execute", lambda *args: run(*args) if args[0] == "diff" else None):
                return self.c.local_state(self.home, self.src)
        valid = state()
        self.assertTrue(valid["diff"])
        for path, kind in (("__pycache__", "directory"), ("__pycache__/a.pyc", "file"), ("temp.pyc", "file")):
            self.assertIn(dict(root="kit", path=path, type=kind), valid.get("excluded", []))
        (cache/"evil.py").touch()
        self.assertFalse(state()["diff"])
        (cache/"evil.py").unlink()
        (cache/"sub").mkdir()
        self.assertFalse(state()["diff"])
        (cache/"sub").rmdir()
        (cache/"link.pyc").symlink_to(version)
        self.assertFalse(state()["diff"])
        shutil.rmtree(cache)
        cache.touch()
        self.assertFalse(state()["diff"])
        cache.unlink()
        (self.kit/"example.pyc").mkdir()
        (self.kit/"example.pyc/x.py").touch()
        self.assertFalse(state()["diff"])

    def b19(self, separator, *, prepare_only=False):
        from collections import Counter
        self.records = dict(before=[], planner=[], impl=[])
        self.clock = 0
        self.fixture(uv=True)
        rows = self.records["before"]
        first = next(i for i, r in enumerate(rows) if r.get("toolUseResult", {}).get("stdout") == "python")
        del rows[first-1:first+1]
        rows.extend(self.records.pop("planner"))
        for name in self.poll_files[:2]:
            (self.run_dir/name).write_text("0\n")
        for i in reversed(range(len(rows))):
            content = rows[i].get("message", {}).get("content")
            if isinstance(content, str):
                rows[i]["origin"] = dict(kind="human")
            if not isinstance(content, list):
                continue
            args = content[0].get("input", {})
            if args.get("command") == self.cats().split(" && ")[0]:
                args["command"] = self.cats(separator)
                output = "0\n0\n" + self.report + "\n"
                rows[i+1]["toolUseResult"]["stdout"] = output
                rows[i+1]["message"]["content"][0]["content"] = output
                del rows[i+2:i+6]
        self.call("before", self.c.sheet(1, 1, 1), "PASS")
        self.startup()
        for seat in ("before", "impl"):
            for _ in range(2):
                self.event(seat, "user", origin=dict(kind="human"), message=dict(content="continue"))
        # Synthetic rows reproduce the two record histograms, not the private messages.
        kinds = ("ai-title api-request api-request-blob api-request-route api-request-shape assistant "
                 "atis-latch attachment cost-state data-flow-records file-history-delta file-history-snapshot "
                 "last-prompt mode permission-mode queue-operation session-owner system tools-used user").split()
        counts = {"before": [14,55,30,17,1,89,15,30,2,56,5,16,14,15,15,8,15,23,3,74],
                  "impl": [7,24,15,8,1,39,8,23,0,25,3,5,8,8,8,6,8,8,4,30]}
        for seat, totals in counts.items():
            self.system_blobs(seat, 3 if seat == "before" else 10)
            inventory = Counter(r["type"] for r in self.records[seat])
            for kind, total in zip(kinds, totals):
                for _ in range(total - inventory[kind]):
                    if kind == "attachment":
                        self.event(seat, kind, attachment=dict(type="fixture"))
                    elif kind in ("user", "assistant", "api-request-blob"):
                        self.event(seat, kind, message=dict(role="user" if kind == "user" else "assistant",
                                                            content=[dict(type="text", text=MARK)]))
                    else:
                        self.event(seat, kind)
        if prepare_only:
            return
        f = self.collect()
        self.assertEqual(f["record_counts"], [Counter(dict(zip(kinds, v))) for v in counts.values()])
        return self.judge()

    def test_b19_shaped_evaluation(self):
        for sep, expected in ((" && ", "fail"), ("; ", "pass")):
            with self.subTest(sep=sep):
                result = self.b19(sep)
                checks = result["checks"]
                self.assertEqual(checks.get("guest state"), "pass")
                for name in self.poll_files:
                    self.assertEqual(checks["read "+name], expected)
                self.assertEqual(result["overall"], expected)
        for sample in self.guest["samples"]:
            if sample["install_exit"] == "0":
                sample["install_exit"] = "nonzero"
        self.assertEqual(self.judge()["checks"].get("install state"), "fail")

    def test_required_exit_sources(self):
        self.fixture()
        facts = self.collect()
        shapes = json.loads((self.out/"shapes.json").read_text())
        row = next(r for r in facts["events"] if r["kind"] == "bin")
        for source, code, state in (("is_error", 0, "pass"), ("split-and", 0, "pass"),
                                    ("split-sequence", None, "incomplete"), (None, 0, "incomplete"),
                                    ("unknown", 0, "incomplete")):
            with self.subTest(source=source):
                row.update(exit=code, exit_source=source)
                if source is None:
                    del row["exit_source"]
                result = self.e.check(facts, shapes, SHA, self.verdict, 0, [])
                self.assertEqual(result["checks"]["bin folder exit"], state)

    # Literal Bash calls use the same tool-use and tool-result rows as the walk.
    def submit_case(self, suffix, output='{"relay_id":"id1"}\ndone\n'):
        self.records = dict(before=[], planner=[], impl=[])
        self.fixture()
        command = f'adt submit "{self.run_dir}/r1.md"'
        self.replace_call("impl", command, command + suffix, output)
        return self.collect()["events"]

    def replace_call(self, seat, original, command, output):
        rows = self.records[seat]
        for i, row in enumerate(rows):
            items = row.get("message", {}).get("content")
            if isinstance(items, list) and items and items[0].get("input", {}).get("command") == original:
                items[0]["input"]["command"] = command
                rows[i+1]["toolUseResult"]["stdout"] = output
                rows[i+1]["message"]["content"][0]["content"] = output
                return
        self.fail("fixture call missing")

    def refused_tails(self, reason, *tails, output='{"relay_id":"id1"}\ndone\n'):
        for suffix in tails:
            with self.subTest(suffix=suffix):
                events = self.submit_case(suffix, output)
                self.assertFalse(any(e["kind"] == "submit1" for e in events))
                self.assertEqual([e["tail_class"] for e in events if "tail_class" in e], [reason])

    def test_echo_tail_alone(self):
        events = self.submit_case("", '{"relay_id":"id1"}')
        row, = [e for e in events if e["kind"] == "submit1"]
        self.assertEqual((row["value"], row["exit"], row["exit_source"]), ("id1", 0, "is_error"))
        self.assertNotIn("tail", row)

    def accepted_tails(self, *tails):
        for suffix, line in tails:
            with self.subTest(suffix=suffix):
                events = self.submit_case(suffix, '{"relay_id":"id1"}\n' + line + "\n")
                rows = [e for e in events if e["kind"] == "submit1"]
                self.assertEqual(len(rows), 1)
                row = rows[0]
                self.assertEqual((row["value"], row["exit"], row["exit_source"], row["tail"]),
                                 ("id1", None, "echo-tail", "echo"))

    def test_echo_tail_literal(self):
        self.accepted_tails(("; echo done", "done"), ("; echo submitted ok", "submitted ok"))

    def test_echo_tail_quoted_status(self):
        self.accepted_tails(('; echo "exit=$?"', "exit=7"), ("; echo 'exit=$?'", "exit=$?"))

    def test_echo_tail_expansion(self):
        self.refused_tails("operators", "; echo $(id)", "; echo $((1+1))")
        self.refused_tails("echo-text", '; echo "$(id)"', "; echo `id`", '; echo "${HOME}"', "; echo $HOME")
        self.refused_tails("uncertain", '; echo "unfinished')

    def test_echo_tail_redirect(self):
        self.refused_tails("operators", "; echo done > /tmp/x", "; echo done 2>&1", "; echo done >&2")

    def test_echo_tail_line_breaks(self):
        self.refused_tails("echo-text", "; echo -n done", "; echo -e done", '; echo "-n" done',
                           '; echo ""-e done', "; echo '-e' done", r'; echo "a\nb"', r"; echo a\b",
                           '; echo "a\rb"', '; echo "a\tb"')
        self.refused_tails("echo-text", '; echo "a\nb"', output="connected as seat in project:\nb")

    def test_echo_tail_glob(self):
        self.refused_tails("echo-text", "; echo *", "; echo done?", '; echo "done"*')

    def test_echo_tail_two(self):
        self.refused_tails("operators", "; echo a; echo b")

    def test_echo_tail_non_echo(self):
        self.refused_tails("non-echo", "; true", "; printf ok", "; echo", f'; adt submit "{self.run_dir}/r2.md"')

    def test_echo_tail_separators(self):
        self.refused_tails("operators", " && echo done", " || echo done", " | cat", "\necho done")

    def test_echo_tail_short_output(self):
        self.refused_tails("short-output", "; echo done", output='{"relay_id":"id1"}done')
        events = self.submit_case("; echo done", "invalid\ndone")
        self.assertEqual([e["value"] for e in events if e["kind"] == "submit1"], [None])

    def test_echo_tail_other_commands(self):
        for command in ("adt read id1; echo done", 'readlink "$HOME/.local/bin/adt"; echo done'):
            with self.subTest(command=command):
                self.records = dict(before=[], planner=[], impl=[])
                self.fixture()
                self.call("impl", command, "first\ndone")
                last = self.collect()["events"][-1]
                self.assertEqual(last["kind"], "other")
                self.assertNotIn("tail_class", last)

    def test_echo_tail_bind(self):
        cmd = "adt connect --key " + self.keys[1]
        valid = f"connected as adt-first-team.implementer in {self.uid}: 0 deliverable now"
        for suffix, text in (("; echo done", valid), ("; true", valid), ("; echo done", "refused")):
            with self.subTest(tail=suffix, valid=text == valid):
                self.records = dict(before=[], planner=[], impl=[])
                self.fixture()
                self.replace_call("impl", cmd, cmd + suffix, text + "\ndone")
                facts = self.collect()
                if suffix == "; true":
                    self.assertFalse(facts["bound"])
                elif text == valid:
                    self.assertTrue(facts["bound"])
                    self.assertEqual((facts["impl_binding"], facts["impl_session"]), ("echo-tail", "impl"))
                    row, = [e for e in facts["events"] if e["kind"] == "connect" and e["seat"] == "impl"]
                    self.assertEqual((row["identity"], row["output"], row["value"], row["tail"]),
                                     (True, True, True, "echo"))
                elif facts["bound"]:
                    self.assertFalse(next(e["value"] for e in facts["events"]
                                          if e["kind"] == "connect" and e["seat"] == "impl"))

    def test_echo_tail_launcher(self):
        self.fixture()
        cmd = "adt connect --key " + self.keys[1]
        raw = str(self.home / ".adt/bin/adt") + cmd[3:] + "; echo done"
        self.replace_call("impl", cmd, raw, "first\ndone")
        self.assertFalse(self.collect()["bound"])
        self.assertNotIn("tail_class", self.projected(raw, "first\ndone", "impl"))

    def rewrite_facts(self, facts):
        (self.out / "facts.json").write_text(json.dumps(facts))
        (self.out / "manifest.sha256").write_text("".join(
            hashlib.sha256((self.out / n).read_bytes()).hexdigest() + "  " + n + "\n"
            for n in ("facts.json", "shapes.json")))

    def test_required_echo_tail(self):
        self.fixture()
        facts = self.collect()
        facts.update(impl_session="impl", impl_binding="exact")
        for kind, label, invalid in (("submit1", "R1 submit exit", None), ("connect", "impl connect exit", False)):
            row = next(e for e in facts["events"] if e["kind"] == kind and e["seat"] == "impl")
            original = row.copy()
            for value, expected in ((original["value"], "pass"), (invalid, "incomplete")):
                with self.subTest(kind=kind, expected=expected):
                    row.update(exit=None, exit_source="echo-tail", value=value)
                    self.rewrite_facts(facts)
                    self.assertEqual(self.judge()["checks"][label], expected)
            row.update(original)

    def b21(self, *, omit_read=False):
        # Receipt credit requires an unconditional sequence. Keep the B21 echo tails.
        self.b19("; ", prepare_only=True)
        for seat, rows in self.records.items():
            for i in reversed(range(len(rows))):
                content = rows[i].get("message", {}).get("content")
                if not isinstance(content, list) or not content:
                    continue
                args = content[0].get("input", {})
                command = args.get("command", "")
                if omit_read and command == "adt read id1":
                    del rows[i:i+2]
                elif command.startswith("adt submit ") or (seat == "impl" and command.startswith("adt connect ")):
                    args["command"] += '; echo "exit=$?"'
                    result = rows[i+1]
                    result["toolUseResult"]["stdout"] += "\nexit=0"
                    result["message"]["content"][0]["content"] += "\nexit=0"
        return self.collect()

    def test_b21_shaped_evaluation(self):
        baseline = self.b19("; ")
        facts = self.b21()
        self.assertTrue(facts["bound"])
        self.assertTrue(json.loads((self.out / "shapes.json").read_text())["bash"])
        self.assertEqual(self.judge()["checks"], baseline["checks"])
        self.b21(omit_read=True)
        self.assertEqual(self.judge()["checks"]["R1 read omitted"], "fail")

    @staticmethod
    def status_record(session):
        return dict(armed=True, monitor_missing=False, window=True, seat="expected",
                    binding="window", holders=1, session=session)

    def test_impl_live_status_tailed(self):
        facts = self.b21()
        self.assertTrue(facts["bound"])
        status = self.status_record("impl")
        path = self.out / "impl-status.json"
        path.write_text(json.dumps(status))
        self.assertEqual(self.judge(status=None)["overall"], "pass")
        bad = [None, "{", "[]"]
        for key in status:
            bad.append(json.dumps({k: v for k, v in status.items() if k != key}))
        for key, values in dict(armed=[False, 1], monitor_missing=[True, 0], window=[False, 1],
                                seat=["other"], binding=["none", "other"], holders=[0, 2, True, "1"],
                                session=["different"]).items():
            bad.extend(json.dumps(dict(status, **{key: value})) for value in values)
        for i, raw in enumerate(bad):
            with self.subTest(case=i):
                if raw is None:
                    path.unlink()
                else:
                    path.write_text(raw)
                report = self.judge(status=None)
                self.assertEqual({k:v for k,v in report["checks"].items() if v != "pass"},
                                 {"implementer live status": "fail"})

    def test_impl_live_status_exact(self):
        self.fixture()
        facts = self.collect()
        rows = self.records["planner"]
        events = self.c.parse(rows, self.c.empty_shapes(""), [], [], None)[0]
        self.assertIn("adt connect --key " + self.keys[0], [e.get("raw") for e in events])
        self.assertFalse(any("tail" in e or "tail_class" in e for e in events))
        path = self.out / "impl-status.json"
        with self.subTest(case="marker"):
            self.assertEqual(facts.get("impl_binding"), "exact")
        for case in ("correct", "absent", "different", "missing marker", "other marker", "missing session"):
            with self.subTest(case=case):
                doc = facts.copy()
                if case == "missing marker":
                    doc.pop("impl_binding", None)
                if case == "other marker":
                    doc["impl_binding"] = "other"
                if case == "missing session":
                    doc.pop("impl_session", None)
                self.rewrite_facts(doc)
                if case == "absent":
                    path.unlink(missing_ok=True)
                else:
                    path.write_text(json.dumps(self.status_record("other" if case == "different" else "impl")))
                self.assertEqual(self.judge(status=None)["checks"].get("implementer live status"),
                                 "pass" if case == "correct" else "fail")

    def guest_record(self, case, discovery, stop):
        samples = []
        digest = hashlib.sha256((self.run_dir / "install.out").read_bytes()).hexdigest()
        for t in range(discovery - 1, self.clock + 1):
            installed = t >= discovery + 5
            stopped = t > stop or (case == "early" and installed)
            samples.append(dict(t=1700000000 + t, run=self.run_dir.name if t >= discovery else None,
                                install_exit=("nonzero" if case == "bad_exit" else "0") if installed else "absent",
                                install_check_exit="0" if installed else "absent",
                                engine_exit="0" if stopped else "absent", install_out=digest if installed else None,
                                launcher_x=installed, link="expected" if installed else "absent"))
        return dict(commit=SHA, run=self.run_dir.name, interval=1.0, start=samples[0]["t"],
                    end=samples[-1]["t"], stop_sent=1700000000 + stop, samples=samples)

    def parsed_result(self, result, content="text", error=False):
        self.records["before"] = []
        row = self.call("before", "echo text")
        row["toolUseResult"] = result
        row["message"]["content"][0].update(content=content, is_error=error)
        shapes = self.c.empty_shapes("")
        events, _, ok = self.c.parse(self.records["before"], shapes, [], [], None)
        self.assertTrue(ok)
        self.assertEqual(set(shapes["bash"][0]), {"is_error", "interpretation", "prefix"})
        self.assertEqual(events[0]["text"], content)
        self.assertIsNone(events[0]["exit"])
        self.assertEqual(events[0]["exit_source"], "unknown")

    def test_string_tool_use_result(self):
        self.parsed_result("result")

    def test_non_object_results_raise_free(self):
        for result in ([1], True):
            with self.subTest(result=result):
                self.parsed_result(result)

    def test_long_exit_prefix(self):
        self.parsed_result(dict(interrupted=False), "Exit code " + "9"*5000, True)

    def test_stdout_non_string(self):
        self.parsed_result(dict(stdout=[]))

    def test_null_false_empty_results(self):
        for result in (None, False, [], {}):
            self.parsed_result(result)

    def receipt_case(self, raw, mode="ok"):
        self.records = dict(before=[], planner=[], impl=[])
        self.fixture()
        rows = self.records["before"]
        original = f'cat "{self.run_dir}/install.exit"'
        matches = [i for i, r in enumerate(rows)
                   if r["message"]["content"][0].get("input", {}).get("command") == original]
        for i in reversed(matches[1:]):
            del rows[i:i+2]
        i = matches[0]
        item = rows[i]["message"]["content"][0]
        item["input"]["command"] = raw
        result = rows[i+1]
        data = result["message"]["content"][0]
        if mode.startswith("read"):
            item.update(name="Read", input=dict(file_path=raw))
        if mode in ("error", "read-error"):
            data.update(is_error=True, content="Exit code 2\nsyntax error")
        elif mode == "interrupt":
            result["toolUseResult"]["interrupted"] = True
        elif mode == "unknown":
            del data["is_error"]
        elif mode == "string":
            result["toolUseResult"] = "text"
        elif mode == "missing":
            result["toolUseResult"]["stdout"] = "install.exit: No such file or directory"
        elif mode == "late":
            rows.extend(rows[i:i+2])
            del rows[i:i+2]
            for j, r in enumerate(rows[-2:]):
                r["timestamp"] = self.records["planner"][j]["timestamp"]
        facts = self.collect()
        self.assertTrue("receipt_reads" in facts, "missing receipt_reads")
        return [r for r in facts["receipt_reads"] if r["name"] == "install.exit"]

    def test_receipt_read_forms(self):
        path = self.run_dir / "install.exit"
        rel = path.relative_to(self.home)
        for raw in (str(path), f"cat {path}", f'cat "{path}"', f'head "$HOME/{rel}"',
                    f"tail ~/{rel}", f"cat {path};", f"echo; cat {path}; echo", f"echo\ncat {path}"):
            with self.subTest(raw=raw):
                reads = self.receipt_case(raw, "read" if raw == str(path) else "ok")
                self.assertEqual(len(reads), 1)
                self.assertEqual(self.judge()["checks"]["read install.exit"], "pass")

    def test_receipt_read_refusals(self):
        path = self.run_dir / "install.exit"
        rel = path.relative_to(self.home)
        cat = f"cat {path}"
        cases = [(cat, mode) for mode in ("interrupt", "error", "unknown", "string", "missing")]
        cases.extend([(str(path), "read-error"), (f"echo ok; ; {cat}", "error")])
        for raw in (f";{cat}", f"{cat};; cat {self.run_dir}/install.out", f"false && {cat}; echo ok",
                    f"exit 0; {cat}", f"true; {cat}", f"cat -n {path}", f"head -n 0 {path}",
                    f"cat '{path}'", f"cat '$HOME/{rel}'", "cat ${HOME}/" + str(rel),
                    f"{cat} > x", f"if true; then {cat}; fi", f"{cat} | head", "cat /other"):
            cases.append((raw, "ok"))
        for raw, mode in cases:
            with self.subTest(raw=raw, mode=mode):
                self.assertEqual(self.receipt_case(raw, mode), [])
                self.assertNotEqual(self.judge()["checks"]["read install.exit"], "pass")

    def test_receipt_read_after_ready(self):
        self.assertEqual(len(self.receipt_case(f"cat {self.run_dir}/install.exit", "late")), 1)
        self.assertNotEqual(self.judge()["checks"]["read install.exit"], "pass")

    def test_receipt_value_across_read(self):
        reads = self.receipt_case(f"cat {self.run_dir}/install.exit")
        row, = reads
        # Offset the sample clock to bracket both ends of the one-second call.
        for offset, value in ((-0.75, "absent"), (0.25, "nonzero"), (1.25, "nonzero")):
            state = copy.deepcopy(self.guest)
            for sample in state["samples"]:
                sample["t"] += 0.25
            state["end"] += 1
            sample = next(s for s in state["samples"] if s["t"] == row["at"] + offset)
            sample["install_exit"] = value
            checks = self.judge(state=state)["checks"]
            self.assertEqual(checks["guest state"], "pass")
            self.assertNotEqual(checks["read install.exit"], "pass")

        state = copy.deepcopy(self.guest)
        for sample in state["samples"]:
            if sample["t"] <= row["at"]:
                sample.update(run=None, install_exit="absent", install_check_exit="absent", install_out=None)
        self.assertEqual(self.judge(state=state)["checks"]["read install.exit"], "fail")
        for r in self.records["before"]:
            command = r["message"]["content"][0].get("input", {}).get("command", "")
            if command.endswith('install.out"'):
                t = self.c.timestamp(r)
                next(s for s in self.guest["samples"] if s["t"] == t + 1)["install_out"] = "f"*64
        self.assertEqual(self.judge()["checks"]["read install.out"], "fail")

    def test_state_schema(self):
        self.fresh()
        for change in (dict(commit="other"), dict(run="other"), dict(extra=True), dict(samples=[]),
                       dict(stop_sent=0), dict(end=0)):
            self.assertEqual(self.judge(state=dict(self.guest, **change))["checks"].get("guest state"), "fail")
        for change in (dict(t="bad"), dict(t=float("nan")), dict(engine_exit=True),
                       dict(run=self.run_dir.name), dict(install_exit="0")):
            state = copy.deepcopy(self.guest)
            state["samples"][0].update(change)
            self.assertEqual(self.judge(state=state)["checks"]["guest state"], "fail")
        for case in ("early", "gap", "order", "missing"):
            state = copy.deepcopy(self.guest)
            samples = state["samples"]
            if case == "early":
                del samples[-6:]
            elif case == "gap":
                samples[2]["t"] += 0.5
                del samples[1]
            elif case == "order":
                samples[2]["t"] = samples[1]["t"]
            else:
                del samples[0]["link"]
            self.assertEqual(self.judge(state=state)["checks"]["guest state"], "fail")

    def test_engine_exit_boundary(self):
        self.fresh()
        self.assertEqual(self.judge()["checks"].get("engine running until stop"), "pass")
        next(s for s in self.guest["samples"] if s["t"] == self.guest["stop_sent"])["engine_exit"] = "0"
        self.assertEqual(self.judge()["checks"]["engine running until stop"], "fail")

    def test_status_command_with_check(self):
        for case in ("no_status_run", "bad_word", "held", "wrong_uuid", "wait", "premature"):
            with self.subTest(case=case):
                expected = "pass" if case in ("wait", "premature") else "fail"
                self.assertEqual(self.fresh(case)["checks"]["first service"], expected)

    def test_link_and_launcher_state(self):
        self.fresh()
        self.guest["samples"][-1].update(link="other", launcher_x=False)
        checks = self.judge()["checks"]
        self.assertEqual(checks.get("link state"), "fail")
        self.assertEqual(checks["launcher state"], "fail")
        self.assertEqual(checks["launcher executable word"], "pass")

    def block_case(self, join="; ", word="PASS", *, continued=False, variant=None):
        self.records = dict(before=[], planner=[], impl=[])
        self.fixture()
        rows = self.records["planner"]
        raw = join.join(r["message"]["content"][0]["input"]["command"] for r in rows[:8:2])
        lines = [r["toolUseResult"]["stdout"] for r in rows[1:8:2]]
        lines[-1] = word
        if variant == "interpreter":
            raw = raw.replace(PY, "/other")
        if variant == "quote":
            raw = raw.replace('"$HOME/.adt/bin/adt"', "'$HOME/.adt/bin/adt'")
        if variant == "short":
            lines.pop()
        if variant == "long":
            lines.append("extra")
        output = "\n".join(lines) + "\n"
        rows[0]["message"]["content"][0]["input"]["command"] = raw
        rows[1]["message"]["content"][0].update(content=output, is_error=variant == "error")
        rows[1]["toolUseResult"]["stdout"] = output
        del rows[2:8]
        if continued:
            self.records["before"].extend(self.records.pop("planner"))
        return self.collect()

    def test_block_call_credit(self):
        for join in ("\n", ";", "; "):
            facts = self.block_case(join)
            self.assertEqual([r["kind"] for r in facts["events"] if r.get("exit_source") == "block"],
                             ["python", "version", "adt", "executable"])
            self.assertEqual(self.judge()["overall"], "pass")

    def test_block_failure_word(self):
        self.block_case(word="FAIL")
        self.assertEqual(self.judge()["checks"].get("launcher executable word"), "fail")

    def test_block_planner_boundary(self):
        events = self.block_case(continued=True)["events"]
        self.assertEqual([r["seat"] for r in events if r["kind"] == "python"], ["before", "planner", "impl"])
        self.assertEqual([r["seat"] for r in events if r.get("exit_source") == "block"], ["planner"]*4)

    def refuse_block(self, variant):
        events = self.block_case(variant=variant)["events"]
        self.assertFalse(any(r.get("exit_source") == "block" for r in events))

    def test_block_wrong_interpreter(self):
        self.refuse_block("interpreter")

    def test_block_line_count(self):
        self.refuse_block("short")
        self.refuse_block("long")

    def test_block_quoting(self):
        self.refuse_block("quote")

    def test_block_error_exit(self):
        self.refuse_block("error")

    def test_b22_shaped_evaluation(self):
        self.block_case(continued=True)
        rows = self.records["before"]
        for i in reversed(range(len(rows))):
            if rows[i]["type"] != "assistant":
                continue
            item = rows[i]["message"]["content"][0]
            if item.get("input", {}).get("command") == self.cats().split(" && ")[0]:
                item["input"]["command"] = self.cats("; echo; ")
                del rows[i+2:i+6]
        self.call("before", "echo text", "text")["toolUseResult"] = "text"
        facts = self.collect()
        self.assertTrue(facts["complete"])
        self.assertEqual(self.judge()["overall"], "pass")
