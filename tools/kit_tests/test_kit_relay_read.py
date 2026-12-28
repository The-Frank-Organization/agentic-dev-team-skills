"""Unit 3 seat documentation checks for relay reads and submissions."""

import ast
from collections import Counter
import re
import runpy
import sys
from unittest.mock import patch

from test_kit_stage_a import KitTreeCase, ROOT


ROLES = (
    "pair-planner", "pair-implementer",
    "orchestrator-planner", "orchestrator-reviewer",
    "domain-planner", "domain-reviewer",
    "master-planner", "master-reviewer",
)
LEGACY_RING = re.compile(r"at most 20 on connect|ring(?:s)? at connect", re.I)
ARRIVAL = "relay: <relay_id> from <sender>: <subject> — read it with adt read <relay_id>"


def _unlabelled_lines(text, directive, allowed=()):
    legacy_section = False
    fenced = False
    label = re.compile(r"2[.]9[.]7(?: relay engine)? only")
    for number, line in enumerate(text.splitlines(), 1):
        if line.startswith("```"):
            fenced = not fenced
        if not fenced and re.match(r"^#{1,6} ", line):
            legacy_section = bool(label.search(line))
        if (directive.search(line) and line not in allowed
                and not label.search(line) and not legacy_section):
            yield f"{number}: {line}"


CONFIRMATION = """On Claude Code, only the complete line "relay-monitor: armed for <seat address>" with your address, after your latest connect, confirms alerts.
A status line, adt connect --doorbell or an earlier line does not.
Until then, use adt inbox and read each relay with adt read.
""".encode()
RECONNECT = """### Reconnect

Use these steps when a command says this window is not connected or sends you here.
1. If this chat has not run a connect command, run the connect command you were given.
Run it alone, with no redirection or pipe.
2. If this chat ran a connect command before, or you are not sure, do not run a key command.
Tell the operator: "This window is not connected."
Name the seat address if you know it.
Keep this chat open.
The operator decides what happens next.
3. Never read a key file or a boot file to find out.
""".encode()


def expected_role_paths() -> list[str]:
    with patch.object(sys, "path", [str(ROOT / "tools"), *sys.path]):
        generator = runpy.run_path(str(ROOT / "tools/generate-plugins.py"))
    return [
        f"plugins/{tier}/skills/{role}/protocol.md"
        for tier, plugin in generator["PLUGINS"].items()
        for role in plugin["skills"] if role in generator["ROLE_SKILLS"]
    ]


class TestReturningChat(KitTreeCase):
    """Step 2 sends a returning chat to the operator on both hosts."""

    def check_policy(self, source):
        tree = ast.parse(source)
        reason = "#1645 step 2"
        name = "RETURNING_CHAT_PASS"
        stores = [node for node in ast.walk(tree)
                  if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Store)]
        if not stores:
            helpers = [node for node in ast.walk(tree)
                       if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                       and node.name == "_returning_chat_pass"]
            self.assertFalse(helpers, reason)
            return
        self.assertEqual(len(stores), 1, reason)
        assignments = [node for node in tree.body
                       if isinstance(node, ast.Assign) and node.targets == stores]
        self.assertEqual(len(assignments), 1, reason)
        policy = assignments[0].value
        self.assertIsInstance(policy, ast.Dict, reason)
        self.assertEqual(len(policy.keys), 2, reason)
        for host in ("claude-code", "codex"):
            values = [value for key, value in zip(policy.keys, policy.values)
                      if isinstance(key, ast.Constant) and key.value == host]
            message = f"{reason}: {host}"
            self.assertEqual(len(values), 1, message)
            self.assertIsInstance(values[0], ast.Constant, message)
            self.assertIs(values[0].value, False, message)

    def test_returning_chat(self):
        self.check_policy(self.canonical_text("tools/adapters/pre_tool_use.py"))

    def test_returning_chat_controls(self):
        helper = "def _returning_chat_pass(host): return RETURNING_CHAT_PASS[host]\n"
        valid = {'claude-code': False, 'codex': False}
        self.check_policy("other = False")
        self.check_policy(helper + f"RETURNING_CHAT_PASS = {valid!r}")
        for change, policy in (
            ("codex", {**valid, "codex": True}),
            ("claude-code", {**valid, "claude-code": True}),
            ("missing", {"codex": False}),
            ("helper alone", None),
            ("extra", {**valid, "other": False}),
            ("numeric zero", {**valid, "codex": 0}),
        ):
            source = helper if policy is None else helper + f"RETURNING_CHAT_PASS = {policy!r}"
            with self.subTest(change=change), self.assertRaisesRegex(AssertionError, "#1645 step 2"):
                self.check_policy(source)


