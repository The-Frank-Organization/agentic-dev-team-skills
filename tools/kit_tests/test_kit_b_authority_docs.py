"""Unit 8 pins shipped authority boundaries and the reviewer decision pointer."""

import ast
from contextlib import redirect_stderr
import copy
import io
import os
import re
import runpy
import sys
from unittest.mock import patch

from test_kit_b_review import REVIEWERS
from test_kit_stage_a import KitTreeCase, PLUGINS, ROOT, TIERS, _section


BOOK = "shared/protocol.md"
GUIDE = "tools/adapters/README.md"
BOOK_HEADING = "## Authority for v3 acts"
LEGACY_COMMAND = " ".join(("tools/relay", "authority", "check"))
GUIDE_HEADING = "## Authority hooks and their limits"
CLAIM_POINTER = ("\x60CLAIM_KINDS\x60 and \x60CLAIM_CHECKS\x60 in "
                 "\x60tools/relay_engine/claims.py\x60")
BOOK_CATEGORIES = (
    "reference-transaction", "prepared", "marked", "branch", "HEAD",
    "reachability", "no local seat record", "can still be refused",
    "pre-push", "refs/heads/main", "PreToolUse",
    "gh pr merge", "REST", "GraphQL", "repo sync", "stack merge",
    "MCP", "protected-branch", "skip flags", "refused-key paths",
    "operator endpoints", "engine off", "team open",
    "confused seats", "universal enforcement", "adversarial containment",
    "exactly-once", "Authority hooks and their limits",
)
GAPS = {
    "hidden": ("scripts", "aliases", "query files"),
    "non-Git": ("non-Git client", "does not run Git hooks"),
    "hooksPath": ("core.hooksPath", "hooks_dir_elsewhere"),
    "disabled": ("disabled Git hook",),
    "workflows/browser": ("workflows", "browser merges", "no prevention"),
    "external-auto": ("externally armed", "automatic", "no prevention"),
    "after-fact": ("GitHub event records", "host transcripts", "after-the-fact"),
    "write_stdin": ("write_stdin", "does not run", "PreToolUse"),
    "push-not-merge": ("installed", "marked caller", "new commits", "protected branch",
                       "Git invokes", "gh", "API pull-request landing"),
    "script-key": ("script", "refused key file", "does not see"),
    "symlink": ("shell", "literal", "without resolving symlinks",
                "supported structured", "hook resolves"),
    "directory": ("lists", "refused folder", "does not trigger", "content-read"),
    "no-record-pass": ("one host identity", "no-record", "commit", "protected-push",
                       "pull-request merge", "passes", "no seat", "does not answer"),
    "classifier": ("classifier match", "does not prove", "hook ran"),
}


HOOK_MESSAGE = "`PreToolUse hook failed. This hook is configured to block continuation on failure.`"
INACTIVE_HOOK = (
    "A hook that was never approved or is disabled is not active and does no check, "
    "but another hook can still refuse the call."
)


def check_hook_failure(text, case):
    lines = text.splitlines()
    terms = ("0.173.0 or later", "active `PreToolUse` hook", "does not start", "times out", "Codex refuses")
    rules = [i for i, line in enumerate(lines) if all(term in line for term in terms)]
    case.assertEqual(len(rules), 1, "hook failure rule")
    case.assertEqual(text.count(HOOK_MESSAGE), 1, "fixed text")
    messages = ("The agent then sees only " + HOOK_MESSAGE, "You then see only " + HOOK_MESSAGE)
    following = rules[0] + 1
    case.assertLess(following, len(lines), "fixed text")
    case.assertIn(lines[following], messages, "fixed text")
    case.assertEqual(lines.count(INACTIVE_HOOK), 1, "inactive hook")

    failure = r"(?:fails to start|does not start|times out)"
    permission = r"(?:lets the tool call through|does not block|goes through)"
    for line in lines:
        case.assertNotRegex(line, rf"(?i){failure}.*{permission}", "contradiction")
        case.assertNotRegex(line, rf"(?i){permission}.*{failure}", "contradiction")


def check_gaps(text, case):
    for gap, terms in GAPS.items():
        with case.subTest(gap=gap):
            case.assertTrue(
                any(all(part.casefold() in line.casefold() for part in terms)
                    for line in text.splitlines()),
                f"missing limit: {gap}",
            )


