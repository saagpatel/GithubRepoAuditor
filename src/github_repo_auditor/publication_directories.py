"""Scoped directory bindings for ordinary publication locks.

Paths may have different spellings or resolve through symlinks. Lock ownership
and ordering use the opened directory's identity, never its spelling.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import fcntl
import os
from pathlib import Path


class PublicationDirectoryError(OSError):
    """A directory could not be bound or locked for publication."""

    def __init__(self, path: Path, cause: OSError):
        super().__init__(cause.errno, str(cause), str(path))
        self.path = path


@dataclass(frozen=True)
class BoundDirectory:
    """An open directory, usable only inside its owning lock scope."""

    fd: int
    identity: tuple[int, int]
    path: Path


class PublicationDirectories:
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
def locked_publication_directories(
    paths: Iterable[Path], *, recovery_directory: Path
) -> Iterator[PublicationDirectories]:
    """Bind each spelling and lock each directory identity once, in order."""
    cwd_fd = None
    opened = []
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
        for path in sorted(keys):
            try:
                if not path.is_absolute() and cwd_error is not None:
                    raise cwd_error
                fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY, dir_fd=cwd_fd)
                opened.append(fd)
                info = os.fstat(fd)
                identity = (info.st_dev, info.st_ino)
                label = path if path.is_absolute() else cwd / path
                resolved = Path(os.path.realpath(label, strict=True))
                named = resolved.stat(follow_symlinks=False)
                if (named.st_dev, named.st_ino) != identity:
                    raise OSError("Publication directory changed while binding.")
                # The descriptor belongs to this spelling. A bind mount can
                # share an inode while having different mount permissions.
                bound = BoundDirectory(fd, identity, resolved)
                bindings[path] = bound
                by_identity.setdefault(identity, bound)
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
        try:
            close_error = None
            for fd in reversed(opened):
                try:
                    os.close(fd)
                except OSError as exc:
                    if close_error is None:
                        close_error = exc
            if close_error is not None:
                raise close_error
        finally:
            if cwd_fd is not None:
                os.close(cwd_fd)
