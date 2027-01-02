"""Private, directory-bound storage for one synthetic demo run.

Exactly one generator owns a fresh private directory. Other writers are
unsupported. Repeated reads and metadata checks detect observed changes,
not every overlapping write on a coarse clock. On use, a reader must
recompute the completion name from all artifacts. It is local consistency
evidence, not authentication against another process with the same user ID.
"""

from __future__ import annotations

import hashlib
import json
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

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*", re.ASCII)


def completion_name(
    directory_name: str, info: os.stat_result, digests: dict[str, bytes]
) -> str:
    """Bind the private marker to this directory and its exact artifact set."""
    if not digests or any(
        not _NAME.fullmatch(name) or len(value) != 32 for name, value in digests.items()
    ):
        raise ValueError("Expected named demo artifacts with SHA-256 digests.")
    manifest = [
        directory_name,
        info.st_dev,
        info.st_ino,
        sorted((name, value.hex()) for name, value in digests.items()),
    ]
    payload = json.dumps(manifest, ensure_ascii=True, separators=(",", ":")).encode(
        "ascii"
    )
    return ".demo-complete-v2-" + hashlib.sha256(payload).hexdigest()


class CompletionUncertain(OSError):
    """The atomic publication may have succeeded. Preserve the run for inspection."""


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


def _live_info(name: str | Path, parent: int | None, pinned: int) -> os.stat_result:
    """Resolve the name again without opening the target for I/O on Linux."""
    if sys.platform != "linux":
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not hasattr(os, "O_PATH"):
        raise OSError("Linux mount verification requires path-only descriptors.")
    live = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
    try:
        _same_mount(pinned, live)
        return os.fstat(live)
    finally:
        os.close(live)


def _version(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


class DemoRun:
    """One run whose descriptors belong to the enclosing context."""

    def __init__(self, chain: list[tuple[Path, int]]):
        self._marker: str | None = None
        self._failed = False
        self._chain = chain
        self._path = chain[-1][0]
        self._files: dict[str, tuple[int, os.stat_result, bytes]] = {}

    @property
    def path(self) -> Path:
        """The original run location, retained for diagnostics after closure."""
        return self._path

    def _file_info(self, name: str, fd: int) -> os.stat_result:
        directory = self._chain[-1][1]
        info = os.fstat(fd)
        _same_mount(directory, fd)
        linux_publication_mount.require_linux_mount(fd, writable=True)
        named = _live_info(name, directory, fd)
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
        if _version(after) != _version(before) or _version(before) != _version(
            original
        ):
            raise OSError("Demo file content or metadata changed since creation.")

    def _verify_directories(self) -> int:
        if not self._chain:
            raise OSError("Demo run is closed.")
        for index, (path, fd) in enumerate(self._chain):
            _trusted_directory(fd, path, parent=index != len(self._chain) - 1)
            parent = self._chain[index - 1][1] if index else None
            if parent is not None:
                _same_mount(parent, fd)
            named = _live_info(path.name if index else path, parent, fd)
            if not os.path.samestat(named, os.fstat(fd)):
                raise OSError("Demo directory identity changed.")
        directory = self._chain[-1][1]
        if set(os.listdir(directory)) != set(self._files):
            raise OSError("Unexpected demo directory contents.")
        return directory

    def verify(self) -> os.stat_result:
        try:
            return self._verify()
        except BaseException:
            self._failed = True
            raise

    def _verify(self) -> os.stat_result:
        """Recheck paths and the whole file set around the digest reads."""
        self._verify_directories()
        versions = {
            name: _version(os.fstat(fd)) for name, (fd, _, _) in self._files.items()
        }
        for name in self._files:
            self._verify_file(name)
        for name, (fd, _, _) in self._files.items():
            if _version(self._file_info(name, fd)) != versions[name]:
                raise OSError("Demo file changed during verification.")
        return os.fstat(self._verify_directories())

    def complete(self) -> Path:
        """Seal the run. Publish only on clean exit, after final verification."""
        if self._marker is not None:
            raise OSError("Demo run is sealed.")
        info = self.verify()
        if self._failed:
            raise OSError("An earlier demo operation failed.")
        self._marker = completion_name(
            self.path.name, info, {name: item[2] for name, item in self._files.items()}
        )
        return self.path / self._marker

    def _publish(self) -> None:
        if self._marker is None:
            return
        if self._failed:
            raise OSError("An earlier demo operation failed.")
        # The name itself is the complete payload. Stage it in memory and
        # publish with a single exclusive create. Never replace or unlink.
        directory = self._chain[-1][1]
        fd = os.open(
            self._marker,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory,
        )
        try:
            try:
                if self._file_info(self._marker, fd).st_size:
                    raise OSError("Unexpected marker content.")
                os.fsync(fd)
            finally:
                os.close(fd)
            os.fsync(directory)
        except OSError as exc:
            raise CompletionUncertain(
                "Demo completion is uncertain. Preserve this run and verify before use."
            ) from exc

    def write(self, name: str, data: bytes) -> Path:
        if self._marker is not None:
            raise OSError("Demo run is sealed.")
        try:
            return self._write(name, data)
        except BaseException:
            self._failed = True
            raise

    def _write(self, name: str, data: bytes) -> Path:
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
def _pinned_directory(
    path: Path, parent: int | None = None, *, create: bool = False
) -> Iterator[int]:
    name = path if parent is None else path.name
    if create:
        if parent is None:
            raise OSError("Creating a directory requires its pinned parent.")
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            # Reuse a parent only after the same no-follow open and checks.
            pass
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if parent is not None:
            _same_mount(parent, fd)
        _trusted_directory(fd, path, parent=True)
        if create and parent is not None:
            # A previous run may have left this name visible after a failed
            # directory sync. Establish durability even on reuse.
            os.fsync(parent)
        yield fd
    finally:
        os.close(fd)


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
    output_path = root / "output"
    runs_path = output_path / "demo-runs"
    with (
        _pinned_directory(root) as root_fd,
        _pinned_directory(output_path, root_fd, create=True) as output,
        _pinned_directory(runs_path, output, create=True) as runs,
    ):
        path = runs_path / ("run-" + secrets.token_hex(16))
        os.mkdir(path.name, 0o700, dir_fd=runs)
        os.fsync(runs)
        created = os.stat(path.name, dir_fd=runs, follow_symlinks=False)
        with _pinned_directory(path, runs) as child:
            _trusted_directory(child, path, parent=False)
            if not os.path.samestat(created, os.fstat(child)) or os.listdir(child):
                raise OSError("Unexpected demo directory contents or identity.")
            run = DemoRun(
                [
                    (root, root_fd),
                    (output_path, output),
                    (runs_path, runs),
                    (path, child),
                ]
            )
            try:
                run.verify()
                yield run
                run.verify()
                run._publish()
            finally:
                run._chain = []
                with ExitStack() as files:
                    for fd, _, _ in run._files.values():
                        files.callback(os.close, fd)
                    run._files.clear()