def check_commit_scope(text, case):
    case.assertNotRegex(text, r"(?i)every (?:implementer )?commit[^.\n]*registered checkout")
    for term in BOOK_CATEGORIES:
        with case.subTest(category=term):
            case.assertIn(term, text)


def verify_claim_pointer(text, claims_source, case):
    match = re.search(r"`(\w+)` and `(\w+)` in `([^\n`]+\.py)`", text)
    case.assertIsNotNone(match, "reviewer has no deciding claim pointer")
    kinds, checks, path = match.groups()
    case.assertEqual(path, "tools/relay_engine/claims.py")
    tree = ast.parse(claims_source)
    request = next(node for node in tree.body
                   if isinstance(node, ast.FunctionDef)
                   and node.name == "file_verification_request")
    case.assertTrue(
        any(isinstance(node, ast.Compare) and isinstance(node.left, ast.Name)
            and node.left.id == "kind"
            and any(isinstance(op, ast.NotIn) for op in node.ops)
            and any(isinstance(x, ast.Name) and x.id == kinds for x in node.comparators)
            for node in ast.walk(request)),
        "pointed kinds do not admit the claim kind",
    )
    case.assertTrue(
        any(isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
            and node.value.id == checks and isinstance(node.slice, ast.Name)
            and node.slice.id == "kind" for node in ast.walk(request)),
        "pointed checks do not supply the verification request",
    )


CODEX_BOOT = """- In a boot pane, run the boot file's connect line exactly as written.
  Do not add a flag or connect a second time.
  Start monitor calls or inbox checks only after the boot file's last check passes.
  If a boot check fails, follow the boot stop instructions.
  Start nothing else.
- Before the first connect outside a boot pane:
  Look at the list of tools you have before you connect.
  If it has no monitor tool, run adt connect --key PATH --without-monitor-tool.
  Otherwise run adt connect --key PATH.
- Do not register or replace a resumed seat."""
CODEX_MONITOR = """  If adt connect or adt connect --doorbell prints monitor instructions, follow them.
  Check existing watches before starting another."""
CODEX_RESUME = """- After a resume or a compaction:
  Run adt connect --doorbell and do what it prints.
  Then run adt inbox <seat address> and read with adt read <relay_id> each relay you have not acted on.
  Never use adt connect --list to check the doorbell: it marks relays delivered.
  Check with adt inbox when you begin each new task, until your next arrival line shows that notices reach this chat.
- An idle Codex seat whose doorbell stops notices nothing until its next turn.
  The operator's pointer block stays the fallback."""
CODEX_RECOVERY = """  Follow the status and recovery instructions that adt connect prints.
  If a command tells you to follow the reconnect section, follow Reconnect in protocol.md."""


class TestCodexDelivery(KitTreeCase):
    def check_delivery(self, text):
        lines = text.splitlines()
        position = 0
        for label, block in (
            ("boot and X6", CODEX_BOOT),
            ("monitor", CODEX_MONITOR),
            ("resume and X4", CODEX_RESUME),
            ("recovery", CODEX_RECOVERY),
        ):
            self.assertEqual(text.count(block), 1, label)
            expected = block.splitlines()
            for line in expected:
                self.assertEqual(lines.count(line), 1, label)
            start = lines.index(expected[0])
            self.assertGreaterEqual(start, position, label)
            position = start + len(expected)
            self.assertEqual(lines[start:position], expected, label)
        self.assertNotIn("SessionStart supplies a start-the-monitor instruction", text)
        self.assertNotIn("Connect using `adt connect --key <key-path>` with your existing seat key", text)

    def test_codex_delivery(self):
        name = "shared/harness-codex.md"
        copies = self.installed_shared_copies("harness-codex.md")
        self.assertEqual(len(copies), 14)
        for path, text in {name: self.canonical_text(name), **copies}.items():
            with self.subTest(path=path):
                self.check_delivery(text)
                for line in (
                    "Input to an existing shell through `write_stdin` does not trigger `PreToolUse` again.",
                    "Git hooks still run for marked commits and pushes when installed and invoked by Git.",
                    "See `protocol.md` § Authority for v3 acts for the binding points and guide.",
                    "- Plugin-route installs ship the relay-write adapter through `hooks/hooks.json`; Codex asks to approve the hook when it or its script bytes are first encountered and again whenever they change, which includes every kit update.",
                    "- A window with no connection says `not connected — ask for your seat name and key` and rings for nothing.",
                    "  Use `adt connect --list` for the rest.",
                    "- The SessionStart hook disconnects a fresh conversation; it never connects a seat.",
                    "  The Stop drain checks undelivered `TO` rows using per-row claims; it does not watch between turns.",
                ):
                    self.assertEqual(text.splitlines().count(line), 1, line)

    def test_codex_delivery_controls(self):
        good = "\n\n".join((CODEX_BOOT, CODEX_MONITOR, CODEX_RESUME, CODEX_RECOVERY))
        self.check_delivery(good)
        boot = CODEX_BOOT.splitlines()
        for label, old, new in (
            ("boot and X6", "Otherwise run", "Instead run"),
            ("boot and X6", CODEX_BOOT, "\n".join(boot[5:9] + boot[:5] + boot[9:])),
            ("resume and X4", "compaction:\n  Run", "compaction: Run"),
            ("recovery", CODEX_RECOVERY, CODEX_RECOVERY.splitlines()[0]),
            ("resume and X4", "Run adt connect --doorbell", "Run adt connect --list"),
        ):
            with self.subTest(change=old), self.assertRaisesRegex(AssertionError, label):
                self.check_delivery(good.replace(old, new, 1))


