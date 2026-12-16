"""Bounded refresh uses the process's pinned working directory for output I/O."""

from __future__ import annotations

import os
import re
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


def require_refresh_destination(path: Path) -> None:
    """Refuse linked workspace destinations in a bound publication."""
    if _REFRESH.get() is None or not path.is_absolute():
        return
    require_refresh_directory()
    if path.resolve() != path:
        raise ValueError("Bound refresh requires canonical nonlinked destinations.")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Bound refresh refuses linked or nonregular destinations.")


_WORKSPACE = ContextVar("refresh_workspace_directory", default=None)


@contextmanager
def pin_refresh_workspace(path: Path, *, registry=None, report=None, legacy=None):
    """Pin the two compatibility outputs alongside the reviewed output directory."""
    if _REFRESH.get() is None:
        yield
        return
    if not path.is_absolute() or str(path.resolve(strict=True)) != str(path):
        raise ValueError("Bound refresh requires a canonical workspace directory.")
    expected_registry = path / "project-registry.md"
    expected_report = path / "PORTFOLIO-AUDIT-REPORT.md"
    if (
        registry is not None
        and registry != expected_registry
        or report is not None
        and report != expected_report
        or legacy is not None
        and legacy != expected_registry
    ):
        raise ValueError("Bound refresh requires the standard workspace output paths.")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    token = None
    try:
        identity = _descriptor_identity(fd)
        if local_project_identity(str(path)) != identity:
            raise ValueError("Refresh workspace directory identity changed.")
        token = _WORKSPACE.set((path, fd, identity))
        require_refresh_workspace()
        # Validate both existing destinations before reading or publishing either.
        publication_exists(expected_registry)
        publication_exists(expected_report)
        yield
    finally:
        if token is not None:
            _WORKSPACE.reset(token)
        os.close(fd)


def refresh_workspace():
    return _WORKSPACE.get()


def require_refresh_workspace() -> None:
    pin = _WORKSPACE.get()
    if pin is not None:
        path, fd, identity = pin
        if (
            _descriptor_identity(fd) != identity
            or local_project_identity(str(path)) != identity
        ):
            raise ValueError("Refresh workspace directory identity changed.")


def publication_location(path: Path) -> tuple[str | Path, int | None]:
    output = _REFRESH.get()
    if output is None:
        return path, None
    require_refresh_directory()
    require_refresh_workspace()
    if path.parent == Path(".") and not path.is_absolute():
        return path.name, output[1]
    if path.is_absolute() and path.parent == output[0]:
        return path.name, output[1]
    workspace = _WORKSPACE.get()
    if (
        workspace is not None
        and path.is_absolute()
        and path.parent == workspace[0]
        and (
            path.name in {"project-registry.md", "PORTFOLIO-AUDIT-REPORT.md"}
            or re.fullmatch(
                r"\.(?:project-registry\.md|PORTFOLIO-AUDIT-REPORT\.md)\.[0-9a-f]{32}\.tmp",
                path.name,
            )
        )
    ):
        return path.name, workspace[1]
    raise ValueError("Publication path is outside the pinned directories.")


def publication_exists(path: Path) -> bool:
    name, fd = publication_location(path)
    if fd is None:
        return path.exists()
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Bound refresh refuses linked or nonregular destinations.")
    return True


def publication_read(path: Path) -> bytes:
    name, fd = publication_location(path)
    if fd is None:
        return path.read_bytes()
    opened = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        info = os.fstat(opened)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Bound refresh refuses linked or nonregular destinations.")
        with os.fdopen(opened, "rb", closefd=False) as stream:
            return stream.read()
    finally:
        os.close(opened)


def publication_replace(source: Path, target: Path) -> None:
    source_name, source_fd = publication_location(source)
    target_name, target_fd = publication_location(target)
    if source_fd is None and target_fd is None:
        source.replace(target)
        return
    publication_exists(source)
    publication_exists(target)
    os.replace(source_name, target_name, src_dir_fd=source_fd, dst_dir_fd=target_fd)


def publication_unlink(path: Path) -> None:
    name, fd = publication_location(path)
    if fd is None:
        path.unlink(missing_ok=True)
        return
    if publication_exists(path):
        os.unlink(name, dir_fd=fd)


def publication_sync(directory: Path) -> None:
    output = _REFRESH.get()
    workspace = _WORKSPACE.get()
    if output is not None:
        require_refresh_directory()
        require_refresh_workspace()
        if directory == Path(".") or directory == output[0]:
            os.fsync(output[1])
            return
        if workspace is not None and directory == workspace[0]:
            os.fsync(workspace[1])
            return
        raise ValueError("Publication directory is outside the pinned directories.")
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
