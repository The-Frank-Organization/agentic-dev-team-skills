"""Check that the Git and PreToolUse stand-ins model the shipped act command."""

import ast
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import re
import tempfile
import time
import unittest
from unittest.mock import patch

from adapters import authority_hooks, pre_tool_use
from adapters.tests import test_authority_hooks, test_pre_tool_use
from relay_engine import act_cli, api_client, guardrail
from relay_engine.adt_cli import main
from tools.adapters.tests import act_replies

GIT = "GitHookTests"
TOOL = "Fixture"
REPLY_NAMES = {"ACT_REPLY", "CLAIM_ACT_EXIT", "CLAIM_ACT_ROW"}


def reply_findings(source, owner):
    """Locate direct reply writes, missing checks and misplaced exceptions."""
    tree = ast.parse(source)
    launcher = "setUp" if owner == GIT else "write_launcher"
    required = {"ACT_REPLY"} if owner == GIT else REPLY_NAMES
    findings = []
    methods = {}
    for cls in tree.body:
        if isinstance(cls, ast.ClassDef) and cls.name == owner:
            methods.update((node.name, node) for node in cls.body if isinstance(node, ast.FunctionDef))
    replies = [node for node in ast.walk(tree)
               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "reply"]
    if replies != [methods.get("reply")]:
        findings.append(f"1: expected only {owner}.reply")

    def members(name):
        return set(ast.walk(methods[name])) if name in methods else set()

    helper, writer = members("reply"), members(launcher)
    lookup = members("test_lookup_forms") if owner == GIT else set()
    tests = {node for cls in tree.body if isinstance(cls, ast.ClassDef)
             for method in cls.body if isinstance(method, ast.FunctionDef) and method.name.startswith("test_")
             for node in ast.walk(method)}
    called = False
    seen = set()
    marked = 0
    for node in ast.walk(tree):
        if isinstance(node, (ast.keyword, ast.Constant)):
            value = node.arg if isinstance(node, ast.keyword) else node.value
            if not isinstance(value, str):
                continue
            if value in REPLY_NAMES:
                if node in helper:
                    seen.add(value)
                else:
                    findings.append(f"2: {value} outside reply")
            elif isinstance(node, ast.Constant):
                for name in sorted(REPLY_NAMES):
                    reads = rf"""os\.environ\[(?:'{name}'|"{name}")\]|\${name}\b"""
                    if name in value and (node not in writer or name in re.sub(reads, "", value)):
                        findings.append(f"3: unexpected {name} in string")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "reply":
            if node in tests and isinstance(node.func.value, ast.Name) and node.func.value.id == "self":
                called = True
            for keyword in node.keywords:
                if keyword.arg == "malformed":
                    marked += 1
                    if node not in lookup or not (isinstance(keyword.value, ast.Constant)
                                                  and keyword.value.value is True):
                        findings.append("5: expected literal True in test_lookup_forms")
    for name in sorted(required - seen):
        findings.append(f"2: missing {name} in reply")
    if not called:
        findings.append("4: no self.reply call in a test")
    if marked != (1 if owner == GIT else 0):
        findings.append(f"5: {marked} marked calls in {owner}")
    return findings


