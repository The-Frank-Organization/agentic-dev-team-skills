"""Paths relative to an explicit account home, independent of engine startup."""

import os
from pathlib import Path
import stat


_ACCOUNT = '.adt'
RUNTIME_COMPONENTS = (_ACCOUNT, 'run')
LAUNCHER = f'{_ACCOUNT}/bin/adt'
SESSIONS = f'{_ACCOUNT}/sessions'


def account_folder(home) -> Path:
    return Path(home) / _ACCOUNT


def store_root(home) -> Path:
    return account_folder(home) / 'store'


def owner_receipts(home) -> Path:
    return Path(home) / '.adt-owner' / 'receipts'


def windows(home) -> Path:
    return account_folder(home) / 'windows'


def sessions(home) -> Path:
    return Path(home) / SESSIONS


def pending_ends(home) -> Path:
    return account_folder(home) / 'pending-ends'


def kit_interpreter(home) -> Path:
    return account_folder(home) / 'kit-python'


def launcher(home) -> Path:
    return Path(home) / LAUNCHER


class AccountFolderUnsafe(ValueError):
    """The account folder could not be established as private."""

    def __init__(self, cause: str):
        self.cause = cause
        super().__init__(cause)


def _open_failure(folder: Path) -> str:
    # O_DIRECTORY and O_NOFOLLOW can report the same errno for a file and a link.
    try:
        mode = folder.lstat().st_mode
    except OSError:
        return 'account_folder_unopened'
    if stat.S_ISLNK(mode):
        return 'account_folder_link'
    if not stat.S_ISDIR(mode):
        return 'account_folder_kind'
    return 'account_folder_unopened'


def ensure_account_folder(home) -> None:
    """Create the account folder or remove excess access from an owned directory."""
    folder = account_folder(home)
    try:
        os.mkdir(folder, mode=0o700)
    except FileExistsError:
        created_inode = None
    except OSError as error:
        raise AccountFolderUnsafe('account_folder_unopened') from error
    else:
        # A restrictive umask can prevent even the creator from opening the folder.
        try:
            entry = folder.lstat()
        except OSError as error:
            raise AccountFolderUnsafe('account_folder_unopened') from error
        if not stat.S_ISDIR(entry.st_mode):
            raise AccountFolderUnsafe('account_folder_kind')
        if entry.st_uid != os.getuid():
            raise AccountFolderUnsafe('account_folder_owner')
        created_inode = entry.st_ino
        try:
            os.chmod(folder, 0o700)
        except OSError as error:
            raise AccountFolderUnsafe('account_folder_mode') from error

    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as error:
        raise AccountFolderUnsafe(_open_failure(folder)) from error
    try:
        info = os.fstat(fd)
        if created_inode is not None and info.st_ino != created_inode:
            raise AccountFolderUnsafe('account_folder_unopened')
        if info.st_uid != os.getuid():
            raise AccountFolderUnsafe('account_folder_owner')
        mode = stat.S_IMODE(info.st_mode)
        if mode == 0o700:
            return
        if created_inode is None and mode & 0o700 == 0o700 and mode & 0o077:
            os.fchmod(fd, 0o700)
        else:
            raise AccountFolderUnsafe('account_folder_mode')
    except OSError as error:
        raise AccountFolderUnsafe('account_folder_mode') from error
    finally:
        os.close(fd)