FORMS = (
    "adt connect --doorbell",
    "adt connect --key PATH",
    "adt connect --key PATH --without-monitor-tool",
    "adt inbox <seat address>",
    "adt read <relay_id>",
)
POINTER = "the reconnect section of your role instructions"


def complete_form(form):
    # Prose can follow an instruction. An option or placeholder extends it.
    return re.compile(r"(?<![\w<>-])" + re.escape(form) + r"(?![\w<>-]| +[-<])")


class TestJoinedDelivery(KitTreeCase):
    def instructions(self):
        # Search all H1 documents. Omit the unrelated install and seat-claim
        # examples in README, which could otherwise mask a missing key form.
        readme = self.canonical_text("README.md")
        recovery = (line for line in readme.splitlines()
                    if "Reconnect in the role skill" in line
                    or "A resumed Codex session" in line
                    or "only if this chat has not run a connect command" in line)
        return "\n".join((self.canonical_text(BOOK), self.canonical_text("shared/harness-codex.md"),
                          *recovery, self.canonical_text(GUIDE), self.canonical_text("CHANGELOG.md")))

    def commands(self, text):
        found = [complete_form(form).findall(text) for form in FORMS]
        missing = [form for form, matches in zip(FORMS, found) if not matches]
        if missing:
            self.fail("missing: " + ", ".join(missing))
        return [matches[0] for matches in found]

    def test_complete_commands(self):
        text = self.instructions()
        self.assertIn("If adt connect or adt connect --doorbell", text)
        self.assertEqual(self.commands(text), list(FORMS))
        self.assertEqual([len(complete_form(form).findall(text)) for form in FORMS],
                         [6, 2, 1, 1, 1])
        for form in FORMS:
            with self.subTest(remove=form):
                self.check_removal(complete_form(form).sub("omitted", text), form)
        short = complete_form(FORMS[1])
        remaining = "\n".join(line for line in text.splitlines() if not short.search(line))
        self.assertEqual(len(complete_form(FORMS[2]).findall(remaining)), 1)
        self.check_removal(remaining, FORMS[1])

    def check_removal(self, text, form):
        with self.assertRaises(AssertionError) as failure:
            self.commands(text)
        self.assertEqual(str(failure.exception), "missing: " + form)

    def parse_command(self, parser, form):
        command = (form.replace("PATH", "/inert/example.key")
                   .replace("<seat address>", "lane-b.implementer@project-b")
                   .replace("<relay_id>", "00000000-0000-4000-8000-000000000001"))
        argv = command.split()[1:]
        with redirect_stderr(io.StringIO()) as errors:
            try:
                args = parser.parse_args(argv)
            except SystemExit as exc:
                self.assertEqual(exc.code, 2)
                self.fail(f"parser rejected {form}: {errors.getvalue()}")
        self.assertEqual(args.command, argv[0])

    def test_parser(self):
        from relay_engine import adt_cli

        # Take the launcher groups at the dispatch boundary. Never call a handler.
        with (patch.object(sys, "argv", ["adt"]), patch.object(adt_cli, "main", return_value=0) as main,
              self.assertRaises(SystemExit) as stop):
            runpy.run_path(str(ROOT / "tools/adt"), run_name="__main__")
        self.assertEqual(stop.exception.code, 0)
        main.assert_called_once()
        parser = adt_cli._parser(main.call_args.kwargs["groups"])
        commands = self.commands(self.instructions())
        for form in commands:
            self.parse_command(parser, form)

        # Remove just the option lookup in a private copy of the connect parser.
        broken = copy.deepcopy(parser)
        subcommands, = (action for action in broken._actions if action.dest == "command")
        subcommands.choices["connect"]._option_string_actions.pop("--doorbell")
        with self.assertRaisesRegex(AssertionError, "^parser rejected adt connect --doorbell:"):
            self.parse_command(broken, commands[0])
        for form in commands[1:]:
            self.parse_command(broken, form)

    def follower_lines(self):
        from adapters.tests.test_relay_monitor import ApiFollowerTests

        # Observe the actual pipe read and let the fixture check its full transcript.
        read = os.read
        lines = []

        def capture(fd, count):
            data = read(fd, count)
            if data.startswith(b"relay-monitor: armed for seat@project\n"):
                lines.extend(data.decode().splitlines())
            return data

        case = ApiFollowerTests("test_idle_sign_out_then_reconnect")
        with patch.object(os, "read", capture):
            case.debug()
        return lines

    def check_route(self, route, lines):
        self.assertTrue(lines, f"empty route: {route}")
        if route == "local_off":
            self.assertTrue(any(line.startswith("To start the doorbell, call the monitor tool with action list.")
                                for line in lines), route)
        else:
            self.assertTrue(any(POINTER in line for line in lines), f"missing pointer: {route}")

    def test_reconnect_routes(self):
        from adapters.tests.test_connect import doorbell_route_lines

        with patch.object(sys, "path", sys.path.copy()):
            self.check_route("session_not_current", self.follower_lines())
            for route in ("not_connected", "engine_off", "unknown_off", "unknown_record", "local_off"):
                lines = doorbell_route_lines(route)
                self.check_route(route, lines)
                if route == "not_connected":
                    changed = [lines[0].replace(POINTER, "another section"), *lines[1:]]
                    with self.assertRaisesRegex(AssertionError, "missing pointer: not_connected"):
                        self.check_route(route, changed)
                    with self.assertRaisesRegex(AssertionError, "empty route: not_connected"):
                        self.check_route(route, [])


