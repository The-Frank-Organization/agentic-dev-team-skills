"""Unit 8 pins shipped authority boundaries and the reviewer decision pointer."""

import ast
import re

from test_kit_b_review import REVIEWERS
from test_kit_stage_a import KitTreeCase, PLUGINS, TIERS, _section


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
    "hook-start": ("fails to start", "lets the tool call through"),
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
                    "If `PreToolUse` fails to start, Codex lets the tool call through.",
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

    def test_guardrail_coverage_categories(self):
        for path, authority in self.book_sections():
            with self.subTest(path=path):
                check_commit_scope(authority, self)
        for path, limits in self.guide_sections():
            with self.subTest(path=path):
                check_gaps(limits, self)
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
                self.assertRegex(host, r"(?i)fails to start[^.\n]*(lets the tool call through|does not block)")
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
