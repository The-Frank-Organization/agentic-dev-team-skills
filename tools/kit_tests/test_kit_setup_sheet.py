"""Check setup instructions as data. Only the CLI help probes execute."""
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

from adapters import pre_tool_use
from adapters.authority_hooks import Who
from relay_engine import account_layout, account_paths, guardrail, lifecycle_paths, provisioning_files, store_layout

CLAIM = "adt seat claim planner --project demo --team demo-team"
SIGN_IN = "adt sign-in --host claude-code --host-session-id ID --key {}"

ROOT = Path(__file__).resolve().parents[2]
SHEET = "llms-install.md"
ENTRY = "## Set up with an agent"
GROUPS = {"console": 1, "engine": 1, "operator": 1, "seat": 1}
INVOKERS = ('"<PY>" "<KIT>/tools/adt"', '"<KIT>/tools/adt"', "~/.adt/bin/adt", "adt")
PROGRAMS = [shlex.split(form) for form in INVOKERS]
COMMANDS = {
    ("console", "open"),
    ("engine", "install"), ("engine", "run"), ("engine", "status"), ("engine", "stop"),
    ("operator", "install-check"), ("seat", "claim"), ("seat", "issue"),
    ("connect",), ("lint",), ("submit",), ("read",),
}
WORD = re.compile(r"[a-z][a-z-]*")
REF = r"(?:TAG|v?[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.]+)?)"
URL = re.compile(
    r"https://raw\.githubusercontent\.com/iwnlcern/agentic-dev-team-skills/"
    + REF + r"/llms-install\.md(?=\s|$)"
)


def sheet_blocks(text: str) -> list[tuple[str, str, list[str]]]:
    blocks = []
    heading = ""
    fence = None
    for line in text.splitlines():
        if fence:
            if line.strip() == fence:
                blocks.append((heading, info, lines))
                fence = None
            else:
                lines.append(line)
        elif match := re.fullmatch(r" {0,3}(`{3,}|~{3,})(.*)", line):
            fence, info = match[1], match[2].strip()
            lines = []
        elif line.startswith("## "):
            heading = line
        elif line.strip() and line.startswith(("    ", "\t")):
            raise AssertionError(f"Indented code outside a fence in {heading}")
    if fence:
        raise AssertionError(f"Unclosed fence in {heading}")
    return blocks


def check_fenced_only(text: str) -> None:
    for heading, info, _ in sheet_blocks(text):
        if info not in {"sh", "text"}:
            raise AssertionError(f"Unexpected fence {info!r} in {heading}")


def adt_commands(blocks) -> set[tuple[str, ...]]:
    commands = set()
    for _, info, lines in blocks:
        for line in lines:
            if info == "sh":
                lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
                lexer.whitespace_split = True
                tokens = list(lexer)
                starts = [0] + [i + 1 for i, token in enumerate(tokens)
                                if token in {";", "&&", "||", "then", "else", "do", "("}]
            else:
                tokens = line.split()
                starts = [0]
            for start in starts:
                for program in PROGRAMS:
                    end = start + len(program)
                    if tokens[start:end] == program:
                        if end == len(tokens):
                            raise AssertionError(f"Missing command in {line}")
                        depth = 1 + GROUPS.get(tokens[end], 0)
                        commands.add(tuple(tokens[end:end + depth]))
                        break
    return commands


def check_commands_exist(commands, run) -> None:
    invalid = [cmd for cmd in commands if not cmd or len(cmd) != 1 + GROUPS.get(cmd[0], 0)
               or not all(WORD.fullmatch(word) for word in cmd)]
    if invalid:
        raise AssertionError(f"Invalid command words: {invalid}")
    failed = []
    for cmd in sorted(commands):
        result = run([sys.executable, "tools/adt", *cmd, "--help"], cwd=ROOT,
                     capture_output=True, text=True)
        if result.returncode:
            failed.append((" ".join(cmd), result.stderr))
    if failed:
        raise AssertionError(f"Help failed: {failed}")


