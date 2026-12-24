"""Read the local doorbell note without turning damage into a fresh session."""

from __future__ import annotations

from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import stat


@dataclass(frozen=True)
class Missing:
    """The initial open found no note."""


@dataclass(frozen=True)
class Malformed:
    """The note is not a UTF-8 JSON object with unambiguous keys."""


@dataclass(frozen=True)
class Unreadable:
    """The note could not be opened or read."""

    error: OSError


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate note key")
    return result


def _invalid_constant(value: str):
    raise ValueError("invalid JSON constant")


def read_note(path: Path) -> dict | Missing | Malformed | Unreadable:
    """Only ENOENT at open proves absence. Never follow a link or wait on a pipe."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        return Missing() if exc.errno == errno.ENOENT else Unreadable(exc)

    try:
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return Unreadable(OSError(errno.EINVAL, "not a regular note"))
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read()
        finally:
            os.close(fd)
    except OSError as exc:
        return Unreadable(exc)

    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object,
                           parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        return Malformed()
    return value if isinstance(value, dict) else Malformed()