class ActContractTests(unittest.TestCase):
    def test_exit_pairs(self):
        check = act_replies.check_reply
        for outcome, status in act_cli._EXITS.items():
            with self.subTest(outcome=outcome):
                self.assertIsNone(check(status, {"outcome": outcome}))
                with self.assertRaisesRegex(AssertionError, "present in act._EXITS"):
                    check(status, {"outcome": outcome}, malformed=True)
        for status in ("hang", "crash", 0):
            self.assertIsNone(check(status, None))
        self.assertIsNone(check(0, {"outcome": "seat"}, malformed=True))
        for status, row, marked in [
            (0, {"outcome": "seat"}, False), (3, {"outcome": "allow"}, False),
            (False, {"outcome": "allow"}, False), (False, {"outcome": "seat"}, True),
            (0, {}, False), (0, "allow", False), (0, {"outcome": []}, False),
            (0, {"outcome": "usage"}, True), (0, None, True),
        ]:
            with self.subTest(status=status, row=row, marked=marked):
                with self.assertRaises(AssertionError) as caught:
                    check(status, row, malformed=marked)
                self.assertIn(repr((status, row.get("outcome") if isinstance(row, dict) else None)),
                              str(caught.exception))
        with patch.dict(act_cli._EXITS, seat=0):
            with self.assertRaisesRegex(AssertionError, "present in act._EXITS"):
                check(0, {"outcome": "seat"}, malformed=True)

    def test_reply_helpers_check_before_they_write(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        allow = {"outcome": "allow"}
        default = [0, allow]
        override = [3, {"outcome": "no-seat"}]
        bad = [3, allow]
        for case in ("Git default", "Git host override", "tool hook"):
            with self.subTest(case=case):
                tool = case == "tool hook"
                host = case == "Git host override"
                fixture = test_pre_tool_use.Fixture() if tool else test_authority_hooks.GitHookTests()
                fixture.env = {"OTHER": "keep"}
                fixture.trace = folder / "trace"
                traces = [fixture.trace]
                if tool:
                    fixture.claim_trace = folder / "claim"
                    traces.append(fixture.claim_trace)
                for trace in traces:
                    trace.write_bytes(b"old")
                hosts = {"codex": override} if host else {}
                fixture.reply(*default, **hosts)
                expected = {"OTHER": "keep"}
                if tool:
                    expected.update(ACT_REPLY=json.dumps(default), CLAIM_ACT_EXIT="0",
                                    CLAIM_ACT_ROW=json.dumps(allow))
                else:
                    expected["ACT_REPLY"] = json.dumps({"default": default, **hosts})
                self.assertEqual(fixture.env, expected, "step 1: environment")
                for trace in traces:
                    self.assertFalse(trace.exists(), "step 1: trace")

                for trace in traces:
                    trace.write_bytes(b"keep")
                with self.assertRaisesRegex(AssertionError, "unclassified stand-in reply"):
                    if host:
                        fixture.reply(*default, codex=bad)
                    else:
                        fixture.reply(*bad)
                self.assertEqual(fixture.env, expected, "step 3: environment")
                for trace in traces:
                    self.assertEqual(trace.read_bytes(), b"keep", "step 3: trace")

    def test_every_reply_uses_the_helper(self):
        for module, owner in [(test_authority_hooks, GIT), (test_pre_tool_use, TOOL)]:
            with self.subTest(module=module.__name__):
                self.assertEqual(reply_findings(Path(module.__file__).read_text(), owner), [])

        git = """
class GitHookTests:
    def setUp(self):
        script = "read = os.environ['ACT_REPLY']"
    def reply(self):
        env["ACT_REPLY"] = value
    def test_lookup_forms(self):
        self.reply(0, row, malformed=True)
"""
        tool = """
class Fixture:
    def write_launcher(self):
        script = "echo $CLAIM_ACT_ROW $CLAIM_ACT_EXIT"
    def reply(self):
        env.update(ACT_REPLY=value, CLAIM_ACT_ROW=row, CLAIM_ACT_EXIT=status)
    def test_host_inputs(self):
        self.reply(0, row)
"""
        for source, owner in [(git, GIT), (tool, TOOL)]:
            with self.subTest(good=owner):
                self.assertEqual(reply_findings(source, owner), [])
        direct = 'env["ACT_REPLY"] = value'
        extra = "        self.reply(0, row, malformed=True)\n"
        outside = "2: ACT_REPLY outside reply"
        with self.subTest(case="duplicate in owner"):
            self.assertEqual(reply_findings(git + "    def reply(self): pass", GIT), [
                "1: expected only GitHookTests.reply",
                "2: ACT_REPLY outside reply",
                "2: missing ACT_REPLY in reply",
            ])
        for case, owner, source, finding in [
            ("override", GIT, git + "class Child(GitHookTests):\n    def reply(self): pass",
             "1: expected only GitHookTests.reply"),
            ("test write", GIT, git + "        " + direct, outside),
            ("launcher write", GIT, git.replace("script =", direct + "\n        script ="), outside),
            ("keyword", GIT, git + "        env.update(ACT_REPLY=value)", outside),
            ("missing", TOOL, tool.replace(", CLAIM_ACT_EXIT=status", ""), "2: missing CLAIM_ACT_EXIT in reply"),
            ("test string", GIT, git + '        script = "echo $ACT_REPLY"', "3: unexpected ACT_REPLY in string"),
            ("launcher string", TOOL, tool.replace("$CLAIM_ACT_EXIT", "CLAIM_ACT_EXIT=0"),
             "3: unexpected CLAIM_ACT_EXIT in string"),
            ("no call", TOOL, tool.replace("self.reply(0, row)", "pass"), "4: no self.reply call in a test"),
            ("twice", GIT, git + extra, "5: 2 marked calls in GitHookTests"),
            ("computed", GIT, git.replace("True", "bool(row)"), "5: expected literal True in test_lookup_forms"),
            ("unmarked", GIT, git.replace(", malformed=True", ""), "5: 0 marked calls in GitHookTests"),
        ]:
            with self.subTest(case=case):
                self.assertEqual(reply_findings(source, owner), [finding])

    def hook_argument_lists(self):
        """Capture each command at the hook's launch boundary, without running it."""
        host, session = "codex", "contract-session"
        who = authority_hooks.Who("none", host, session)
        seated = authority_hooks.Who("seat", host, session, "contract-seat", "fixture.implementer")
        home, checkout = Path.cwd(), str(Path.cwd())
        ref, head = "refs/heads/topic", "a" * 40
        push = guardrail.Match("protected-push", ref=ref)
        unparsed = guardrail.Match("protected-push")
        merge = guardrail.Match("pr-merge", repository="fixture/project", pr=41, head=head)
        deadline = authority_hooks.Deadline(time.monotonic(), 60)

        def git_ask(effect, **kwargs):
            authority_hooks._ask(home, deadline, effect, ref, host, session, **kwargs)

        def pre_ask(person, row, action, cwd=checkout):
            pre_tool_use._ask(person, row, action, cwd, home, {}, deadline)

        # Only the separate target measurement is synthetic here.
        cases = {
            "git commit with record": lambda: git_ask("commit", seat=seated.seat_id, head=head),
            "git commit without record": lambda: git_ask("commit", head=head),
            "git lookup": lambda: git_ask("lookup"),
            "pre lookup": lambda: pre_ask(who, push, "lookup"),
            "pre lookup empty ref": lambda: pre_ask(who, unparsed, "lookup"),
            "pre lookup empty checkout": lambda: pre_ask(who, push, "lookup", ""),
            "pre lookup both empty": lambda: pre_ask(who, unparsed, "lookup", ""),
            "pre merge without record": lambda: pre_ask(who, merge, "probe-merge"),
            "pre merge with record": lambda: pre_ask(seated, merge, "ask-seat"),
        }
        lists = {}
        with patch.object(pre_tool_use, "read_target", return_value="main"):
            for name, ask in cases.items():
                with patch.object(authority_hooks, "run_act") as launch:
                    ask()
                launch.assert_called_once()
                (argv,), kwargs = launch.call_args
                lists[name] = [*argv, "--deadline-ms", str(kwargs["deadline_ms"])]
        return lists

    def check_arguments(self, argv, parser_module=act_cli):
        # Run the real parser and argument validation. Stop at the API boundary.
        out, err = io.StringIO(), io.StringIO()
        refusal = api_client.LocalRefusal("ready_file_invalid")
        with redirect_stdout(out), redirect_stderr(err), patch.object(
            parser_module, "_connect", side_effect=refusal
        ) as connect:
            code = main(["act", *argv], groups=(parser_module.act_group(self.fail),))
        self.assertEqual(err.getvalue(), "")
        self.assertEqual((code, json.loads(out.getvalue())["outcome"]), (4, "unavailable"), argv)
        connect.assert_called_once()

    def test_hook_arguments(self):
        for name, argv in self.hook_argument_lists().items():
            with self.subTest(name=name):
                self.check_arguments(argv)
