"""Preserve access controls when replacing a regular local file."""

from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import os
import stat
import struct
import sys
import tempfile
import secrets
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def private_replacement_file(parent: Path):
    """Stage on the destination filesystem without exposing copied access controls."""
    directory = Path(tempfile.mkdtemp(prefix=".replacement-", dir=parent))
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    fd = None
    try:
        require_private_access(directory_fd, directory=True)
        fd = os.open(
            "replacement",
            os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_fd,
        )
        yield fd, directory_fd
    finally:
        if fd is not None:
            os.close(fd)
            try:
                os.unlink("replacement", dir_fd=directory_fd)
            except FileNotFoundError:
                # The staged entry may already have been moved into place.
                pass
        os.close(directory_fd)
        directory.rmdir()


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


def _darwin_acl_text(libc: ctypes.CDLL, fd: int) -> bytes | None:
    get_acl = libc.acl_get_fd_np
    get_acl.argtypes = (ctypes.c_int, ctypes.c_int)
    get_acl.restype = ctypes.c_void_p
    to_text = libc.acl_to_text
    to_text.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ssize_t))
    to_text.restype = ctypes.c_void_p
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
        length = ctypes.c_ssize_t()
        text = to_text(acl, ctypes.byref(length))
        if not text:
            raise OSError("Could not serialize file ACL.")
        try:
            return ctypes.string_at(text, length.value)
        finally:
            free(text)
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

    def read(call, *args):
        size = call(*args, None, 0, *(() if call is listing else (0,)), 0)
        if size < 0 or size > 16 * 1024 * 1024:
            raise OSError("Could not safely read file attributes.")
        buffer = ctypes.create_string_buffer(size)
        actual = call(*args, buffer, size, *(() if call is listing else (0,)), 0)
        if actual != size:
            raise OSError("File attributes changed during replacement.")
        return buffer.raw[:size]

    names = read(listing, fd).split(b"\0")
    return {name: read(getter, fd, name) for name in names if name}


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
    if _darwin_acl_text(libc, source) != _darwin_acl_text(libc, destination):
        raise OSError("Could not preserve file ACL.")
    if _darwin_xattrs(libc, source) != _darwin_xattrs(libc, destination):
        raise OSError("Could not preserve file attributes.")


def _copy_attributes(source: int, destination: int) -> None:
    if sys.platform == "darwin":
        _copy_darwin_attributes(source, destination)
    elif hasattr(os, "listxattr"):
        source_names = set(os.listxattr(source))
        destination_names = set(os.listxattr(destination))
        for name in destination_names - source_names:
            os.removexattr(destination, name)
        for name in source_names:
            os.setxattr(destination, name, os.getxattr(source, name))
        if set(os.listxattr(destination)) != source_names or any(
            os.getxattr(destination, name) != os.getxattr(source, name)
            for name in source_names
        ):
            raise OSError("Could not preserve file attributes.")
    else:
        raise OSError("File access controls cannot be preserved on this platform.")


def _linux_inode_flags(fd: int) -> int:
    # FS_IOC_GETFLAGS uses the native long size in the ioctl request.
    request = 0x80000000 | (struct.calcsize("l") << 16) | (ord("f") << 8) | 1
    data = bytearray(struct.calcsize("l"))
    try:
        fcntl.ioctl(fd, request, data, True)
    except OSError as error:
        raise OSError("Cannot verify Linux inode flags for replacement.") from error
    return struct.unpack("l", data)[0]


def _require_replaceable(info: os.stat_result, fd: int) -> None:
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.getuid()
        or getattr(info, "st_flags", 0)
    ):
        raise OSError("Unsupported file ownership, links, or flags for replacement.")
    if sys.platform.startswith("linux"):
        # FS_EXTENT_FL describes storage format. Other flags may carry policy.
        if _linux_inode_flags(fd) & ~0x00080000:
            raise OSError("Unsupported Linux inode flags for replacement.")


def access_metadata_fingerprint(fd: int) -> str:
    """Fingerprint supported access controls that survive a rename."""
    before = os.fstat(fd)
    _require_replaceable(before, fd)
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        acl = _darwin_acl_text(libc, fd)
        attrs = _darwin_xattrs(libc, fd)
    elif hasattr(os, "listxattr"):
        acl = None
        attrs = {os.fsencode(name): os.getxattr(fd, name) for name in os.listxattr(fd)}
    else:
        raise OSError("File access controls cannot be verified on this platform.")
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
    if sys.platform == "darwin":
        if _darwin_acl_text(ctypes.CDLL(None, use_errno=True), fd) is not None:
            raise OSError("Private approval state must not have an ACL.")
    elif hasattr(os, "listxattr"):
        if {"system.posix_acl_access", "system.posix_acl_default"} & set(
            os.listxattr(fd)
        ):
            raise OSError("Private approval state must not have an ACL.")
    else:
        raise OSError("Cannot verify private approval access controls.")


def require_writable_regular_file(
    path: Path | str, *, dir_fd: int | None = None
) -> None:
    """Check write permission without truncating or replacing the file."""
    fd = os.open(
        path, os.O_RDWR | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd
    )
    try:
        info = os.fstat(fd)
        _require_replaceable(info, fd)
    finally:
        os.close(fd)


def copy_replacement_metadata(
    path: Path | str, destination: int, *, dir_fd: int | None = None
) -> tuple[int, ...] | None:
    """Copy access controls from a pinned source descriptor or refuse."""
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
        target = os.fstat(destination)
        if (target.st_uid, target.st_gid) != (info.st_uid, info.st_gid):
            os.fchown(destination, info.st_uid, info.st_gid)
        os.fchmod(destination, stat.S_IMODE(info.st_mode))
        _copy_attributes(source, destination)
        after = os.fstat(destination)
        if (after.st_uid, after.st_gid, stat.S_IMODE(after.st_mode)) != (
            info.st_uid,
            info.st_gid,
            stat.S_IMODE(info.st_mode),
        ):
            raise OSError("Could not preserve file ownership and mode.")
        if _identity(os.fstat(source)) != _identity(info):
            raise OSError("Source access controls changed during replacement.")
        return _identity(info)
    finally:
        os.close(source)


def verify_replacement_metadata(
    path: Path | str, expected: tuple[int, ...] | None, *, dir_fd: int | None = None
) -> None:
    try:
        current = _identity(os.stat(path, dir_fd=dir_fd, follow_symlinks=False))
    except FileNotFoundError:
        current = None
    if current != expected:
        raise OSError("Source access controls changed before replacement.")


@contextmanager
def private_replacement_file_at(parent_fd: int):
    """Stage inside a private directory relative to the pinned parent."""
    name = ".replacement-" + secrets.token_hex(16)
    os.mkdir(name, mode=0o700, dir_fd=parent_fd)
    directory_fd = os.open(
        name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd
    )
    fd = None
    try:
        require_private_access(directory_fd, directory=True)
        fd = os.open(
            "replacement",
            os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_fd,
        )
        yield fd, directory_fd
    finally:
        if fd is not None:
            os.close(fd)
            try:
                os.unlink("replacement", dir_fd=directory_fd)
            except FileNotFoundError:
                # The staged entry may already have been moved into place.
                pass
        os.close(directory_fd)
        os.rmdir(name, dir_fd=parent_fd)
