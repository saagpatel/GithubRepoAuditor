"""Synthetic checks for the Linux mount ABI used by publication."""

import ctypes
import errno
import os
import re
import sys
import struct
from types import SimpleNamespace

import pytest

from github_repo_auditor import linux_publication_mount as mount


def statx_bytes(*, mask=0x4000, unique=123, device=(8, 1)):
    data = bytearray(256)
    struct.pack_into("=I", data, 0, mask)
    struct.pack_into("=II", data, 0x88, *device)
    struct.pack_into("=Q", data, 0x90, unique)
    return bytes(data)


def statmount_bytes(
    *, mask=0x23, size=None, unique=123, old=72, device=(8, 1), attrs=0, fs=b"ext4"
):
    data = bytearray(768)
    if size is None:
        size = 513 + len(fs)
    struct.pack_into("=I", data, 0, size)
    struct.pack_into("=Q", data, 8, mask)
    struct.pack_into("=II", data, 16, *device)
    struct.pack_into("=I", data, 36, 0)
    struct.pack_into("=Q", data, 40, unique)
    struct.pack_into("=I", data, 56, old)
    struct.pack_into("=Q", data, 64, attrs)
    data[512 : 513 + len(fs)] = fs + b"\0"
    return bytes(data)


def test_abi_parsers_require_complete_identity():
    assert mount._parse_statx(statx_bytes()) == (123, (8, 1))
    assert mount._parse_statmount(statmount_bytes()) == mount.MountStatus(
        123, 72, (8, 1), 0, 0, b"ext4"
    )
    for data in (b"", statx_bytes(mask=0x1000), statx_bytes(unique=0)):
        with pytest.raises(OSError):
            mount._parse_statx(data)
    for data in (
        b"",
        statmount_bytes(mask=1),
        statmount_bytes(mask=2),
        statmount_bytes(mask=3),
        statmount_bytes(size=512),
        statmount_bytes(size=769),
        statmount_bytes(size=516),
        statmount_bytes(fs=b""),
        statmount_bytes(fs=b"ext\n"),
        statmount_bytes(unique=0),
        statmount_bytes(old=0),
    ):
        with pytest.raises(OSError):
            mount._parse_statmount(data)


def _simulate_pointer_width(monkeypatch, width):
    # Keep the real ctypes module intact for pytest and the synthetic buffers.
    proxy = SimpleNamespace(**vars(ctypes))

    def sizeof(value):
        return width if value is ctypes.c_void_p else ctypes.sizeof(value)

    proxy.sizeof = sizeof
    monkeypatch.setattr(mount, "ctypes", proxy)


@pytest.mark.parametrize("mountpoint", [b"/carriage\rreturn", b"/vertical\vtab"])
def test_mountinfo_preserves_literal_control_bytes_in_mountpoints(mountpoint):
    row = b"72 1 8:1 / " + mountpoint + b" rw - ext4 fixture rw\n"
    assert mount._mount_is_local(
        b"mnt_id: 72\n", row, b"8:1", filesystem_type=b"ext4", writable=True
    )
    assert not mount._mount_is_local(
        b"mnt_id: 73\n", row, b"8:1", filesystem_type=b"ext4", writable=True
    )


class SyntheticCall:
    def __init__(self, implementation):
        self.implementation = implementation

    def __call__(self, *args):
        return self.implementation(*args)