class TestReconnect(KitTreeCase):
    def setUp(self):
        self.paths = expected_role_paths()
        self.assertEqual(Counter(p.split("/")[1] for p in self.paths),
                         {"adt-pair": 2, "adt-orchestrator": 4, "adt-master": 8})
        self.assertEqual(len(set(self.paths)), 14)
        self.documents = {p: (ROOT / p).read_bytes() for p in self.paths if (ROOT / p).is_file()}
        self.documents["shared/protocol.md"] = (ROOT / "shared/protocol.md").read_bytes()

    def check_reconnect(self, documents):
        self.assertEqual(set(documents), {*self.paths, "shared/protocol.md"}, "missing protocol")
        for path, data in documents.items():
            self.assertEqual(data.count(b"\n### Reconnect\n"), 1, path)
            section = data.partition(b"\n## Addressing and delivery\n")[2]
            body, following, _ = section.partition(b"\n## ")
            self.assertTrue(following and body.endswith(b"\n\n" + RECONNECT), path)

    def test_reconnect(self):
        self.check_reconnect(self.documents)

    def test_current_connect_confirmation(self):
        for path, data in self.documents.items():
            with self.subTest(path=path):
                self.assertEqual(data.count(CONFIRMATION), 1, path)
                anchor, = (line for line in data.splitlines(True)
                           if line.startswith(b"Use `adt connect --key <key-path>`"))
                self.assertIn(anchor + CONFIRMATION, data)

    def test_reconnect_controls(self):
        # Use a complete fixture so a missing real block cannot mask a broken control.
        heading = b"\n## Addressing and delivery\n"
        good = heading + b"Delivery.\n\n" + RECONNECT + b"\n## Next\n"
        docs = dict.fromkeys([*self.paths, "shared/protocol.md"], good)
        self.check_reconnect(docs)
        path = self.paths[-1]
        for label, replacement in (
            ("missing", None),
            ("empty", good.replace(RECONNECT, b"### Reconnect\n")),
            ("changed step", good.replace(b"Never read", b"Read")),
            ("misplaced", good.replace(heading, heading + b"\n## Other\n")),
        ):
            broken = docs.copy()
            if replacement is None:
                del broken[path]
            else:
                broken[path] = replacement
            with self.subTest(label=label), self.assertRaises(AssertionError):
                self.check_reconnect(broken)


