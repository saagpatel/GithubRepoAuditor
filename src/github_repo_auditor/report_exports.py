"""Keep display dates out of saved-report identity and warehouse history."""

from __future__ import annotations

import os
import re
import secrets
import stat
import sys
from datetime import datetime
from pathlib import Path

from github_repo_auditor.linux_publication_mount import require_linux_mount
from github_repo_auditor.replacement_metadata import require_private_access


def source_datetime(value: object) -> datetime | None:
    """Accept only an explicit, unambiguous source timestamp for clearance."""
    if (
        not isinstance(value, str)
        or not value.isascii()
        or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
            value,
        )
        or value.endswith("-00:00")
    ):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _trusted_directory(fd: int, path: Path, *, parent: bool) -> None:
    info = os.fstat(fd)
    if (
        info.st_uid != os.getuid()
        or info.st_mode & (0o022 if parent else 0o077)
        or not stat.S_ISDIR(info.st_mode)
        or not os.path.samestat(info, path.lstat())
    ):
        raise OSError("Untrusted report export directory.")
    require_linux_mount(fd, writable=True)
    if sys.platform == "darwin":
        require_private_access(fd, directory=True, parent=parent)


def saved_export_directory(
    output_dir: Path, username: str, source_clock: object
) -> Path:
    """Use a new owner-only folder per undated refresh. Never reuse a fallback date."""
    if source_datetime(source_clock) is not None:
        return output_dir
    if sys.platform not in {"darwin", "linux"}:
        raise OSError("Unsupported private report export filesystem.")
    if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", username):
        raise ValueError("Invalid report username for private export.")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(output_dir, flags)
    try:
        _trusted_directory(parent, output_dir, parent=True)
        name = "undated-report-" + secrets.token_hex(16)
        path = output_dir / name
        os.mkdir(name, mode=0o700, dir_fd=parent)
        child = os.open(name, flags, dir_fd=parent)
        try:
            _trusted_directory(child, path, parent=False)
            _trusted_directory(parent, output_dir, parent=True)
            return path
        finally:
            os.close(child)
    finally:
        os.close(parent)
