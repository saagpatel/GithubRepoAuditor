"""Private transport for a fresh, isolated publication transaction process."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import sysconfig

_LIMIT = 64 * 1024 * 1024
_HEADER = struct.Struct(">8sQ")
_MAGIC = b"PUBTXN01"


def _trusted(path: Path, *, directory: bool = False) -> Path:
    """Check the resolved object and its ancestors before using installed code."""
    absolute = path.absolute()
    for item in (absolute, *absolute.parents):
        info = item.lstat()
        if info.st_uid not in (0, os.geteuid()):
            raise RuntimeError("Publication worker code is not trusted.")
        if stat.S_ISLNK(info.st_mode):
            continue
        sticky_root = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
        if info.st_mode & 0o022 and not (stat.S_ISDIR(info.st_mode) and sticky_root):
            raise RuntimeError("Publication worker code is not trusted.")
    resolved = path.resolve(strict=True)
    for item in (resolved, *resolved.parents):
        info = item.stat()
        if info.st_uid not in (0, os.geteuid()):
            raise RuntimeError("Publication worker code is not trusted.")
        # A root-owned sticky directory can contain user-owned private trees.
        sticky_root = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
        if info.st_mode & 0o022 and not (stat.S_ISDIR(info.st_mode) and sticky_root):
            raise RuntimeError("Publication worker code is not trusted.")
    mode = resolved.stat().st_mode
    if not (stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)):
        raise RuntimeError("Publication worker code is not trusted.")
    return resolved


def require_worker() -> None:
    """Require the process actually started by the isolated bootstrap."""
    main = sys.modules.get("__main__")
    bootstrap = Path(__file__).with_name("_publication_bootstrap.py").resolve()
    if (
        not sys.flags.isolated
        or not sys.flags.no_site
        or len(sys.orig_argv) < 4
        or sys.orig_argv[1:4] != ["-I", "-S", str(bootstrap)]
        or getattr(main, "_PUBLICATION_OWNER_PID", None) != os.getpid()
        or getattr(main, "__file__", None) != str(bootstrap)
    ):
        raise RuntimeError("Publication requires its isolated worker.")


def invoke(payload: bytes) -> bytes:
    """Run one transaction. Any transport failure leaves its outcome unknown."""
    if not isinstance(payload, bytes) or len(payload) > _LIMIT:
        raise ValueError("Invalid publication worker payload.")
    try:
        bootstrap = _trusted(Path(__file__).with_name("_publication_bootstrap.py"))
        package = _trusted(bootstrap.parent, directory=True)
        # Source files must be protected too, even when their directory is.
        for source in package.rglob("*.py"):
            if not _trusted(source).is_relative_to(package):
                raise RuntimeError("Publication worker source is outside its package.")
        # Keep the venv executable spelling so its installed environment is retained.
        executable = Path(sys.executable).absolute()
        _trusted(executable.parent, directory=True)
        _trusted(executable)
        dependencies = sorted(
            {
                str(_trusted(Path(sysconfig.get_path(key)), directory=True))
                for key in ("purelib", "platlib")
            }
        )
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("PYTHON", "DYLD_", "LD_"))
            and key != "__PYVENV_LAUNCHER__"
        }
        process = subprocess.Popen(
            [str(executable), "-I", "-S", str(bootstrap), *dependencies],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            env=env,
        )
        response, _ = process.communicate(_HEADER.pack(_MAGIC, len(payload)) + payload)
        if process.returncode != 0 or len(response) < _HEADER.size:
            raise RuntimeError("Publication worker outcome is unknown.")
        magic, size = _HEADER.unpack_from(response)
        if magic != _MAGIC or size > _LIMIT or len(response) != _HEADER.size + size:
            raise RuntimeError("Publication worker outcome is unknown.")
        return response[_HEADER.size :]
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Publication worker outcome is unknown.") from exc
