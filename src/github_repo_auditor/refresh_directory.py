"""Bounded refresh uses the process's pinned working directory for output I/O."""

from __future__ import annotations

import os
import stat
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

from github_repo_auditor.local_identity import (
    _descriptor_identity,
    local_project_identity,
)
from github_repo_auditor.queue_directory import parse_output_identity

_REFRESH = ContextVar("refresh_output_directory", default=None)


class RefreshOutputUncertain(RuntimeError):
    """A replacement occurred but durability could not be confirmed."""


@contextmanager
def pin_refresh_directory(expected: str):
    """Pin the CLI's working directory; callers must use relative output names."""
    identity = parse_output_identity(expected)
    named = Path.cwd()
    fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    token = None
    try:
        if (
            _descriptor_identity(fd) != identity
            or local_project_identity(str(named)) != identity
        ):
            raise ValueError("Refresh output directory identity changed.")
        token = _REFRESH.set((named, fd, identity))
        require_refresh_directory()
        yield
    finally:
        if token is not None:
            _REFRESH.reset(token)
        os.close(fd)


def refresh_directory():
    return _REFRESH.get()


def require_refresh_directory() -> None:
    pin = _REFRESH.get()
    if pin is None:
        return
    named, fd, identity = pin
    if (
        _descriptor_identity(fd) != identity
        or local_project_identity(str(named)) != identity
        or not os.path.samestat(os.stat("."), os.fstat(fd))
    ):
        raise ValueError("Refresh output directory identity changed.")


def write_refresh_text(path: Path, content: str) -> None:
    """Atomically replace a direct output child without following links."""
    pin = _REFRESH.get()
    if pin is None:
        path.write_text(content, encoding="utf-8")
        return
    require_refresh_directory()
    if path.is_absolute() or path.parent != Path(".") or path.name in {"", ".", ".."}:
        raise ValueError("Bound refresh output must be a direct directory child.")
    fd = pin[1]
    mode = 0o600
    try:
        info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Bound refresh refuses linked or nonregular output.")
        mode = stat.S_IMODE(info.st_mode)
    temporary = f".{path.name}.{uuid4().hex}.tmp"
    staged = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=fd
    )
    try:
        with os.fdopen(staged, "wb") as stream:
            stream.write(content.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        require_refresh_directory()
        os.replace(temporary, path.name, src_dir_fd=fd, dst_dir_fd=fd)
        try:
            os.fsync(fd)
        except OSError as error:
            raise RefreshOutputUncertain(
                "Refresh output durability is uncertain."
            ) from error
    finally:
        try:
            os.unlink(temporary, dir_fd=fd)
        except FileNotFoundError:
            pass


def validate_refresh_output_tree() -> None:
    """Refuse linked output entries before legacy report writers run."""
    if _REFRESH.get() is None:
        return
    require_refresh_directory()
    pending = [(Path("."), 0)]
    count = 0
    while pending:
        directory, depth = pending.pop()
        if depth > 8:
            raise ValueError("Bound refresh output exceeds the directory depth limit.")
        with os.scandir(directory) as entries:
            for entry in entries:
                count += 1
                if count > 20000:
                    raise ValueError("Bound refresh output exceeds the entry limit.")
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    pending.append((Path(entry.path), depth + 1))
                elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError(
                        "Bound refresh refuses linked or nonregular output."
                    )
