"""Check the seat issuer's tool inputs as data. No tool runs and no boot file exists."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from adapters import pre_tool_use
from adapters.authority_hooks import Who
from relay_engine import account_paths, approval_seal, guardrail


PROJECT = "11111111-1111-7111-8111-111111111111"
ISSUER = Who("seat", seat_id="22222222-2222-7222-8222-222222222222")
RECIPIENT = "33333333-3333-7333-8333-333333333333"
KEY = "44444444-4444-7444-8444-444444444444"
NEXT_KEY = "55555555-5555-7555-8555-555555555555"
RELAY = "66666666-6666-7666-8666-666666666666"
NEXT_RELAY = "77777777-7777-7777-8777-777777777777"
HEADER = "project demo"
SEATS = "seats.txt"


class SeatHandoffGuardTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        store = home / ".adt" / "store"
        seal = home / "seal"
        self.enterContext(patch.object(account_paths, "account_home", return_value=str(home)))
        self.enterContext(patch.object(account_paths, "store_root", return_value=store))
        self.enterContext(patch.object(approval_seal, "production_root", return_value=seal))

        self.folders = pre_tool_use._refused_key_folders()
        self.assertEqual(self.folders, (str(seal), str(store / "operator"), str(store / "projects" / "*" / "keys")))
        self.cwd = str(home / "repo")
        folder = store / "projects" / PROJECT / "keys" / RECIPIENT
        self.boot = str(folder / f"{KEY}.boot")
        self.row = f"a.implementer@demo {self.boot} adt-orchestrator:pair-implementer {RELAY}"
        self.replacement = self.row.replace(self.boot, str(folder / f"{NEXT_KEY}.boot"))

    def classify(self, tool, inputs, *, who=ISSUER, with_cwd=True):
        return guardrail.classify_tool(
            tool, inputs, (), home=account_paths.account_home(), cwd=self.cwd if with_cwd else None,
            refused_folders=self.folders, refused_folder_exceptions=(), key_handoff=(who.kind == "none"),
        )

    def assert_refused(self, match):
        self.assertIsNotNone(match)
        self.assertEqual(match.effect, "key-file-read")

    def test_allowed_writes(self):
        for action, old, new, row in (
            ("issue", HEADER, f"{HEADER}\n{self.row}", self.row),
            ("replace", self.row, self.replacement, self.replacement),
        ):
            content = f"{HEADER}\n{row}\n"
            added = "".join(f"+{line}\n" for line in new.splitlines())
            patch_text = f"*** Begin Patch\n*** Update File: {SEATS}\n@@\n-{old}\n{added}*** End Patch\n"
            for tool, inputs in (
                ("Write", {"file_path": SEATS, "content": content}),
                ("Edit", {"file_path": SEATS, "old_string": old, "new_string": new}),
                ("apply_patch", {"command": patch_text}),
            ):
                with self.subTest(action=action, tool=tool):
                    self.assertIsNone(self.classify(tool, inputs))

    def test_replace_with_both_fields(self):
        inputs = {"file_path": SEATS, "old_string": self.row,
                  "new_string": self.replacement.replace(RELAY, NEXT_RELAY)}
        self.assertIsNone(self.classify("Edit", inputs))

    def test_protected_cases(self):
        self.assert_refused(self.classify("Read", {"file_path": self.boot}))
        self.assert_refused(self.classify("Write", {"file_path": SEATS, "content": self.boot + "\n"}))
        self.assert_refused(self.classify("Write", {"file_path": self.boot, "content": "fixture"}))

    def test_handoff_control(self):
        self.assertIsNone(self.classify("Read", {"file_path": self.boot}, who=Who("none")))

    def test_shell_writes_as_they_are(self):
        # Only the folder rule applies. The boot path is absent from the single-file list.
        # The issuer must use native edits regardless of these classifier results.
        for tool, field in (("Bash", "command"), ("exec_command", "cmd")):
            for command, refused in (
                (f"printf '%s\\n' '{self.row}' >> seats.txt", False),
                (f"cat >> seats.txt <<'EOF'\n{self.row}\nEOF\n", False),
                (f"printf '%s %s %s %s\\n' {self.row} >> seats.txt", True),
                (f"echo {self.row} >> seats.txt", True),
            ):
                with self.subTest(tool=tool, command=command):
                    match = self.classify(tool, {field: command})
                    if refused:
                        self.assert_refused(match)
                    else:
                        self.assertIsNone(match)

    def test_no_cwd_pair(self):
        inputs = {"file_path": SEATS, "content": f"{HEADER}\n{self.row}\n"}
        self.assertIsNone(self.classify("Write", inputs))
        self.assert_refused(self.classify("Write", inputs, with_cwd=False))
