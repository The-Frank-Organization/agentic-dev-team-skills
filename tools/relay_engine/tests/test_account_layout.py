"""Account paths and private folder creation in disposable homes."""

import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from relay_engine import account_paths


def _snapshot(folder):
    info = folder.lstat()
    return info.st_dev, info.st_ino, info.st_mode, sorted(os.listdir(folder))


def setUpModule():
    outer = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(outer.cleanup)
    home = Path(outer.name).resolve()
    folder = home / '.adt'
    folder.mkdir(mode=0o700)
    (folder / 'sentinel').touch()
    before = _snapshot(folder)
    unittest.enterModuleContext(patch.dict(os.environ, HOME=str(home)))
    unittest.enterModuleContext(patch.object(account_paths, 'account_home', return_value=str(home)))

    def check_outer():
        if _snapshot(folder) != before or os.path.lexists(home / '.adt-owner'):
            raise AssertionError('disposable outer account changed')

    unittest.addModuleCleanup(check_outer)


class AccountLayoutTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(account_paths, 'account_home', return_value=str(self.home)))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        from relay_engine import account_layout
        self.layout = account_layout
        self.folder = self.home / '.adt'

    def test_paths_create_nothing(self):
        layout = self.layout
        for home in (self.home, account_paths.account_home()):
            self.assertEqual(layout.account_folder(home), self.folder)
            self.assertEqual(layout.store_root(home), self.folder / 'store')
            self.assertEqual(layout.RUNTIME_COMPONENTS, ('.adt', 'run'))
            self.assertEqual(layout.owner_receipts(home), self.home / '.adt-owner' / 'receipts')
            self.assertEqual(layout.windows(home), self.folder / 'windows')
            self.assertEqual(layout.pending_ends(home), self.folder / 'pending-ends')
            self.assertEqual(layout.sessions(home), self.folder / 'sessions')
            self.assertEqual(layout.launcher(home), self.folder / 'bin' / 'adt')
            self.assertEqual(self.home / layout.LAUNCHER, layout.launcher(home))
            self.assertEqual(self.home / layout.SESSIONS, layout.sessions(home))
        self.assertEqual(list(self.home.iterdir()), [])

    def test_creation_restores_owner_write(self):
        previous = os.umask(0o277)
        try:
            self.assertIsNone(self.layout.ensure_account_folder(str(self.home)))
        finally:
            os.umask(previous)
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o700)
        with patch.object(os, 'fchmod', side_effect=AssertionError):
            self.layout.ensure_account_folder(self.home)

    def test_existing_windows_preserved(self):
        self.folder.mkdir()
        windows = self.folder / 'windows'
        windows.mkdir()
        record = windows / 'record'
        record.write_bytes(b'keep')
        before = _snapshot(windows)
        self.folder.chmod(0o755)
        self.layout.ensure_account_folder(self.home)
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o700)
        self.assertEqual(_snapshot(windows), before)
        self.assertEqual(record.read_bytes(), b'keep')

    def refused(self, cause):
        with self.assertRaises(self.layout.AccountFolderUnsafe) as error:
            self.layout.ensure_account_folder(self.home)
        self.assertEqual(error.exception.cause, 'account_folder_' + cause)

    def test_link_and_file(self):
        target = self.home / 'other'
        target.mkdir()
        target.chmod(0o755)
        before = _snapshot(target)
        self.folder.symlink_to(target)
        self.refused('link')
        self.assertEqual(_snapshot(target), before)
        self.assertTrue(self.folder.is_symlink())
        self.folder.unlink()
        self.folder.write_bytes(b'keep')
        self.refused('kind')
        self.assertEqual(self.folder.read_bytes(), b'keep')

    def test_unopened(self):
        self.folder.mkdir()
        before = _snapshot(self.folder)
        with patch.object(os, 'open', side_effect=PermissionError):
            self.refused('unopened')
        self.assertEqual(_snapshot(self.folder), before)

    def test_no_owner_permission_added(self):
        self.folder.mkdir()
        self.folder.chmod(0o500)
        self.refused('mode')
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o500)

    def test_wrong_owner_before_chmod(self):
        with (patch.object(os, 'getuid', return_value=os.getuid() + 1),
              patch.object(os, 'fchmod', side_effect=AssertionError)):
            self.refused('owner')
            self.folder.chmod(0o755)
            self.refused('owner')

    def test_missing_home(self):
        missing = self.home / 'absent'
        with self.assertRaises(self.layout.AccountFolderUnsafe):
            self.layout.ensure_account_folder(missing)
        self.assertFalse(missing.exists())

    def test_concurrent_creator_keeps_its_entries(self):
        mkdir = os.mkdir

        def create_first(path, mode):
            mkdir(path, mode)
            self.folder.chmod(0o755)
            (self.folder / 'windows').touch()
            raise FileExistsError

        with patch.object(os, 'mkdir', side_effect=create_first):
            self.layout.ensure_account_folder(self.home)
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o700)
        self.assertTrue((self.folder / 'windows').is_file())

    def test_creation_restores_all_owner_bits(self):
        previous = os.umask(0o777)
        try:
            self.layout.ensure_account_folder(self.home)
        except self.layout.AccountFolderUnsafe:
            self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0)
            raise
        finally:
            os.umask(previous)
        before = _snapshot(self.folder)
        self.assertEqual(stat.S_IMODE(before[2]), 0o700)
        self.layout.ensure_account_folder(self.home)
        self.assertEqual(_snapshot(self.folder), before)

    def test_replaced_after_creation(self):
        chmod = os.chmod
        original = self.home / 'original'

        def replace_after_chmod(path, mode):
            chmod(path, mode)
            self.folder.rename(original)
            self.folder.mkdir(mode=0o700)

        with patch.object(os, 'chmod', side_effect=replace_after_chmod):
            self.refused('unopened')
        self.assertNotEqual(original.stat().st_ino, self.folder.stat().st_ino)
