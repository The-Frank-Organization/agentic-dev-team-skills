"""Unit 7b checks for the alpha's hook instructions."""

import json
import re

from test_kit_stage_a import KitTreeCase, TIERS, _section


CHECKOUT_LIMIT = "Checkout registration installs the kit's Git hooks before it records the checkout."
HOOKS_LIMIT = "Without these hooks, Git does not run the kit's commit checks."
STANDALONE_INSTALL = "To install them without registering the checkout, run `adt hooks install --checkout PATH`."
HOOKS_PATH_LIMIT = (
    "A project whose `core.hooksPath` points to another folder is refused at hook setup, "
    "and its commits are not checked until it returns to Git's default hooks folder."
)
CODEX_APPROVAL = '- Codex holds every kit hook after every kit update ("plugin contents changed; hook approval required"); approve them again with `/hooks` in each Codex seat.'
CODEX_STUB_NOTE = 'Changed Codex plugin hooks still need the approval described above.'
REGISTERED = "refused: this checkout is registered, so its hooks stay; the operator unregisters it from their own terminal first"
UNKNOWN = "refused: the engine is not running, so I cannot tell whether this checkout is registered; start it, then run this again"
CODEX_SEAT_LINES = (
    "Codex seats need Codex's sandbox and command approval prompts off.",
    "The Codex CLI reference says to use that mode only in an externally hardened environment, because it affects every command in the session.",
    "Where the environment is not externally hardened, or where a managed policy forbids that mode, Codex seats are not supported in this alpha.",
    "Keep Codex's normal sandbox and command approval prompts there.",
    "Codex's default sandbox does not allow the connection to the engine's socket or the writes under `~/.adt`, so the `adt` relay commands cannot work in a seat that uses those defaults.",
    "In an externally hardened environment, give the flag on each launch of a Codex seat: `codex --dangerously-bypass-approvals-and-sandbox`.",
    "The kit has tested Codex seats only on Linux, and only in the implementer role.",
)
CODEX_BULLET = "- Codex: install via the plugin route"


def check_codex_seat_lines(readme: str) -> None:
    lines = iter(readme.splitlines())
    if not any(line.startswith(CODEX_BULLET) for line in lines):
        raise AssertionError("Missing Codex install bullet")
    bullet = []
    for line in lines:
        if line.strip() and not line.startswith("  "):
            break
        bullet.append(line)

    errors = []
    previous = -1
    for sentence in CODEX_SEAT_LINES:
        expected = "  " + sentence
        count = bullet.count(expected)
        if count != 1:
            errors.append(f"Expected once, found {count}: {sentence}")
        elif bullet.index(expected) <= previous:
            errors.append(f"Out of order: {sentence}")
        else:
            previous = bullet.index(expected)
    if errors:
        raise AssertionError("\n".join(errors))


