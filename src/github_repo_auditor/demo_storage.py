"""Private, directory-bound storage for one synthetic demo run."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from github_repo_auditor import linux_publication_mount
from github_repo_auditor.replacement_metadata import require_private_access
from github_repo_auditor.report_exports import _trusted_directory

_NAME = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9_.-]*|\.demo-complete-v1)", re.ASCII)


def _same_mount(parent: int, child: int) -> None:
    if sys.platform == "linux":
        same = (
            linux_publication_mount._query_mount(parent).unique_id
            == linux_publication_mount._query_mount(child).unique_id
        )
    else:
        same = os.fstat(parent).st_dev == os.fstat(child).st_dev
    if not same:
        raise OSError("Demo output crosses a mount boundary.")


class DemoRun:
    """One run whose descriptors belong to the enclosing context."""

    def __init__(self, chain: list[tuple[Path, int]]):
        self._chain = chain
        self.path = chain[-1][0]
        self._files: dict[str, tuple[int, os.stat_result, bytes]] = {}

    def _file_info(self, name: str, fd: int) -> os.stat_result:
        directory = self._chain[-1][1]
        info = os.fstat(fd)
        _same_mount(directory, fd)
        linux_publication_mount.require_linux_mount(fd, writable=True)
        named = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
            or not info.st_mode & stat.S_IRUSR
            or not os.path.samestat(info, named)
        ):
            raise OSError("Demo file identity or permissions changed.")
        if sys.platform == "darwin":
            require_private_access(fd, directory=False)
        elif sys.platform == "linux" and "system.posix_acl_access" in os.listxattr(fd):
            raise OSError("Demo file has an extended access ACL.")
        return info

    def _verify_file(self, name: str) -> None:
        fd, original, digest = self._files[name]
        before = self._file_info(name, fd)
        if not os.path.samestat(before, original) or before.st_size != original.st_size:
            raise OSError("Demo file identity or size changed.")
        h = hashlib.sha256()
        offset = 0
        while offset < before.st_size:
            chunk = os.pread(fd, min(before.st_size - offset, 1024 * 1024), offset)
            if not chunk:
                raise OSError("Incomplete demo file.")
            h.update(chunk)
            offset += len(chunk)
        if os.pread(fd, 1, offset) or h.digest() != digest:
            raise OSError("Demo file content changed.")
        after = self._file_info(name, fd)
        if after.st_size != before.st_size:
            raise OSError("Demo file size changed.")

    def verify(self) -> os.stat_result:
        """Check the entire pathname chain and each completed artifact."""
        if not self._chain:
            raise OSError("Demo run is closed.")
        for index, (path, fd) in enumerate(self._chain):
            _trusted_directory(fd, path, parent=index != len(self._chain) - 1)
            if index:
                parent = self._chain[index - 1][1]
                _same_mount(parent, fd)
                named = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                if not os.path.samestat(named, os.fstat(fd)):
                    raise OSError("Demo directory identity changed.")
        directory = self._chain[-1][1]
        if set(os.listdir(directory)) != set(self._files):
            raise OSError("Unexpected demo directory contents.")
        for name in self._files:
            self._verify_file(name)
        return os.fstat(directory)

    def write(self, name: str, data: bytes) -> Path:
        if (
            type(name) is not str
            or not _NAME.fullmatch(name)
            or type(data) is not bytes
        ):
            raise ValueError("Expected a simple ASCII demo filename and bytes.")
        self.verify()
        directory = self._chain[-1][1]
        fd = os.open(
            name,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory,
        )
        try:
            if self._file_info(name, fd).st_size:
                raise OSError("New demo file is not empty.")
            pending = memoryview(data)
            while pending:
                count = os.write(fd, pending)
                if count <= 0:
                    raise OSError("Incomplete demo file write.")
                pending = pending[count:]
            os.fsync(fd)
            info = self._file_info(name, fd)
            if info.st_size != len(data):
                raise OSError("Demo file size changed.")
            os.fsync(directory)
            self._files[name] = (fd, info, hashlib.sha256(data).digest())
            self.verify()
        except BaseException:
            self._files.pop(name, None)
            os.close(fd)
            raise
        return self.path / name


@contextmanager
def open_demo_run(root: Path) -> Iterator[DemoRun]:
    """Create a fresh private run, retaining all directory handles until exit."""
    if sys.platform not in {"darwin", "linux"}:
        raise OSError("Synthetic demo generation requires macOS or Linux.")
    root = root.absolute()
    for path in (root / "output", root / "output" / "demo-runs"):
        if path.is_symlink() or path.is_junction():
            raise OSError(
                "Cannot generate demos through redirected output directories."
            )
    with ExitStack() as stack:
        chain: list[tuple[Path, int]] = []

        @contextmanager
        def open_directory(
            path: Path, parent: int | None = None, *, create: bool = False
        ) -> Iterator[int]:
            name = path if parent is None else path.name
            if create:
                try:
                    os.mkdir(name, 0o700, dir_fd=parent)
                except FileExistsError:
                    pass
            fd = os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
            )
            try:
                if parent is not None:
                    _same_mount(parent, fd)
                chain.append((path, fd))
                _trusted_directory(fd, path, parent=True)
                yield fd
            finally:
                os.close(fd)

        root_fd = stack.enter_context(open_directory(root))
        output = stack.enter_context(
            open_directory(root / "output", root_fd, create=True)
        )
        runs = stack.enter_context(
            open_directory(root / "output" / "demo-runs", output, create=True)
        )
        path = root / "output" / "demo-runs" / ("run-" + secrets.token_hex(16))
        os.mkdir(path.name, 0o700, dir_fd=runs)
        created = os.stat(path.name, dir_fd=runs, follow_symlinks=False)
        child = stack.enter_context(open_directory(path, runs))
        _trusted_directory(child, path, parent=False)
        if not os.path.samestat(created, os.fstat(child)) or os.listdir(child):
            raise OSError("Unexpected demo directory contents or identity.")
        run = DemoRun(chain)
        try:
            run.verify()
            yield run
            run.verify()
        finally:
            run._chain = []
            with ExitStack() as files:
                for fd, _, _ in run._files.values():
                    files.callback(os.close, fd)
                run._files.clear()
