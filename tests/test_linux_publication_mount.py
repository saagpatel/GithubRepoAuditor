"""Synthetic checks for the Linux mount ABI used by publication."""

import ctypes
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


def statmount_bytes(*, mask=3, size=512, unique=123, old=72, device=(8, 1), attrs=0):
    data = bytearray(512)
    struct.pack_into("=I", data, 0, size)
    struct.pack_into("=Q", data, 8, mask)
    struct.pack_into("=II", data, 16, *device)
    struct.pack_into("=Q", data, 40, unique)
    struct.pack_into("=I", data, 56, old)
    struct.pack_into("=Q", data, 64, attrs)
    return bytes(data)


def test_abi_parsers_require_complete_identity():
    assert mount._parse_statx(statx_bytes()) == (123, (8, 1))
    assert mount._parse_statmount(statmount_bytes()) == mount.MountStatus(
        123, 72, (8, 1), 0, 0
    )
    for data in (b"", statx_bytes(mask=0x1000), statx_bytes(unique=0)):
        with pytest.raises(OSError):
            mount._parse_statx(data)
    for data in (
        b"",
        statmount_bytes(mask=1),
        statmount_bytes(mask=2),
        statmount_bytes(size=71),
        statmount_bytes(size=513),
        statmount_bytes(unique=0),
        statmount_bytes(old=0),
    ):
        with pytest.raises(OSError):
            mount._parse_statmount(data)


class SyntheticCall:
    def __init__(self, implementation):
        self.implementation = implementation

    def __call__(self, *args):
        return self.implementation(*args)


def test_query_uses_held_fd_and_checks_returned_identity(monkeypatch):
    calls = []

    def statx(fd, path, flags, mask, output):
        calls.append((fd, path, flags, mask))
        ctypes.memmove(output, statx_bytes(), 256)
        return 0

    def syscall(number, request, output, size, flags):
        assert number.value == 457 and size.value == 512 and flags.value == 0
        assert struct.unpack("=IIQQ", request._obj.raw) == (24, 0, 123, 3)
        ctypes.memmove(output, statmount_bytes(attrs=0x00100000), 512)
        return 0

    libc = SimpleNamespace(statx=SyntheticCall(statx), syscall=SyntheticCall(syscall))
    monkeypatch.setattr(mount, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(mount, "platform", SimpleNamespace(machine=lambda: "x86_64"))
    monkeypatch.setattr(mount.ctypes, "CDLL", lambda *args, **kwargs: libc)
    assert mount._query_mount(42).attributes == 0x00100000
    assert calls == [(42, b"", 0x1000, 0x4000)]

    def wrong_mount(number, request, output, size, flags):
        ctypes.memmove(output, statmount_bytes(unique=124), 512)
        return 0

    libc.syscall = SyntheticCall(wrong_mount)
    with pytest.raises(OSError, match="identity changed"):
        mount._query_mount(42)


def test_query_fails_closed_on_unsupported_abi_or_syscall(monkeypatch):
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


def test_native_mount_query_matches_kernel_descriptor_or_blocks(tmp_path):
    import os
    import sys

    if not sys.platform.startswith("linux"):
        pytest.skip("Native Linux descriptor query")
    fd = os.open(tmp_path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        try:
            identity = mount._query_mount(fd)
        except OSError:
            # An unsupported kernel, restricted syscall or missing proof must
            # never let a real descriptor through the production gate.
            with pytest.raises(OSError):
                mount.require_linux_mount(fd)
            with pytest.raises(OSError):
                mount.require_linux_mount(fd, writable=True)
            return

        dev = os.fstat(fd).st_dev
        assert identity.device == (os.major(dev), os.minor(dev))
        info = mount.Path(f"/proc/self/fdinfo/{fd}").read_bytes()
        old = [
            int(line[7:]) for line in info.splitlines() if line.startswith(b"mnt_id:")
        ]
        assert old == [identity.old_id]
        if identity.attributes & mount._MOUNT_ATTR_IDMAP:
            with pytest.raises(OSError):
                mount.require_linux_mount(fd)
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
        verified = mount.MountStatus(1000, 72, number, 0, 0)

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
