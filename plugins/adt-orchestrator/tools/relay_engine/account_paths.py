"""Derive engine paths from the current account, without loading the store."""

import os
from pathlib import Path
import pwd


def account_home() -> str:
    return os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)


def store_root() -> Path:
    from relay_engine import account_layout

    return account_layout.store_root(account_home())
