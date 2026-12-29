"""Window records hold credential paths, survive temporary-folder cleanup and share a durable lock."""
from dataclasses import replace as evolve
import errno
import importlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import unittest
from unittest import mock

from tools.adapters.tests.account_fixture import use_account
from tools.adapters import store_lock
from tools.adapters.tests.test_relay_monitor import load_script


class WindowRecordTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name)
        self.home = self.base / "home"
        use_account(self, self.home)
        self.home.mkdir()
        self.runtime = self.base / "runtime"
        self.runtime.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.home)}))

    def module(self):
        self.assertTrue((Path(__file__).parents[1] / "window_record.py").is_file(),
                        "window record storage is not implemented")
        return importlib.import_module("tools.adapters.window_record")

    def record(self, module):
        return module.WindowRecord("cx-thread-1", "codex", "host-session", "seat-id", "v3-adapter.implementer",
                                   "project-id", str(self.home / "a b" / "é.key"), "internal-session", 2,
                                   str(self.home / "ready.json"), True, 1234)

    def checked_reader(self, module):
        self.assertTrue(callable(getattr(module, "read_checked", None)),
                        "A1 requires a checked window read")
        return module.read_checked

    def test_checked_read_distinguishes_absent_and_valid_in_one_open(self):
        m = self.module()
        read_checked = self.checked_reader(m)
        record = self.record(m)
        path = self.home / ".adt/windows/cx-thread-1.json"
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with mock.patch.object(m.os, "open", wraps=os.open) as opened:
            self.assertIsInstance(read_checked(record.window_key, home=self.home), m.Absent)
            opened.assert_called_once_with(path, flags)
        self.assertIsNone(m.read(record.window_key, home=self.home))

        m.write(record, home=self.home)
        path.write_bytes(path.read_bytes().ljust(65536, b" "))
        with mock.patch.object(m.os, "open", wraps=os.open) as opened:
            self.assertEqual(read_checked(record.window_key, home=self.home), record)
            opened.assert_called_once_with(path, flags)
        self.assertEqual(m.read(record.window_key, home=self.home), record)

    def test_checked_read_only_open_enoent_means_absent(self):
        m = self.module()
        read_checked = self.checked_reader(m)
        record = self.record(m)
        m.write(record, home=self.home)
        for operation, error in (("open", errno.EACCES), ("fstat", errno.ENOENT),
                                 ("fdopen", errno.EIO)):
            with self.subTest(operation=operation), mock.patch.object(
                    m.os, operation, side_effect=OSError(error, os.strerror(error))) as fault:
                self.assertIsInstance(read_checked(record.window_key, home=self.home), m.Unreadable)
                self.assertEqual(fault.call_count, 1)
                self.assertIsNone(m.read(record.window_key, home=self.home))
        self.assertEqual(read_checked(record.window_key, home=self.home), record)

    def test_checked_read_rejects_unsafe_or_invalid_records(self):
        m = self.module()
        read_checked = self.checked_reader(m)
        record = self.record(m)
        m.write(record, home=self.home)
        path = self.home / ".adt/windows/cx-thread-1.json"
        valid = path.read_bytes()

        def assert_unreadable():
            self.assertIsInstance(read_checked(record.window_key, home=self.home), m.Unreadable)
            self.assertIsNone(m.read(record.window_key, home=self.home))

        with self.subTest("wrong owner"), mock.patch.object(m.os, "getuid", return_value=os.getuid() + 1):
            assert_unreadable()
        with self.subTest("wrong mode"):
            path.chmod(0o644)
            assert_unreadable()
        path.chmod(0o600)
        for reason, data in (("oversize", valid.ljust(65537, b" ")),
                             ("bad JSON", b"{"),
                             ("another window", valid.replace(b"cx-thread-1", b"cx-thread-2"))):
            with self.subTest(reason):
                path.write_bytes(data)
                assert_unreadable()
        path.unlink()
        with self.subTest("directory"):
            path.mkdir(mode=0o600)
            assert_unreadable()
        path.rmdir()
        with self.subTest("symlink"):
            path.symlink_to(self.home / "missing")
            assert_unreadable()

    def test_window_record_fields_no_secret(self):
        m = self.module()
        record = self.record(m)
        key = Path(record.key_path)
        key.parent.mkdir()
        key.write_text("SECRET-NEVER-COPIED")
        m.write(record, home=self.home)
        path = self.home / ".adt/windows/cx-thread-1.json"
        body = path.read_text()
        self.assertNotIn("SECRET-NEVER-COPIED", body)
        self.assertEqual(json.loads(body), {
            "window_key": "cx-thread-1", "host": "codex", "host_session_id": "host-session",
            "seat_id": "seat-id", "seat_address": "v3-adapter.implementer", "project_id": "project-id",
            "key_path": str(key), "session_id": "internal-session", "generation": 2,
            "ready_path": str(self.home / "ready.json"), "connected": True, "written_at_ms": 1234})
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(m.read(record.window_key, home=self.home), record)
        # A writer copying the credential bytes must fail the same no-secret assertion.
        from dataclasses import asdict
        copied = asdict(record)
        copied["key_path"] = key.read_text()
        with mock.patch.object(m, "asdict", return_value=copied):
            m.write(record, home=self.home)
        with self.assertRaises(AssertionError):
            self.assertNotIn("SECRET-NEVER-COPIED", path.read_text())
        m.write(record, home=self.home)
        real_replace = os.replace
        observed = []
        def replace(source, destination):
            self.assertEqual(m.read(record.window_key, home=self.home), record)
            self.assertEqual(stat.S_IMODE(Path(source).stat().st_mode), 0o600)
            observed.append(Path(destination))
            return real_replace(source, destination)
        changed = evolve(record, connected=False)
        with store_lock.held(store_lock.WINDOWS, home=self.home, deadline=None):
            with mock.patch.object(m.os, "replace", side_effect=replace):
                self.assertTrue(m.mark_not_connected_if(record, home=self.home))
            self.assertFalse(m.mark_not_connected_if(evolve(record, window_key="missing-window"),
                                                     home=self.home))
        self.assertEqual(observed, [path])
        self.assertEqual(m.read(record.window_key, home=self.home), changed)
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_window_record_survives_tmpdir_clean(self):
        m = self.module()
        record = self.record(m)
        # This removes only a private runtime fixture, never the inherited TMPDIR.
        with mock.patch.dict(os.environ, {"TMPDIR": str(self.runtime)}):
            m.write(record, home=self.home)
            doomed = self.runtime / "old-record.json"
            with mock.patch.object(m, "_path", return_value=doomed):
                m.write(record, home=self.home)
            shutil.rmtree(self.runtime)
            self.assertEqual(m.read(record.window_key, home=self.home), record)
            with mock.patch.object(m, "_path", return_value=doomed):
                with self.assertRaises(AssertionError):
                    self.assertEqual(m.read(record.window_key, home=self.home), record)

    def test_key_path_with_space_round_trips(self):
        m = self.module()
        record = self.record(m)
        m.write(record, home=self.home)
        self.assertEqual(m.read(record.window_key, home=self.home).key_path.encode(),
                         str(self.home / "a b" / "é.key").encode())
        self.assertIsNone(m.read("missing-window", home=self.home))

    def test_window_lock_lives_beside_window_record(self):
        rm = load_script()
        with mock.patch.dict(os.environ, {"TMPDIR": str(self.runtime)}):
            first = rm.WindowLock("cx-lock-test", home=self.home)
            self.assertTrue(first.acquire())
            self.addCleanup(first.release)
            expected = self.home / ".adt/windows/cx-lock-test.lock"
            self.assertTrue(expected.is_file(), "window lock still lives in temporary storage")
            self.assertEqual(stat.S_IMODE(expected.parent.stat().st_mode), 0o700)
            shutil.rmtree(self.runtime)
            second = rm.WindowLock("cx-lock-test", home=self.home)
            self.assertFalse(second.acquire(), "temporary cleanup let a second doorbell run")
            first.release()
            self.assertTrue(second.acquire())
            second.release()
        # The old temporary-folder placement loses exclusion when its file is removed.
        import fcntl
        self.runtime.mkdir()
        old = self.runtime / "window.lock"
        a = os.open(old, os.O_CREAT | os.O_RDWR, 0o600)
        b = None
        try:
            fcntl.flock(a, fcntl.LOCK_EX | fcntl.LOCK_NB)
            old.unlink()
            b = os.open(old, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(b, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(a)
            if b is not None:
                os.close(b)