class TestRelayRead(KitTreeCase):
    def test_relay_read_lines(self):
        for role in ROLES:
            path = f"skills/{role}/SKILL.md"
            copies = self.installed_texts(path)
            self.assertTrue(copies, path)
            documents = {"canonical": self.canonical_text(path), **copies}
            if role in ("pair-planner", "pair-implementer"):
                variant = f"skills/variants/{role}/SKILL.md"
                documents[variant] = self.canonical_text(variant)
            for where, text in documents.items():
                with self.subTest(role=role, where=where):
                    self.assertTrue(ARRIVAL in text, "arrival literal missing")
                    lines = [line for line in text.splitlines() if "`adt read" in line]
                    self.assertTrue(lines)
                    self.assertFalse("INDEX.md" in text, "file-based index reference in skill")
                    self.assertFalse("filed bytes" in text, "old read instruction in skill")
                    self.assertIn("`adt inbox SEAT_ADDRESS`", text)

        path = "shared/protocol.md"
        copies = self.installed_shared_copies("protocol.md")
        self.assertTrue(copies)
        for where, text in {path: self.canonical_text(path), **copies}.items():
            with self.subTest(protocol=where):
                self.assertIn("every ring prints at most 20 TO relays", text)
                arrivals = [line for line in text.splitlines() if line.startswith("An arrival is E0")]
                self.assertEqual(len(arrivals), 1)
                self.assertIn("`adt read`", arrivals[0])
                self.assertFalse("INDEX.md" in text, "file-based index reference in rulebook")
                self.assertFalse("filed bytes" in text, "old read instruction in rulebook")
        self.assertLess((ROOT / path).stat().st_size, 16000)  # R17 recovery text, including a separate cap on each installed copy.

    def test_no_connect_only_ring_cap(self):
        texts = self.shipped_text_files()
        for path in ("README.md", "CHANGELOG.md"):
            texts[path] = self.canonical_text(path)
        legacy = [path for path, text in texts.items() if LEGACY_RING.search(text)]
        self.assertEqual(legacy, [])

    def test_readme_v3_commands_and_changelog_migration(self):
        readme = self.canonical_text("README.md")
        block = readme.split("A typical run:", 1)[1].split("Running more than one pair", 1)[0]
        self.assertFalse("tools/relay submit" in block, "legacy submit command found")
        for command in (
            "adt lint DRAFT", "adt submit DRAFT", "adt connect --list",
            "--without-monitor-tool", "adt sign-in",
        ):
            with self.subTest(command=command):
                self.assertIn(command, block)
        for sentence in (
            "Every ring prints at most 20 `TO` relays (DD-v3-adapter § 4.1–4.2).",
            "Use the relay id in the receipt with `adt read RELAY_ID`.",
            "A bare `adt read` works in a connected window and returns `no_session` elsewhere.",
            "Submission deduplication is permanent.",
        ):
            with self.subTest(sentence=sentence):
                self.assertTrue(sentence in block, f"missing README line: {sentence}")

        draft = self.canonical_text("CHANGELOG.md").split("\n## ", 2)[1]
        self.assertIn("In 3.0, tools that read relay files from a project folder find none.", draft)
        self.assertIn("`adt inbox SEAT_ADDRESS --json` replaces scripts that swept those files.", draft)

    def test_no_project_relay_files(self):
        from unittest.mock import patch
        import sys

        with patch.object(sys, "path", [str(ROOT / "tools"), *sys.path]):
            from relay_engine import header

        def copies(path):
            return {"canonical": self.canonical_text(path), **self.installed_texts(path)}

        legacy_vocabulary = r"hand-authored|relay files|RELAY_ROOT"
        readme_directive = re.compile(r"file-first handoff|" + legacy_vocabulary, re.I)
        readme = copies("README.md")
        for where, text in readme.items():
            with self.subTest(document="README", where=where):
                self.assertNotIn(".relays/", text, "README scaffolds a relay substrate")
                self.assertEqual(list(_unlabelled_lines(text, readme_directive)), [],
                                 "unlabelled legacy README directive")

        path = "shared/protocol.md"
        for where, text in {"canonical": self.canonical_text(path),
                            **self.installed_shared_copies("protocol.md")}.items():
            for forbidden in ("relay file", "access the file", ".relays/", "INDEX.md"):
                with self.subTest(document="rulebook", where=where, forbidden=forbidden):
                    self.assertNotIn(forbidden, text, f"rulebook still says {forbidden!r}")

        path = "skills/orchestrator-planner/handoff-templates.md"
        templates = copies(path)
        self.assertEqual(set(templates), {"canonical", "adt-master", "adt-orchestrator"})
        boot_id = "0192f3a4-5b6c-7d8e-9f01-23456789abcd"
        for where, text in templates.items():
            boot = text.partition("## Template G ")[2].partition("\n## Template H ")[0]
            for field in ("Relay root:", "INDEX:"):
                with self.subTest(document="boot", where=where, field=field):
                    self.assertFalse(any(line.startswith(field) for line in boot.splitlines()),
                                     f"boot template still has {field}")
            with self.subTest(document="templates", where=where):
                directive = re.compile(r"\.relays/|\bINDEX\b|--admits-against|" + legacy_vocabulary, re.I)
                self.assertEqual(list(_unlabelled_lines(text, directive)), [],
                                 "unlabelled legacy template directive")
            for section, needs_parent in (("Native v3 boot draft", False),
                                          ("Native v3 boot acknowledgment", True)):
                with self.subTest(document=section, where=where):
                    fence = boot.partition(f"### {section}\n\n```text\n")
                    self.assertTrue(fence[1], f"missing {section}")
                    draft, end, _ = fence[2].partition("\n```")
                    self.assertTrue(end, f"missing end of {section}")
                    if needs_parent:
                        self.assertIn("PARENT: <boot_relay_id>", draft.splitlines())
                        draft = draft.replace("<boot_relay_id>", boot_id, 1)
                    try:
                        parsed = header.parse((draft + "\n").encode("utf-8"))
                    except header.errors.EngineError as error:
                        self.fail(f"{section} native parser refused: {error.code} {error.params}")
                    self.assertEqual((parsed.kind, parsed.needs), ("SITREP", "none"))
                    self.assertEqual(parsed.parent, boot_id if needs_parent else None)
                    if not needs_parent:
                        self.assertTrue(parsed.bundle, "native boot draft opens a bundle")
                        self.assertIn(
                            b"File an acknowledgment to the sender with `adt submit`.",
                            parsed.body,
                        )
                        self.assertIn(b"Set `PARENT` to this boot relay's ID.", parsed.body)

        no_files = "A v3 run writes no relay file or `INDEX.md` into a project folder."
        instructions = re.compile(
            r"\.relays/|INDEX\.md|relay root|relay substrate|hand-authored|"
            r"root's mode|receipt's path|--admits-against", re.I)
        path = "skills/sprint-doc-setup/SKILL.md"
        setup = copies(path)
        self.assertEqual(set(setup), {"canonical", "adt-master", "adt-orchestrator", "adt-pair"})
        for where, text in setup.items():
            with self.subTest(document="setup legacy labels", where=where):
                self.assertEqual(list(_unlabelled_lines(text, instructions, (no_files,))), [],
                                 "unlabelled sprint-doc-setup directive")
            with self.subTest(document="setup v3 valid case", where=where):
                self.assertEqual(text.splitlines().count(no_files), 1,
                                 "missing or duplicate v3 no-files sentence")
                paragraph = text.split(no_files, 1)[0].rsplit("\n\n", 1)[-1]
                for command in ("`adt submit`", "`adt read`"):
                    self.assertIn(command, paragraph)

    def test_orchestrator_planner_legacy_root_is_labelled(self):
        path = "skills/orchestrator-planner/SKILL.md"
        directive = re.compile(r"hand-authored|file-first", re.I)
        copies = self.installed_texts(path)
        self.assertEqual(set(copies), {"adt-master", "adt-orchestrator"})
        for where, text in {"canonical": self.canonical_text(path), **copies}.items():
            with self.subTest(where=where):
                self.assertEqual(list(_unlabelled_lines(text, directive)), [],
                                 "unlabelled Orchestrator Planner root mode")

    def test_legacy_reviewer_checkpoint_pointers(self):
        path = "skills/orchestrator-planner/handoff-templates.md"
        removed_pointer = re.compile(r"protocol[.]md`?\s*§\s*Reviewer checkpoints")
        texts = self.shipped_text_files()
        texts["README.md"] = self.canonical_text("README.md")
        obsolete = [
            (where, number) for where, text in texts.items()
            for number, line in enumerate(text.splitlines(), 1) if removed_pointer.search(line)
        ]
        self.assertEqual(obsolete, [], "obsolete Reviewer checkpoints pointer")
        reviewer = "skills/orchestrator-reviewer/SKILL.md"
        deleted = re.compile(r"\bgate_checkpoint_findings\b|\borchestrator_review_gate_errors\b")
        for rel in (path, reviewer):
            copies = self.installed_texts(rel)
            self.assertEqual(set(copies), {"adt-master", "adt-orchestrator"})
            for where, text in {"canonical": self.canonical_text(rel), **copies}.items():
                with self.subTest(rel=rel, where=where):
                    named = [number for number, line in enumerate(text.splitlines(), 1)
                             if deleted.search(line)]
                    self.assertEqual(named, [], "names a deleted 2.9.7 engine rule")
        engine_lines = (
            "  For the 2.9.7 relay engine only, use Template L for the checkpoint that the 2.9.7 engine checks.",
            "For the 2.9.7 relay engine only, use the legacy checkpoint that the 2.9.7 engine enforces.",
            "For the 2.9.7 relay engine only, an adopting run applies the checkpoint and disposition rules"
            " that the 2.9.7 engine checks before this grant.",
            "For the 2.9.7 relay engine only, the optional `GATE_REVIEW: on` line declares adoption"
            " of the 2.9.7 engine's gate checkpoint.",
        )
        copies = self.installed_texts(path)
        for where, text in {"canonical": self.canonical_text(path), **copies}.items():
            with self.subTest(where=where):
                lines = text.splitlines()
                for line in engine_lines:
                    self.assertEqual(lines.count(line), 1, line)
                # The section holds the 2.9.7 checkpoint and the native v3 drafts.
                self.assertIn("## Template L — addressed gate review (2.9.7 checkpoint and native v3 drafts)\n", text)
                self.assertNotIn("## Template L — addressed gate review (2.9.7 relay engine only)", text)
                section = text.split("## Template L — ", 1)[1].split("\n## Template ", 1)[0]
                self.assertIn("\n### Native v3 gate drafts\n", section)

    def test_no_unshipped_lint_directives(self):
        forbidden = re.compile(r"\bRELAY_LINT\b|Stop on a hand-authored governing relay lint error")
        texts = self.shipped_text_files()
        texts["README.md"] = self.canonical_text("README.md")
        findings = [(where, number, line) for where, text in texts.items()
                    for number, line in enumerate(text.splitlines(), 1) if forbidden.search(line)]
        self.assertEqual(findings, [], "unshipped hand-authored lint directive")