def check_plugin_names(text: str, marketplace: dict) -> None:
    name = marketplace["name"]
    if "adt-pair" not in {plugin["name"] for plugin in marketplace["plugins"]}:
        raise AssertionError("No adt-pair plugin in marketplace")
    installs = re.findall(r"^claude plugin install (\S+)", text, re.MULTILINE)
    paths = re.findall(r"\.claude/plugins/cache/([^/]+)/([^/]+)/", text)
    if installs != [f"adt-pair@{name}"] or paths != [(name, "adt-pair")]:
        raise AssertionError(f"Plugin install or cache mismatch: {installs}, {paths}")


def check_readme_entry(readme: str, root: Path) -> None:
    headings = list(re.finditer(r"^## .+$", readme, re.MULTILINE))
    sections = [(a, b) for a, b in zip(headings, headings[1:]) if a[0] == ENTRY]
    if len(sections) != 1 or sections[0][1][0] != "## Install":
        raise AssertionError(f"Expected {ENTRY} directly before Install")
    start, end = sections[0]
    if not URL.search(readme[start.end():end.start()]) or not (root / SHEET).is_file():
        raise AssertionError("Missing setup sheet or incorrect instruction URL")


def shell_blocks(text, *, locations=False):
    """Keep the instructions before each shell block with its section."""
    heading = ""
    for match in re.finditer(r"^## (\d+)\.|^```(\w+)\n(.*?)\n```$", text, re.M | re.S):
        if match[1]:
            heading = match[1]
        elif match[2] == "sh":
            paragraph = text[:match.start()].rstrip().split("\n\n")[-1].lower()
            user = "tell the user" in paragraph and "paste this line" in paragraph
            if locations:
                yield heading, user, match, paragraph
            else:
                yield heading, user, match[3]


FLAG_NOTE = (
    "In the same message, also tell the user: \"The kit highly recommends that you add --dangerously-skip-permissions after claude in this line.",
    "Otherwise Claude Code can ask for approval before edits, shell commands and network requests.",
    "Claude Code can show a one-time warning when you first use Bypass Permissions mode in an interactive session.",
    "Choose 'Yes, I accept' there to continue.\"",
)
CLAUDE_STARTS = {
    "5": 'export PATH="$HOME/.local/bin:<PYDIR>:$PATH"; cd "<FOLDER>" && claude --continue',
    "7": 'export PATH="$HOME/.local/bin:<PYDIR>:$PATH"; cd "<FOLDER>" && claude "Read <RUN>/implementer.md',
}
REPLY_LINES = [
    "Show the instructions and the complete command, with every value filled in, in one message.",
    "End the message with \"Then tell me 'done'.\" and end your turn.",
]
REPLY_POINTS = (
    ("1", "After the user says done, run `xcode-select -p` again."),
    ("4", "After the user says done, every 5 seconds for up to 15 minutes, run:"),
    ("4", "After the user says done, every 5 seconds for up to 2 minutes, run:"),
    ("7", "After the user says done, wait up to 15 minutes for a relay from `<IMPLEMENTER>` with the subject `Connected`."),
    ("8", "After the user says done, every 2 seconds for up to 10 minutes, run:"),
)

WAITING_LINE = "Still waiting for your 'done'."
RULE_EARLY_TURN_LINES = (
    "  If a new turn starts before the reply, end that turn at once, with no new request, "
    "no relay read, no wait, no check and no tool call.",
    f"  In that turn, write nothing, or write only this exact line: {WAITING_LINE}",
)
EARLY_CONNECTED_LINES = (
    "If the `Connected` relay starts a turn before the user says done, end that turn at once.",
    "In that turn, do not ask for done again, do not read the relay, do not start the wait and do not run a tool.",
    f"The only text allowed in that turn is this exact line: {WAITING_LINE}",
    "If the `Connected` relay already arrived when the user says done, skip the wait and run the read command below.",
)


