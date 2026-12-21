"""File operations relative to directories held by a publication lock scope.

Path values are labels for diagnostics and the V1 journal. Filesystem operations
use the held directory descriptor even if a caller's path is redirected.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import secrets
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path

from github_repo_auditor.file_observation import (
    MAX_OBSERVATION_BYTES,
    observe_regular_file,
)
from github_repo_auditor.publication_directories import (
    BoundDirectory,
    PublicationDirectories,
)
from github_repo_auditor.replacement_metadata import (
    require_ownership_mount,
    require_private_access,
)


def _leaf(name: str) -> str:
    if not name or name in {".", ".."} or "/" in name or "\0" in name:
        raise ValueError("Invalid publication filename.")
    return name


def _fingerprint(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        getattr(info, "st_flags", 0),
        getattr(info, "st_gen", 0),
    )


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


def _require_linux_mount(fd: int, *, writable: bool = False) -> None:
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


def _require_private(fd: int) -> None:
    """Reject staged files whose access cannot be established as private."""
    _require_linux_mount(fd, writable=True)
    require_ownership_mount(fd, writable=True)
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or info.st_nlink != 1
    ):
        raise OSError("Publication stage is not private.")
    if sys.platform == "darwin":
        # macOS extended ACLs can grant access beyond the mode bits.
        import ctypes

        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        lib.acl_get_fd_np.argtypes = [ctypes.c_int, ctypes.c_int]
        lib.acl_get_fd_np.restype = ctypes.c_void_p
        lib.acl_valid.argtypes = [ctypes.c_void_p]
        lib.acl_valid.restype = ctypes.c_int
        lib.acl_get_entry.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        lib.acl_get_entry.restype = ctypes.c_int
        lib.acl_free.argtypes = [ctypes.c_void_p]
        lib.acl_free.restype = ctypes.c_int
        ctypes.set_errno(0)
        acl = lib.acl_get_fd_np(fd, 0x100)
        if not acl:
            import errno

            if ctypes.get_errno() == errno.ENOENT:
                return
            raise OSError("Could not inspect publication stage ACL.")
        try:
            if lib.acl_valid(acl) != 0:
                raise OSError("Invalid publication stage ACL.")
            entry = ctypes.c_void_p()
            ctypes.set_errno(0)
            result = lib.acl_get_entry(acl, 0, ctypes.byref(entry))
            import errno

            if result != -1 or ctypes.get_errno() != errno.EINVAL:
                raise OSError("Publication stage has an extended ACL.")
        finally:
            lib.acl_free(acl)


def _verify_payload(fd: int, content: bytes, fingerprint: tuple[int, ...]) -> None:
    """Compare the exact input with the synced descriptor, bounded per read."""
    info = os.fstat(fd)
    if _fingerprint(info) != fingerprint or info.st_size != len(content):
        raise OSError("Publication stage changed during payload verification.")
    offset = 0
    while offset < len(content):
        chunk = os.pread(fd, min(len(content) - offset, 1024 * 1024), offset)
        if not chunk or chunk != content[offset : offset + len(chunk)]:
            raise OSError(
                "Publication stage payload differs from the requested content."
            )
        offset += len(chunk)
    if _fingerprint(os.fstat(fd)) != fingerprint:
        raise OSError("Publication stage changed during payload verification.")


@dataclass(frozen=True)
class PublicationFolder:
    scope: PublicationDirectories
    directory: BoundDirectory
    cli_trusted: bool = False

    def __post_init__(self) -> None:
        # Descriptor numbers can be reused. Equality of values does not prove
        # that a binding was created by this particular live lock scope.
        if not any(self.directory is bound for bound in self.scope.all):
            raise ValueError("Publication directory belongs to a different scope.")

    @property
    def identity(self) -> tuple[int, int]:
        _ = self.scope.recovery
        return self.directory.identity

    @property
    def fd(self) -> int:
        # Reject use after the owning context has closed its descriptors.
        _ = self.scope.recovery
        return self.directory.fd

    def resolve(self) -> Path:
        return self.directory.path

    def __truediv__(self, name: str) -> PublicationFile:
        return PublicationFile(self, _leaf(name))

    def glob(self, pattern: str) -> list[PublicationFile]:
        return [
            self / name
            for name in os.listdir(self.fd)
            if fnmatch.fnmatchcase(name, pattern)
        ]

    def sync(self) -> None:
        os.fsync(self.fd)


def _require_stage_directory(folder: PublicationFolder) -> None:
    """Require a source directory without other writers before staging or rename."""
    _require_linux_mount(folder.fd, writable=True)
    info = os.fstat(folder.fd)
    if (
        (info.st_dev, info.st_ino) != folder.identity
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o022
    ):
        raise OSError("Publication stage requires a trusted source directory.")
    if sys.platform == "darwin":
        require_private_access(folder.fd, directory=True, parent=True)
    elif not sys.platform.startswith("linux"):
        raise OSError("Publication staging is unsupported on this platform.")


@dataclass(frozen=True)
class PublicationFile:
    parent: PublicationFolder
    name: str
    _staged_fingerprint: tuple[int, ...] | None = field(
        default=None, compare=False, repr=False
    )

    def __post_init__(self) -> None:
        _leaf(self.name)

    def resolve(self) -> Path:
        # The canonical label was captured when the directory was bound.
        return self.parent.resolve() / self.name

    def __str__(self) -> str:
        return str(self.resolve())

    def _stat(self) -> os.stat_result:
        info = os.stat(self.name, dir_fd=self.parent.fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("Publication file is not a regular file.")
        return info

    def exists(self) -> bool:
        try:
            self._stat()
        except FileNotFoundError:
            return False
        return True

    def read_bytes(self, *, fd: int | None = None) -> bytes:
        """Read a borrowed verified handle, or a supported same-file Linux handle.

        Path-only opens on macOS cannot establish a regular-file-only open.
        Callers must retain a verified handle there or leave the operation blocked.
        """
        before = self._stat()
        if fd is not None:
            return self._read_handle(fd, before)
        if self.parent.cli_trusted:
            return self.read_cli_bytes()
        if not sys.platform.startswith("linux") or not hasattr(os, "O_PATH"):
            raise OSError("A verified publication file handle is required.")
        pinned = os.open(self.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=self.parent.fd)
        try:
            info = os.fstat(pinned)
            if not stat.S_ISREG(info.st_mode) or _fingerprint(info) != _fingerprint(
                before
            ):
                raise OSError("Publication file changed while binding.")
            readable = os.open(f"/proc/self/fd/{pinned}", os.O_RDONLY | os.O_NONBLOCK)
            try:
                return self._read_handle(readable, before)
            finally:
                os.close(readable)
        finally:
            os.close(pinned)

    def _require_cli_directory(self) -> None:
        if not self.parent.cli_trusted:
            raise OSError("Ordinary CLI reads are not enabled for this directory.")
        _require_linux_mount(self.parent.fd)
        directory = os.fstat(self.parent.fd)
        if (
            (directory.st_dev, directory.st_ino) != self.parent.identity
            or not stat.S_ISDIR(directory.st_mode)
            or directory.st_uid != os.getuid()
            or directory.st_mode & 0o022
        ):
            raise OSError("Ordinary CLI reads require a trusted output directory.")
        if sys.platform == "darwin":
            require_private_access(self.parent.fd, directory=True, parent=True)
        elif not sys.platform.startswith("linux"):
            raise OSError("Ordinary CLI reads are unsupported on this platform.")

    def read_cli_bytes(self) -> bytes:
        """Ordinary CLI compatibility read in a trusted local output directory.

        This path-based open is deliberately unavailable to desktop publication.
        It verifies the bound directory and file identity before and after reading.
        """
        self._require_cli_directory()
        before = self._stat()
        fd = os.open(
            self.name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=self.parent.fd,
        )
        try:
            _require_linux_mount(fd)
            data = self._read_handle(fd, before)
            _require_linux_mount(fd)
            self._require_cli_directory()
            return data
        finally:
            os.close(fd)

    def _read_handle(self, fd: int, before: os.stat_result) -> bytes:
        if _fingerprint(os.fstat(fd)) != _fingerprint(before):
            raise OSError("Publication file changed while binding.")
        try:
            observation = observe_regular_file(fd, max_bytes=MAX_OBSERVATION_BYTES)
        except ValueError as error:
            raise OSError("Publication file cannot be observed safely.") from error
        chunks = []
        offset = 0
        while offset < observation.byte_count:
            chunk = os.pread(
                fd, min(1024 * 1024, observation.byte_count - offset), offset
            )
            if not chunk:
                raise OSError("Publication file changed while reading.")
            chunks.append(chunk)
            offset += len(chunk)
        content = b"".join(chunks)
        if (
            hashlib.sha256(content).hexdigest() != observation.sha256
            or _fingerprint(os.fstat(fd)) != _fingerprint(before)
            or _fingerprint(self._stat()) != _fingerprint(before)
        ):
            raise OSError("Publication file changed while reading.")
        return content

    def read_text(self, encoding: str = "utf-8", *, fd: int | None = None) -> str:
        return self.read_bytes(fd=fd).decode(encoding)

    def check_stage(self) -> None:
        if self._staged_fingerprint is None:
            raise OSError("Publication stage has no captured identity.")
        _require_stage_directory(self.parent)
        # The original descriptor was checked for private access at creation.
        # Do not open a path that may now name a device or other special file.
        if _fingerprint(self._stat()) != self._staged_fingerprint:
            raise OSError("Publication stage changed before replacement.")

    def replace(self, target: PublicationFile) -> None:
        """Rename relative to held directories after caller-authorized verification.

        Stages are checked here. Journal recovery sources require independent
        identity, content and access verification by the recovery caller.
        """
        if self._staged_fingerprint is not None:
            self.check_stage()
        os.replace(
            self.name,
            target.name,
            src_dir_fd=self.parent.fd,
            dst_dir_fd=target.parent.fd,
        )

    def unlink(self, missing_ok: bool = False) -> None:
        try:
            if self._staged_fingerprint is not None:
                self.check_stage()
            os.unlink(self.name, dir_fd=self.parent.fd)
        except FileNotFoundError:
            if not missing_ok:
                raise

    def stage(self, content: bytes, suffix: str) -> PublicationFile:
        _require_stage_directory(self.parent)
        for _ in range(8):
            candidate = self.parent / f".{secrets.token_hex(16)}.{self.name}.{suffix}"
            try:
                fd = os.open(
                    candidate.name,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=self.parent.fd,
                )
            except FileExistsError:
                continue
            identity = None
            try:
                identity = os.fstat(fd)
                _require_private(fd)
                with os.fdopen(fd, "wb", closefd=False) as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(fd)
                fingerprint = _fingerprint(os.fstat(fd))
                _require_private(fd)
                if _fingerprint(os.fstat(fd)) != fingerprint:
                    raise OSError("Stage changed during final privacy verification.")
                _verify_payload(fd, content, fingerprint)
                stage = PublicationFile(self.parent, candidate.name, fingerprint)
                # The held file and its current name must still describe one
                # verified stage before it can be recorded for recovery.
                stage.check_stage()
                return stage
            except BaseException as error:
                if identity is None:
                    error.add_note(
                        "Stage identity unavailable; preserve for reconciliation."
                    )
                else:
                    try:
                        _require_stage_directory(self.parent)
                        named = candidate._stat()
                        if not os.path.samestat(identity, named) or named.st_nlink != 1:
                            raise OSError("Publication stage identity changed.")
                        candidate.unlink()
                    except FileNotFoundError:
                        error.add_note(
                            "The stage name disappeared. Preserve any displaced file "
                            "for manual reconciliation."
                        )
                    except OSError:
                        error.add_note(
                            "Stage cleanup could not be verified; preserve for reconciliation."
                        )
                raise
            finally:
                os.close(fd)
        raise OSError("Could not create a unique publication stage.")


class PublicationFiles:
    def __init__(self, scope: PublicationDirectories, *, cli_trusted: bool = False):
        self.scope = scope
        self.cli_trusted = cli_trusted

    def folder(self, path: Path) -> PublicationFolder:
        return PublicationFolder(
            self.scope, self.scope.directory(path), self.cli_trusted
        )

    def file(self, path: Path) -> PublicationFile:
        return self.folder(path.parent) / path.name
