"""Regression checks for event waits in tests and release checks."""

import json
from pathlib import Path
import sys
from unittest import TestCase, mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
try:
    from relay_engine.tests import wait_support
    from release_check_tests import wait_census as census
finally:
    sys.path.pop(0)


def listed(row, count=1):
    return dict(zip(("file", "function", "call", "value", "unit"), row.key()),
                **{"class": "D", "reason": "test fixture", "count": count})


class WaitCeilings(TestCase):
    def test_wait_until_returns_value(self):
        expected = object()
        predicate = mock.Mock(side_effect=[False, None, expected])
        with mock.patch.object(wait_support, "time") as clock:
            clock.monotonic.return_value = 0
            result = wait_support.wait_until(predicate, describe=self.fail)
        self.assertIs(result, expected)
        self.assertEqual(predicate.call_count, 3)
        self.assertEqual(clock.sleep.call_count, 2)

    def test_wait_until_expiry_names_state(self):
        seen = []
        with mock.patch.object(wait_support, "time") as clock:
            clock.monotonic.side_effect = [0, 0, 59.996, 60]
            with self.assertRaisesRegex(AssertionError, "60.*last state: 1"):
                wait_support.wait_until(lambda: seen.append(False), describe=lambda: str(len(seen)))
        clock.sleep.assert_called_once()
        self.assertAlmostEqual(clock.sleep.call_args.args[0], 0.004)

    def test_wait_until_refuses_short_ceiling(self):
        with self.assertRaises(ValueError):
            wait_support.wait_until(self.fail, describe=self.fail, ceiling=59.9)

    def test_no_unlisted_short_wait(self):
        entries = json.loads(Path(__file__).with_name("wait_ceilings.json").read_text())
        problems = list(census.findings(census.inventory(ROOT), entries))
        if problems:
            self.fail("\n" + "\n".join(problems))

    def test_guard_flags_each_form(self):
        examples = [
            ("py", "event.wait(1)"),
            ("py", "event.wait(60 if ready else 3)"),
            ("py", "wait_for(ready, seconds=10)"),
            ("py", "ticket.wait(time.monotonic() + 5)"),
            ("py", "CAP = 5\nthread.join(CAP)"),
            ("py", "CAP = 2\nchild.communicate(timeout=CAP * 4)"),
            ("py", "child = 'ready.wait(3)'"),
            ("py", "future.result(5)"),
            ("py", "future.result(timeout=5)"),
            ("py", "future.exception(5)"),
            ("py", "concurrent.futures.wait(tasks, timeout=5)"),
            ("py", "concurrent.futures.as_completed(tasks, 5)"),
            ("py", "condition.wait_for(ready, 5)"),
            ("py", "lock.acquire(True, 5)"),
            ("py", "semaphore.acquire(timeout=5)"),
            ("py", "queue.get(True, 5)"),
            ("py", "queue.put(item, True, 5)"),
            ("py", "barrier.wait(timeout=5)"),
            ("py", "asyncio.wait_for(task, 5)"),
            ("py", "asyncio.wait(tasks, timeout=5)"),
            ("py", "select.select([pipe], [], [], 5)"),
            ("py", "sock.settimeout(5)"),
            ("py", "subprocess.run(argv, timeout=5)"),
            ("py", "class Worker:\n    DELAY = 2\n    def run(self):\n        ready.wait(self.DELAY)"),
            ("py", "time.sleep(.1)"),
            ("py", """child = "subprocess.Popen(['/bin/sleep', '40'])" """),
            ("mjs", "await locator.waitFor({ timeout: 5000 });"),
            ("mjs", "page.setDefaultTimeout(5000);"),
            ("mjs", "const end = performance.now() + 5000;\n"
                    "while (performance.now() < end) {\n  await delay(25);\n}"),
            ("mjs", "await delay(25);"),
            ("sh", 'while [ "$i" -lt 100 ]; do\n  sleep 0.05\ndone'),
        ]
        for suffix, source in examples:
            with self.subTest(source=source):
                rows = census.scan("check." + suffix, source)
                self.assertEqual(len(list(census.findings(rows, []))), 1)
                self.assertEqual(list(census.findings(rows, [listed(rows[0])])), [])

    def test_guard_counts_identical_sites(self):
        for path, text in [
            ("check.py", "def run():\n" + "    event.wait(1)\n" * 2),
            ("check.mjs", "page.setDefaultTimeout(10);\n" * 2),
        ]:
            with self.subTest(path=path):
                rows = census.scan(path, text)
                self.assertEqual(len(list(census.findings(rows, [listed(rows[0])]))), 1)
                self.assertEqual(list(census.findings(rows, [listed(rows[0], 2)])), [])

    def test_guard_poll_loops(self):
        loop = "while time.monotonic() < deadline:\n    time.sleep(0.01)"
        bounded = census.scan("check.py", "deadline = time.monotonic() + 60\n" + loop)
        self.assertEqual(list(census.findings(bounded, [])), [])
        unbounded = census.scan("check.py", "while True:\n    time.sleep(0.01)")
        self.assertEqual(len(list(census.findings(unbounded, []))), 1)

    def test_guard_inner_outer(self):
        rows = census.scan("check.py", "deadline = time.monotonic() + 5\n"
                                      "while time.monotonic() < deadline:\n    event.wait(60)")
        self.assertEqual(len(list(census.findings(rows, []))), 1)

        child = census.scan("check.py", 'subprocess.run(["python", "-c", "time.sleep(1)"], timeout=5)')
        self.assertEqual(child[1].launcher_limit, "run at 1, 5 s")
        self.assertEqual(len(list(census.findings(child, []))), 2)

    def test_listed_entries_exist(self):
        row, = census.scan("check.py", "event.wait(2)")
        issue, = census.findings([], [listed(row)])
        self.assertIn("stale", issue)
