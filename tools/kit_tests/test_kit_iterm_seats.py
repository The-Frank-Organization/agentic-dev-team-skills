"""Checks for the iterm-seats skill: its layout and command lines are a pure function of the seat file and the confirmed choices."""

import contextlib
import importlib.util
import io
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_kit_stage_a import KitTreeCase, PLUGINS, ROOT, TIERS


SCRIPT = ROOT / "skills" / "iterm-seats" / "iterm_seats.py"
V3_TEAMS = ("engine", "platform", "store", "authority", "kit", "console", "adapter", "tests")
PROJECT = "adt-skills"
SECRET = "FIXTURE-KEY-BYTES-7f3a"
SPECIAL_PROMPT = 'say "hi" \\ back\nnext line $HOME `date` !! it\'s'


def load_script():
    spec = importlib.util.spec_from_file_location("iterm_seats", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    # dataclasses reads the module's namespace from sys.modules while the module runs.
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


def engine_addresses():
    """The v3 engine's address module, which renders the lines that adt seat commands print."""
    spec = importlib.util.spec_from_file_location("iterm_seats_engine_addresses", ROOT / "tools" / "relay_engine" / "addresses.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    return module


def skill_for(role):
    return "adt-orchestrator:" + {"planner": "pair-planner", "implementer": "pair-implementer"}.get(role, role)


class ItermSeatsCase(KitTreeCase):
    def setUp(self):
        self.m = load_script()
        self.temp = Path(tempfile.mkdtemp(prefix="iterm-seats-test-"))
        self.addCleanup(shutil.rmtree, self.temp)
        self.repo = str(self.temp / "repo folder")

    def key(self, name):
        """An absolute fixture key path; each file holds its own secret so that a read would show."""
        path = self.temp / "keys" / name / "occupant.key"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(SECRET + "-" + name, encoding="utf-8")
        return str(path)

    def line(self, name, project=PROJECT):
        """One seat line in the form the engine prints, then the role skill."""
        role = name.rpartition(".")[2]
        return f"{name}@{project} {self.key(name)} {skill_for(role)}"

    def seat_file(self, names, extra=(), project=PROJECT):
        return "\n".join([f"project {project}", *(self.line(n, project) for n in names), *extra]) + "\n"

    def plan(self, names, extra=()):
        return self.m.parse_seat_file(self.seat_file(names, extra))

    def v3_names(self):
        seats = ["v3.orchestrator-reviewer", "v3.orchestrator-planner"]
        for team in V3_TEAMS:
            seats += [f"v3-{team}.planner", f"v3-{team}.implementer", f"v3-{team}-b.implementer"]
        return seats

    def shape(self, tabs):
        return [(t.title, [p.address for p in t.left], [p.address for p in t.right]) for t in tabs]

    def placed(self, plan):
        return [s.name for s in plan.seats if not s.left_out]


class TestSelection(ItermSeatsCase):
    names = ["v3-kit.implementer", "v3-kit.planner"]

    def check(self, plan, *changes):
        for change in changes:
            self.m.apply_line(plan, change)
        return self.m.selection_check(plan)

    def invoke(self, command, text, *args):
        path = self.temp / "seats.txt"
        path.write_text(text, encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(self.m, "iterm_present", return_value=True), \
                mock.patch.object(self.m.subprocess, "run") as launch, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            launch.return_value.returncode = 0
            code = self.m.main([command, str(path), *args])
        return code, out.getvalue(), err.getvalue(), launch

    def test_selection_check_line_follows_team_order(self):
        plan = self.plan(self.names)
        lines = self.m.render_table(plan).splitlines()
        self.assertTrue(lines[1].startswith("team order:"))
        self.assertRegex(lines[2], r"^selection check: [0-9a-f]{8}$")
        self.assertEqual(lines[2], "selection check: " + self.check(plan))

    def test_selection_check_is_stable(self):
        def read():
            return self.check(self.plan(self.names), "all make=codex", "1 effort=high")
        self.assertEqual(read(), read())

    def test_same_label_skill_swap_after_matching_dry_run(self):
        text = self.seat_file(self.names)
        changed = text.replace("adt-orchestrator:pair-implementer", "adt-pair:pair-implementer")
        table = self.invoke("table", text)[1]
        self.assertIn("pair-implementer", table)
        args = ("--selection-check", table.splitlines()[2].split()[-1], "--seat", self.names[1] + "@" + PROJECT)
        code, _, _, launch = self.invoke("open", text, "--dry-run", *args)
        self.assertEqual(code, 0)
        launch.assert_not_called()
        self.assertIn("pair-implementer", self.invoke("table", changed)[1])
        code, out, err, launch = self.invoke("open", changed, *args)
        self.assertEqual((code, out, err), (2, "", "iterm-seats: refused: " + self.m.REFUSALS["R18"] + "\n"))
        launch.assert_not_called()

    def test_each_effective_field_changes_the_value(self):
        before = self.check(self.plan(self.names))
        for change in ("make=codex", "model=opus", "effort=high", "mode=bypass"):
            with self.subTest(change=change):
                self.assertNotEqual(before, self.check(self.plan(self.names), "1 " + change))
        text = self.seat_file(self.names)
        for old, new in (("v3-kit.implementer@", "v3-other.implementer@"),
                         ("adt-orchestrator:pair-implementer", "adt-pair:pair-implementer")):
            self.assertNotEqual(before, self.check(self.m.parse_seat_file(text.replace(old, new))))

    def test_out_and_left_out_rows_are_not_in_the_value(self):
        extra = self.plan(self.names + ["other.planner"], ["malformed"])
        self.assertEqual(self.check(self.plan(self.names)), self.check(extra, f"other.planner@{PROJECT} out"))

    def test_numbered_line_moves_to_another_row(self):
        names = self.names + ["v3-store.planner"]
        original, inserted = self.plan(names), self.plan(names + ["aaa.planner"])
        self.assertNotEqual(original.seats[2].address, inserted.seats[2].address)
        self.assertNotEqual(self.check(original, "3 make=codex"),
                            self.check(inserted, "3 make=codex", "aaa.planner out"))

    def test_reorder_control(self):
        names = self.names + ["v3-store.planner"]
        self.assertEqual(self.check(self.plan(names)), self.check(self.plan(names[::-1]), "order v3-store"))

    def test_grouped_second_builder_added(self):
        self.assertNotEqual(self.check(self.plan(self.names)),
                            self.check(self.plan(self.names + ["v3-kit-b.implementer"])))

    def test_out_after_in_stays_out(self):
        address = self.names[0] + "@" + PROJECT
        self.assertEqual(self.check(self.plan(self.names), address + " in", address + " out"),
                         self.check(self.plan(self.names[1:])))
        with self.assertRaises(self.m.Refused):
            self.check(self.plan(self.names[1:]), address + " out")

    def test_dry_run_and_open_give_the_same_r18(self):
        args = ("--selection-check", "wrong")
        for flags in [("--dry-run",), ()]:
            code, out, err, launch = self.invoke("open", self.seat_file(self.names), *args, *flags)
            self.assertEqual((code, out, err), (2, "", "iterm-seats: refused: " + self.m.REFUSALS["R18"] + "\n"))
            launch.assert_not_called()

    def test_open_without_selection_check_is_unchanged(self):
        code, _, _, launch = self.invoke("open", self.seat_file(self.names), "--repo", self.repo)
        self.assertEqual(code, 0)
        tabs = self.m.layout(self.plan(self.names), self.repo, [])
        launch.assert_called_once_with(self.m.osascript_argv(tabs), check=False)

    def test_r18_text_matches_design(self):
        self.assertEqual(self.m.REFUSALS["R18"], "a seat, skill, make, model, effort or mode is not "
                         "the one that the table checked; show the table again")


class TestLayout(ItermSeatsCase):
    def test_engine_rendered_line_for_every_role_word_gives_its_pane(self):
        engine = engine_addresses()
        lines = [f"project {PROJECT}"]
        for n, role in enumerate(sorted(engine.ROLE_WORDS)):
            address = engine.render(engine.Address(team=f"t{n}", role=role, project=PROJECT))
            lines.append(f"{address} {self.key(address)} {skill_for(role)}")
        plan = self.m.parse_seat_file("\n".join(lines) + "\n")
        self.assertEqual([s.left_out for s in plan.seats], [""] * len(engine.ROLE_WORDS))
        self.assertEqual(sorted(s.role for s in plan.seats), sorted(engine.ROLE_WORDS))
        self.assertEqual(set(self.m.ROLE_WORDS), set(engine.ROLE_WORDS))
        self.assertEqual(set(self.m.RETIRED_ROLE_WORDS), set(engine.RETIRED_ROLE_ALIASES))
        panes = [p.address for t in self.m.layout(plan, self.repo, [])[:-1] for p in t.left + t.right]
        self.assertEqual(sorted(panes), sorted(s.name for s in plan.seats))

    def test_v3_seat_file_in_engine_form_gives_ten_tabs(self):
        plan = self.plan(self.v3_names())
        self.assertEqual(len(self.placed(plan)), 26)
        tabs = self.m.layout(plan, self.repo, [])
        self.assertEqual(
            [t.title for t in tabs],
            ["v3", *sorted(f"v3-{t}" for t in V3_TEAMS), "shell"],
        )
        self.assertEqual(self.shape(tabs)[0], ("v3", ["v3.orchestrator-reviewer"], ["v3.orchestrator-planner"]))
        self.assertEqual(
            self.shape(tabs)[1],
            ("v3-adapter", ["v3-adapter.implementer", "v3-adapter-b.implementer"], ["v3-adapter.planner"]),
        )
        self.assertEqual(self.shape(tabs)[-1], ("shell", ["shell"], []))

    def test_confirmed_order_orders_the_other_teams(self):
        plan = self.plan(self.v3_names())
        ordered = [f"v3-{t}" for t in V3_TEAMS]
        self.m.apply_line(plan, "order " + " ".join(ordered))
        self.assertEqual([t.title for t in self.m.layout(plan, self.repo, [])], ["v3", *ordered, "shell"])
        with self.assertRaises(self.m.Refused):
            self.m.apply_line(plan, "order v3-nothing")

    def test_team_with_one_builder_gives_one_left_pane(self):
        plan = self.plan(["v3.orchestrator-planner", "v3-kit.planner", "v3-kit.implementer"])
        kit = [t for t in self.m.layout(plan, self.repo, []) if t.title == "v3-kit"][0]
        self.assertEqual(self.shape([kit]), [("v3-kit", ["v3-kit.implementer"], ["v3-kit.planner"])])

    def test_master_team_then_orchestrator_teams_then_the_others(self):
        plan = self.plan([
            "app.planner", "app.implementer", "dom.domain-planner", "dom.domain-reviewer",
            "ops.orchestrator-planner", "ops.orchestrator-reviewer", "m.master-planner", "m.master-reviewer",
        ])
        self.assertEqual(
            self.shape(self.m.layout(plan, self.repo, [])),
            [
                ("m", ["m.master-reviewer"], ["m.master-planner"]),
                ("ops", ["ops.orchestrator-reviewer"], ["ops.orchestrator-planner"]),
                ("app", ["app.implementer"], ["app.planner"]),
                ("dom", ["dom.domain-reviewer"], ["dom.domain-planner"]),
                ("shell", ["shell"], []),
            ],
        )

    def test_second_builder_rule(self):
        plan = self.plan([
            "kit.planner", "kit.implementer", "kit-b.implementer",
            "solo-b.implementer",
            "two.planner", "two-b.implementer", "two-b.planner",
        ])
        self.assertEqual(
            self.shape(self.m.layout(plan, self.repo, [])),
            [
                ("kit", ["kit.implementer", "kit-b.implementer"], ["kit.planner"]),
                ("solo-b", ["solo-b.implementer"], []),
                ("two", ["two.planner"], []),
                ("two-b", ["two-b.implementer"], ["two-b.planner"]),
                ("shell", ["shell"], []),
            ],
        )

    def test_tab_with_planners_only_or_no_planner_has_one_column(self):
        plan = self.plan(["rev.reviewer", "rev.implementer", "pl.planner", "pl.orchestrator-planner"])
        self.assertEqual(
            self.shape(self.m.layout(plan, self.repo, [])),
            [
                ("pl", ["pl.orchestrator-planner", "pl.planner"], []),
                ("rev", ["rev.reviewer", "rev.implementer"], []),
                ("shell", ["shell"], []),
            ],
        )

    def test_lines_that_give_no_pane_show_their_reasons(self):
        text = self.seat_file(["v3-kit.planner", "v3-kit.implementer"], extra=(
            f"v3-kit.reviewer@elsewhere {self.key('other')} adt-orchestrator:reviewer",
            f"v3-kit-b.pair-implementer@{PROJECT} {self.key('retired')} adt-orchestrator:pair-implementer",
            f"v3-store.planner@{PROJECT} keys/v3-store.planner.key adt-orchestrator:pair-planner",
            f"v3-store.implementer@{PROJECT} {self.key('old')} adt-orchestrator:pair-implementer",
            f"v3-store.implementer@{PROJECT} {self.key('new')} adt-orchestrator:pair-implementer",
            f"-x.planner@{PROJECT} {self.key('dash')} adt-orchestrator:pair-planner",
            f"v3-kit.builder@{PROJECT} {self.key('builder')} adt-orchestrator:pair-implementer",
            f"v3-kit.planner {self.key('bare')} adt-orchestrator:pair-planner",
            f"v3.kit.planner@{PROJECT} {self.key('dots')} adt-orchestrator:pair-planner",
            "v3-tests.planner",
        ))
        plan = self.m.parse_seat_file(text)
        self.assertEqual(self.placed(plan), ["v3-kit.implementer", "v3-kit.planner"])
        reasons = {s.line: s.left_out for s in plan.seats if s.left_out}
        self.assertEqual(reasons, {
            4: "other project", 5: "retired role word", 6: "relative key path",
            7: "repeated address", 8: "repeated address",
            9: "malformed line 9", 10: "malformed line 10", 11: "malformed line 11", 12: "malformed line 12",
            13: "malformed line 13",
        })
        table = self.m.render_table(plan)
        self.assertRegex(table, r"(?m)^ \d  v3-kit\.reviewer@elsewhere +left out: other project$")
        self.assertEqual(table.count("left out: repeated address"), 2)
        self.assertTrue(all(s.key == "" for s in plan.seats if s.left_out))
        self.assertEqual(self.shape(self.m.layout(plan, self.repo, []))[0], ("v3-kit", ["v3-kit.implementer"], ["v3-kit.planner"]))

    def test_malformed_replacement_line_still_leaves_out_the_old_line(self):
        old = self.line("v3-kit.planner")
        new = f"v3-kit.planner@{PROJECT} {self.key('replaced')}"
        plan = self.m.parse_seat_file("\n".join([f"project {PROJECT}", old, self.line("v3-kit.implementer"), new]) + "\n")
        self.assertEqual(self.placed(plan), ["v3-kit.implementer"])
        self.assertEqual({s.line: s.left_out for s in plan.seats if s.left_out},
                         {2: "repeated address", 4: "malformed line 4"})

    def test_hash_and_blank_lines_are_skipped_before_the_project_line(self):
        text = "# seats for the v3 run\n\n" + self.seat_file(["v3-kit.planner"])
        self.assertEqual(self.placed(self.m.parse_seat_file(text)), ["v3-kit.planner"])
        with self.assertRaises(self.m.Refused):
            self.m.parse_seat_file("run v3\n" + self.line("v3-kit.planner") + "\n")

    def test_left_out_seat_and_team(self):
        plan = self.plan(self.v3_names())
        self.m.apply_line(plan, "v3.orchestrator-planner out")
        for name in ("v3-kit.planner", "v3-kit.implementer", "v3-kit-b.implementer"):
            self.m.apply_line(plan, f"{name} out")
        tabs = self.m.layout(plan, self.repo, [])
        self.assertNotIn("v3-kit", [t.title for t in tabs])
        self.assertEqual(self.shape(tabs)[0], ("v3", ["v3.orchestrator-reviewer"], []))
        self.m.apply_line(plan, f"v3-kit.planner@{PROJECT} in")
        self.assertIn("v3-kit", [t.title for t in self.m.layout(plan, self.repo, [])])

    def test_one_team_and_one_seat(self):
        plan = self.plan(self.v3_names())
        self.assertEqual(
            self.shape(self.m.layout(plan, self.repo, [], team="v3-kit")),
            [("v3-kit", ["v3-kit.implementer", "v3-kit-b.implementer"], ["v3-kit.planner"])],
        )
        for seat in ("v3-kit-b.implementer", f"v3-kit-b.implementer@{PROJECT}"):
            self.assertEqual(
                self.shape(self.m.layout(plan, self.repo, [], seat=seat)),
                [("v3-kit-b.implementer", ["v3-kit-b.implementer"], [])],
            )


class TestKeysAndPrompts(ItermSeatsCase):
    def test_start_prompt_holds_the_key_path_byte_for_byte(self):
        key = "/Volumes/x y/k'e$y`z!/a\\b.key".replace(" ", "_")
        plan = self.m.parse_seat_file(f"project {PROJECT}\nv3-kit.planner@{PROJECT} {key} adt-orchestrator:pair-planner\n")
        seat = plan.seats[0]
        self.assertEqual(seat.key, key)
        prompt = self.m.start_prompt(plan, seat, self.repo, [])
        self.assertIn(f"Your seat key, the only one you use: {key} ", prompt)
        self.assertIn(f"adt connect --key {shlex.quote(key)} ", prompt)
        command = prompt.split("Connect to relay delivery first: ")[1].split(" If you have")[0]
        self.assertEqual(shlex.split(command), ["adt", "connect", "--key", key])

    def test_no_key_file_is_read_and_no_folder_is_listed(self):
        seat_file = self.temp / "seats.txt"
        names = self.v3_names()
        seat_file.write_text(self.seat_file(names), encoding="utf-8")
        refuse = mock.Mock(side_effect=AssertionError("the script listed a folder"))
        real_open, real_os_open = open, os.open
        real_read_text, real_read_bytes = Path.read_text, Path.read_bytes

        def is_key(path):
            return str(path).endswith(".key")

        def guarded_open(path, *args, **kwargs):
            if is_key(path):
                raise AssertionError("the script opened a key file")
            return real_open(path, *args, **kwargs)

        def guarded_os_open(path, *args, **kwargs):
            if is_key(path):
                raise AssertionError("the script opened a key file")
            return real_os_open(path, *args, **kwargs)

        def guarded_read(real):
            def read(self, *args, **kwargs):
                if is_key(self):
                    raise AssertionError("the script read a key file")
                return real(self, *args, **kwargs)
            return read

        outputs, argvs = [], []
        for args in (["table", str(seat_file)], ["open", str(seat_file), "--repo", self.repo]):
            stdout = io.StringIO()
            with mock.patch("os.listdir", refuse), mock.patch("os.scandir", refuse), mock.patch("os.walk", refuse), \
                    mock.patch.object(Path, "iterdir", refuse), mock.patch("builtins.open", guarded_open), \
                    mock.patch("io.open", guarded_open), mock.patch("os.open", guarded_os_open), \
                    mock.patch.object(Path, "read_text", guarded_read(real_read_text)), \
                    mock.patch.object(Path, "read_bytes", guarded_read(real_read_bytes)), \
                    mock.patch.object(self.m, "iterm_present", return_value=True), \
                    mock.patch.object(self.m.subprocess, "run") as run, contextlib.redirect_stdout(stdout):
                self.assertEqual(self.m.main(args), 0 if args[0] == "table" else run.return_value.returncode)
            outputs.append(stdout.getvalue())
            argvs += [call.args[0] for call in run.call_args_list]
        self.assertEqual(len(argvs), 1)
        for name in names:
            secret = SECRET + "-" + name
            for text in outputs + argvs[0]:
                self.assertNotIn(secret, text)
        self.assertIn(f"adt connect --key {self.temp / 'keys' / 'v3-kit.planner' / 'occupant.key'}", "\n".join(argvs[0]))

    def test_start_prompt_names_the_seat(self):
        plan = self.plan(["v3-kit-b.implementer"])
        seat = plan.seats[0]
        prompt = self.m.start_prompt(plan, seat, self.repo, ["v3-run/SITREP-x.md"])
        for part in (f"You are seat v3-kit-b.implementer@{PROJECT}, role implementer, in project {PROJECT}.",
                     "adt-orchestrator:pair-implementer", self.repo, seat.key, "boot relay", "own latest relays",
                     "v3-run/SITREP-x.md"):
            self.assertIn(part, prompt)
        self.assertNotIn("\n", prompt)

    def test_flags_for_each_make_model_effort_and_mode(self):
        c = self.m.Choice
        argv = self.m.client_argv
        self.assertEqual(argv(c(), "P"), ["claude", "P"])
        self.assertEqual(
            argv(c(model="opus", effort="high", mode="bypass"), "P"),
            ["claude", "--model", "opus", "--effort", "high", "--dangerously-skip-permissions", "P"],
        )
        self.assertEqual(argv(c(make="codex"), "P"), ["codex", "P"])
        self.assertEqual(
            argv(c(make="codex", model="gpt-5", effort="high", mode="bypass"), "P"),
            ["codex", "-m", "gpt-5", "-c", "model_reasoning_effort=high", "--dangerously-bypass-approvals-and-sandbox", "P"],
        )
        plan = self.plan(["v3-kit.planner"])
        for bad in ("model=o'pus", 'effort="high"', "model=a$b", "make=vim", "mode=yolo", "colour=red"):
            with self.subTest(bad=bad), self.assertRaises(self.m.Refused):
                self.m.apply_line(plan, "1 " + bad)
        with self.assertRaises(self.m.Refused):
            argv(c(model="gpt 5"), "P")
        with self.assertRaises(self.m.Refused):
            argv(c(effort="hi'gh"), "P")

    def test_change_lines_apply_to_rows(self):
        plan = self.plan(self.v3_names())
        self.m.apply_line(plan, "all model=opus effort=high")
        self.m.apply_line(plan, "3 make=codex model=gpt-5 mode=bypass")
        third = plan.seats[2]
        self.assertEqual(self.m.choice_for(plan, third), self.m.Choice("codex", "gpt-5", "high", "bypass"))
        self.assertEqual(self.m.choice_for(plan, plan.seats[0]).model, "opus")
        lines = self.m.render_table(plan).splitlines()
        row = next(line for line in lines if line.startswith(" 3  v3-adapter.implementer "))
        self.assertIn("codex", row)

    def test_table_matches_mockup_a(self):
        plan = self.plan(self.v3_names())
        lines = self.m.render_table(plan).splitlines()
        self.assertEqual(lines[0], f"iterm-seats — project {PROJECT} — 26 seats — window: new")
        self.assertEqual(lines[1], "team order: v3 " + " ".join(sorted(f"v3-{t}" for t in V3_TEAMS)))
        self.assertRegex(lines[2], r"^selection check: [0-9a-f]{8}$")
        self.assertRegex(lines[5], r"^ 1  v3\.orchestrator-reviewer +orchestrator-rev\. +claude +default +default +stock$")
        self.assertRegex(lines[6], r"^ 2  v3\.orchestrator-planner +orchestrator-pl\. +claude +default +default +stock$")
        self.assertRegex(lines[7], r"^ 3  v3-adapter\.implementer +pair-implementer +claude")
        self.assertRegex(lines[8], r"^ 4  v3-adapter-b\.implementer +pair-implementer +claude")
        self.assertRegex(lines[9], r"^ 5  v3-adapter\.planner +pair-planner +claude")
        self.assertNotIn("@", "\n".join(lines))
        self.assertIn("Open:          yes", lines)


class TestQuoting(ItermSeatsCase):
    def osascript_for(self, prompt):
        command = self.m.command_line(self.repo, self.m.client_argv(self.m.Choice(), prompt))
        tab = self.m.Tab("t", (self.m.Pane("a.planner", command),), ())
        return command, self.m.osascript_argv([tab])

    def test_applescript_source_holds_no_prompt_byte(self):
        command, argv = self.osascript_for(SPECIAL_PROMPT)
        source = [argv[i + 1] for i, word in enumerate(argv) if word == "-e"]
        data = argv[1 + 2 * len(source):]
        _, plain = self.osascript_for("plain")
        self.assertEqual(source, [plain[i + 1] for i, word in enumerate(plain) if word == "-e"])
        joined = "\n".join(source)
        for byte in ("\\", "$HOME", "`", "!", "'", "next line"):
            self.assertNotIn(byte, joined)
        self.assertTrue(all("\n" not in line for line in source))
        self.assertEqual(joined.count('"'), 2, "only the application name is quoted in the source")
        self.assertEqual(data, ["t", "1", "0", "a.planner", command])

    def test_applescript_addresses_panes_by_list_index(self):
        # iTerm refuses "contents of" a loop reference inside its tell block (live check 033217).
        source = self.m.APPLESCRIPT
        self.assertNotIn("contents", "\n".join(source))
        loop = source.index("set panes to leftPanes & rightPanes")
        self.assertEqual(
            source[loop:loop + 7],
            (
                "set panes to leftPanes & rightPanes",
                "repeat with k from 1 to count of panes",
                "set s to item k of panes",
                "set name of s to (item i of argv)",
                "tell s to write text (item (i + 1) of argv)",
                "set i to i + 2",
                "end repeat",
            ),
        )

    def test_prompt_reaches_the_client_unchanged_through_interactive_zsh(self):
        stubs = self.temp / "bin"
        stubs.mkdir()
        out = self.temp / "last-argument"
        for client in ("claude", "codex"):
            stub = stubs / client
            stub.write_text('#!/bin/sh\nfor a do last=$a; done\nprintf %s "$last" > "$STUB_OUT"\n', encoding="utf-8")
            stub.chmod(0o755)
        Path(self.repo).mkdir()
        zdot = self.temp / "zdot"
        zdot.mkdir()
        env = {"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(self.temp), "ZDOTDIR": str(zdot), "STUB_OUT": str(out)}
        for make in ("claude", "codex"):
            with self.subTest(make=make):
                choice = self.m.Choice(make=make, model="m-1", effort="high", mode="bypass")
                command = self.m.command_line(self.repo, self.m.client_argv(choice, SPECIAL_PROMPT))
                result = subprocess.run(["zsh", "-i", "-c", command], env=env, capture_output=True, timeout=60,
                                        stdin=subprocess.DEVNULL)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(out.read_text(encoding="utf-8"), SPECIAL_PROMPT.replace("\n", " "))


class TestOpen(ItermSeatsCase):
    def run_main(self, *args):
        seat_file = self.temp / "seats.txt"
        seat_file.write_text(self.seat_file(self.v3_names()), encoding="utf-8")
        stdout = io.StringIO()
        with mock.patch.object(self.m.subprocess, "run") as run, contextlib.redirect_stdout(stdout):
            code = self.m.main(["open", str(seat_file), "--repo", self.repo, *args])
        return code, stdout.getvalue(), run

    def test_without_iterm_the_script_prints_and_calls_no_osascript(self):
        with mock.patch.object(self.m, "iterm_present", return_value=False):
            code, text, run = self.run_main()
        self.assertEqual(code, 0)
        run.assert_not_called()
        self.assertIn("tab 10 shell", text)
        self.assertIn("iTerm is not present on this host: nothing opened", text)
        self.assertNotIn(SECRET, text)

    def test_dry_run_opens_nothing_on_any_host(self):
        with mock.patch.object(self.m, "iterm_present", return_value=True):
            code, text, run = self.run_main("--dry-run")
        self.assertEqual(code, 0)
        run.assert_not_called()
        self.assertIn("dry run: nothing opened", text)
        self.assertIn("  right 1 v3-kit.planner", text)

    def test_with_iterm_the_script_calls_osascript_once_with_left_panes_first(self):
        with mock.patch.object(self.m, "iterm_present", return_value=True):
            code, text, run = self.run_main("--team", "v3-kit")
        run.assert_called_once()
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], "osascript")
        data = argv[1 + 2 * len(self.m.APPLESCRIPT):]
        self.assertEqual(data[:3], ["v3-kit", "2", "1"])
        self.assertEqual(data[3::2], ["v3-kit.implementer", "v3-kit-b.implementer", "v3-kit.planner"])
        for name, command in zip(data[3::2], data[4::2]):
            self.assertIn(f"You are seat {name}@{PROJECT},", command)

    def test_refused_change_line_exits_2(self):
        seat_file = self.temp / "seats.txt"
        seat_file.write_text(self.seat_file(["v3-kit.planner"]), encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            code = self.m.main(["table", str(seat_file), "--set", "1 make=vim"])
        self.assertEqual(code, 2)
        self.assertIn("refused", err.getvalue())


class TestSeatInputs(ItermSeatsCase):
    name = "v3-kit.implementer"
    address = f"{name}@{PROJECT}"

    def invoke(self, key, *args, table=False):
        path = self.temp / "seats.txt"
        path.write_text(f"project {PROJECT}\n{self.address} {key} adt-pair:pair-implementer\n", encoding="utf-8")
        argv = ["table", str(path)] if table else ["open", str(path), "--dry-run", "--repo", self.repo]
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = self.m.main([*argv, *args])
        return code, out.getvalue(), err.getvalue()

    def check_boot(self, path):
        code, table, error = self.invoke(path, table=True)
        self.assertEqual((code, error), (0, ""))
        self.assertIn(self.name, table)
        self.assertIn("left out: boot file, not a key", table)
        code, layout, error = self.invoke(path)
        self.assertEqual((code, error), (0, ""))
        self.assertNotIn(self.name, layout)
        self.assertNotIn("adt connect", layout)

    def test_boot_path_and_missing_boot_path(self):
        path = self.temp / "issued.boot"
        for exists in (False, True):
            with self.subTest(exists=exists):
                if exists:
                    path.write_text("unused", encoding="utf-8")
                self.check_boot(path)
        self.assertIn("adt connect --key /fixture.key", self.invoke("/fixture.key")[1])

    def test_key_field(self):
        self.assertIn("malformed line 2", self.invoke("/a b.key", table=True)[1])
        self.assertNotIn("adt connect", self.invoke("/a b.key")[1])

    def test_apostrophe_in_boot_and_pane(self):
        spec = importlib.util.spec_from_file_location("provisioning_files", ROOT / "tools/relay_engine/provisioning_files.py")
        files = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(files)
        key = "/keys/kit's.key"
        boot = files.boot_bytes("pair-implementer", self.address, key, "relay")
        words = shlex.split(boot.decode().splitlines()[2])
        self.assertEqual(words, ["adt", "connect", "--key", key])
        code, layout, error = self.invoke(words[-1])
        self.assertEqual((code, error), (0, ""))
        commands = [line for line in layout.splitlines() if "adt connect" in line]
        self.assertEqual(len(commands), 1)
        prompt = shlex.split(commands[0])[-1]
        connect = prompt.split("Connect to relay delivery first: ")[-1].split(" If you have")[0]
        try:
            actual = shlex.split(connect)
        except ValueError as error:
            self.fail(f"Cannot parse connect command: {error}")
        self.assertEqual(actual, words)

    def check_out(self, address):
        code, layout, error = self.invoke("/fixture.key", "--seat", address, "--set", "1 out")
        self.assertEqual((code, layout), (2, ""))
        self.assertEqual(error, f"iterm-seats: refused: seat {address} is left out; put it back with 1 in first\n")

    def test_excluded_seat_and_recovery(self):
        for address in (self.name, self.address):
            with self.subTest(address=address):
                self.check_out(address)
                code, layout, error = self.invoke("/fixture.key", "--seat", address, "--set", "1 out", "--set", "1 in")
                self.assertEqual((code, error), (0, ""))
                self.assertEqual(layout.count("adt connect --key /fixture.key"), 1)
                self.assertEqual(layout.count("tab "), 1)

    def test_launcher_controls(self):
        parse = self.m.parse_seat_file
        layout = self.m.layout

        def accept_boot(text):
            return parse(text.replace(".boot", ".key"))

        def ignore_out(plan, repo, reads, team=None, seat=None):
            if seat:
                plan.choices.clear()
            return layout(plan, repo, reads, team, seat)

        with self.subTest("accept boot"), mock.patch.object(self.m, "parse_seat_file", accept_boot):
            with self.assertRaises(AssertionError):
                self.check_boot("/fixture.boot")
        with self.subTest("ignore out"), mock.patch.object(self.m, "layout", ignore_out):
            with self.assertRaises(AssertionError):
                self.check_out(self.address)


class TestSeatInstructions(KitTreeCase):
    old_row = 'Each other line is `ADDRESS KEY_PATH SKILL`: the two words that `adt seat claim`, `issue`, `replace` or `replace-top` printed, then the role skill to load.'
    old_path = 'Copy the key path exactly as that command printed it. It must be absolute.'
    row = (
        'Each other line is `ADDRESS KEY_PATH SKILL`: one seat address, one key path and one role skill.',
        '`adt seat claim` and `adt seat replace-top` print the address and the key path.',
        "`adt seat issue` and `adt seat replace` print the address and a boot file path; the boot file's third line is `adt connect --key KEY_PATH`; copy the key path as the shell reads that line.",
        'ADDRESS has the form `TEAM.ROLE@PROJECT`, as the engine prints it.',
        'The key path must be absolute and contain no whitespace.',
    )
    reason = '- a line whose key path ends in `.boot`: "boot file, not a key";'
    restore = 'A seat that a change line left out does not open with `--seat`; put it back with `N in` first.'

    def check_instructions(self, text):
        lines = text.splitlines()
        for line in (*self.row, self.reason, self.restore):
            self.assertEqual(lines.count(line), 1, line)
        self.assertNotIn(self.old_row, text)
        self.assertNotIn(self.old_path, text)
        start = lines.index(self.row[0])
        self.assertEqual(tuple(lines[start:start + len(self.row)]), self.row)
        self.assertIn(self.reason, text.split("These lines give no pane")[1].split("## ")[0].splitlines())
        self.assertIn(self.restore, text.split("## One team or one seat")[1].split("## ")[0].splitlines())

    def test_seat_instructions(self):
        text = self.canonical_text("skills/iterm-seats/SKILL.md")
        self.check_instructions(text)
        for current, old in ((self.row[0], self.old_row), (self.row[-1], self.old_path)):
            with self.subTest(old=old), self.assertRaises(AssertionError):
                self.check_instructions(text.replace(current, old))


class TestShipped(KitTreeCase):
    def test_skill_ships_in_every_tier(self):
        for tier in TIERS:
            with self.subTest(tier=tier):
                folder = PLUGINS / tier / "skills" / "iterm-seats"
                self.assertTrue((folder / "SKILL.md").is_file())
                self.assertTrue((folder / "iterm_seats.py").is_file())

    def test_skill_text_names_the_hold_on_held_seats(self):
        text = self.canonical_text("skills/iterm-seats/SKILL.md")
        self.assertIn("leave out every seat that another session holds now", text)
        self.assertIn("Open nothing before the operator confirms.", text)
        self.assertIn("Mode `stock` adds no flag, so the client's own permission settings decide what runs without a prompt.", text)
        self.assertIn("Tab titles and pane names follow what the shell or client sets, so the confirmation table and the printed layout are the record of which pane holds which seat.", text)


if __name__ == "__main__":
    unittest.main()
