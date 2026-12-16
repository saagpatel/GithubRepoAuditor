"""Identity of a canonical local project directory."""

from __future__ import annotations

import os
import re
from pathlib import Path


def local_project_identity(value: str) -> dict[str, int | str]:
    path = Path(value)
    if not value or not path.is_absolute() or str(path.resolve(strict=True)) != value:
        raise ValueError("Local project path must be canonical.")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        current = path.lstat()
        if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
            raise ValueError("Local project directory changed.")
        return {"version": 1, "device": str(info.st_dev), "inode": str(info.st_ino)}
    finally:
        os.close(fd)


def valid_local_identity(identity: object) -> bool:
    def u64(value: object, *, positive: bool) -> bool:
        return (
            isinstance(value, str)
            and len(value) <= 20
            and re.fullmatch(r"[1-9][0-9]*" if positive else r"0|[1-9][0-9]*", value)
            is not None
            and int(value) <= 2**64 - 1
        )

    return (
        isinstance(identity, dict)
        and set(identity) == {"version", "device", "inode"}
        and type(identity["version"]) is int
        and identity["version"] == 1
        and u64(identity["device"], positive=False)
        and u64(identity["inode"], positive=True)
    )


def require_local_identity(path: str, identity: object) -> None:
    if not valid_local_identity(identity) or local_project_identity(path) != identity:
        raise ValueError("Local project directory identity changed; propose again.")
