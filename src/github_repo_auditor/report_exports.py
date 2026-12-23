"""Keep display dates out of saved-report identity and warehouse history."""

from __future__ import annotations

import os
import re
import secrets
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from github_repo_auditor.linux_publication_mount import require_linux_mount
from github_repo_auditor.replacement_metadata import require_private_access
from github_repo_auditor.timestamps import source_datetime as source_datetime


def _trusted_directory(
    fd: int,
    path: Path,
    *,
    parent: bool,
    mount_check: Callable[..., None] | None = None,
) -> None:
    info = os.fstat(fd)
    if (
        info.st_uid != os.getuid()
        or info.st_mode & (0o022 if parent else 0o077)
        or not stat.S_ISDIR(info.st_mode)
        or not os.path.samestat(info, path.lstat())
    ):
        raise OSError("Untrusted report export directory.")
    (mount_check or require_linux_mount)(fd, writable=True)
    if sys.platform == "darwin":
        require_private_access(fd, directory=True, parent=parent)


class PrivateExport:
    """One checked output directory. Its descriptor belongs to the enclosing refresh."""

    def __init__(self, path: Path, parent: int, directory: int):
        self.path = path
        self._parent = parent
        self._directory = directory
        self.report_json: bytes | None = None

    def verify(self) -> None:
        _trusted_directory(self._parent, self.path.parent, parent=True)
        _trusted_directory(self._directory, self.path, parent=False)

    def close(self) -> None:
        self._directory = self._parent = -1

    def write_bytes(self, path: Path, content: bytes) -> None:
        if path.parent != self.path or path.name in {"", ".", ".."}:
            raise ValueError("Expected one file in the selected export directory.")
        self.verify()
        fd = os.open(
            path.name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=self._directory,
        )
        try:

            def verify_file(expected_size: int) -> None:
                require_linux_mount(fd, writable=True)
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_nlink != 1
                    or info.st_size != expected_size
                    or info.st_mode & 0o077
                    or not os.path.samestat(
                        info,
                        os.stat(
                            path.name, dir_fd=self._directory, follow_symlinks=False
                        ),
                    )
                ):
                    raise OSError(
                        "Private export file identity or permissions changed."
                    )
                if sys.platform == "darwin":
                    require_private_access(fd, directory=False)

            verify_file(0)
            pending = memoryview(content)
            while pending:
                written = os.write(fd, pending)
                if written <= 0:
                    raise OSError("Incomplete private export.")
                pending = pending[written:]
            os.fsync(fd)
            verify_file(len(content))
            self.verify()
        finally:
            os.close(fd)

    def write_text(self, path: Path, text: str) -> None:
        self.write_bytes(path, text.encode("utf-8"))


def write_export_text(path: Path, text: str, private: PrivateExport | None) -> None:
    if private is None:
        path.write_text(text)
    else:
        private.write_text(path, text)


@contextmanager
def saved_export_directory(
    output_dir: Path, username: str, source_clock: object
) -> Iterator[PrivateExport | None]:
    """Use a new owner-only folder per undated refresh. Never reuse a fallback date."""
    if source_datetime(source_clock) is not None:
        yield None
        return
    if sys.platform not in {"darwin", "linux"}:
        raise OSError("Unsupported private report export filesystem.")
    if (
        not isinstance(username, str)
        or username in {".", ".."}
        or not re.fullmatch(r"[A-Za-z0-9_.-]+", username)
    ):
        raise ValueError("Invalid report username for private export.")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(output_dir, flags)
    try:
        _trusted_directory(parent, output_dir, parent=True)
        name = "undated-report-" + secrets.token_hex(16)
        path = output_dir / name
        os.mkdir(name, mode=0o700, dir_fd=parent)
        # mkdir does not return a descriptor. Bind the first observation in
        # the trusted parent to the handle and reject any existing contents.
        created = os.stat(name, dir_fd=parent, follow_symlinks=False)
        child = os.open(name, flags, dir_fd=parent)
        try:
            if not os.path.samestat(created, os.fstat(child)):
                raise OSError("Private export directory changed before opening.")
            private = PrivateExport(path, parent, child)
            try:
                private.verify()
                with os.scandir(child) as entries:
                    if next(entries, None) is not None:
                        raise OSError("Private export directory is not empty.")
                yield private
                private.verify()
            finally:
                private.close()
        finally:
            os.close(child)
    finally:
        os.close(parent)
