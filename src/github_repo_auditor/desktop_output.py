"""Publish staged refresh artifacts using borrowed verified file handles.

Only new files are published. Private journals are retained for manual cleanup.
An unfinished transaction prevents further publication.
"""

from __future__ import annotations

import ctypes
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import sys
from contextlib import ExitStack, contextmanager
from collections.abc import Callable

from github_repo_auditor.desktop_inventory import (
    PRIOR_TRUTH as _PRIOR_TRUTH,
    SECURITY_INPUTS as _SECURITY_INPUTS,
    SECURITY_LOCK as _SECURITY_LOCK,
    TRUTH_JOURNAL as _TRUTH_JOURNAL,
    TRUTH_LOCK as _TRUTH_LOCK,
    is_supported_input,
    supported_input_names,
)
from github_repo_auditor.local_identity import (
    _descriptor_identity,
    valid_local_identity,
)
from github_repo_auditor.replacement_metadata import (
    require_private_access,
    require_replacement_mount,
)

_LIMIT = 512 * 1024 * 1024
PENDING_DESKTOP_PREFIX = ".desktop-refresh-pending-"
_PENDING = PENDING_DESKTOP_PREFIX
_RETAINED = ".desktop-refresh-retained-"
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,239}\Z")


@contextmanager
def pinned_output(fd: int, expected: object):
    if not valid_local_identity(expected):
        raise ValueError("Invalid desktop output identity.")
    # dup() shares the caller's open file description and therefore its flock.
    # Each operation needs a separate description for independent ownership.
    owned = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
    try:
        if (
            not stat.S_ISDIR(os.fstat(owned).st_mode)
            or _descriptor_identity(owned) != expected
        ):
            raise ValueError("Desktop output identity changed.")
        yield owned
    finally:
        os.close(owned)


def _digest(fd: int, limit: int = _LIMIT) -> str:
    digest = hashlib.sha256()
    offset = 0
    while chunk := os.pread(fd, min(1024 * 1024, limit - offset + 1), offset):
        offset += len(chunk)
        if offset > limit:
            raise ValueError("Desktop input exceeds the size limit.")
        digest.update(chunk)
    return digest.hexdigest()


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


def _verify_handle(parent: int, name: str, fd: int | None) -> None:
    try:
        named = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        if fd is None:
            return
        raise ValueError("Desktop output changed.") from None
    if (
        fd is None
        or not stat.S_ISREG(named.st_mode)
        or not stat.S_ISREG(os.fstat(fd).st_mode)
    ):
        raise ValueError("A verified regular-file handle is required.")
    if (
        fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE
    ) != os.O_RDONLY or named.st_nlink != 1:
        raise ValueError("A read-only single-link input handle is required.")
    if _identity(named) != _identity(os.fstat(fd)):
        raise ValueError("Desktop output changed.")


def _validate_names(names, *, inputs: bool = False) -> None:
    names = list(names)
    if any(not isinstance(n, str) for n in names):
        raise ValueError("Invalid desktop artifact names.")
    reserved = {n.lower() for n in (_PRIOR_TRUTH, *_SECURITY_INPUTS)}
    if len({n.lower() for n in names}) != len(names) or any(
        not isinstance(n, str)
        or (not inputs and n.lower() in reserved)
        or (
            inputs
            and n.lower() in reserved
            and n not in {_PRIOR_TRUTH, *_SECURITY_INPUTS}
        )
        or not (_NAME.fullmatch(n) or (inputs and n in {_SECURITY_LOCK, _TRUTH_LOCK}))
        for n in names
    ):
        raise ValueError("Invalid desktop artifact names.")