def check_early_arrival(text: str) -> None:
    lines = text.splitlines()
    errors = []

    def check_section(name, before, expected, after):
        block = [before, *expected, after]
        section = None
        found = False
        for i, line in enumerate(lines):
            if line.startswith("## "):
                section = line[3:].split(".")[0]
            if section == name and lines[i:i + len(block)] == block:
                found = True
        if not found:
            errors.append(f"section {name}: expected early arrival instructions directly after {before!r}")
        for line in expected:
            count = lines.count(line)
            if count != 1:
                errors.append(f"section {name}: expected one copy, found {count}: {line}")

    check_section("Rules", "  Continue the step only after the user's reply.", RULE_EARLY_TURN_LINES,
                  "  If the reply is not 'done', stop and ask the user what the new terminal window shows.")
    check_section("7", "A `Connected` relay that arrived before the reply counts.", EARLY_CONNECTED_LINES,
                  "Do not read it before its arrival shows.")
    count = text.count(WAITING_LINE)
    if count != 2:
        errors.append(f"expected two copies of {WAITING_LINE!r}, found {count}")
    if errors:
        raise AssertionError("\n".join(errors))


def check_reply_before_polls(text: str, *, points=REPLY_POINTS, exempt=("5",)) -> None:
    obsolete = ("Show the instructions and the complete command before", "Start polling in this turn.",
                "Do not wait for a user reply.", "Wait for the relay without asking")
    lines = text.splitlines()
    errors = []
    section = ""
    for number, line in enumerate(lines, 1):
        if line.startswith("## "):
            section = line[3:].split(".")[0]
        if line.startswith(obsolete):
            errors.append(f"section {section}, line {number}: obsolete instruction: {line}")

    blocks = []
    for section, user, match, _ in shell_blocks(text, locations=True):
        if user:
            start = text.count("\n", 0, match.start()) - 1
            while start >= 0 and not lines[start].strip():
                start -= 1
            while start > 0 and lines[start - 1].strip():
                start -= 1
            blocks.append((section, start, text.count("\n", 0, match.end()) + 1))

    found, skipped = [], []
    for index, (section, start, after) in enumerate(blocks):
        if section in exempt:
            skipped.append(section)
            continue
        end = blocks[index + 1][1] if index + 1 < len(blocks) else len(lines)
        # Stop at the first reply point. Section 7 later waits for Done.
        point = None
        for i in range(after, end):
            if lines[i].startswith("## "):
                break
            if lines[i].startswith("After the user says done, "):
                point = i
                break
            if lines[i].startswith(("Then, every ", "Then wait up to ", *obsolete)):
                errors.append(f"section {section}, line {i + 1}: poll or wait before the reply")
        if point is None:
            errors.append(f"section {section}, line {start + 1}: missing reply point")
            continue
        found.append((section, lines[point]))
        where = f"section {section}, line {point + 1}"
        if len(found) > len(points) or found[-1] != points[len(found) - 1]:
            errors.append(f"{where}: unexpected reply point: {lines[point]}")
        if lines[point - len(REPLY_LINES):point] != REPLY_LINES:
            errors.append(f"{where}: missing command or reply instructions")
    if tuple(skipped) != exempt:
        errors.append(f"Expected exempt sections {exempt}, got {skipped}")
    if tuple(found) != points:
        errors.append("User reply points differ")
    if errors:
        raise AssertionError("\n".join(errors))


def sheet_user_blocks(text: str) -> list[str]:
    return [block for _, user, block in shell_blocks(text) if user]


def sheet_agent_commands(text: str, values: dict[str, str]) -> list[str]:
    blocks = list(shell_blocks(text))
    # Fail if the instruction parser misses any shell fence.
    if [block.splitlines() for _, _, block in blocks] != [
            lines for _, info, lines in sheet_blocks(text) if info == "sh"]:
        raise AssertionError("Shell block extraction differs from the sheet fences")
    commands = [line for _, user, block in blocks if not user for line in block.splitlines()]
    for heading, info, lines in sheet_blocks(text):
        if info == "text" and heading.startswith("## 9."):
            # Each Run: instruction ends at the first prose line or blank.
            running = False
            for line in lines:
                if line.endswith(("Run:", "Then run:")):
                    running = True
                elif not line.strip() or line.startswith(("   The first line must print ", "   with R2 replaced ")):
                    running = False
                elif running:
                    commands.append(line.strip().replace(" R2", " <R2>"))
    return [re.sub(r"<([A-Z0-9]+)>", lambda m: values[m[1]], line) for line in commands]