class TestHooksReadme(KitTreeCase):
    def test_codex_seat_runs_unsandboxed(self):
        bullet = CODEX_BULLET + "\n  Install the plugin.\n\n"
        lines = ["  " + sentence + "\n" for sentence in CODEX_SEAT_LINES]
        with self.subTest(control="missing flag"), self.assertRaises(AssertionError):
            check_codex_seat_lines(bullet + "".join(lines[:5] + lines[6:]))
        with self.subTest(control="outside bullet"), self.assertRaises(AssertionError):
            check_codex_seat_lines(bullet + "Next topic\n" + "".join(lines))
        check_codex_seat_lines(self.canonical_text("README.md"))

    def test_only_landed_hooks_actions(self):
        readme = self.canonical_text("README.md")
        actions = set(re.findall(r"\badt[ \t]+hooks[ \t]+([\w-]+)", readme))
        unexpected = actions - {"install", "status", "remove"}
        self.assertEqual(unexpected, set(), f"unsupported adt hooks action: {sorted(unexpected)}")

    def test_no_prompt_hook(self):
        readme = self.canonical_text("README.md")
        self.assertFalse("UserPromptSubmit" in readme, "UserPromptSubmit does not ship in the alpha")

    def test_install_hooks(self):
        install = _section(self.canonical_text("README.md"), "## Install")
        for tier in TIERS:
            source = self.canonical_text(f"plugins/{tier}/hooks/hooks.json")
            events = json.loads(source)["hooks"]
            listed = ", ".join(f"`{event}`" for event in events)
            with self.subTest(tier=tier):
                self.assertIn(f"Every plugin tier ships host hooks for {listed}.", install)
        for sentence in (
            "Install the Kit's Git hooks with `adt hooks install --checkout PATH`.",
            "Check the current checkout with `adt hooks status`.",
            "Use `adt hooks status --checkout PATH` to check a different checkout.",
            "[Authority hooks and their limits](tools/adapters/README.md#authority-hooks-and-their-limits)",
            CHECKOUT_LIMIT,
            HOOKS_LIMIT,
            HOOKS_PATH_LIMIT,
            "After clearing, branching, or forking a host session, connect again with `adt connect --key PATH`.",
        ):
            with self.subTest(sentence=sentence):
                self.assertTrue(sentence in install, f"missing Install line: {sentence}")

    def test_registration_hooks(self):
        def check(text, *, adapter):
            self.assertNotIn("registering a checkout does not install", text)
            lines = text.splitlines()
            expected = [CHECKOUT_LIMIT, HOOKS_LIMIT]
            if adapter:
                expected.append(STANDALONE_INSTALL)
            for sentence in expected:
                self.assertEqual(lines.count(sentence), 1, sentence)
            start = lines.index(CHECKOUT_LIMIT)
            self.assertEqual(lines[start:start + len(expected)], expected)

        for path in ("README.md", "tools/adapters/README.md"):
            with self.subTest(path=path):
                check(self.canonical_text(path), adapter=path == "tools/adapters/README.md")

        old_sentence = (
            "A checkout where `adt hooks install` has not run has no kit Git hooks, "
            "so its commits are not checked; registering a checkout does not install them."
        )
        for case, text, adapter in (
            ("old wording", old_sentence, False),
            ("reversed", f"{HOOKS_LIMIT}\n{CHECKOUT_LIMIT}", False),
            ("missing limit", CHECKOUT_LIMIT, False),
            ("missing command", f"{CHECKOUT_LIMIT}\n{HOOKS_LIMIT}", True),
        ):
            with self.subTest(case=case), self.assertRaises(AssertionError):
                check(text, adapter=adapter)

    def test_upgrade_hooks(self):
        upgrade = _section(self.canonical_text("README.md"), "## Upgrade")
        for sentence in (
            "Each Git stub calls `~/.adt/bin/adt hook`, so a Kit update changes Git hook behavior without reinstalling the hooks.",
            CODEX_APPROVAL,
            CODEX_STUB_NOTE,
            "Remove the Kit's Git hooks with `adt hooks remove --checkout PATH`.",
            REGISTERED,
            UNKNOWN,
        ):
            with self.subTest(sentence=sentence):
                self.assertTrue(sentence in upgrade, f"missing Upgrade line: {sentence}")

    def test_upgrade_distinguishes_refusal_before_removal(self):
        upgrade = _section(self.canonical_text("README.md"), "## Upgrade")
        self.assertNotIn("The command leaves the hooks in place for these two refusals.", upgrade)
        for sentence in (
            "The two registration refusals below leave the hooks in place.",
            "Other checks that refuse before removal begins also leave the hooks in place.",
            "After a `refused: could not access the checkout` or `error:` line, run `adt hooks status --checkout PATH` to see which hooks remain.",
        ):
            with self.subTest(sentence=sentence):
                self.assertIn(sentence, upgrade)

    def test_upgrade_names_other_pre_removal_checks(self):
        upgrade = _section(self.canonical_text("README.md"), "## Upgrade")
        self.assertIn(
            "These include the checkout path, Git resolution, checkout lock, moved-checkout, and registration-file checks.",
            upgrade,
        )