def _retained_size(parent: int) -> int:
    size = 0
    for name in os.listdir(parent):
        if name.startswith(_PENDING):
            raise ValueError(
                "Unresolved desktop refresh requires manual reconciliation."
            )
        if not name.startswith(_RETAINED):
            continue
        directory = os.open(
            name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
        )
        try:
            if sys.platform == "darwin":
                require_private_access(directory, directory=True)
            else:
                info = os.fstat(directory)
                if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
                    raise ValueError("Invalid retained desktop directory.")
            for leaf in os.listdir(directory):
                info = os.stat(leaf, dir_fd=directory, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Invalid retained desktop artifact.")
                size += info.st_size
        finally:
            os.close(directory)
    return size


def _rename(
    source_dir: int, source: str, destination_dir: int, destination: str, flag: int
) -> None:
    if sys.platform != "darwin":
        raise OSError("Verified desktop publication requires macOS.")
    libc = ctypes.CDLL(None, use_errno=True)
    call = getattr(libc, "renameatx_np", None)
    if call is None:
        raise OSError("Verified desktop publication is unavailable.")
    call.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    call.restype = ctypes.c_int
    if call(
        source_dir, os.fsencode(source), destination_dir, os.fsencode(destination), flag
    ):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def read_desktop_files(
    output_fd: int, identity: object, handles: dict[str, int | None]
) -> tuple[dict[str, bytes], dict[str, str | None]]:
    """Read only already verified, caller-owned regular-file handles."""
    _validate_names(handles, inputs=True)
    with pinned_output(output_fd, identity) as parent:
        fcntl.flock(parent, fcntl.LOCK_EX)
        try:
            _retained_size(parent)
            data: dict[str, bytes] = {}
            expected: dict[str, str | None] = {}
            total = 0
            for name, fd in handles.items():
                _verify_handle(parent, name, fd)
                if fd is None:
                    expected[name] = None
                    continue
                before = os.fstat(fd)
                if before.st_size > _LIMIT - total:
                    raise ValueError("Desktop input exceeds the size limit.")
                chunks = []
                offset = 0
                while chunk := os.pread(
                    fd, min(1024 * 1024, _LIMIT - total - offset + 1), offset
                ):
                    offset += len(chunk)
                    if total + offset > _LIMIT:
                        raise ValueError("Desktop input exceeds the size limit.")
                    chunks.append(chunk)
                _verify_handle(parent, name, fd)
                if _identity(before) != _identity(os.fstat(fd)):
                    raise ValueError("Desktop input changed while reading.")
                content = b"".join(chunks)
                total += len(content)
                data[name] = content
                expected[name] = hashlib.sha256(content).hexdigest()
            return data, expected
        finally:
            fcntl.flock(parent, fcntl.LOCK_UN)


def _write_all(fd: int, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        size = os.write(fd, remaining)
        if size <= 0:
            raise OSError("Desktop write made no progress.")
        remaining = remaining[size:]
    os.fsync(fd)


def _record(journal: int, data: dict) -> None:
    _write_all(journal, (json.dumps(data, sort_keys=True) + "\n").encode())


@contextmanager
def _journal(transaction: int):
    fd = os.open(
        "journal.jsonl",
        os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
        dir_fd=transaction,
    )
    try:
        yield fd
    finally:
        os.close(fd)


def _staged_file(
    resources: ExitStack, transaction: int, stage: str, content: bytes
) -> int:
    """Close the writer locally and retain a duplicate for transaction verification."""

    def create(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW, 0o600, dir_fd=transaction)

    with open(stage, "x+b", buffering=0, opener=create) as stream:
        _write_all(stream.fileno(), content)
        # Retain the same opened file through rename, without a second path lookup.
        pinned = os.dup(stream.fileno())
        try:
            resources.callback(os.close, pinned)
        except BaseException:
            os.close(pinned)
            raise
        return pinned


@contextmanager
def _truth_publication_lock(parent: int, handles: dict[str, int | None]):
    """Acquire the ordinary publisher lock after the directory lock."""
    handle = handles.get(_TRUTH_LOCK)
    _verify_handle(parent, _TRUTH_LOCK, handle)
    if handle is None:
        handle = os.open(
            _TRUTH_LOCK,
            os.O_RDONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent,
        )
    else:
        # A duplicate shares the caller's flock. Linux can reopen the
        # verified descriptor itself; macOS has no verified same-file reopen.
        # Never open the existing lock by name, even with O_NOFOLLOW.
        if not sys.platform.startswith("linux"):
            raise ValueError(
                "Existing truth lock requires manual handling on this platform."
            )
        try:
            independent = os.open(
                f"/proc/self/fd/{handle}", os.O_RDONLY | os.O_NONBLOCK
            )
        except OSError as exc:
            raise ValueError("Independent truth lock is unavailable.") from exc
        try:
            _verify_handle(parent, _TRUTH_LOCK, independent)
            if _identity(os.fstat(independent)) != _identity(os.fstat(handle)):
                raise ValueError("Truth publication lock changed.")
        except BaseException:
            os.close(independent)
            raise
        handle = independent
    try:
        _verify_handle(parent, _TRUTH_LOCK, handle)
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            _check_truth_lock(parent, handle)
            yield handle
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        os.close(handle)


def _check_truth_lock(parent: int, handle: int) -> None:
    _verify_handle(parent, _TRUTH_LOCK, handle)
    try:
        os.stat(_TRUTH_JOURNAL, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise ValueError("An unfinished truth publication requires reconciliation.")


def _require_publication_platform() -> None:
    if sys.platform != "darwin" or not hasattr(ctypes.CDLL(None), "renameatx_np"):
        raise OSError("Verified desktop publication requires macOS rename support.")


def preflight_desktop_files(
    output_fd: int, identity: object, handles: dict[str, int | None]
) -> None:
    """Check supported storage and all borrowed handles before staging."""
    _validate_names(handles, inputs=True)
    with pinned_output(output_fd, identity) as parent:
        fcntl.flock(parent, fcntl.LOCK_EX)
        try:
            if _retained_size(parent) >= _LIMIT:
                raise ValueError("Desktop retention limit requires manual cleanup.")
            for name, fd in handles.items():
                _verify_handle(parent, name, fd)
            if handles.get(_TRUTH_LOCK) is not None and not sys.platform.startswith(
                "linux"
            ):
                raise ValueError(
                    "Existing truth lock requires manual handling on this platform."
                )
            _require_publication_platform()
            require_private_access(parent, directory=True, parent=True)
            require_replacement_mount(parent)
        finally:
            fcntl.flock(parent, fcntl.LOCK_UN)


def _verify_inputs(
    parent: int,
    inputs: dict[str, tuple[int, str]],
    source_mtimes: dict[str, int] | None = None,
    published: dict[str, tuple[int, str, tuple[int, ...]]] | None = None,
    fingerprints: dict[str, tuple[int, ...]] | None = None,
) -> None:
    """Recheck borrowed inputs while holding the same lock as publication."""
    _validate_names(inputs, inputs=True)
    # The ordinary publisher may create its lock after the initial snapshot.
    # It is separately verified and held through publication.
    observed = supported_input_names(parent) - {_TRUTH_LOCK}
    published = published or {}
    recorded = (
        {name for name in inputs if is_supported_input(name)}
        | {name for name in published if is_supported_input(name)}
    ) - {_TRUTH_LOCK}
    if observed != recorded:
        raise ValueError("Desktop inputs changed during refresh.")
    if source_mtimes is not None and set(source_mtimes) != set(inputs):
        raise ValueError("Invalid desktop input timestamps.")
    for name, (handle, digest) in inputs.items():
        if fingerprints is not None and (
            name not in fingerprints
            or _published_fingerprint(os.fstat(handle)) != fingerprints[name]
        ):
            raise ValueError("Desktop inputs changed during refresh.")
        if (
            source_mtimes is not None
            and os.fstat(handle).st_mtime_ns != source_mtimes[name]
        ):
            raise ValueError("Desktop input timestamps changed during refresh.")
        _verify_handle(parent, name, handle)
        before = _identity(os.fstat(handle))
        if _digest(handle) != digest or _identity(os.fstat(handle)) != before:
            raise ValueError("Desktop inputs changed during refresh.")
        _verify_handle(parent, name, handle)
    for name, (handle, digest, fingerprint) in published.items():
        _verify_published(parent, name, handle, digest, fingerprint)
    if supported_input_names(parent) - {_TRUTH_LOCK} != recorded:
        raise ValueError("Desktop inputs changed during refresh.")


def _published_fingerprint(info: os.stat_result) -> tuple[int, ...]:
    return (*_identity(info), info.st_size, info.st_mtime_ns)


def _verify_published(
    parent: int, name: str, handle: int, digest: str, fingerprint: tuple[int, ...]
) -> None:
    """Verify a file created by this transaction without reopening its path."""
    named = os.stat(name, dir_fd=parent, follow_symlinks=False)
    borrowed = os.fstat(handle)
    if (
        not stat.S_ISREG(named.st_mode)
        or named.st_nlink != 1
        or _published_fingerprint(named) != fingerprint
        or _published_fingerprint(borrowed) != fingerprint
        or _digest(handle) != digest
        or _published_fingerprint(os.fstat(handle)) != fingerprint
        or _published_fingerprint(os.stat(name, dir_fd=parent, follow_symlinks=False))
        != fingerprint
    ):
        raise ValueError("Published desktop output changed during refresh.")


def publish_desktop_files(
    output_fd: int,
    identity: object,
    files: dict[str, bytes],
    expected: dict[str, str | None],
    handles: dict[str, int | None],
    inputs: dict[str, tuple[int, str]] | None = None,
    source_mtimes: dict[str, int] | None = None,
    verify_current: Callable[[], None] | None = None,
    verify_final: Callable[[], None] | None = None,
) -> None:
    """Publish only new files. Existing outputs require manual handling.

    An incomplete transaction blocks subsequent writes. Each rename is
    exclusive, and a partial publication retains its journal and staged files.
    """
    _validate_names(files)
    if (
        not files
        or set(files) != set(expected)
        or not set(files).issubset(handles)
        or any(not isinstance(b, bytes) for b in files.values())
    ):
        raise ValueError("Invalid desktop refresh artifacts.")
    if any(expected[name] is not None or handles[name] is not None for name in files):
        raise ValueError("Existing desktop outputs require manual handling.")
    if sum(map(len, files.values())) > _LIMIT:
        raise ValueError("Desktop retention limit requires manual cleanup.")
    if inputs and _TRUTH_LOCK in inputs:
        handles = {**handles, _TRUTH_LOCK: inputs[_TRUTH_LOCK][0]}
    preflight_desktop_files(output_fd, identity, handles)
    if verify_current is None or verify_final is None:
        raise ValueError("Current producer and receipt verification is required.")
    with pinned_output(output_fd, identity) as parent:
        fcntl.flock(parent, fcntl.LOCK_EX)
        try:
            # Preflight released its lock. Recheck the actual parent before
            # creating any lock, journal, or output in it.
            require_private_access(parent, directory=True, parent=True)
            require_replacement_mount(parent)
            with _truth_publication_lock(parent, handles) as truth_lock:
                _publish_locked(
                    parent,
                    identity,
                    files,
                    expected,
                    {**handles, _TRUTH_LOCK: truth_lock},
                    inputs,
                    source_mtimes,
                    verify_current,
                    verify_final,
                    truth_lock,
                )
        finally:
            fcntl.flock(parent, fcntl.LOCK_UN)


def _publish_locked(
    parent,
    identity,
    files,
    expected,
    handles,
    inputs,
    source_mtimes,
    verify_current,
    verify_final,
    truth_lock,
):
    fingerprints = {
        name: _published_fingerprint(os.fstat(handle))
        for name, (handle, _) in (inputs or {}).items()
    }
    _verify_inputs(parent, inputs or {}, source_mtimes, fingerprints=fingerprints)
    retained = _retained_size(parent)
    if retained + sum(map(len, files.values())) > _LIMIT:
        raise ValueError("Desktop retention limit requires manual cleanup.")
    for name, handle in handles.items():
        _verify_handle(parent, name, handle)
    # Keep the same read-only validation on each platform. Publication
    # still requires exclusive rename support before the first write.
    _require_publication_platform()
    token = secrets.token_hex(16)
    pending = _PENDING + token
    os.mkdir(pending, mode=0o700, dir_fd=parent)
    os.fsync(parent)
    transaction = os.open(
        pending, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
    )
    try:
        require_private_access(transaction, directory=True)
        staged_handles = {}
        published = {}
        with _journal(transaction) as journal, ExitStack() as resources:
            _record(
                journal,
                {
                    "state": "pending",
                    "identity": identity,
                    "expected": expected,
                },
            )
            os.fsync(transaction)
            staged = {}
            for index, (leaf, content) in enumerate(files.items()):
                stage = f"file-{index}"
                staged_handles[leaf] = _staged_file(
                    resources, transaction, stage, content
                )
                staged[leaf] = stage
            os.fsync(transaction)
            _verify_inputs(
                parent, inputs or {}, source_mtimes, fingerprints=fingerprints
            )
            _check_truth_lock(parent, truth_lock)
            if verify_current is None:
                raise ValueError(
                    "Current producer and receipt verification is required."
                )
            verify_current()
            _verify_inputs(
                parent, inputs or {}, source_mtimes, fingerprints=fingerprints
            )
            _check_truth_lock(parent, truth_lock)
            for leaf, stage in staged.items():
                _verify_handle(parent, leaf, None)
                _record(
                    journal,
                    {"state": "publishing", "name": leaf, "stage": stage},
                )
                # Other report writers need not hold the truth lock. Include
                # this transaction's previous outputs in every inventory scan.
                _verify_inputs(
                    parent, inputs or {}, source_mtimes, published, fingerprints
                )
                _check_truth_lock(parent, truth_lock)
                fd = staged_handles[leaf]
                if (
                    _published_fingerprint(
                        os.stat(stage, dir_fd=transaction, follow_symlinks=False)
                    )
                    != _published_fingerprint(os.fstat(fd))
                    or _digest(fd) != hashlib.sha256(files[leaf]).hexdigest()
                ):
                    raise ValueError("Staged desktop output changed during refresh.")
                verify_final()
                # The callback can take time. Revalidate every mutable input
                # and the staged file after it returns, before the rename.
                _verify_inputs(
                    parent, inputs or {}, source_mtimes, published, fingerprints
                )
                _check_truth_lock(parent, truth_lock)
                _verify_handle(parent, leaf, None)
                if (
                    _published_fingerprint(
                        os.stat(stage, dir_fd=transaction, follow_symlinks=False)
                    )
                    != _published_fingerprint(os.fstat(fd))
                    or _digest(fd) != hashlib.sha256(files[leaf]).hexdigest()
                ):
                    raise ValueError("Staged desktop output changed during refresh.")
                _rename(transaction, stage, parent, leaf, 4)  # RENAME_EXCL
                published[leaf] = (
                    fd,
                    hashlib.sha256(files[leaf]).hexdigest(),
                    _published_fingerprint(os.fstat(fd)),
                )
                os.fsync(parent)
                os.fsync(transaction)
            _verify_inputs(parent, inputs or {}, source_mtimes, published, fingerprints)
            _check_truth_lock(parent, truth_lock)
            _record(journal, {"state": "complete"})
        _rename(parent, pending, parent, _RETAINED + token, 4)
        os.fsync(parent)
    finally:
        os.close(transaction)
