"""Scoped checkout configuration for verified desktop operations."""

import os
import stat
import sys
import hashlib
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_DESKTOP_CONFIG: ContextVar[Path | None] = ContextVar(
    "desktop_checkout_config", default=None
)
_DESKTOP_FILES: ContextVar[dict[Path, bytes | None] | None] = ContextVar(
    "desktop_checkout_files", default=None
)
_CONFIG_NAMES = (
    "portfolio-catalog.yaml",
    "notion-config.json",
    "project-registry-overrides.json",
    "scorecards.yaml",
)
_MAX_CONFIG_BYTES = 16 * 1024 * 1024


def read_checkout_file(
    directory: Path, name: str, *, required=False, handles: dict[str, int] | None = None
) -> bytes | None:
    """Read a regular, unlinked checkout file through a pinned directory."""
    if name not in (*_CONFIG_NAMES, "audit-config.yaml"):
        raise ValueError("Unsupported desktop configuration file.")
    if directory.resolve(strict=True) != directory:
        raise ValueError("Unverified desktop configuration directory.")
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            named = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            if handles is not None and name in handles:
                raise ValueError(
                    "Desktop configuration handle has no named file."
                ) from None
            if required:
                raise ValueError("Required desktop configuration is missing.") from None
            return None
        if not stat.S_ISREG(named.st_mode) or named.st_nlink != 1:
            raise ValueError("Unverified desktop configuration file.")
        if handles is not None and name in handles:
            fd = os.dup(handles[name])
        elif (
            sys.platform.startswith("linux")
            and hasattr(os, "O_PATH")
            and handles is None
        ):
            # O_PATH does not activate devices. Reopen only the verified inode.
            path_fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=dir_fd)
            try:
                opened = os.fstat(path_fd)
                if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(
                    named, opened
                ):
                    raise ValueError("Desktop configuration changed before opening.")
                fd = os.open(f"/proc/self/fd/{path_fd}", os.O_RDONLY | os.O_NONBLOCK)
            finally:
                os.close(path_fd)
        else:
            raise ValueError("A verified desktop configuration handle is required.")
        try:
            before = os.fstat(fd)
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_nlink != 1
                or not os.path.samestat(before, named)
                or before.st_size > _MAX_CONFIG_BYTES
            ):
                raise ValueError("Unverified desktop configuration file.")
            from github_repo_auditor.file_observation import observe_regular_file

            observation = observe_regular_file(fd, max_bytes=_MAX_CONFIG_BYTES)
            chunks = []
            remaining = _MAX_CONFIG_BYTES + 1
            while remaining:
                chunk = os.pread(
                    fd, min(remaining, 65536), _MAX_CONFIG_BYTES + 1 - remaining
                )
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
            after = os.fstat(fd)
            named = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            current_dir = os.stat(directory, follow_symlinks=False)
            if (
                len(raw) != before.st_size
                or hashlib.sha256(raw).hexdigest() != observation.sha256
                or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                or not os.path.samestat(after, named)
                or not os.path.samestat(os.fstat(dir_fd), current_dir)
            ):
                raise ValueError("Desktop configuration changed during read.")
            return raw
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)


def validate_desktop_audit_config(raw: bytes | None) -> None:
    """Validate the required audit configuration's YAML mapping."""
    try:
        import yaml
    except ImportError as error:
        raise ValueError("Desktop configuration requires PyYAML.") from error
    try:
        value = yaml.safe_load(raw) if raw is not None else None
    except (yaml.YAMLError, UnicodeError) as error:
        raise ValueError("Invalid desktop audit configuration.") from error
    if not isinstance(value, dict):
        raise ValueError("Invalid desktop audit configuration.")


def desktop_config_bytes(path: Path) -> bytes | None:
    """Return the verified snapshot, never reopening a named config file."""
    files = _DESKTOP_FILES.get()
    if files is None or path not in files:
        raise ValueError("Desktop configuration is outside the verified scope.")
    return files[path]


def desktop_config_dir() -> Path | None:
    return _DESKTOP_CONFIG.get()


def desktop_git_read_options() -> list[str]:
    """Avoid Git's optional writes and monitor activation during desktop reads."""
    options = ["--no-optional-locks"]
    if desktop_config_dir() is not None:
        options.extend(["-c", "core.fsmonitor=false"])
    return options


@contextmanager
def desktop_checkout_config(config_dir: Path, *, handles: dict[str, int] | None = None):
    files = {
        config_dir / name: read_checkout_file(
            config_dir, name, required=name == "portfolio-catalog.yaml", handles=handles
        )
        for name in _CONFIG_NAMES
    }
    token = _DESKTOP_CONFIG.set(config_dir)
    files_token = _DESKTOP_FILES.set(files)
    try:
        yield
    finally:
        _DESKTOP_FILES.reset(files_token)
        _DESKTOP_CONFIG.reset(token)
