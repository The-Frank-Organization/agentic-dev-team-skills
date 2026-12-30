"""Two-host integration tests."""

import hashlib
import json
import re
import sys
import unittest
from pathlib import Path

_TOOLS = str(Path(__file__).resolve().parents[1])
if _TOOLS not in sys.path:
    sys.path.insert(0,_TOOLS)
import release_check_integration as subject
import release_check_isolated as isolated

ROOT = Path(__file__).resolve().parents[2]
FILE = "tools/host_coverage.json"
SERVICE = "relay_engine.tests.test_api_service"
PLAIN = SERVICE + ".ApiServiceTests.test_act_context_names_alpha_notice_post"
SOURCE = "tools/relay_engine/tests/test_api_service.py"


def row_bytes(change=None):
    original = (ROOT/FILE).read_bytes()
    if change is None:
        return original
    doc = json.loads(original)
    row = doc["rows"][SERVICE]
    if change == "unknown":
        row["unknown"] = 1
    elif change == "missing":
        del row["names"]["sha256"]
    elif change == "twice":
        row["full_on_mac"].append(row["full_on_mac"][0])
    elif change == "key":
        # Keep the two equal members. A dict would erase the fault before decoding.
        # Isolate the service row so another module can have the same count.
        text = json.dumps({"version": doc["version"], "rows": {SERVICE: row}})
        member = '"count": ' + str(row["names"]["count"])
        return text.replace(member, member + ", " + member, 1).encode()
    elif change in ("mac-missing", "mac-order"):
        items = list(row["mac"].items())
        if change == "mac-missing":
            items[0] = (items[0][0]+"_absent", items[0][1])
        else:
            items[0], items[1] = items[1], items[0]
        row["mac"] = dict(items)
    elif change == "support":
        row["mac_support"][PLAIN] = "Deliberate overlap."
    elif change == "unapproved":
        doc["rows"]["relay_engine.tests.test_unapproved"] = doc["rows"].pop(SERVICE)
    else:
        raise AssertionError(change)
    return json.dumps(doc, sort_keys=False).encode()


def original_ids():
    return isolated.expected_ids(SERVICE, isolated.APPROVED[SERVICE], ROOT)


class Row(unittest.TestCase):
    def test_names_match_source(self):
        row = subject.load_row(row_bytes(), SERVICE)
        ids = original_ids()
        self.assertEqual(len(ids), row["names"]["count"])
        self.assertEqual(len(ids),len(set(ids)))
        self.assertEqual(row["names"], dict(count=len(ids), sha256=hashlib.sha256(
            ("\n".join(ids)+"\n").encode()).hexdigest()))
        self.assertIn(PLAIN, ids)
        self.assertNotIn(PLAIN, row["mac"])

    def test_stdout_records_name_real_tests(self):
        row = subject.load_row(row_bytes(), SERVICE)
        linux = row["linux"]
        positions = {name: i for i, name in enumerate(original_ids())}
        records = [entry["test"] for entry in linux["stdout"]]
        self.assertEqual(len(records), 13)
        # The nested_failure keys are the outer tests. The values are nested IDs.
        for field, names in (("stdout", records), ("lines", linux["lines"]),
                             ("nested_failure", linux["nested_failure"])):
            for name in names:
                with self.subTest(field=field, name=name):
                    self.assertIn(name, positions)
        order = [positions[name] for name in records]
        self.assertEqual(order, sorted(order))
        self.assertLess(len(set(records)), len(records))
        for field in ("mac_lines", "records"):
            for name in row[field]:
                with self.subTest(field=field, name=name):
                    self.assertIn(name, row["mac"])
        for forms in (linux["lines"], row["mac_lines"]):
            for name, pattern in forms.items():
                with self.subTest(name=name, pattern=pattern):
                    re.compile(pattern)

    def test_mac_names_in_loader_order(self):
        row = subject.load_row(row_bytes(), SERVICE)
        self.assertEqual([name for name in original_ids() if name in row["mac"]], list(row["mac"]))
        self.assertEqual((len(row["mac"]), len(row["mac_support"])), (12,10))
        self.assertFalse(set(row["mac_support"]).intersection(original_ids()))
        descriptions = subject._descriptions(ROOT, SERVICE, isolated.APPROVED[SERVICE],
                                             original_ids(), row["mac_support"])
        self.assertLessEqual(set(descriptions), set(original_ids()) | set(row["mac_support"]))

    def test_triggers_exist(self):
        paths = subject.load_row(row_bytes(), SERVICE)["full_on_mac"]
        self.assertEqual(len(paths), 20)
        self.assertEqual(len(set(paths)), 20)
        for path in paths:
            self.assertTrue((ROOT/path).is_file() and not (ROOT/path).is_symlink(), path)

    def test_macos_files_are_listed(self):
        root = ROOT/"tools/relay_engine"
        words = ("darwin", "macos", "osascript", "tmutil", "sys.platform", "platform.system")
        exceptions = {"api_writer.py", "lifecycle_lock.py", "operator_check_install.py",
                      "operator_queue/notifier.py"}
        hits = set()
        for path in sorted(root.rglob("*.py")):
            rel = path.relative_to(root)
            if "tests" in rel.parts[:-1]:
                continue
            source = path.read_text(encoding="utf-8").casefold()
            if any(word in source for word in words):
                hits.add(rel.as_posix())
        triggers = set(subject.load_row(row_bytes(), SERVICE)["full_on_mac"])
        self.assertFalse(exceptions - hits, "A listed exception no longer contains a platform term.")
        self.assertEqual({"tools/relay_engine/"+name for name in hits - exceptions} - triggers, set())

    def test_missing_doubled_or_moved_name_is_refused(self):
        for change in ("mac-missing", "duplicate", "mac-order"):
            with self.subTest(change=change):
                if change == "duplicate":
                    # Duplicate a key inside mac, not a legitimate repeated event name.
                    row = json.loads(row_bytes())["rows"][SERVICE]
                    key, value = next(iter(row["mac"].items()))
                    member = json.dumps(key) + ": " + json.dumps(value)
                    text = json.dumps(dict(version=1, rows={SERVICE: row}))
                    self.assertEqual(text.count(member), 1)
                    raw = text.replace(member, member + ", " + member, 1).encode()
                else:
                    raw = row_bytes(change)
                reasons = {}
                subject._coverage(ROOT, SERVICE, raw, reasons)
                self.assertEqual(sorted(reasons), [2] if change == "duplicate" else [4])

    def test_unknown_field_is_refused(self):
        for fault in ("unknown", "missing", "twice"):
            with self.subTest(fault=fault), self.assertRaisesRegex(ValueError, "^invalid coverage row$"):
                subject.load_row(row_bytes(fault), SERVICE)

    def test_repeated_key_is_refused(self):
        with self.assertRaisesRegex(ValueError, "^repeated key: count$"):
            subject.load_row(row_bytes("key"), SERVICE)

    def test_descriptions(self):
        name = "sample.Child.test_method"
        for doc, expected in (("",{}), ("  ",{}), ("   one  \n two", {name:"one"})):
            data = ("class Child:\n    def test_method(self):\n        " + repr(doc) + "\n").encode()
            self.assertEqual(subject.descriptions(data,[name]), expected)
        with self.assertRaises(ValueError) as caught:
            subject.descriptions(b"class Base:\n def test_method(self): pass\nclass Child(Base): pass\n",[name])
        self.assertEqual(caught.exception.args, (name,))
