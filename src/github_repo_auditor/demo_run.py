"""Local completion evidence for a generated synthetic run, separate from its exports."""

from __future__ import annotations

import hashlib
import stat
from pathlib import Path

_MARKER = ".demo-complete-v1"


def _identity(directory: Path) -> bytes:
    # Keep absolute paths and filesystem identifiers out of the public fixture.
    info = directory.stat()
    identity = f"demo-run-v1:{info.st_dev}:{info.st_ino}:{directory.name}"
    return hashlib.sha256(identity.encode()).hexdigest().encode("ascii") + b"\n"


def complete_demo_run(directory: Path) -> None:
    """Call once after the generator has closed all its outputs."""
    with (directory / _MARKER).open("xb") as marker:
        marker.write(_identity(directory))


def is_completed_demo_run(directory: Path) -> bool:
    """Recognize the original run folder, without certifying artifact contents."""
    if directory.is_symlink() or directory.is_junction():
        return False
    resolved = directory.resolve(strict=True)
    if resolved.parent.parts[-2:] != (
        "output",
        "demo-runs",
    ) or not resolved.name.startswith("run-"):
        return False
    marker = resolved / _MARKER
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return False
    expected = _identity(resolved)
    if not stat.S_ISREG(info.st_mode) or info.st_size != len(expected):
        return False
    with marker.open("rb") as stream:
        return stream.read(len(expected) + 1) == expected
