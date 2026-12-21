"""Create dated workbooks without replacing existing evidence."""

from __future__ import annotations

import hashlib
import os
import secrets
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

from github_repo_auditor.linux_publication_mount import require_linux_mount
from github_repo_auditor.report_exports import _trusted_directory
from github_repo_auditor.replacement_metadata import require_private_access


def _fingerprint(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _require_private(fd: int) -> None:
    require_linux_mount(fd, writable=True)
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or not info.st_mode & stat.S_IRUSR
        or info.st_mode & 0o077
    ):
        raise OSError("Dated workbook is not private.")
    if sys.platform == "darwin":
        require_private_access(fd, directory=False)
    elif sys.platform == "linux":
        if "system.posix_acl_access" in os.listxattr(fd):
            raise OSError("Dated workbook has an extended access ACL.")


def _verify_payload(fd: int, content: bytes, fingerprint: tuple[int, ...]) -> None:
    if _fingerprint(os.fstat(fd)) != fingerprint or not hasattr(os, "pread"):
        raise OSError("Dated workbook cannot be verified.")
    offset = 0
    while offset < len(content):
        chunk = os.pread(fd, min(len(content) - offset, 1024 * 1024), offset)
        if not chunk or chunk != content[offset : offset + len(chunk)]:
            raise OSError("Dated workbook bytes differ.")
        offset += len(chunk)
    if os.pread(fd, 1, offset) or _fingerprint(os.fstat(fd)) != fingerprint:
        raise OSError("Dated workbook changed during verification.")


@dataclass(frozen=True, slots=True)
class DatedWorkbookSink:
    """Bind a trusted output directory and create a new workbook per call.

    Existing names, including links, are never opened for writing. A failed
    write leaves its new file in place for inspection.
    """

    output_dir: Path

    def __call__(self, path: Path, content: bytes) -> Path:
        output_dir = self.output_dir
        if (
            path.parent != output_dir
            or path.name in {"", ".", ".."}
            or path.suffix != ".xlsx"
            or type(content) is not bytes
        ):
            raise ValueError("Expected workbook bytes and one output directory leaf.")
        if sys.platform not in {"darwin", "linux"}:
            raise OSError("Unsupported dated workbook filesystem.")
        directory = os.open(output_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _trusted_directory(directory, output_dir, parent=True)
            limit = os.fpathconf(directory, "PC_NAME_MAX")
            for attempt in range(16):
                name = path.name
                if attempt:
                    nonce = secrets.token_hex(16)
                    name = f"{path.stem}-{nonce}.xlsx"
                    if limit > 0 and len(os.fsencode(name)) > limit:
                        tag = hashlib.sha256(os.fsencode(path.name)).hexdigest()[:16]
                        date = path.stem[-10:]
                        name = f"audit-dashboard-{tag}-{date}-{nonce}.xlsx"
                if limit > 0 and len(os.fsencode(name)) > limit:
                    raise ValueError("Workbook filename exceeds the directory limit.")
                try:
                    fd = os.open(
                        name,
                        os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o600,
                        dir_fd=directory,
                    )
                except FileExistsError:
                    continue
                break
            else:
                raise OSError("Could not select a new workbook name.")

            try:

                def verify(size: int) -> os.stat_result:
                    require_linux_mount(fd, writable=True)
                    _require_private(fd)
                    info = os.fstat(fd)
                    named = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    if (
                        not stat.S_ISREG(info.st_mode)
                        or info.st_size != size
                        or not os.path.samestat(info, named)
                    ):
                        raise OSError("Dated workbook identity or size changed.")
                    return info

                verify(0)
                pending = memoryview(content)
                while pending:
                    count = os.write(fd, pending)
                    if count <= 0:
                        raise OSError("Incomplete dated workbook write.")
                    pending = pending[count:]
                os.fsync(fd)
                fingerprint = _fingerprint(verify(len(content)))
                _trusted_directory(directory, output_dir, parent=True)
                os.fsync(directory)
                verify(len(content))
                # A same-length write can be invisible to coarse timestamps.
                # Compare the actual bytes after both syncs have returned.
                _verify_payload(fd, content, fingerprint)
                _trusted_directory(directory, output_dir, parent=True)
                if _fingerprint(verify(len(content))) != fingerprint:
                    raise OSError("Dated workbook changed during directory sync.")
            finally:
                os.close(fd)
            return output_dir / name
        finally:
            os.close(directory)


def dated_workbook_sink(output_dir: Path) -> DatedWorkbookSink:
    return DatedWorkbookSink(output_dir)
