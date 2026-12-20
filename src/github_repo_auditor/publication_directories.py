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


def _path_key(path: Path, cwd: Path) -> Path:
    # abspath/normpath collapse '..' before resolving a preceding symlink.
    # Preserve that spelling until the filesystem resolves the full path.
    return path if path.is_absolute() else cwd / path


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

    def __init__(self, bindings: dict[Path, BoundDirectory], recovery: Path, cwd: Path):
        self._bindings = bindings
        self._recovery = recovery
        self._cwd = cwd
        self._active = True

    def directory(self, path: Path) -> BoundDirectory:
        if not self._active:
            raise ValueError("Publication directory scope has ended.")
        try:
            return self._bindings[_path_key(path, self._cwd)]
        except KeyError:
            raise ValueError("Publication directory was not bound.") from None

    @property
    def recovery(self) -> BoundDirectory:
        return self.directory(self._recovery)


@contextmanager
def locked_publication_directories(
    paths: Iterable[Path], *, recovery_directory: Path
) -> Iterator[PublicationDirectories]:
    """Open all directories, then lock unique identities in stable order.

    Existing directory symlinks remain supported. Bindings retain the opened
    directory even if a path is subsequently redirected. The caller owns no
    descriptors and must not use them after leaving this scope.
    """
    try:
        cwd = Path.cwd()
    except OSError as exc:
        raise PublicationDirectoryError(recovery_directory, exc) from exc
    keys = {_path_key(path, cwd) for path in (*paths, recovery_directory)}
    with ExitStack() as resources:
        by_identity: dict[tuple[int, int], BoundDirectory] = {}
        bindings = {}
        for path in sorted(keys):
            try:
                # Let the kernel interpret the supplied spelling. Resolving first
                # can erase an invalid component such as regular-file/.. .
                fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    info = os.fstat(fd)
                    identity = (info.st_dev, info.st_ino)
                    resolved = Path(os.path.realpath(path, strict=True))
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
        directories = PublicationDirectories(
            bindings, _path_key(recovery_directory, cwd), cwd
        )
        try:
            yield directories
        finally:
            directories._active = False
