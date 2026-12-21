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


@dataclass
class _Lifetime(_Scoped):
    owner_pid: int
    active: bool = True

    def require_active(self) -> None:
        if not self.active or self.owner_pid != os.getpid():
            raise ValueError(
                "Publication directory scope has ended or belongs to another process."
            )


@dataclass(frozen=True)
class BoundDirectory(_Scoped):
    """An open directory, usable only inside its owning lock scope."""

    _fd: int = field(repr=False)
    _identity: tuple[int, int]
    _path: Path
    _lifetime: _Lifetime = field(repr=False, compare=False)

    @property
    def fd(self) -> int:
        self._lifetime.require_active()
        return self._fd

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
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY, dir_fd=cwd_fd)
    try:
        info = os.fstat(fd)
        identity = (info.st_dev, info.st_ino)
        resolved = Path(os.path.realpath(label, strict=True))
        named = resolved.stat(follow_symlinks=False)
        if (named.st_dev, named.st_ino) != identity:
            raise OSError("Publication directory changed while binding.")
        # A bind mount may share an inode but have distinct permissions.
        yield BoundDirectory(fd, identity, resolved, lifetime)
    finally:
        os.close(fd)


@contextmanager
def locked_publication_directories(
    paths: Iterable[Path], *, recovery_directory: Path
) -> Iterator[PublicationDirectories]:
    """Bind each spelling and lock each directory identity once, in order."""
    lifetime = _Lifetime(os.getpid())
    cwd_fd = None
    try:
        # Capture before consuming paths. Absolute inputs do not require a cwd.
        cwd = None
        cwd_error = None
        try:
            cwd_fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY)
            cwd = Path.cwd()
            if not os.path.samestat(os.fstat(cwd_fd), cwd.stat()):
                raise OSError("Working directory changed while binding.")
        except OSError as exc:
            cwd_error = exc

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
                        fd = bound.fd
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX)
                        except OSError as exc:
                            raise PublicationDirectoryError(bound.path, exc) from exc
                        locks.callback(_unlock_in_owner, fd, lifetime.owner_pid)
                    directories = PublicationDirectories(
                        bindings, recovery_directory, lifetime
                    )
                    yield directories
                finally:
                    # Borrowed bindings expire before the first unlock callback.
                    lifetime.active = False
    finally:
        lifetime.active = False
        if cwd_fd is not None:
            os.close(cwd_fd)


def _unlock_in_owner(fd: int, owner_pid: int) -> None:
    """A forked child must not unlock the parent's open file description."""
    if os.getpid() == owner_pid:
        fcntl.flock(fd, fcntl.LOCK_UN)
