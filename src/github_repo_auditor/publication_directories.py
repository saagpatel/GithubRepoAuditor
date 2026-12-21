"""Scoped directory bindings for ordinary publication locks.

Paths may have different spellings or resolve through symlinks. Lock ownership
and ordering use the opened directory's identity, never its spelling.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
import fcntl
import os
from pathlib import Path
import threading


class PublicationDirectoryError(OSError):
    """A directory could not be bound or locked for publication."""

    def __init__(self, path: Path, cause: OSError):
        super().__init__(cause.errno, str(cause), str(path))
        self.path = path


class _Scoped:
    """Ownership of borrowed descriptors cannot be copied or serialized."""

    def __copy__(self):
        raise TypeError("Publication scopes cannot be copied.")

    def __deepcopy__(self, memo):
        raise TypeError("Publication scopes cannot be copied.")

    def __reduce_ex__(self, protocol):
        raise TypeError("Publication scopes cannot be serialized.")


class _Lifetime(_Scoped):
    def __init__(self, owner_pid: int):
        self.owner_pid = owner_pid
        self.active = True

    def require_active(self) -> None:
        if not self.active or self.owner_pid != os.getpid():
            raise ValueError(
                "Publication directory scope has ended or belongs to another process."
            )


class _OwnedDescriptor(_Scoped):
    """An owned descriptor whose cleanup cannot close a reused child fd."""

    def __init__(self, fd: int):
        self._fd = fd
        self._pid = os.getpid()

    @property
    def fd(self) -> int:
        if self._pid != os.getpid() or _descriptors.get(self._fd) is not self:
            raise ValueError("Publication descriptor has ended.")
        return self._fd

    def close(self) -> None:
        if self._pid != os.getpid():
            return
        with _fork_gate:
            if _descriptors.get(self._fd) is self:
                del _descriptors[self._fd]
                os.close(self._fd)


# The gate protects only descriptor creation/registration and removal/close.
# In particular, it is never held while waiting for a publication flock.
_fork_gate = threading.RLock()
_descriptors: dict[int, _OwnedDescriptor] = {}


def _before_fork() -> None:
    _fork_gate.acquire()


def _after_fork_parent() -> None:
    _fork_gate.release()


def _after_fork_child() -> None:
    try:
        current_pid = os.getpid()
        # Earlier child callbacks may already have opened new scopes. Preserve
        # their handles, and never close a number whose registry entry changed.
        for fd, owned in tuple(_descriptors.items()):
            if owned._pid == current_pid or _descriptors.get(fd) is not owned:
                continue
            del _descriptors[fd]
            try:
                os.close(fd)
            except OSError:
                # Close may already have released this number. Retrying could
                # close a reused fd. Still release every other inherited copy.
                continue
    finally:
        _fork_gate.release()


os.register_at_fork(
    before=_before_fork,
    after_in_parent=_after_fork_parent,
    after_in_child=_after_fork_child,
)


def _open_owned(path: Path | str, *, dir_fd: int | None = None) -> _OwnedDescriptor:
    with _fork_gate:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY, dir_fd=dir_fd)
        try:
            owned = _OwnedDescriptor(fd)
            _descriptors[fd] = owned
            return owned
        except BaseException:
            os.close(fd)
            raise


@dataclass(frozen=True)
class BoundDirectory(_Scoped):
    """An open directory, usable only inside its owning lock scope."""

    # The non-dataclass descriptor rejects deepcopy, including the conversion
    # performed by dataclasses.asdict/astuple.
    _descriptor: _OwnedDescriptor = field(repr=False)
    _identity: tuple[int, int]
    _path: Path
    _lifetime: _Lifetime = field(repr=False, compare=False)

    @property
    def fd(self) -> int:
        self._lifetime.require_active()
        return self._descriptor.fd

    @property
    def identity(self) -> tuple[int, int]:
        self._lifetime.require_active()
        return self._identity

    @property
    def path(self) -> Path:
        self._lifetime.require_active()
        return self._path


class PublicationDirectories(_Scoped):
    """Resolve previously bound path spellings without reopening them."""

    def __init__(
        self, bindings: dict[Path, BoundDirectory], recovery: Path, lifetime: _Lifetime
    ):
        lifetime.require_active()
        if any(bound._lifetime is not lifetime for bound in bindings.values()):
            raise ValueError("Publication bindings belong to a different scope.")
        self._bindings = bindings
        self._recovery = recovery
        self._lifetime = lifetime

    def directory(self, path: Path) -> BoundDirectory:
        self._lifetime.require_active()
        try:
            return self._bindings[path]
        except KeyError:
            raise ValueError("Publication directory was not bound.") from None

    @property
    def all(self) -> tuple[BoundDirectory, ...]:
        self._lifetime.require_active()
        return tuple(self._bindings.values())

    @property
    def recovery(self) -> BoundDirectory:
        return self.directory(self._recovery)


@contextmanager
def _bind_directory(
    path: Path, cwd_fd: int | None, cwd: Path | None, lifetime: _Lifetime
) -> Iterator[BoundDirectory]:
    """Own one spelling, including cleanup when identity verification fails."""
    label = path
    if not path.is_absolute():
        if cwd is None:
            raise OSError("Relative publication path has no working directory.")
        label = cwd / path
    owned = _open_owned(path, dir_fd=cwd_fd)
    try:
        fd = owned.fd
        info = os.fstat(fd)
        identity = (info.st_dev, info.st_ino)
        resolved = Path(os.path.realpath(label, strict=True))
        named = resolved.stat(follow_symlinks=False)
        if (named.st_dev, named.st_ino) != identity:
            raise OSError("Publication directory changed while binding.")
        # A bind mount may share an inode but have distinct permissions.
        yield BoundDirectory(owned, identity, resolved, lifetime)
    finally:
        owned.close()


@contextmanager
def locked_publication_directories(
    paths: Iterable[Path], *, recovery_directory: Path
) -> Iterator[PublicationDirectories]:
    """Bind each spelling and lock each directory identity once, in order."""
    lifetime = _Lifetime(os.getpid())
    cwd = None
    cwd_handle = None
    try:
        # Capture before consuming paths. Absolute inputs do not require a cwd.
        cwd_error = None
        try:
            cwd_handle = _open_owned(".")
            cwd_fd = cwd_handle.fd
            cwd = Path.cwd()
            if not os.path.samestat(os.fstat(cwd_fd), cwd.stat()):
                raise OSError("Working directory changed while binding.")
        except OSError as exc:
            cwd_error = exc

        cwd_fd = cwd_handle.fd if cwd_handle is not None else None

        keys = set(paths)
        keys.add(recovery_directory)
        bindings = {}
        by_identity: dict[tuple[int, int], BoundDirectory] = {}
        with ExitStack() as opened:
            for path in sorted(keys):
                try:
                    if not path.is_absolute() and cwd_error is not None:
                        raise cwd_error
                    bound = opened.enter_context(
                        _bind_directory(path, cwd_fd, cwd, lifetime)
                    )
                    bindings[path] = bound
                    by_identity.setdefault(bound.identity, bound)
                except OSError as exc:
                    raise PublicationDirectoryError(path, exc) from exc
            with ExitStack() as locks:
                try:
                    for identity in sorted(by_identity):
                        bound = by_identity[identity]
                        try:
                            # An independent open file description keeps borrowed
                            # directory duplicates from retaining the lock.
                            lock_handle = _open_owned(".", dir_fd=bound.fd)
                            locks.callback(lock_handle.close)
                            fd = lock_handle.fd
                            info = os.fstat(fd)
                            if (info.st_dev, info.st_ino) != identity:
                                raise OSError("Publication lock directory changed.")
                            fcntl.flock(fd, fcntl.LOCK_EX)
                        except OSError as exc:
                            raise PublicationDirectoryError(bound.path, exc) from exc
                        locks.callback(
                            _unlock_in_owner, lock_handle, lifetime.owner_pid
                        )
                    directories = PublicationDirectories(
                        bindings, recovery_directory, lifetime
                    )
                    yield directories
                finally:
                    # Borrowed bindings expire before the first unlock callback.
                    lifetime.active = False
    finally:
        lifetime.active = False
        if cwd_handle is not None:
            cwd_handle.close()


def _unlock_in_owner(handle: _OwnedDescriptor, owner_pid: int) -> None:
    """A forked child must not unlock the parent's open file description."""
    if os.getpid() == owner_pid:
        fcntl.flock(handle.fd, fcntl.LOCK_UN)
