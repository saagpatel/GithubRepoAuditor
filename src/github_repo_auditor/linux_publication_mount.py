"""Verify Linux publication mounts using the held descriptor.

Linux v6.8 UAPI defines statx STATX_MNT_ID_UNIQUE and statmount
STATMOUNT_MNT_BASIC. The latter reports MOUNT_ATTR_IDMAP in mnt_attr for
ID-mapped mounts. See include/uapi/linux/{stat,mount}.h and
fs/namespace.c:statmount_mnt_basic in the Linux v6.8 source. The unique ID
binds the query to the held mount, even if its old mount ID is reused.
The syscall number is 457 on the supported native ABIs, as listed in
arch/x86/entry/syscalls/syscall_64.tbl and include/uapi/asm-generic/unistd.h.
The fixed offsets below follow the Linux UAPI structures, not libc structs.

Only native 64-bit x86 and ARM Linux ABIs are supported. Missing libc or
kernel support, inaccessible procfs, incomplete results and ID mapping all
fail closed. No mount changes or privileges are requested.
"""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import platform
import struct
import sys
from dataclasses import dataclass

_STATX_MNT_ID_UNIQUE = 0x4000
_AT_EMPTY_PATH = 0x1000
_STATMOUNT_SB_BASIC = 1
_STATMOUNT_MNT_BASIC = 2
_MOUNT_ATTR_IDMAP = 0x00100000
_MOUNT_ATTR_RDONLY = 1
_SB_RDONLY = 1
_SYS_STATMOUNT = 457


@dataclass(frozen=True)
class MountStatus:
    unique_id: int
    old_id: int
    device: tuple[int, int]
    attributes: int
    super_flags: int


def _parse_statx(data: bytes) -> tuple[int, tuple[int, int]]:
    # Linux struct statx is 256 bytes. stx_dev_{major,minor} are at 0x88
    # and stx_mnt_id is at 0x90 on the fixed-width UAPI layout.
    if len(data) < 256:
        raise OSError("Incomplete Linux mount identity.")
    mask = struct.unpack_from("=I", data, 0)[0]
    unique_id = struct.unpack_from("=Q", data, 0x90)[0]
    device = struct.unpack_from("=II", data, 0x88)
    if not mask & _STATX_MNT_ID_UNIQUE or not unique_id:
        raise OSError("Linux unique mount identity is unavailable.")
    return unique_id, device


def _parse_statmount(data: bytes) -> MountStatus:
    # The v6.8 struct statmount has a 512-byte fixed part. Read only the
    # requested basic fields, checking the returned mask and size first.
    if len(data) < 72:
        raise OSError("Incomplete Linux mount status.")
    size = struct.unpack_from("=I", data, 0)[0]
    mask = struct.unpack_from("=Q", data, 8)[0]
    if not 72 <= size <= len(data) or mask & 3 != 3:
        raise OSError("Incomplete Linux mount status.")
    device = struct.unpack_from("=II", data, 16)
    super_flags = struct.unpack_from("=I", data, 32)[0]
    unique_id = struct.unpack_from("=Q", data, 40)[0]
    old_id = struct.unpack_from("=I", data, 56)[0]
    attributes = struct.unpack_from("=Q", data, 64)[0]
    if not unique_id or not old_id:
        raise OSError("Incomplete Linux mount identity.")
    return MountStatus(unique_id, old_id, device, attributes, super_flags)


def _query_mount(fd: int) -> MountStatus:
    if (
        not sys.platform.startswith("linux")
        or platform.machine() not in {"x86_64", "aarch64"}
        or ctypes.sizeof(ctypes.c_void_p) != 8
    ):
        raise OSError("Linux mount verification is unsupported on this ABI.")
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        statx = libc.statx
        syscall = libc.syscall
    except (AttributeError, OSError) as error:
        raise OSError("Linux mount verification is unavailable.") from error
    statx.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.c_void_p,
    ]
    statx.restype = ctypes.c_int
    syscall.restype = ctypes.c_long
    result = ctypes.create_string_buffer(256)
    if statx(fd, b"", _AT_EMPTY_PATH, _STATX_MNT_ID_UNIQUE, result) != 0:
        raise OSError("Cannot verify Linux unique mount identity.")
    unique_id, device = _parse_statx(result.raw)
    # struct mnt_id_req v0 is u32 size, u32 spare, u64 id, u64 mask.
    request = ctypes.create_string_buffer(
        struct.pack(
            "=IIQQ", 24, 0, unique_id, _STATMOUNT_SB_BASIC | _STATMOUNT_MNT_BASIC
        ),
        24,
    )
    response = ctypes.create_string_buffer(512)
    if (
        syscall(
            ctypes.c_long(_SYS_STATMOUNT),
            ctypes.byref(request),
            ctypes.byref(response),
            ctypes.c_size_t(len(response)),
            ctypes.c_ulong(0),
        )
        != 0
    ):
        raise OSError("Cannot verify Linux mount attributes.")
    status = _parse_statmount(response.raw)
    if status.unique_id != unique_id or status.device != device:
        raise OSError("Linux mount identity changed.")
    return status


def _mount_is_local(
    fdinfo: bytes, mounts: bytes, device: bytes, *, writable: bool
) -> bool:
    """Match the held Linux object's mount, never a path prefix or device alone."""
    ids = [
        line[7:].strip() for line in fdinfo.splitlines() if line.startswith(b"mnt_id:")
    ]
    if len(ids) != 1 or not ids[0].isdigit():
        return False
    rows = [line for line in mounts.splitlines() if line.startswith(ids[0] + b" ")]
    if len(rows) != 1:
        return False
    fields, _, tail = rows[0].partition(b" - ")
    mount = fields.split()
    volume = tail.split()
    if len(mount) < 6 or mount[2] != device or len(volume) != 3:
        return False
    # Limit trusted access to local filesystems enforcing Unix permissions.
    # In particular, a network, FUSE or overlay mount is never inferred safe
    # from a plausible owner/mode or an apparently local source name.
    if volume[0] not in {b"ext4", b"xfs", b"btrfs", b"tmpfs"}:
        return False
    for options in (mount[5], volume[2]):
        flags = options.split(b",")
        if (b"rw" in flags) == (b"ro" in flags) or (writable and b"ro" in flags):
            return False
    return True


def require_linux_mount(fd: int, *, writable: bool = False) -> None:
    if not sys.platform.startswith("linux"):
        return
    device = os.fstat(fd).st_dev
    number = f"{os.major(device)}:{os.minor(device)}".encode("ascii")
    try:
        info = Path(f"/proc/self/fdinfo/{fd}").read_bytes()
        mounts = Path("/proc/self/mountinfo").read_bytes()
    except OSError as error:
        raise OSError("Cannot verify local publication filesystem.") from error
    if not _mount_is_local(info, mounts, number, writable=writable):
        raise OSError("Unverified local publication filesystem.")
    status = _query_mount(fd)
    old_ids = [
        line[7:].strip() for line in info.splitlines() if line.startswith(b"mnt_id:")
    ]
    if (
        status.device != (os.major(device), os.minor(device))
        or old_ids != [str(status.old_id).encode("ascii")]
        or status.attributes & _MOUNT_ATTR_IDMAP
        or (
            writable
            and (
                status.attributes & _MOUNT_ATTR_RDONLY
                or status.super_flags & _SB_RDONLY
            )
        )
    ):
        raise OSError("Unverified local publication filesystem.")
