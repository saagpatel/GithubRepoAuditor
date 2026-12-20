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
    def recovery(self) -> BoundDirectory:
        return self.directory(self._recovery)


@contextmanager
def _entry_directory(recovery_directory: Path) -> Iterator[tuple[int, Path]]:
    """Pin the working directory before consuming the caller's path iterable."""
    try:
        fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        raise PublicationDirectoryError(recovery_directory, exc) from exc
    try:
        try:
            cwd = Path.cwd()
            if not os.path.samestat(os.fstat(fd), cwd.stat()):
                raise OSError("Working directory changed while binding.")
        except OSError as exc:
            raise PublicationDirectoryError(recovery_directory, exc) from exc
        yield fd, cwd
    finally:
        os.close(fd)


@contextmanager
def locked_publication_directories(
    paths: Iterable[Path], *, recovery_directory: Path
) -> Iterator[PublicationDirectories]:
    """Open all directories, then lock unique identities in stable order.

    Existing directory symlinks remain supported. Bindings retain the opened
    directory even if a path is subsequently redirected. The caller owns no
    descriptors and must not use them after leaving this scope.
    """
    with (
        _entry_directory(recovery_directory) as (cwd_fd, cwd),
        ExitStack() as resources,
    ):
        # Keep relative and absolute spellings distinct. Relative paths are
        # opened against cwd_fd even if cwd has since been renamed or changed.
        keys = set(paths)
        keys.add(recovery_directory)
        by_identity: dict[tuple[int, int], BoundDirectory] = {}
        bindings = {}
        for path in sorted(keys):
            try:
                # Let the kernel interpret the supplied spelling. Resolving first
                # can erase an invalid component such as regular-file/.. .
                fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY, dir_fd=cwd_fd)
                try:
                    info = os.fstat(fd)
                    identity = (info.st_dev, info.st_ino)
                    label = path if path.is_absolute() else cwd / path
                    resolved = Path(os.path.realpath(label, strict=True))
                    named = resolved.stat(follow_symlinks=False)
                    if (named.st_dev, named.st_ino) != identity:
                        raise OSError("Publication directory changed while binding.")
                    bound = by_identity.get(identity)
                    if bound is None:
                        bound = BoundDirectory(fd, identity, resolved)
                        by_identity[identity] = bound
                        resources.callback(os.close, fd)
                        fd = -1
                    bindings[path] = bound
                finally:
                    if fd != -1:
                        os.close(fd)
            except OSError as exc:
                raise PublicationDirectoryError(path, exc) from exc
        for identity in sorted(by_identity):
            bound = by_identity[identity]
            fd = bound.fd
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError as exc:
                raise PublicationDirectoryError(bound.path, exc) from exc
            resources.callback(fcntl.flock, fd, fcntl.LOCK_UN)
        directories = PublicationDirectories(bindings, recovery_directory)
        try:
            yield directories
        finally:
            directories._active = False
