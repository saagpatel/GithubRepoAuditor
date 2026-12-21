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
    active: bool = True


@dataclass(frozen=True)
class BoundDirectory(_Scoped):
    """An open directory, usable only inside its owning lock scope."""

    _fd: int = field(repr=False)
    identity: tuple[int, int]
    path: Path
    _lifetime: _Lifetime = field(default_factory=_Lifetime, repr=False, compare=False)

    @property
    def fd(self) -> int:
        if not self._lifetime.active:
            raise ValueError("Publication directory scope has ended.")
        return self._fd


class PublicationDirectories(_Scoped):
    """Resolve previously bound path spellings without reopening them."""

    def __init__(self, bindings: dict[Path, BoundDirectory], recovery: Path):
        self._bindings = bindings
        self._recovery = recovery
        self._active = True

    def directory(self, path: Path) -> BoundDirectory:
        if not self._active:
            raise ValueError("Publication directory scope has ended.")
        try:
            return self._bindings[path]
        except KeyError:
            raise ValueError("Publication directory was not bound.") from None

    @property
    def all(self) -> tuple[BoundDirectory, ...]:
        if not self._active:
            raise ValueError("Publication directory scope has ended.")
        return tuple(self._bindings.values())

    @property
    def recovery(self) -> BoundDirectory:
        return self.directory(self._recovery)


@contextmanager
def _bind_directory(
    path: Path, cwd_fd: int | None, cwd: Path | None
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
        bound = BoundDirectory(fd, identity, resolved)
        try:
            yield bound
        finally:
            bound._lifetime.active = False
    finally:
        os.close(fd)


@contextmanager
def locked_publication_directories(
    paths: Iterable[Path], *, recovery_directory: Path
) -> Iterator[PublicationDirectories]:
    """Bind each spelling and lock each directory identity once, in order."""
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
                    bound = opened.enter_context(_bind_directory(path, cwd_fd, cwd))
                    bindings[path] = bound
                    by_identity.setdefault(bound.identity, bound)
                except OSError as exc:
                    raise PublicationDirectoryError(path, exc) from exc
            with ExitStack() as locks:
                for identity in sorted(by_identity):
                    bound = by_identity[identity]
                    try:
                        fcntl.flock(bound.fd, fcntl.LOCK_EX)
                    except OSError as exc:
                        raise PublicationDirectoryError(bound.path, exc) from exc
                    locks.callback(fcntl.flock, bound.fd, fcntl.LOCK_UN)
                directories = PublicationDirectories(bindings, recovery_directory)
                try:
                    yield directories
                finally:
                    directories._active = False
    finally:
        if cwd_fd is not None:
            os.close(cwd_fd)
