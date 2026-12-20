"""Read-only, identity-bound directory scopes for refresh consumers."""

from __future__ import annotations

import asyncio
import ctypes
import fcntl
import os
import stat
import sys
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from github_repo_auditor.local_identity import (
    _descriptor_identity,
    local_project_identity,
)
from github_repo_auditor.queue_directory import parse_output_identity
from github_repo_auditor.replacement_metadata import require_ownership_mount

_REFRESH = ContextVar("refresh_output_directory", default=None)
_WORKSPACE = ContextVar("refresh_workspace_directory", default=None)
_MAX_READ_BYTES = 512 * 1024 * 1024


@dataclass
class _ScopeLease:
    pid: int
    thread: threading.Thread
    task: object
    ancestor: _ScopeLease | None
    token: object = None
    active: bool = True


_LEASE: ContextVar[_ScopeLease | None] = ContextVar("refresh_scope_lease", default=None)


def _task():
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def _current_lease():
    lease = _LEASE.get()
    current = lease
    while current is not None:
        if (
            not current.active
            or current.pid != os.getpid()
            or current.thread is not threading.current_thread()
            or current.task is not _task()
        ):
            raise ValueError("Expired or foreign refresh scope.")
        current = current.ancestor
    if lease is not None:
        # Tokens belong to the exact Context that created them. A copied
        # Context can share the lease object but cannot reset this token.
        _LEASE.reset(lease.token)
        lease.token = _LEASE.set(lease)
    return lease


def _scope_get(variable):
    _current_lease()
    return variable.get()


class _OwnedScope:
    """Keep descriptor cleanup in the context that acquired the lease."""

    def __init__(self, manager):
        self.manager = manager
        self.lease = None
        self.state = "new"

    def __enter__(self):
        if self.state != "new":
            raise ValueError("Refresh scope is single-use.")
        ancestor = _current_lease()
        self.state = "entering"
        self.lease = _ScopeLease(
            os.getpid(), threading.current_thread(), _task(), ancestor
        )
        self.lease.token = _LEASE.set(self.lease)
        try:
            value = self.manager.__enter__()
        except BaseException:
            _LEASE.reset(self.lease.token)
            self.lease.active = False
            self.state = "closed"
            raise
        self.state = "entered"
        return value

    def __exit__(self, exc_type, exc, traceback):
        if self.state != "entered" or _current_lease() is not self.lease:
            raise ValueError("Expired or foreign refresh scope.")
        _LEASE.reset(self.lease.token)
        self.lease.active = False
        self.state = "closed"
        return self.manager.__exit__(exc_type, exc, traceback)


def _leased_scope(manager):
    def scoped(*args, **kwargs):
        return _OwnedScope(manager(*args, **kwargs))

    return scoped


@_leased_scope
@contextmanager
def pin_refresh_directory(expected: str):
    """Pin the current directory without changing its contents."""
    identity = parse_output_identity(expected)
    existing = _scope_get(_REFRESH)
    if existing is not None:
        require_refresh_directory()
        require_refresh_workspace()
        if identity != existing[2]:
            raise ValueError("Refresh output directory identity changed.")
        yield
        return
    named = Path.cwd()
    fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    token = None
    try:
        require_ownership_mount(fd)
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
    return _scope_get(_REFRESH)


def require_refresh_directory() -> None:
    pin = _scope_get(_REFRESH)
    if pin is None:
        return
    named, fd, identity = pin
    require_ownership_mount(fd)
    try:
        valid = (
            _descriptor_identity(fd) == identity
            and local_project_identity(str(named)) == identity
            and os.path.samestat(os.stat("."), os.fstat(fd))
        )
    except (OSError, ValueError) as error:
        raise ValueError("Refresh output directory identity changed.") from error
    if not valid:
        raise ValueError("Refresh output directory identity changed.")


