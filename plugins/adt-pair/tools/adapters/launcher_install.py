"""Install the operator's launcher without opening or creating an engine store."""

from contextlib import contextmanager, suppress
import os
from pathlib import Path
import secrets
import shlex
import stat
import sys

from relay_engine import account_layout


def _check_folder(entry):
    if not stat.S_ISDIR(entry.st_mode) or entry.st_uid != os.getuid():
        raise ValueError("unexpected launcher folder")


@contextmanager
def _private_folder(folder):
    created = None
    try:
        os.mkdir(folder, mode=0o700)
    except FileExistsError:
        pass
    else:
        created = folder.lstat()
        _check_folder(created)
        # A restrictive umask can remove read access before the first open.
        os.chmod(folder, 0o700)

    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        entry = os.fstat(fd)
        if created is not None and not os.path.samestat(created, entry):
            raise ValueError("launcher folder replaced")
        _check_folder(entry)
        mode = stat.S_IMODE(entry.st_mode)
        if mode != 0o700:
            if created is not None or mode & 0o700 != 0o700 or not mode & 0o077:
                raise ValueError("unexpected launcher folder mode")
            os.fchmod(fd, 0o700)
        yield fd
    finally:
        os.close(fd)


def _script(target, interpreter):
    message = f"adt: Cannot find {target}. Run python3 PATH/tools/adt engine install from the current installation."
    path = shlex.quote(str(target))
    return (f'#!/bin/sh\n'
            f'if [ ! -f {path} ]; then\n'
            f'    printf "%s\\n" {shlex.quote(message)} >&2\n'
            f'    exit 127\n'
            f'fi\n'
            f'exec {shlex.quote(interpreter)} {path} "$@"\n')


def install_launcher(home, *, target, interpreter, version_info=sys.version_info) -> Path:
    if version_info[:2] < (3, 11):
        raise ValueError("Python 3.11 or newer required")
    if not os.path.isabs(interpreter):
        raise ValueError("absolute interpreter required")
    account_layout.ensure_account_folder(home)
    launcher = account_layout.launcher(home)
    record = account_layout.kit_interpreter(home)
    with _private_folder(record.parent) as account, _private_folder(launcher.parent) as folder:
        try:
            entry = os.stat(launcher.name, dir_fd=folder, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(entry.st_mode) or entry.st_uid != os.getuid():
                raise ValueError("unexpected launcher entry")

        try:
            link = os.stat(record.name, dir_fd=account, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISLNK(link.st_mode) or link.st_uid != os.getuid():
                raise ValueError("unexpected interpreter entry")

        name = ".launcher-" + secrets.token_hex(16)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700, dir_fd=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as output:
                os.fchmod(fd, 0o700)
                output.write(_script(target, interpreter))
                output.flush()
                os.fsync(fd)
            temporary = ".interpreter-" + secrets.token_hex(16)
            os.symlink(interpreter, temporary, dir_fd=account)
            try:
                os.replace(temporary, record.name, src_dir_fd=account, dst_dir_fd=account)
            except BaseException:
                with suppress(FileNotFoundError):
                    os.unlink(temporary, dir_fd=account)
                raise
            os.replace(name, launcher.name, src_dir_fd=folder, dst_dir_fd=folder)
        except BaseException:
            with suppress(FileNotFoundError):
                os.unlink(name, dir_fd=folder)
            raise
    return launcher
