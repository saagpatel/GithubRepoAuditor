"""Identity of a canonical local project directory."""

from __future__ import annotations

import ctypes
import os
import re
import struct
import sys
from pathlib import Path


class _AttrList(ctypes.Structure):
    _fields_ = [
        ("bitmapcount", ctypes.c_uint16),
        ("reserved", ctypes.c_uint16),
        ("commonattr", ctypes.c_uint32),
        ("volattr", ctypes.c_uint32),
        ("dirattr", ctypes.c_uint32),
        ("fileattr", ctypes.c_uint32),
        ("forkattr", ctypes.c_uint32),
    ]


def _directory_birth_ns(fd: int) -> int:
    """Read the native creation time from a pinned directory descriptor."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":

        class Result(ctypes.Structure):
            _pack_ = 4
            _fields_ = [
                ("length", ctypes.c_uint32),
                ("seconds", ctypes.c_int64),
                ("nanoseconds", ctypes.c_int64),
            ]

        call = libc.fgetattrlist
        call.argtypes = (
            ctypes.c_int,
            ctypes.POINTER(_AttrList),
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_ulong,
        )
        call.restype = ctypes.c_int
        attrs = _AttrList(5, 0, 0x200, 0, 0, 0, 0)  # ATTR_CMN_CRTIME
        result = Result()
        if call(
            fd, ctypes.byref(attrs), ctypes.byref(result), ctypes.sizeof(result), 0
        ) != 0 or result.length != ctypes.sizeof(result):
            raise ValueError("Directory creation identity is unavailable.")
        seconds, nanos = result.seconds, result.nanoseconds
    elif sys.platform.startswith("linux") and hasattr(libc, "statx"):
        call = libc.statx
        call.argtypes = (
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_uint,
            ctypes.c_void_p,
        )
        call.restype = ctypes.c_int
        result = ctypes.create_string_buffer(256)
        if call(fd, b"", 0x1000, 0x800, result) != 0 or not (
            struct.unpack_from("=I", result.raw)[0] & 0x800
        ):
            raise ValueError("Directory creation identity is unavailable.")
        seconds, nanos = struct.unpack_from("=qI", result.raw, 80)
    else:
        raise ValueError("Directory creation identity is unavailable.")
    birth = seconds * 1_000_000_000 + nanos
    if not 0 <= nanos < 1_000_000_000 or not 0 < birth <= 2**64 - 1:
        raise ValueError("Directory creation identity is unavailable.")
    return birth


def _descriptor_identity(fd: int) -> dict[str, int | str]:
    info = os.fstat(fd)
    return {
        "version": 2,
        "device": str(info.st_dev),
        "inode": str(info.st_ino),
        "birth_ns": str(_directory_birth_ns(fd)),
    }


def local_project_identity(value: str) -> dict[str, int | str]:
    path = Path(value)
    if not value or not path.is_absolute() or str(path.resolve(strict=True)) != value:
        raise ValueError("Local project path must be canonical.")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        identity = _descriptor_identity(fd)
        current = os.open(path, flags)
        try:
            if (
                _descriptor_identity(current) != identity
                or str(path.resolve(strict=True)) != value
            ):
                raise ValueError("Local project directory changed.")
        finally:
            os.close(current)
        return identity
    finally:
        os.close(fd)


def _u64(value: object, *, positive: bool) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= 20
        and re.fullmatch(r"[1-9][0-9]*" if positive else r"0|[1-9][0-9]*", value)
        is not None
        and int(value) <= 2**64 - 1
    )


def valid_local_identity(identity: object) -> bool:
    return (
        isinstance(identity, dict)
        and set(identity) == {"version", "device", "inode", "birth_ns"}
        and type(identity["version"]) is int
        and identity["version"] == 2
        and _u64(identity["device"], positive=False)
        and _u64(identity["inode"], positive=True)
        and _u64(identity["birth_ns"], positive=True)
    )


def readable_local_identity(identity: object) -> bool:
    return valid_local_identity(identity) or (
        isinstance(identity, dict)
        and set(identity) == {"version", "device", "inode"}
        and type(identity["version"]) is int
        and identity["version"] == 1
        and _u64(identity["device"], positive=False)
        and _u64(identity["inode"], positive=True)
    )


def require_local_identity(path: str, identity: object) -> None:
    if not valid_local_identity(identity) or local_project_identity(path) != identity:
        raise ValueError("Local project directory identity changed; propose again.")
