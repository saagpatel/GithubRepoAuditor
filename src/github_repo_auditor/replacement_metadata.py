"""Preserve access controls when replacing a regular local file."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import stat
import struct
import sys
import secrets
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ReplacementMetadata:
    identity: tuple[int, ...]
    access: str


def _darwin_mount_flags(fd: int) -> int:
    # Darwin sys/mount.h, __DARWIN_STRUCT_STATFS64. Use the explicitly
    # 64-bit API, including on Intel where fstatfs can use the legacy ABI.
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        query = libc.fstatfs64
    except AttributeError as error:
        raise OSError("Cannot verify volume ownership.") from error
    query.argtypes = (ctypes.c_int, ctypes.c_void_p)
    query.restype = ctypes.c_int
    # The 2168-byte statfs64 has f_flags at byte 64. Reserve extra space.
    data = (ctypes.c_uint64 * 512)()
    if query(fd, ctypes.byref(data)) != 0:
        raise OSError(ctypes.get_errno(), "Cannot inspect volume ownership.")
    return struct.unpack_from("=I", data, 64)[0]


def require_ownership_mount(fd: int, *, writable: bool = False) -> None:
    if sys.platform == "darwin":
        flags = _darwin_mount_flags(fd)
        # Require MNT_LOCAL and refuse MNT_IGNORE_OWNERSHIP.
        if not flags & 0x1000 or flags & 0x00200000:
            raise OSError("Unverified volume ownership.")
        if writable and flags & 0x00000001:  # MNT_RDONLY
            raise OSError("Read-only replacement volume.")


def _darwin_volume_interfaces(fd: int) -> tuple[int, int]:
    """Read the volume of the held object. Never resolve a mount by name."""
    # Darwin sys/attr.h: ATTR_CMN_RETURNED_ATTRS, ATTR_VOL_INFO and
    # ATTR_VOL_CAPABILITIES. The response starts with its byte length,
    # five returned attribute masks, then capabilities[4] and valid[4].
    attrs = struct.pack("=HH5I", 5, 0, 0x80000000, 0x80020000, 0, 0, 0)
    request = ctypes.create_string_buffer(attrs, len(attrs))
    result = (ctypes.c_uint32 * 14)()
    try:
        query = ctypes.CDLL(None, use_errno=True).fgetattrlist
    except AttributeError as error:
        raise OSError("Cannot verify volume capabilities.") from error
    query.argtypes = (
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_ulong,
    )
    query.restype = ctypes.c_int
    size = ctypes.sizeof(result)
    if query(fd, request, result, size, 0) != 0:
        raise OSError(ctypes.get_errno(), "Cannot inspect volume capabilities.")
    if result[0] != size or result[1:6] != [0x80000000, 0x20000, 0, 0, 0]:
        raise OSError("Incomplete volume capabilities.")
    return result[7], result[11]  # VOL_CAPABILITIES_INTERFACES


def _require_metadata_volume(fd: int, *, writable: bool = False) -> None:
    require_verified_replacement_support()
    require_ownership_mount(fd, writable=writable)
    if sys.platform == "darwin":
        supported, known = _darwin_volume_interfaces(fd)
        required = 0x400 | 0x4000  # EXTENDED_SECURITY (ACLs) and EXTENDED_ATTR
        if supported & known & required != required:
            raise OSError("Unverified volume capabilities for replacement.")


def require_replacement_mount(fd: int) -> None:
    """Check current write eligibility on the open object, without probing by creation."""
    _require_metadata_volume(fd, writable=True)
    if stat.S_ISDIR(os.fstat(fd).st_mode) and not os.access(
        ".", os.W_OK | os.X_OK, dir_fd=fd
    ):
        raise OSError("Replacement directory is not writable.")


@contextmanager
def private_replacement_file(parent: Path):
    """Stage on the destination filesystem without exposing copied access controls."""
    parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with private_replacement_file_at(parent_fd) as stage:
            yield stage
    finally:
        os.close(parent_fd)


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_uid,
        info.st_gid,
        info.st_mode,
        info.st_nlink,
        info.st_ctime_ns,
    )


def _darwin_acl_bytes(libc: ctypes.CDLL, fd: int) -> bytes | None:
    get_acl = libc.acl_get_fd_np
    get_acl.argtypes = (ctypes.c_int, ctypes.c_int)
    get_acl.restype = ctypes.c_void_p
    size = libc.acl_size
    size.argtypes = (ctypes.c_void_p,)
    size.restype = ctypes.c_ssize_t
    export = libc.acl_copy_ext
    export.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ssize_t)
    export.restype = ctypes.c_ssize_t
    free = libc.acl_free
    free.argtypes = (ctypes.c_void_p,)
    ctypes.set_errno(0)
    acl = get_acl(fd, 0x100)  # ACL_TYPE_EXTENDED
    if not acl:
        error = ctypes.get_errno()
        if error == errno.ENOENT:
            return None
        raise OSError(error, "Could not read file ACL.")
    try:
        # Text rendering can silently skip entries. Export every ACE.
        length = size(acl)
        if not 0 < length <= 1024 * 1024:
            raise OSError("File ACL outside the verification limit.")
        buffer = ctypes.create_string_buffer(length)
        if export(buffer, acl, length) != length:
            raise OSError("Incomplete file ACL export.")
        return buffer.raw
    finally:
        free(acl)


def _darwin_xattrs(libc: ctypes.CDLL, fd: int) -> dict[bytes, bytes]:
    listing = libc.flistxattr
    listing.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int)
    listing.restype = ctypes.c_ssize_t
    getter = libc.fgetxattr
    getter.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_uint32,
        ctypes.c_int,
    )
    getter.restype = ctypes.c_ssize_t

    remaining = 16 * 1024 * 1024

    def read(call, *args):
        nonlocal remaining
        size = call(*args, None, 0, *(() if call is listing else (0,)), 0)
        if size < 0 or size > remaining:
            raise OSError("Could not safely read file attributes.")
        remaining -= size
        buffer = ctypes.create_string_buffer(size)
        actual = call(*args, buffer, size, *(() if call is listing else (0,)), 0)
        if actual != size:
            raise OSError("File attributes changed during replacement.")
        return buffer.raw[:size]

    raw = read(listing, fd)
    if not raw:
        return {}
    if not raw.endswith(b"\0") or raw.count(b"\0") > 1024:
        raise OSError("Invalid or oversized file attribute list.")
    names = raw[:-1].split(b"\0")
    if not all(names) or len(set(names)) != len(names):
        raise OSError("Ambiguous file attribute list.")
    return {name: read(getter, fd, name) for name in names}


def _copy_darwin_attributes(source: int, destination: int) -> None:
    # Darwin's descriptor API copies ACLs and extended attributes, including
    # inherited ACLs, without following paths or copying file contents.
    libc = ctypes.CDLL(None, use_errno=True)
    copy = libc.fcopyfile
    copy.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    copy.restype = ctypes.c_int
    if copy(source, destination, None, 1 | 4) != 0:  # COPYFILE_ACL | COPYFILE_XATTR
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    if _darwin_acl_bytes(libc, source) != _darwin_acl_bytes(libc, destination):
        raise OSError("Could not preserve file ACL.")
    if _darwin_xattrs(libc, source) != _darwin_xattrs(libc, destination):
        raise OSError("Could not preserve file attributes.")


def require_verified_replacement_support() -> None:
    """Never infer complete attribute visibility from a successful listing."""
    # Linux can omit trusted.* entries even when listxattr() succeeds.
    # Require a verified backend before treating metadata as authority.
    if sys.platform != "darwin":
        raise OSError("Cannot verify replacement metadata on this platform.")


def _require_replaceable(info: os.stat_result, fd: int) -> None:
    _require_metadata_volume(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.getuid()
        or getattr(info, "st_flags", 0)
    ):
        raise OSError("Unsupported file ownership, links, or flags for replacement.")


def access_metadata_fingerprint(fd: int) -> str:
    """Fingerprint supported access controls that survive a rename."""
    before = os.fstat(fd)
    _require_replaceable(before, fd)
    libc = ctypes.CDLL(None, use_errno=True)
    acl = _darwin_acl_bytes(libc, fd)
    attrs = _darwin_xattrs(libc, fd)
    digest = hashlib.sha256(b"ghra-access-metadata-v2\0")
    digest.update(
        struct.pack(">QQQ", before.st_uid, before.st_gid, stat.S_IMODE(before.st_mode))
    )
    for value in [b"0" if acl is None else b"1" + acl]:
        digest.update(len(value).to_bytes(8, "big"))
        digest.update(value)
    for name, value in sorted(attrs.items()):
        for part in (name, value):
            digest.update(len(part).to_bytes(8, "big"))
            digest.update(part)
    if _identity(os.fstat(fd)) != _identity(before):
        raise OSError("File access controls changed during verification.")
    return digest.hexdigest()


def require_private_access(fd: int, *, directory: bool, parent: bool = False) -> None:
    """Reject access controls that could expose or modify private approval state."""
    _require_metadata_volume(fd)
    info = os.fstat(fd)
    kind_ok = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    forbidden_mode = 0o022 if parent else 0o077
    if (
        not kind_ok
        or info.st_uid != os.getuid()
        or (not directory and info.st_nlink != 1)
        or stat.S_IMODE(info.st_mode) & forbidden_mode
    ):
        raise OSError("Private approval state has unsafe ownership or permissions.")
    if _darwin_acl_bytes(ctypes.CDLL(None, use_errno=True), fd) is not None:
        raise OSError("Private approval state must not have an ACL.")


def require_writable_regular_file(
    path: Path | str, *, dir_fd: int | None = None
) -> None:
    """Check write permission without truncating or replacing the file."""
    fd = os.open(
        path, os.O_RDWR | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd
    )
    try:
        info = os.fstat(fd)
        require_replacement_mount(fd)
        _require_replaceable(info, fd)
    finally:
        os.close(fd)


def copy_replacement_metadata(
    path: Path | str, destination: int, *, dir_fd: int | None = None
) -> ReplacementMetadata | None:
    """Copy access controls from a pinned source descriptor or refuse."""
    require_replacement_mount(destination)
    try:
        source = os.open(
            path,
            os.O_RDWR | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=dir_fd,
        )
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(source)
        _require_replaceable(info, source)
        access = access_metadata_fingerprint(source)
        target = os.fstat(destination)
        _require_replaceable(target, destination)
        if info.st_dev != target.st_dev or os.path.samestat(info, target):
            raise OSError("Invalid replacement file identity.")
        if (target.st_uid, target.st_gid) != (info.st_uid, info.st_gid):
            os.fchown(destination, info.st_uid, info.st_gid)
        os.fchmod(destination, stat.S_IMODE(info.st_mode))
        _copy_darwin_attributes(source, destination)
        after = os.fstat(destination)
        _require_replaceable(after, destination)
        if (after.st_uid, after.st_gid, stat.S_IMODE(after.st_mode)) != (
            info.st_uid,
            info.st_gid,
            stat.S_IMODE(info.st_mode),
        ):
            raise OSError("Could not preserve file ownership and mode.")
        if (
            access_metadata_fingerprint(destination) != access
            or access_metadata_fingerprint(source) != access
            or _identity(os.fstat(source)) != _identity(info)
        ):
            raise OSError("Source access controls changed during replacement.")
        return ReplacementMetadata(_identity(info), access)
    finally:
        os.close(source)


def verify_replacement_metadata(
    path: Path | str, expected: ReplacementMetadata | None, *, dir_fd: int | None = None
) -> None:
    try:
        named = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        if expected is None:
            return
        raise
    if expected is None or _identity(named) != expected.identity:
        raise OSError("Source access controls changed before replacement.")
    fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        if (
            _identity(os.fstat(fd)) != expected.identity
            or access_metadata_fingerprint(fd) != expected.access
            or _identity(os.fstat(fd)) != expected.identity
            or _identity(os.stat(path, dir_fd=dir_fd, follow_symlinks=False))
            != expected.identity
        ):
            raise OSError("Source access controls changed before replacement.")
    finally:
        os.close(fd)


@contextmanager
def private_replacement_file_at(parent_fd: int):
    """Stage inside a private directory relative to the pinned parent."""
    require_private_access(parent_fd, directory=True, parent=True)
    require_replacement_mount(parent_fd)
    name = ".replacement-" + secrets.token_hex(16)
    os.mkdir(name, mode=0o700, dir_fd=parent_fd)
    created = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if (
        not stat.S_ISDIR(created.st_mode)
        or created.st_uid != os.getuid()
        or stat.S_IMODE(created.st_mode) & 0o077
    ):
        raise OSError("Unsafe replacement staging directory.")
    try:
        directory_fd = os.open(
            name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd
        )
    except OSError:
        # Even descriptor exhaustion permits a relative stat and rmdir.
        # Never clean up a substituted name, or recurse through its contents.
        require_private_access(parent_fd, directory=True, parent=True)
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if _identity(named) == _identity(created):
            os.rmdir(name, dir_fd=parent_fd)
        raise
    try:
        if _identity(os.fstat(directory_fd)) != _identity(created):
            raise OSError("Replacement staging entry changed.")
    except BaseException:
        os.close(directory_fd)
        raise
    fd = None
    try:
        require_private_access(directory_fd, directory=True)
        fd = os.open(
            "replacement",
            os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_fd,
        )
        require_private_access(fd, directory=False)
        yield fd, directory_fd
    finally:
        try:
            require_private_access(parent_fd, directory=True, parent=True)
            require_private_access(directory_fd, directory=True)

            def verify_name(parent: int, leaf: str, opened: int) -> None:
                named = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
                if not os.path.samestat(named, os.fstat(opened)):
                    raise OSError("Replacement staging entry changed.")

            verify_name(parent_fd, name, directory_fd)
            if fd is not None:
                try:
                    verify_name(directory_fd, "replacement", fd)
                except FileNotFoundError:
                    # Publication already moved this entry into place.
                    pass
                else:
                    os.unlink("replacement", dir_fd=directory_fd)
            verify_name(parent_fd, name, directory_fd)
            os.rmdir(name, dir_fd=parent_fd)
        finally:
            try:
                if fd is not None:
                    os.close(fd)
            finally:
                os.close(directory_fd)
