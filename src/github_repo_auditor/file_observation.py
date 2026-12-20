"""Bounded observations of caller-owned readable regular file descriptors.

This module makes no statement about paths, directory membership, access
controls, or authority to use a file. The caller must keep the descriptor
open and bound to the same file throughout the observation.
"""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass

try:
    import fcntl
except ImportError:  # Descriptor inspection is unavailable on this platform.
    fcntl = None

MAX_OBSERVATION_BYTES = 512 * 1024 * 1024
_CHUNK_BYTES = 1024 * 1024


@dataclass(frozen=True, slots=True)
class FileIdentity:
    """The descriptor's observed identity and change-sensitive attributes."""

    device: int
    inode: int
    mode: int
    links: int
    uid: int
    gid: int
    size: int
    mtime_ns: int
    ctime_ns: int
    flags: int | None
    generation: int | None


@dataclass(frozen=True, slots=True)
class FileObservation:
    """Identity and digest of the exact bytes read from the descriptor."""

    identity: FileIdentity
    byte_count: int
    sha256: str


def _identity(fd: int) -> FileIdentity:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_ino <= 0
        or info.st_size < 0
    ):
        raise ValueError("A single-link regular file with stable identity is required.")
    return FileIdentity(
        device=info.st_dev,
        inode=info.st_ino,
        mode=info.st_mode,
        links=info.st_nlink,
        uid=info.st_uid,
        gid=info.st_gid,
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        ctime_ns=info.st_ctime_ns,
        flags=getattr(info, "st_flags", None),
        generation=getattr(info, "st_gen", None),
    )


def _require_readable(fd: int) -> None:
    if fcntl is None or not hasattr(os, "pread"):
        raise ValueError("Positional descriptor reads are unsupported.")
    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    unsupported = (
        getattr(os, "O_PATH", 0)
        | getattr(os, "O_EVTONLY", 0)
        | getattr(os, "O_EXEC", 0)
    )
    if flags & unsupported or flags & os.O_ACCMODE not in (os.O_RDONLY, os.O_RDWR):
        raise ValueError("A readable file descriptor is required.")


def observe_regular_file(
    fd: int, *, max_bytes: int = MAX_OBSERVATION_BYTES
) -> FileObservation:
    """Observe a trusted descriptor without closing it or changing its offset.

    The accepted content is bounded by both max_bytes and the hard limit.
    A one-byte positional EOF probe detects files whose reported size does not
    match their readable content. I/O errors and detected identity changes
    fail the observation. Callers requiring a coherent snapshot must keep the
    contents stable throughout the read. Metadata checks alone cannot detect
    every concurrent rewrite.
    """
    if type(fd) is not int or fd < 0:
        raise ValueError("A valid caller-owned file descriptor is required.")
    if type(max_bytes) is not int or not 0 <= max_bytes <= MAX_OBSERVATION_BYTES:
        raise ValueError("The byte limit must be between zero and 512 MiB.")
    _require_readable(fd)
    initial = _identity(fd)
    if initial.size > max_bytes:
        raise ValueError("File exceeds the observation byte limit.")

    digest = hashlib.sha256()
    offset = 0
    while offset < initial.size:
        amount = min(_CHUNK_BYTES, initial.size - offset)
        chunk = os.pread(fd, amount, offset)
        if not chunk or len(chunk) > amount:
            raise ValueError("File content does not match its observed size.")
        digest.update(chunk)
        offset += len(chunk)
        if _identity(fd) != initial:
            raise ValueError("File changed during observation.")
    if os.pread(fd, 1, offset):
        raise ValueError("File content exceeds its observed size.")
    if _identity(fd) != initial:
        raise ValueError("File changed during observation.")
    return FileObservation(initial, offset, digest.hexdigest())
