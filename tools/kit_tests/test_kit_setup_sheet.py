"""Check setup instructions as data. Only the CLI help probes execute."""
import json
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[2]
SHEET = "llms-install.md"
ENTRY = "## Set up with an agent"
GROUPS = {"engine": 1, "operator": 1, "seat": 1}
INVOKERS = ('"<PY>" "<KIT>/tools/adt"', '"<KIT>/tools/adt"', "~/.adt/bin/adt", "adt")
PROGRAMS = [shlex.split(form) for form in INVOKERS]
COMMANDS = {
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


class TestSetupSheet(unittest.TestCase):
    def sheet(self):
        path = ROOT / SHEET
        self.assertTrue(path.is_file(), "llms-install.md is missing")
        return path.read_text(encoding="utf-8")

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