class TestAuthorityDocs(KitTreeCase):
    def book_sections(self):
        yield BOOK, _section(self.canonical_text(BOOK), BOOK_HEADING)
        for path, text in self.installed_shared_copies("protocol.md").items():
            yield path, _section(text, BOOK_HEADING)

    def guide_sections(self):
        yield GUIDE, _section(self.canonical_text(GUIDE), GUIDE_HEADING)
        copies = sorted(PLUGINS.glob(f"*/{GUIDE}"))
        self.assertEqual({path.relative_to(PLUGINS).parts[0] for path in copies}, set(TIERS))
        for path in copies:
            yield path, _section(path.read_text(encoding="utf-8"), GUIDE_HEADING)

    def test_adapter_doorbell_instructions(self):
        idle = [
            "An idle Codex seat whose doorbell stops notices nothing until its next turn.",
            "The operator's pointer block stays the fallback.",
        ]
        stop = [
            "On the fork, Stop prints no re-arm instruction.",
            "To check the doorbell, run `adt connect --doorbell`.",
        ]
        copies = {GUIDE: self.canonical_text(GUIDE)}
        for tier in TIERS:
            path = f"plugins/{tier}/{GUIDE}"
            copies[path] = self.canonical_text(path)
        for path, text in copies.items():
            lines = text.splitlines()
            for line in idle + stop:
                with self.subTest(path=path, line=line):
                    self.assertEqual(lines.count(line), 1)
            with self.subTest(path=path):
                self.assertNotIn("On the fork, a connected window without a doorbell gets a conditional re-arm instruction once per absence episode.", text)
                start = lines.index("If a host cannot start a monitor, use the operator's hand-off pointer to read the exact relay.") + 1
                self.assertEqual(lines[start:start + len(idle)], idle)
                self.assertIn("\n".join(stop), text)

    def test_hook_failure_controls(self):
        rule = ("In Codex 0.173.0 or later, if the active `PreToolUse` hook does not start, "
                "times out or gives no usable answer, Codex refuses that tool call.")
        fixed = "You then see only " + HOOK_MESSAGE
        good = "\n".join((rule, fixed, INACTIVE_HOOK))
        check_hook_failure(good, self)
        old_adapter = ("Codex lets the tool call through when a host hook fails to start, "
                       "times out, or fails without returning the blocking exit and reason.")
        old_guide = "If `PreToolUse` fails to start, Codex lets the tool call through."
        exchanged = rule.replace("Codex refuses that tool call", "Codex lets the tool call through")
        for label, changed, message in (
            ("old adapter", good + "\n" + old_adapter, "contradiction"),
            ("old guide", good + "\n" + old_guide, "contradiction"),
            ("exchanged result", good + "\n" + exchanged, "contradiction"),
            ("missing rule", good.replace(rule, ""), "hook failure rule"),
            ("missing fixed text", good.replace(fixed, ""), "fixed text"),
            ("missing inactive hook", good.replace(INACTIVE_HOOK, ""), "inactive hook"),
        ):
            with self.subTest(control=label), self.assertRaisesRegex(AssertionError, message):
                check_hook_failure(changed, self)

    def test_guardrail_coverage_categories(self):
        for path, authority in self.book_sections():
            with self.subTest(path=path):
                check_commit_scope(authority, self)
        for path, limits in self.guide_sections():
            with self.subTest(path=path):
                check_gaps(limits, self)
                check_hook_failure(limits, self)
                with self.subTest(claim="blanket symlink claim"):
                    self.assertNotRegex(
                        limits,
                        r"(?im)^[^.\n]*(?:miss(?:es)? (?:all )?symlinks?|symlinks? (?:are |is )?(?:missed|not (?:seen|detected)))",
                        "blanket symlink claim",
                    )

    def test_authority_guidance_uses_hook_binding_points(self):
        for path, authority in self.book_sections():
            with self.subTest(path=path):
                self.assertNotIn("Run `" + LEGACY_COMMAND, authority)
                for term in ("reference-transaction", "pre-push", "PreToolUse",
                             "refusal", "hold", "unanswerable", "fails to start",
                             "grant", "resume", "scope", "self-authorize", "partial"):
                    self.assertIn(term, authority)
        hosts = {"shared/harness-codex.md": self.canonical_text("shared/harness-codex.md")}
        hosts.update(self.installed_shared_copies("harness-codex.md"))
        for path, host in hosts.items():
            with self.subTest(path=path):
                self.assertNotIn("does not depend on hooks", host)
                check_hook_failure(host, self)
        rel = "skills/orchestrator-planner/handoff-templates.md"
        templates = {rel: self.canonical_text(rel), **self.installed_texts(rel)}
        self.assertTrue(self.installed_texts(rel))
        for path, body in templates.items():
            with self.subTest(path=path):
                self.assertEqual(body.count("Authors: see `protocol.md` § Authority for v3 acts."), 3)
                self.assertNotIn("What the check reads", body)
        for role in ("pair-implementer", "pair-planner"):
            rel = f"skills/{role}/SKILL.md"
            copies = {rel: self.canonical_text(rel), **self.installed_texts(rel)}
            for path, skill in copies.items():
                with self.subTest(role=role, path=path):
                    if role == "pair-implementer":
                        self.assertNotIn(LEGACY_COMMAND, skill)
                        self.assertIn("On a managed root, require a filed IMPL for the work.", skill)
                        self.assertIn("Stop on refusal, hold or an unanswerable check.", skill)
                        self.assertIn("Begin only under a live implement slip", skill)
                    else:
                        self.assertIn("§ IMPL for the managed-root direct-message rule.", skill)
                        self.assertIn("For continuations, see `skills/pair-implementer/SKILL.md` § Resume checks.", skill)

    def test_claim_kind_pointers_decide_claims(self):
        source = self.canonical_text("tools/relay_engine/claims.py")
        for role, tiers in REVIEWERS.items():
            rel = f"skills/{role}/SKILL.md"
            copies = {rel: self.canonical_text(rel), **self.installed_texts(rel)}
            self.assertEqual(set(copies) - {rel}, set(tiers))
            for path, text in copies.items():
                with self.subTest(path=path):
                    body = _section(text, "## Verification requests")
                    verify_claim_pointer(body, source, self)
                    self.assertIn(CLAIM_POINTER, body)
                    self.assertNotIn("until its table is published", body)
