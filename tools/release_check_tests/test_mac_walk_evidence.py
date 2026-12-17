"""Mac walk evidence fixtures. Never open the operator's logs."""
import datetime
import hashlib
import importlib.util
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

    def fixture(self, case="", uv=False, *, user_form=False, reply_sender=None, short_header=False):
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
            if bad or case != "no_run":
                self.call(b, line(4, 6))
            word = {"startup": "FAILED", "bad_word": "UNKNOWN", "held": "READY",
                    "wrong_uuid": "READY", "": "READY"}.get(bad, "WAIT")
            check = line(4, 6, 1)
            if not bad and case == "other_id":
                check = check.replace(self.uid, str(uuid.uuid4()))
            self.call(b, check, json.dumps({} if bad == "startup" else state) + "\n" + word)
        for seat in (p, i):
            self.call(seat, "command -v python3", "/other" if case == "wrong" else py)
            self.call(seat, "python3 --version", "Python 3.13.5")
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

        self.call(p, line(8, 2), "engine.exit")
        self.call(p, line(8, 2, 1))
        self.call(p, line(8, 2, 2), json.dumps(self.local["stopped"]) + ("\nWAIT" if case == "stop" else "\nSTOPPED"))
        for seat in (b, p, i):
            self.event(seat, "assistant", message=dict(content=[dict(type="text", text=MARK)]))

    def collect(self):
        for old in self.logs.glob("*.jsonl"):
            old.unlink()
        for seat, rows in self.records.items():
            (self.logs / (seat + ".jsonl")).write_text("".join(json.dumps(row)+"\n" for row in rows))
        self.out = self.home / uuid.uuid4().hex
        return self.c.collect(self.home, self.src, SHA, self.out, lambda: self.local)

    def judge(self, **kwargs):
        return self.e.evaluate(self.out, kwargs.pop("commit", SHA), kwargs.pop("verdict", self.verdict),
                               kwargs.pop("tally", 0), kwargs.pop("extra", []))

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

    def projected(self, raw, text="", seat="planner"):
        event = dict(tool="Bash", raw=raw, text=text, pos=0, at=0, end=1, exit=0, exit_source="fixture")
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
                     "other_id", "no_run", "premature", "bad_report", "bad_exit", "reverse"):
            with self.subTest(case=case):
                self.assertEqual(self.fresh(case)["overall"], "fail")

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