@_leased_scope
@contextmanager
def pin_refresh_workspace(path: Path, *, registry=None, report=None, legacy=None):
    """Pin the canonical workspace and validate its standard read targets."""
    if _scope_get(_REFRESH) is None:
        yield
        return
    require_refresh_directory()
    existing = _scope_get(_WORKSPACE)
    if existing is not None:
        require_refresh_workspace()
    if not path.is_absolute() or str(path.resolve(strict=True)) != str(path):
        raise ValueError("Bound refresh requires a canonical workspace directory.")
    expected_registry = path / "project-registry.md"
    expected_report = path / "PORTFOLIO-AUDIT-REPORT.md"
    if (
        (registry is not None and registry != expected_registry)
        or (report is not None and report != expected_report)
        or (legacy is not None and legacy != expected_registry)
    ):
        raise ValueError("Bound refresh requires the standard workspace output paths.")
    if existing is not None:
        if path != existing[0]:
            raise ValueError("A different refresh workspace is already pinned.")
        publication_exists(expected_registry)
        publication_exists(expected_report)
        yield
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    token = None
    try:
        require_ownership_mount(fd)
        identity = _descriptor_identity(fd)
        if local_project_identity(str(path)) != identity:
            raise ValueError("Refresh workspace directory identity changed.")
        token = _WORKSPACE.set((path, fd, identity))
        require_refresh_workspace()
        publication_exists(expected_registry)
        publication_exists(expected_report)
        yield
    finally:
        if token is not None:
            _WORKSPACE.reset(token)
        os.close(fd)


def refresh_workspace():
    return _scope_get(_WORKSPACE)


def require_refresh_workspace() -> None:
    pin = _scope_get(_WORKSPACE)
    if pin is not None:
        require_refresh_directory()
        path, fd, identity = pin
        require_ownership_mount(fd)
        try:
            valid = (
                _descriptor_identity(fd) == identity
                and local_project_identity(str(path)) == identity
            )
        except (OSError, ValueError) as error:
            raise ValueError("Refresh workspace directory identity changed.") from error
        if not valid:
            raise ValueError("Refresh workspace directory identity changed.")


def publication_location(path: Path) -> tuple[str | Path, int | None]:
    """Resolve only direct children of the pinned output or standard workspace files."""
    output = _scope_get(_REFRESH)
    if output is None:
        return path, None
    require_refresh_directory()
    require_refresh_workspace()
    if path.name in {"", ".", ".."}:
        raise ValueError("Invalid publication filename.")
    if (path.parent == Path(".") and not path.is_absolute()) or (
        path.is_absolute() and path.parent == output[0]
    ):
        return path.name, output[1]
    workspace = _scope_get(_WORKSPACE)
    if (
        workspace is not None
        and path.is_absolute()
        and path.parent == workspace[0]
        and path.name in {"project-registry.md", "PORTFOLIO-AUDIT-REPORT.md"}
    ):
        return path.name, workspace[1]
    raise ValueError("Publication path is outside the pinned directories.")


def _require_regular(info) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Bound refresh refuses linked or nonregular destinations.")


def publication_exists(path: Path) -> bool:
    name, fd = publication_location(path)
    if fd is None:
        return path.exists()
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        _verify_read_parent(path, name, fd)
        return False
    _require_regular(info)
    _verify_read_parent(path, name, fd)
    return True


def _verify_read_parent(path: Path, name, fd: int) -> None:
    current_name, current_fd = publication_location(path)
    if (
        current_name != name
        or current_fd is None
        or not os.path.samestat(os.fstat(fd), os.fstat(current_fd))
    ):
        raise ValueError("Bound refresh input parent changed.")


def _read_identity(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_uid,
        info.st_gid,
        info.st_mode,
        info.st_nlink,
        info.st_size,
        info.st_ctime_ns,
    )


def _verify_named_read(path: Path, name, parent_fd, expected) -> None:
    current_name, current_fd = publication_location(path)
    if current_name != name or (parent_fd is None) != (current_fd is None):
        raise ValueError("Bound refresh input parent changed.")
    if parent_fd is not None and not os.path.samestat(
        os.fstat(parent_fd), os.fstat(current_fd)
    ):
        raise ValueError("Bound refresh input parent changed.")
    try:
        named = os.stat(current_name, dir_fd=current_fd, follow_symlinks=False)
    except FileNotFoundError as error:
        if parent_fd is not None:
            _verify_read_parent(path, name, parent_fd)
        raise ValueError("Bound refresh input changed during read.") from error
    _require_regular(named)
    if _read_identity(named) != _read_identity(expected):
        raise ValueError("Bound refresh input changed during read.")
    publication_location(path)


def _require_readable_file(fd: int, observed) -> None:
    info = os.fstat(fd)
    _require_regular(info)
    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    if (
        _read_identity(info) != _read_identity(observed)
        or flags & os.O_ACCMODE not in (os.O_RDONLY, os.O_RDWR)
        or flags & getattr(os, "O_PATH", 0)
    ):
        raise ValueError("Bound refresh requires a matching readable file handle.")