def test_query_uses_held_fd_and_checks_returned_identity(monkeypatch):
    _simulate_pointer_width(monkeypatch, 8)
    calls = []

    def statx(fd, path, flags, mask, output):
        calls.append((fd, path, flags, mask))
        ctypes.memmove(output, statx_bytes(), 256)
        return 0

    def syscall(number, request, output, size, flags):
        assert number.value == 457 and size.value == 768 and flags.value == 0
        assert struct.unpack("=IIQQ", request._obj.raw) == (24, 0, 123, 0x23)
        ctypes.memmove(output, statmount_bytes(attrs=0x00100000), 768)
        return 0

    libc = SimpleNamespace(statx=SyntheticCall(statx), syscall=SyntheticCall(syscall))
    monkeypatch.setattr(mount, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(mount, "platform", SimpleNamespace(machine=lambda: "x86_64"))
    monkeypatch.setattr(mount.ctypes, "CDLL", lambda *args, **kwargs: libc)
    monkeypatch.setattr(
        mount,
        "os",
        SimpleNamespace(
            fstat=lambda _: SimpleNamespace(st_dev=os.makedev(8, 1)),
            major=os.major,
            minor=os.minor,
        ),
    )
    assert mount._query_mount(42).attributes == 0x00100000
    assert calls == [(42, b"", 0x1000, 0x4000)]

    def wrong_mount(number, request, output, size, flags):
        ctypes.memmove(output, statmount_bytes(unique=124), 768)
        return 0

    libc.syscall = SyntheticCall(wrong_mount)
    with pytest.raises(OSError, match="identity changed"):
        mount._query_mount(42)

    def btrfs_mount(number, request, output, size, flags):
        ctypes.memmove(output, statmount_bytes(fs=b"btrfs", device=(0, 42)), 768)
        return 0

    libc.syscall = SyntheticCall(btrfs_mount)
    status = mount._query_mount(42)
    assert status.device == (0, 42) and status.filesystem_type == b"btrfs"
    libc.syscall = SyntheticCall(
        lambda number, request, output, size, flags: (
            ctypes.memmove(output, statmount_bytes(device=(0, 42)), 768) and 0
        )
    )
    with pytest.raises(OSError, match="identity changed"):
        mount._query_mount(42)


def test_query_fails_closed_on_unsupported_abi_or_syscall(monkeypatch):
    _simulate_pointer_width(monkeypatch, 8)
    monkeypatch.setattr(mount, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(
        mount, "platform", SimpleNamespace(machine=lambda: "unsupported")
    )
    with pytest.raises(OSError, match="unsupported"):
        mount._query_mount(42)

    monkeypatch.setattr(mount, "platform", SimpleNamespace(machine=lambda: "aarch64"))
    libc = SimpleNamespace(
        statx=SyntheticCall(lambda *args: -1), syscall=SyntheticCall(lambda *args: 0)
    )
    monkeypatch.setattr(mount.ctypes, "CDLL", lambda *args, **kwargs: libc)
    with pytest.raises(OSError, match="unique mount identity"):
        mount._query_mount(42)


def test_query_rejects_32_bit_pointer_width(monkeypatch):
    _simulate_pointer_width(monkeypatch, 4)
    monkeypatch.setattr(mount, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(mount, "platform", SimpleNamespace(machine=lambda: "x86_64"))
    with pytest.raises(OSError) as error:
        mount._query_mount(42)
    assert error.value.errno == errno.ENOTSUP


def _native_mount_or_skip(fd):
    try:
        return mount._query_mount(fd)
    except OSError as error:
        # Only kernel/ABI unavailability or a permission restriction is
        # independently sufficient to skip. Parsing/identity errors have
        # no errno and must fail this test.
        if error.errno not in {
            errno.ENOSYS,
            errno.ENOTSUP,
            errno.EPERM,
            errno.EACCES,
        }:
            raise
        return pytest.skip(f"Linux mount query unavailable: errno {error.errno}")


def test_native_mount_query_matches_kernel_descriptor_or_blocks(tmp_path):
    if not sys.platform.startswith("linux"):
        pytest.skip("Native Linux descriptor query")
    release = re.match(r"(\d+)\.(\d+)", os.uname().release)
    if release and tuple(map(int, release.groups())) < (6, 8):
        pytest.skip("Kernel predates statmount and unique mount IDs")
    fd = os.open(tmp_path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        identity = _native_mount_or_skip(fd)
        info = mount.Path(f"/proc/self/fdinfo/{fd}").read_bytes()
        old = [
            int(line[7:]) for line in info.splitlines() if line.startswith(b"mnt_id:")
        ]
        assert old == [identity.old_id]
        device = os.fstat(fd).st_dev
        object_device = (os.major(device), os.minor(device))
        if identity.filesystem_type != b"btrfs":
            assert identity.device == object_device

        unsupported = (
            identity.filesystem_type not in mount._LOCAL_TYPES
            or identity.attributes & mount._MOUNT_ATTR_IDMAP
        )
        if unsupported:
            with pytest.raises(OSError):
                mount.require_linux_mount(fd)
            with pytest.raises(OSError):
                mount.require_linux_mount(fd, writable=True)
        else:
            mount.require_linux_mount(fd)
            if (
                identity.attributes & mount._MOUNT_ATTR_RDONLY
                or identity.super_flags & mount._SB_RDONLY
            ):
                with pytest.raises(OSError):
                    mount.require_linux_mount(fd, writable=True)
            else:
                assert os.access(tmp_path, os.W_OK)
                mount.require_linux_mount(fd, writable=True)
    finally:
        os.close(fd)


@pytest.mark.parametrize(
    "kind",
    [
        b"ext4",
        b"tmpfs",
        b"xfs",
        b"btrfs",
        b"overlay",
        b"nfs",
        b"cifs",
        b"fuse",
        b"unknown",
    ],
)
def test_mount_requires_local_unmapped_identity_and_write_access(
    tmp_path, monkeypatch, kind
):
    from dataclasses import replace
    import os

    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        device = os.fstat(fd).st_dev
        number = (os.major(device), os.minor(device))
        raw = f"{number[0]}:{number[1]}".encode()
        verified = mount.MountStatus(1000, 72, number, 0, 0, kind)

        def read(path):
            if str(path) == f"/proc/self/fdinfo/{fd}":
                return b"mnt_id: 72\n"
            assert str(path) == "/proc/self/mountinfo"
            return b"72 1 " + raw + b" / / rw - " + kind + b" fixture rw\n"

        monkeypatch.setattr(mount, "sys", SimpleNamespace(platform="linux"))
        monkeypatch.setattr(mount.Path, "read_bytes", read)
        monkeypatch.setattr(mount, "_query_mount", lambda _: verified)
        if kind not in {b"ext4", b"xfs", b"tmpfs", b"btrfs"}:
            with pytest.raises(OSError):
                mount.require_linux_mount(fd)
            return
        mount.require_linux_mount(fd, writable=True)
        for change in (
            {"attributes": mount._MOUNT_ATTR_IDMAP},
            {"old_id": 73},
            {"device": (number[0], number[1] + 1)},
            {"attributes": mount._MOUNT_ATTR_RDONLY},
            {"super_flags": mount._SB_RDONLY},
        ):
            current = replace(verified, **change)
            monkeypatch.setattr(mount, "_query_mount", lambda _, status=current: status)
            with pytest.raises(OSError):
                mount.require_linux_mount(fd, writable=True)
            if current.attributes == mount._MOUNT_ATTR_RDONLY or current.super_flags:
                mount.require_linux_mount(fd)
            else:
                with pytest.raises(OSError):
                    mount.require_linux_mount(fd)
    finally:
        os.close(fd)


def test_btrfs_superblock_and_proc_type_must_match(tmp_path, monkeypatch):
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        status = mount.MountStatus(1000, 72, (0, 42), 0, 0, b"btrfs")
        proc_type = b"btrfs"

        def read(path):
            if str(path) == f"/proc/self/fdinfo/{fd}":
                return b"mnt_id: 72\n"
            assert str(path) == "/proc/self/mountinfo"
            return b"72 1 0:42 / / rw - " + proc_type + b" fixture rw\n"

        monkeypatch.setattr(mount, "sys", SimpleNamespace(platform="linux"))
        monkeypatch.setattr(mount.Path, "read_bytes", read)
        monkeypatch.setattr(mount, "_query_mount", lambda _: status)
        mount.require_linux_mount(fd, writable=True)
        proc_type = b"ext4"
        with pytest.raises(OSError):
            mount.require_linux_mount(fd)
        status = mount.MountStatus(1000, 72, (0, 42), 0, 0, b"overlay")
        with pytest.raises(OSError):
            mount.require_linux_mount(fd)
    finally:
        os.close(fd)
