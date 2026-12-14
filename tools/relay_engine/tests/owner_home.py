"""Separate the module sentinel from the disposable home of each owner fixture."""
from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from relay_engine import account_paths


@contextmanager
def selected(home):
    with (patch.dict(os.environ, HOME=str(home)),
          patch.object(account_paths, 'account_home', return_value=str(home))):
        yield


def guard_module():
    directory = tempfile.TemporaryDirectory(prefix='outer-', dir='/tmp')
    unittest.addModuleCleanup(directory.cleanup)
    home = Path(directory.name).resolve()
    folder = home / '.adt'
    folder.mkdir(mode=0o700)
    (folder / 'sentinel').touch()
    unittest.enterModuleContext(selected(home))

    def snapshot():
        info = folder.lstat()
        return info.st_dev, info.st_ino, info.st_mode, sorted(os.listdir(folder))

    before = snapshot()

    def check():
        if snapshot() != before or os.path.lexists(home / '.adt-owner'):
            raise AssertionError('The outer account changed.')

    unittest.addModuleCleanup(check)


def fixture(test, home=None):
    if home is None:
        home = Path(test.enterContext(tempfile.TemporaryDirectory(prefix='oh-', dir='/tmp'))).resolve()
    test.enterContext(selected(home))