def _require_linux_procfs(fd: int) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        fstatfs = libc.fstatfs
    except AttributeError as error:
        raise OSError("Verified procfs is unavailable.") from error
    fstatfs.argtypes = (ctypes.c_int, ctypes.c_void_p)
    fstatfs.restype = ctypes.c_int
    buffer = (ctypes.c_long * 32)()
    if fstatfs(fd, ctypes.byref(buffer)) != 0 or buffer[0] != 0x9FA0:
        raise OSError("Verified procfs is unavailable.")


def _open_proc_readable(path_fd: int) -> int:
    """Reopen a held Linux O_PATH object through the calling thread's procfs."""
    proc_fd = os.open(
        "/proc", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    )
    try:
        _require_linux_procfs(proc_fd)
        native_id = getattr(threading, "get_native_id", None)
        if native_id is None:
            raise OSError("Verified procfs thread directory is unavailable.")
        thread_path = f"{os.getpid()}/task/{native_id()}"
        if os.readlink("thread-self", dir_fd=proc_fd) != thread_path:
            raise OSError("Verified procfs thread directory is unavailable.")
        descriptors = os.open(
            f"{thread_path}/fd",
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=proc_fd,
        )
        try:
            _require_linux_procfs(descriptors)
            return os.open(
                str(path_fd),
                os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC,
                dir_fd=descriptors,
            )
        finally:
            os.close(descriptors)
    finally:
        os.close(proc_fd)


@contextmanager
def _publication_read_handle(name, parent_fd, observed, readable_fd):
    """Own only the duplicate or Linux-acquired handle, never the caller's fd."""
    if readable_fd is not None:
        fd = os.dup(readable_fd)
        try:
            _require_readable_file(fd, observed)
            yield fd
        finally:
            os.close(fd)
        return
    if not sys.platform.startswith("linux") or not hasattr(os, "O_PATH"):
        raise ValueError(
            "A verified readable file handle is required on this platform."
        )
    try:
        path_fd = os.open(
            name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd
        )
    except FileNotFoundError as error:
        raise ValueError("Bound refresh input changed before opening.") from error
    try:
        info = os.fstat(path_fd)
        _require_regular(info)
        if _read_identity(info) != _read_identity(observed):
            raise ValueError("Bound refresh input changed before opening.")
        try:
            fd = _open_proc_readable(path_fd)
        except OSError as error:
            raise OSError("Verified procfs readable handle is unavailable.") from error
        try:
            _require_readable_file(fd, observed)
            yield fd
        finally:
            os.close(fd)
    finally:
        os.close(path_fd)


def publication_read(
    path: Path, *, max_bytes: int | None = None, readable_fd: int | None = None
) -> bytes:
    """Read a verified regular file up to 512 MiB or the smaller requested limit.

    On macOS the caller must supply a trusted readable descriptor. The caller
    retains ownership and its offset. Linux may acquire the same object using
    O_PATH and procfs. Unsupported acquisition fails closed on every platform.
    """
    if max_bytes is not None and max_bytes < 0:
        raise ValueError("Publication size limit must be nonnegative.")
    limit = _MAX_READ_BYTES if max_bytes is None else min(max_bytes, _MAX_READ_BYTES)
    name, fd = publication_location(path)
    try:
        observed = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        if fd is not None:
            _verify_read_parent(path, name, fd)
        raise
    _require_regular(observed)
    if observed.st_size > limit:
        raise ValueError("Bound refresh input exceeds its size limit.")
    with _publication_read_handle(name, fd, observed, readable_fd) as opened:
        info = os.fstat(opened)
        _require_regular(info)
        if _read_identity(info) != _read_identity(observed):
            raise ValueError("Bound refresh input changed before opening.")
        if info.st_size > limit:
            raise ValueError("Bound refresh input exceeds its size limit.")
        _verify_named_read(path, name, fd, info)
        content = bytearray()
        while len(content) <= info.st_size:
            chunk = os.pread(
                opened, min(1024 * 1024, info.st_size + 1 - len(content)), len(content)
            )
            if _read_identity(os.fstat(opened)) != _read_identity(info):
                raise ValueError("Bound refresh input changed during read.")
            _verify_named_read(path, name, fd, info)
            if not chunk:
                break
            if len(chunk) > info.st_size + 1 - len(content):
                raise ValueError("Bound refresh input size changed during read.")
            content.extend(chunk)
        after = os.fstat(opened)
        if (
            _read_identity(info) != _read_identity(after)
            or len(content) != info.st_size
        ):
            raise ValueError("Bound refresh input changed or exceeded its size limit.")
        _verify_named_read(path, name, fd, after)
        return bytes(content)