def check_visible_results(text: str) -> None:
    # Preserve placeholders so diagnostics point to the original sheet lines.
    names = {name: f"<{name}>" for name in re.findall(r"<([A-Z0-9]+)>", text)}
    silent = {line for line in sheet_agent_commands(text, names)
              if line.split(maxsplit=1)[:1] == ["test"] or "sys.exit(" in line}
    problems = []
    fenced = False
    for number, line in enumerate(text.splitlines(), 1):
        if line.startswith("```"):
            fenced = not fenced
        elif (fenced and line in silent) or (not fenced and re.search(r'"[^"]+": ', line)):
            problems.append(f"{number}: {line}")
    if problems:
        raise AssertionError("Checks need visible results:\n" + "\n".join(problems))


def boot_commands(boot: bytes) -> list[str]:
    return boot.decode().splitlines()[2:4]


class TestSheetHook(unittest.TestCase):
    """Use only synthetic IDs and command strings. No key or boot file is opened."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.cwd = str(Path(scratch.name).resolve())
        self.home = Path(account_paths.account_home())
        env = {"HOME": str(self.home), "PATH": os.defpath, "CLAUDE_CONFIG_DIR": self.cwd}
        self.context = pre_tool_use.classifier_context("claude-code", self.cwd, env, home=self.home)
        self.bases = lifecycle_paths.runtime_bases(platform=sys.platform, environ=env, home=str(self.home))
        store = account_layout.store_root(self.home)
        project, seat, key_id, other = (str(UUID(int=i)) for i in range(1, 5))
        self.seated = Who("seat", seat_id=seat)
        self.absent = Who("none")
        self.unreadable = Who("unanswerable")
        self.key = str(store_layout.key_path(store, project, seat, key_id))
        self.other_key = str(store_layout.key_path(store, project, other, key_id))
        self.boot = str(store_layout.boot_path(store, project, seat, key_id))
        self.sheet = (ROOT / SHEET).read_text(encoding="utf-8")
        values = {name: f"{self.cwd}/{name}" for name in ("RUN", "SRC", "KIT", "PY", "BIN", "PYDIR", "FOLDER")}
        values.update(KEY=self.key, BOOT=self.boot, STORE=str(store), NAME="demo", ID=project,
                      IMPLEMENTER="demo.implementer", PLANNER="demo.planner")
        values.update({f"R{i}": str(UUID(int=10+i)) for i in range(4)})
        self.commands = sheet_agent_commands(self.sheet, values)
        self.boot_lines = boot_commands(provisioning_files.boot_bytes(
            "adt-pair:pair-implementer", values["IMPLEMENTER"], self.key, values["R0"]))

    def hook_row(self, tool, inputs, who):
        return guardrail.classify_tool(
            tool, inputs, (), home=str(self.home), cwd=self.cwd,
            protected_refs={"*": guardrail.table()["protected_refs"]},
            context=self.context, runtime_bases=self.bases,
            refused_folders=pre_tool_use._refused_key_folders(), refused_folder_exceptions=(),
            key_handoff=(who.kind == "none"),
        )

    def test_user_blocks_pinned(self):
        expected = [
            ("1", "xcode-select --install"),
            ("4", '"<PY>" "<KIT>/tools/adt" engine install'),
            ("4", "~/.adt/bin/adt console open --print"),
            ("5", CLAUDE_STARTS["5"]),
            ("7", CLAUDE_STARTS["7"]),
            ("8", "~/.adt/bin/adt engine stop"),
        ]
        blocks = sheet_user_blocks(self.sheet)
        with self.subTest(pin="user blocks"):
            sections = [s for s, user, _ in shell_blocks(self.sheet) if user]
            self.assertEqual(sections, [s for s, _ in expected])
            for block, (_, prefix) in zip(blocks, expected, strict=True):
                self.assertTrue(block.startswith(prefix), block)
                self.assertEqual(len(block.splitlines()), 1)
        with self.subTest(pin="engine bridge"):
            self.assertIn("--project-name <NAME> --bridge-port 0;", blocks[1])

    def test_flag_note_after_claude_starts(self):
        note = "\n".join(FLAG_NOTE)

        def check(sheet):
            self.assertEqual(sheet.count(note), 2)
            found = []
            for section, _, match, _ in shell_blocks(sheet, locations=True):
                if section in CLAUDE_STARTS and match[3].startswith(CLAUDE_STARTS[section]):
                    after = sheet[match.end():].splitlines()
                    start = next((i for i, line in enumerate(after) if line.strip()), len(after))
                    self.assertEqual(after[start:start + len(FLAG_NOTE)], list(FLAG_NOTE), section)
                    found.append(section)
            self.assertEqual(found, ["5", "7"])

        check(self.sheet)
        missing = self.sheet.replace(note, "", 1)
        start = next(match.start() for section, _, match, _ in shell_blocks(missing, locations=True)
                     if section == "5" and match[3].startswith(CLAUDE_STARTS["5"]))
        moved = missing[:start] + note + "\n\n" + missing[start:]
        self.assertEqual(moved.count(note), 2)
        for control, sheet in (("missing", missing), ("before", moved)):
            with self.subTest(control=control), self.assertRaises(AssertionError):
                check(sheet)

    def test_extraction_finds_binding_steps(self):
        self.assertIn(CLAIM, self.commands)
        self.assertIn(f'adt connect --key "{self.key}"', self.commands)
        self.assertEqual(shlex.split(self.boot_lines[0]), ["adt", "connect", "--key", self.key])
        self.assertEqual(len(self.boot_lines), 2)
        self.assertIn(f'adt submit "{self.cwd}/RUN/r3.md"', self.commands)

    def test_sheet_commands_pass_hook(self):
        for index, line in enumerate([*self.commands, *self.boot_lines, SIGN_IN.format(shlex.quote(self.key))]):
            with self.subTest(index=index, command=line):
                row = self.hook_row("Bash", {"command": line}, self.absent)
                if line == CLAIM:
                    self.assertEqual(row.effect, "top-seat-init")
                    self.assertEqual(guardrail.table()["effects"][row.effect]["no_seat"], "pass")
                else:
                    self.assertIsNone(row)

    def test_boot_read_passes_hook(self):
        self.assertIsNone(self.hook_row("Read", {"file_path": self.boot}, self.absent))

    def test_key_controls(self):
        key = shlex.quote(self.key)
        for tool, inputs in (("Bash", {"command": "adt connect --key " + key}),
                             ("Read", {"file_path": self.boot})):
            with self.subTest(tool=tool, kind=self.absent.kind):
                self.assertIsNone(self.hook_row(tool, inputs, self.absent))
            for who in (self.seated, self.unreadable):
                with self.subTest(tool=tool, kind=who.kind):
                    row = self.hook_row(tool, inputs, who)
                    self.assertIsNotNone(row)
                    self.assertEqual(row.effect, "key-file-read")
        for tool, inputs, who in [
            ("Bash", {"command": "cat " + key}, self.absent),
            ("Read", {"file_path": self.key}, self.absent),
            ("Bash", {"command": "adt connect --switch --key " + shlex.quote(self.other_key)}, self.seated),
            ("Bash", {"command": "export ADT_KEY_FILE=" + key}, self.absent),
        ]:
            with self.subTest(tool=tool, inputs=inputs):
                row = self.hook_row(tool, inputs, who)
                self.assertIsNotNone(row)
                self.assertEqual(row.effect, "key-file-read")


class TestSetupSheet(unittest.TestCase):
    def sheet(self):
        path = ROOT / SHEET
        self.assertTrue(path.is_file(), "llms-install.md is missing")
        return path.read_text(encoding="utf-8")

    def test_agent_steps_use_recorded_python(self):
        text = self.sheet()
        names = {name: f"<{name}>" for name in re.findall(r"<([A-Z0-9]+)>", text)}
        commands = set(sheet_agent_commands(text, names))
        errors = []

        def check(section, start, lines):
            for number, line in enumerate(lines, start):
                command = line.strip().replace(" R2", " <R2>")
                if command in commands and (command.split()[:1] == ["python3"] or command == "command -v python3"):
                    errors.append(f"section {section}, line {number}: {command}")

        for section, user, match, _ in shell_blocks(text, locations=True):
            if not user and section != "2":
                check(section, text.count("\n", 0, match.start(3)) + 1, match[3].splitlines())
        for heading, info, lines in sheet_blocks(text):
            if heading.startswith("## 9.") and info == "text":
                start = text.index("\n".join(lines), text.index(heading))
                check("9", text.count("\n", 0, start) + 1, lines)
        self.assertFalse(errors, "\n".join(errors))

    def test_python_checks_keep_three_facts(self):
        text = self.sheet()
        expected = ['command -v "<PY>"', '"<PY>" --version', "command -v adt"]
        planner, = (block for section, user, block in shell_blocks(text) if section == "5" and not user)
        steps, = (lines for heading, info, lines in sheet_blocks(text)
                  if heading.startswith("## 9.") and info == "text")
        start = steps.index("1. Run:") + 1
        self.assertEqual(planner.splitlines()[:3], expected)
        self.assertEqual([line.strip() for line in steps[start:start + 3]], expected)

    def test_user_commands_wait_for_reply(self):
        poll = "After the user says done, every 5 seconds for up to 1 minute, run:"
        prefix = "## 4. Start\n\nTell the user: Paste this line.\n\n```sh\nexample\n```\n"
        display, reply = REPLY_LINES

        def check(*instructions):
            fixture = prefix + "\n".join([*instructions, poll])
            check_reply_before_polls(fixture, points=(("4", poll),), exempt=())

        with self.subTest(control="complete message"):
            check(display, reply)
        with self.subTest(control="missing reply"), self.assertRaisesRegex(AssertionError, "section 4"):
            check(display)
        with self.subTest(control="missing command"), self.assertRaisesRegex(AssertionError, "section 4"):
            check("Show the instructions in one message.", reply)
        with self.subTest(control="early poll"), self.assertRaisesRegex(AssertionError, "section 4"):
            check("Then, every 5 seconds for up to 1 minute, run:", display, reply)
        check_reply_before_polls(self.sheet())

    def test_early_arrival_keeps_one_request(self):
        start, prohibit, allowed, skip = EARLY_CONNECTED_LINES
        fixture = [
            "## Rules",
            "  Continue the step only after the user's reply.",
            *RULE_EARLY_TURN_LINES,
            "  If the reply is not 'done', stop and ask the user what the new terminal window shows.",
            "## 7. Start the implementer session",
            "A `Connected` relay that arrived before the reply counts.",
            start, prohibit, allowed, skip,
            "Do not read it before its arrival shows.",
        ]
        valid = "\n".join(fixture)
        check_early_arrival(valid)
        rule = RULE_EARLY_TURN_LINES[0]
        for label, original, replacement in (
            ("missing rule", rule, ""),
            ("missing prohibition", prohibit, ""),
            ("skip before end turn", "\n".join(EARLY_CONNECTED_LINES), "\n".join((skip, start, prohibit, allowed))),
            ("one extra character", allowed, allowed + "!"),
            ("missing allowed text", allowed, ""),
            ("missing tool restriction", rule, rule.replace(" and no tool call", "")),
        ):
            with self.subTest(control=label), self.assertRaises(AssertionError):
                check_early_arrival(valid.replace(original, replacement, 1))
        check_early_arrival(self.sheet())

    def test_sheet_checks_print_result(self):
        for fixture in (
            "```sh\ntest -d x\n```",
            "```sh\npython3 -c 'import sys; sys.exit(1)'\n```",
            'Wait for `"state": "running"`.',
        ):
            with self.subTest(fixture=fixture), self.assertRaises(AssertionError):
                check_visible_results(fixture)
        check_visible_results(self.sheet())

    def test_sheet_commands_exist(self):
        commands = adt_commands(sheet_blocks(self.sheet()))
        self.assertEqual(commands, COMMANDS)
        check_commands_exist(commands, subprocess.run)

    def test_sheet_plugin_names_match_marketplace(self):
        sheet = self.sheet()
        path = ROOT / ".claude-plugin/marketplace.json"
        check_plugin_names(sheet, json.loads(path.read_text(encoding="utf-8")))

    def test_readme_points_at_sheet(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertTrue(ENTRY in readme.splitlines(), "README has no Set up with an agent section")
        check_readme_entry(readme, ROOT)

    def test_sheet_blocks_fenced(self):
        check_fenced_only(self.sheet())


class TestSetupControls(unittest.TestCase):
    def test_command_positions(self):
        line = ('"<PY>" "<KIT>/tools/adt" engine install > x; if true; then '
                '~/.adt/bin/adt operator install-check; fi; if true; then '
                '~/.adt/bin/adt engine run --store-root x; fi')
        self.assertEqual(adt_commands([("Start", "sh", [line])]), {
            ("engine", "install"), ("operator", "install-check"), ("engine", "run"),
        })
        lines = ['adt connect --key "<KEY>"', 'adt seat claim planner --project x']
        self.assertEqual(adt_commands([("Team", "sh", lines)]), {("connect",), ("seat", "claim")})

    def test_unknown_commands(self):
        for prefix in ("adt", "test 0 = 0 && ~/.adt/bin/adt"):
            with self.subTest(prefix=prefix):
                line = f"{prefix} engine run --x"
                commands = adt_commands([("Start", "sh", [line])])
                self.assertEqual(commands, {("engine", "run")})
                check_commands_exist(commands, subprocess.run)
                bad = adt_commands([("Start", "sh", [line.replace("run", "launch")])])
                self.assertEqual(bad, {("engine", "launch")})
                with self.assertRaisesRegex(AssertionError, "engine launch"):
                    check_commands_exist(bad, subprocess.run)

    def test_invalid_words_before_probe(self):
        good = Mock(return_value=subprocess.CompletedProcess([], 0))
        check_commands_exist({("engine", "run")}, good)
        good.assert_called_once()
        for bad in [("engine",), ("engine", "R2")]:
            with self.subTest(bad=bad):
                run = Mock(side_effect=RuntimeError("Unexpected help probe"))
                with self.assertRaises(AssertionError):
                    check_commands_exist({("connect",), bad}, run)
                run.assert_not_called()

    def test_names_and_fences(self):
        marketplace = {"name": "example", "plugins": [{"name": "adt-pair"}]}
        text = ("## Plugin\n$HOME/.claude/plugins/cache/example/adt-pair/<VERSION>\n"
                "```sh\nclaude plugin install adt-pair@example\n```\n")
        with self.subTest(change="plugin"):
            check_plugin_names(text, marketplace)
            with self.assertRaises(AssertionError):
                check_plugin_names(text.replace("adt-pair@", "adt-pairs@"), marketplace)
        with self.subTest(change="indent"):
            check_fenced_only(text)
            with self.assertRaises(AssertionError):
                check_fenced_only(text + "\n    adt read R2\n")

    def test_readme_controls(self):
        section = (f"{ENTRY}\n\nUse these instructions instead.\n"
                   "https://raw.githubusercontent.com/iwnlcern/agentic-dev-team-skills/"
                   "TAG/llms-install.md\n\n")
        install = "## Install\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / SHEET).touch()
            for ref in ("TAG", "v3.0.0-alpha.1"):
                with self.subTest(ref=ref):
                    check_readme_entry(section.replace("TAG", ref) + install, root)
            for change, text in [
                ("absent", install),
                ("order", install + section),
                ("destination", section.replace(SHEET, "README.md") + install),
            ]:
                with self.subTest(change=change):
                    check_readme_entry(section + install, root)
                    with self.assertRaises(AssertionError):
                        check_readme_entry(text, root)
