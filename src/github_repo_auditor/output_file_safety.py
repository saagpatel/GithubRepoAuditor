"""Checks for ordinary CLI output files in trusted local directories.

These checks protect against accidental links and nonregular destinations.
They do not establish ownership of an untrusted directory or provide a
transaction across multiple outputs.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO


def _is_windows() -> bool:
    return os.name == "nt"


def _is_reparse_point(info: os.stat_result) -> bool:
    return bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _windows_directory(path: Path) -> os.stat_result:
    if not path.name or path.name in {".", ".."}:
        raise ValueError(f"Invalid output filename: {path}")
    info = path.parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or _is_reparse_point(info):
        raise ValueError(f"Output directory is linked or nonregular: {path.parent}")
    return info


def _windows_existing(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    _check_regular(info, path)
    return info


@contextmanager
def _windows_open(
    path: Path,
    *,
    write: bool,
    protected_file: os.stat_result | None = None,
    truncate: bool = True,
    require_new: bool = False,
    require_existing: bool = False,
) -> Iterator[BinaryIO]:
    # Windows lacks dir_fd operations. Check identities before truncation and
    # reject reparse points. This does not pin the directory against renames.
    directory = _windows_directory(path)
    existing = _windows_existing(path)
    if require_new and existing is not None:
        raise FileExistsError(path)
    if require_existing and existing is None:
        raise FileNotFoundError(path)
    if existing is None and not write:
        raise FileNotFoundError(path)
    flags = os.O_WRONLY if write else os.O_RDONLY
    flags |= getattr(os, "O_BINARY", 0)
    if existing is None:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(path, flags, 0o600)
    try:
        opened = os.fstat(fd)
        _check_regular(opened, path)
        named = _windows_existing(path)
        if (
            named is None
            or not os.path.samestat(opened, named)
            or (existing is not None and not os.path.samestat(existing, opened))
            or not os.path.samestat(directory, _windows_directory(path))
            or (protected_file is not None and os.path.samestat(opened, protected_file))
        ):
            raise ValueError(f"Output file or directory changed: {path}")
        if write and truncate and existing is not None:
            os.ftruncate(fd, 0)
        stream = os.fdopen(fd, "wb" if write else "rb")
        fd = -1
        with stream:
            yield stream
    finally:
        if fd != -1:
            os.close(fd)


def _check_regular(info: os.stat_result, path: Path) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or _is_reparse_point(info):
        raise ValueError(f"Output must be a singly linked regular file: {path}")


@contextmanager
def _output_directory(path: Path) -> Iterator[int]:
    if not path.name or path.name in {".", ".."}:
        raise ValueError(f"Invalid output filename: {path}")
    # Directory-relative operations require search permission. Prefer a
    # descriptor that does not additionally require directory read access.
    access = getattr(os, "O_SEARCH", getattr(os, "O_PATH", os.O_RDONLY))
    flags = access | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.parent, flags)
    try:
        _check_directory(path, fd)
        yield fd
    finally:
        os.close(fd)


def _check_directory(path: Path, fd: int) -> None:
    named = os.stat(path.parent, follow_symlinks=False)
    if not stat.S_ISDIR(named.st_mode) or not os.path.samestat(named, os.fstat(fd)):
        raise ValueError(f"Output directory changed: {path.parent}")


def _existing_file(path: Path, directory_fd: int) -> os.stat_result | None:
    try:
        info = os.stat(path.name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    _check_regular(info, path)
    return info


def validate_output_file(path: Path) -> None:
    """Preflight a destination. A missing file or directory may be created later."""
    if _is_windows():
        try:
            _windows_directory(path)
            _windows_existing(path)
        except FileNotFoundError:
            if path.parent.exists():
                raise
        return
    try:
        with _output_directory(path) as directory_fd:
            _existing_file(path, directory_fd)
    except FileNotFoundError:
        if path.parent.exists():
            raise


@contextmanager
def open_output_file(
    path: Path,
    *,
    protected_file: os.stat_result | None = None,
    truncate: bool = True,
    require_new: bool = False,
    require_existing: bool = False,
) -> Iterator[BinaryIO]:
    """Open a regular, singly linked output after checking its identity.

    The caller creates the parent directory if needed. Existing files are
    truncated only after the open descriptor and directory entry agree.
    Creation modes apply to POSIX permissions. Windows uses inherited ACLs.
    With truncate=False, the caller must validate the handle before truncating.
    """
    if _is_windows():
        with _windows_open(
            path,
            write=True,
            protected_file=protected_file,
            truncate=truncate,
            require_new=require_new,
            require_existing=require_existing,
        ) as stream:
            yield stream
        return
    with _output_directory(path) as directory_fd:
        existing = _existing_file(path, directory_fd)
        if require_new and existing is not None:
            raise FileExistsError(path)
        if require_existing and existing is None:
            raise FileNotFoundError(path)
        flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        if existing is None:
            flags |= os.O_CREAT | os.O_EXCL
        fd = os.open(path.name, flags, 0o600, dir_fd=directory_fd)
        try:
            opened = os.fstat(fd)
            _check_regular(opened, path)
            if protected_file is not None and os.path.samestat(opened, protected_file):
                raise ValueError(f"Output aliases the protected input: {path}")
            named = _existing_file(path, directory_fd)
            if (
                named is None
                or not os.path.samestat(opened, named)
                or (existing is not None and not os.path.samestat(existing, opened))
            ):
                raise ValueError(f"Output file changed: {path}")
            _check_directory(path, directory_fd)
            if truncate and existing is not None:
                os.ftruncate(fd, 0)
            stream = os.fdopen(fd, "wb")
            fd = -1
            with stream:
                yield stream
        finally:
            if fd != -1:
                os.close(fd)


def validate_open_output_file(
    path: Path, stream: BinaryIO, *, protected_files: tuple[os.stat_result, ...]
) -> os.stat_result:
    """Recheck an open, untruncated output against its name and protected files."""
    opened = os.fstat(stream.fileno())
    _check_regular(opened, path)
    if any(os.path.samestat(opened, info) for info in protected_files):
        raise ValueError(f"Output aliases a protected input or companion: {path}")
    validate_output_file(path)
    named = path.lstat()
    if not os.path.samestat(opened, named):
        raise ValueError(f"Output file changed: {path}")
    return opened


def same_file_snapshot(first: os.stat_result, second: os.stat_result) -> bool:
    """Compare identity and change metadata for a held input snapshot."""
    return (
        os.path.samestat(first, second)
        and first.st_size == second.st_size
        and first.st_mtime_ns == second.st_mtime_ns
        and first.st_ctime_ns == second.st_ctime_ns
    )


@contextmanager
def open_existing_output_file(path: Path) -> Iterator[BinaryIO]:
    """Read an existing ordinary output through its checked directory entry."""
    if _is_windows():
        with _windows_open(path, write=False) as stream:
            yield stream
        return
    with _output_directory(path) as directory_fd:
        existing = _existing_file(path, directory_fd)
        if existing is None:
            raise FileNotFoundError(path)
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd
        )
        try:
            opened = os.fstat(fd)
            _check_regular(opened, path)
            named = _existing_file(path, directory_fd)
            if (
                named is None
                or not os.path.samestat(existing, opened)
                or not os.path.samestat(opened, named)
            ):
                raise ValueError(f"Output file changed: {path}")
            _check_directory(path, directory_fd)
            stream = os.fdopen(fd, "rb")
            fd = -1
            with stream:
                yield stream
        finally:
            if fd != -1:
                os.close(fd)
