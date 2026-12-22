"""Private, append-only checkpoints for one cooperating audit writer.

A run consists of an immutable metadata record, ordered audit records, and an
optional terminal record. Failed or uncertain writes are preserved for manual
inspection. This is local consistency evidence, not authentication against a
process running as the same user. No legacy progress files are modified.
The output directory must be canonical, owned by the current user, and on a
verified local writable filesystem. Ancestors must be searchable, and readable
on platforms without search-only directory descriptors.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import stat
import sys
import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from github_repo_auditor import linux_publication_mount
from github_repo_auditor.replacement_metadata import (
    require_ownership_mount,
    require_private_access,
)
from github_repo_auditor.report_exports import _trusted_directory

MAX_CHECKPOINT_BYTES = 64 * 1024 * 1024
_RUN_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}", re.ASCII)
_RECORD = re.compile(r"[0-9]{8}\.json", re.ASCII)
_ZERO = "0" * 64


def validate_run_id(run_id: str) -> None:
    """Reject unsafe IDs before any filesystem or provider activity."""
    if type(run_id) is not str or not _RUN_ID.fullmatch(run_id):
        raise ValueError(
            "Expected a lowercase ASCII run ID of 1–64 letters, digits or hyphens, starting with a letter or digit."
        )


def _task():
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def _version(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _verify_ancestors(chain: list[tuple[str, int]]) -> None:
    for index, (name, fd) in enumerate(chain):
        parent = chain[index - 1][1] if index else None
        named = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISDIR(named.st_mode) or not os.path.samestat(named, os.fstat(fd)):
            raise OSError("Checkpoint output ancestor changed.")


@contextmanager
def _pin_component(
    chain: list[tuple[str, int]], name: str, access: int
) -> Iterator[None]:
    """Own a directory descriptor for exactly the lifetime of its chain entry."""
    owner_pid = os.getpid()
    parent = chain[-1][1] if chain else None
    fd = os.open(name, access | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        chain.append((name, fd))
        try:
            yield
        finally:
            chain.pop()
    finally:
        if os.getpid() == owner_pid:
            os.close(fd)


@contextmanager
def _pin_output(output: Path) -> Iterator[list[tuple[str, int]]]:
    # Resolve every component relative to its already-pinned parent. A final
    # O_NOFOLLOW alone cannot protect intermediate path components.
    owner_pid = os.getpid()
    with ExitStack() as stack:
        chain: list[tuple[str, int]] = []
        for index, name in enumerate(output.parts):
            access = os.O_RDONLY
            if index < len(output.parts) - 1:
                access = getattr(os, "O_SEARCH", getattr(os, "O_PATH", os.O_RDONLY))
            stack.enter_context(_pin_component(chain, name, access))
        _verify_ancestors(chain)
        yield chain
        if os.getpid() == owner_pid:
            _verify_ancestors(chain)


def _same_mount(parent: int, child: int) -> None:
    if sys.platform == "linux":
        same = (
            linux_publication_mount._query_mount(parent).unique_id
            == linux_publication_mount._query_mount(child).unique_id
        )
    else:
        same = os.fstat(parent).st_dev == os.fstat(child).st_dev
    if not same:
        raise OSError("Checkpoint crosses a mount boundary.")


def _require_writable_directory(fd: int) -> None:
    if sys.platform == "darwin":
        require_ownership_mount(fd, writable=True)
    else:
        linux_publication_mount.require_linux_mount(fd, writable=True)
    info = os.fstat(fd)
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or not info.st_mode & stat.S_IWUSR
        or not info.st_mode & stat.S_IXUSR
    ):
        raise OSError(
            "Checkpoint directory is not writable and searchable by its owner."
        )
    options = {"dir_fd": fd}
    if os.access in os.supports_effective_ids:
        options["effective_ids"] = True
    elif os.getuid() != os.geteuid() or os.getgid() != os.getegid():
        raise OSError("Cannot verify effective checkpoint directory access.")
    if not os.access(".", os.W_OK | os.X_OK, **options):
        raise OSError("Checkpoint directory is not writable and searchable.")


def _private_file(fd: int, *, creating: bool = False) -> os.stat_result:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or info.st_mode & 0o077
        or (not creating and not info.st_mode & stat.S_IRUSR)
    ):
        raise OSError("Checkpoint record has unsafe ownership or permissions.")
    if sys.platform == "darwin":
        require_private_access(fd, directory=False)
    else:
        linux_publication_mount.require_linux_mount(fd, writable=True)
        if "system.posix_acl_access" in os.listxattr(fd):
            raise OSError("Checkpoint record has an extended access ACL.")
    return info


def _json_value(value: object) -> None:
    if value is None or type(value) in (bool, int):
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("Checkpoint numbers must be finite.")
    elif type(value) is str:
        value.encode("utf-8", "strict")
    elif type(value) is list:
        for item in value:
            _json_value(item)
    elif type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError("Checkpoint object keys must be strings.")
            _json_value(key)
            _json_value(item)
    else:
        raise ValueError("Checkpoint data must contain only JSON values.")


def _encode(value: dict) -> bytes:
    _json_value(value)
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8", "strict")


def _decode(payload: bytes) -> dict:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate checkpoint JSON key.")
            result[key] = value
        return result

    value = json.loads(payload.decode("utf-8", "strict"), object_pairs_hook=pairs)
    if type(value) is not dict or _encode(value) != payload:
        raise ValueError("Invalid or noncanonical checkpoint record.")
    return value


def _identity(audit: dict) -> tuple[str, str | None]:
    metadata = audit.get("metadata")
    if type(metadata) is not dict:
        raise ValueError("Checkpoint audit requires repository metadata.")
    name, full = metadata.get("name"), metadata.get("full_name")
    if type(name) is not str or not name.strip():
        raise ValueError("Checkpoint audit requires a repository name.")
    if full is not None and (type(full) is not str or not full.strip()):
        raise ValueError("Invalid checkpoint repository identity.")
    return name.casefold(), full.casefold() if full is not None else None


def _unique_identity(
    identity: tuple[str, str | None], previous: list[tuple[str, str | None]]
) -> None:
    name, full = identity
    if any(
        (full is not None and full == old_full)
        or (name == old_name and (full is None or old_full is None))
        for old_name, old_full in previous
    ):
        raise ValueError("Duplicate or ambiguous checkpoint repository identity.")


class CheckpointStore:
    """Use only inside open_checkpoint, on the owning thread and task."""

    def __init__(
        self,
        output: Path,
        parent: int,
        path: Path,
        directory: int,
        run_id: str,
        resume: bool,
        ancestors: list[tuple[str, int]],
    ):
        self._output, self._parent = output, parent
        self._path, self._directory = path, directory
        self._run_id, self._resume = run_id, resume
        self._ancestors = ancestors
        self._owner = (os.getpid(), threading.current_thread(), _task())
        self._active, self._failed = True, False
        self._started, self._loaded, self._completed = False, False, False
        self._records: list[tuple[os.stat_result, bytes]] = []
        self._identities: list[tuple[str, str | None]] = []
        self._size = 0

    def _verify_dirs(self) -> None:
        if not self._active or self._owner != (
            os.getpid(),
            threading.current_thread(),
            _task(),
        ):
            raise OSError("Checkpoint store is closed or belongs to another writer.")
        _verify_ancestors(self._ancestors)
        _trusted_directory(self._parent, self._output, parent=True)
        _trusted_directory(self._directory, self._path, parent=False)
        _require_writable_directory(self._directory)
        _same_mount(self._parent, self._directory)
        _verify_ancestors(self._ancestors)
        if sys.platform == "linux" and "system.posix_acl_access" in os.listxattr(
            self._directory
        ):
            raise OSError("Checkpoint directory has an extended access ACL.")

    def _record_info(self, name: str) -> os.stat_result:
        info = os.stat(name, dir_fd=self._directory, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("Checkpoint record is linked or nonregular.")
        return info

    def _record_names(self) -> set[str]:
        # Each valid record contains two 64-character hashes alone. Bound
        # directory enumeration even if unrelated entries were inserted.
        limit = MAX_CHECKPOINT_BYTES // 128
        names = set()
        with os.scandir(self._directory) as entries:
            for entry in entries:
                if len(names) >= limit:
                    raise ValueError("Too many checkpoint records for the byte limit.")
                names.add(entry.name)
        return names

    def _verify(self) -> None:
        self._verify_dirs()
        expected = {f"{i:08d}.json" for i in range(len(self._records))}
        if self._record_names() != expected:
            raise OSError("Unexpected checkpoint records.")
        for i, (info, _) in enumerate(self._records):
            if _version(self._record_info(f"{i:08d}.json")) != _version(info):
                raise OSError("Checkpoint record changed.")

    def _read_record(
        self, name: str, remaining: int, *, sync: bool = False
    ) -> tuple[dict, os.stat_result, bytes]:
        before = self._record_info(name)
        if before.st_size > remaining:
            raise ValueError("Checkpoint exceeds the 64 MiB total limit.")
        fd = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self._directory
        )
        try:
            _same_mount(self._directory, fd)
            opened = _private_file(fd)
            if _version(opened) != _version(before):
                raise OSError("Checkpoint record changed before read.")
            chunks = bytearray()
            while len(chunks) <= remaining:
                chunk = os.read(fd, min(1024 * 1024, remaining + 1 - len(chunks)))
                if not chunk:
                    break
                chunks.extend(chunk)
            if len(chunks) > remaining or len(chunks) != opened.st_size:
                raise ValueError(
                    "Checkpoint record exceeds its bounds or is incomplete."
                )
            if _version(_private_file(fd)) != _version(opened) or _version(
                self._record_info(name)
            ) != _version(opened):
                raise OSError("Checkpoint record changed during read.")
            payload = bytes(chunks)
            record = _decode(payload)
            checksum = record.get("checksum")
            body = {key: value for key, value in record.items() if key != "checksum"}
            if checksum != hashlib.sha256(_encode(body)).hexdigest():
                raise ValueError("Invalid checkpoint record checksum.")
            if sync:
                # A prior process may have died after write but before fsync.
                # Sync the same descriptor whose contents were validated.
                os.fsync(fd)
                if _version(_private_file(fd)) != _version(opened) or _version(
                    self._record_info(name)
                ) != _version(opened):
                    raise OSError("Checkpoint record changed during recovery sync.")
            return record, opened, hashlib.sha256(payload).digest()
        finally:
            os.close(fd)

    def _envelope(self, kind: str, value: dict, seq: int, previous: str) -> bytes:
        record = {
            "version": 1,
            "run_id": self._run_id,
            "sequence": seq,
            "previous": previous,
            "kind": kind,
            "value": value,
        }
        record["checksum"] = hashlib.sha256(_encode(record)).hexdigest()
        return _encode(record)

    def _require_sealable(self, size: int, next_seq: int, previous: str) -> None:
        # One metadata record precedes the audit records. Use the exact same
        # terminal representation for both fresh and recovered partial runs.
        terminal = self._envelope(
            "complete", {"audits": next_seq - 1}, next_seq, previous
        )
        if size + len(terminal) > MAX_CHECKPOINT_BYTES:
            raise ValueError("Checkpoint exceeds the 64 MiB total limit.")

    def _append_record(self, kind: str, value: dict) -> None:
        if type(value) is not dict:
            raise ValueError("Checkpoint record value must be an object.")
        self._verify()
        seq = len(self._records)
        if seq > 99_999_999:
            raise ValueError("Too many checkpoint records.")
        prev = self._records[-1][1].hex() if self._records else _ZERO
        payload = self._envelope(kind, value, seq, prev)
        digest = hashlib.sha256(payload).digest()
        size = self._size + len(payload)
        if kind != "complete":
            self._require_sealable(size, seq + 1, digest.hex())
        elif size > MAX_CHECKPOINT_BYTES:
            raise ValueError("Checkpoint exceeds the 64 MiB total limit.")
        name = f"{seq:08d}.json"
        fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=self._directory,
        )
        try:
            _same_mount(self._directory, fd)
            # The process mask can remove even the owner's read permission.
            # Restore only the new, empty record through its exclusive handle.
            created = _private_file(fd, creating=True)
            if (
                created.st_size
                or stat.S_IMODE(created.st_mode) & ~0o600
                or not os.path.samestat(created, self._record_info(name))
            ):
                raise OSError("Unexpected new checkpoint record.")
            if stat.S_IMODE(created.st_mode) != 0o600:
                os.fchmod(fd, 0o600)
            info = _private_file(fd)
            if (
                info.st_size
                or stat.S_IMODE(info.st_mode) != 0o600
                or not os.path.samestat(info, self._record_info(name))
            ):
                raise OSError("Unexpected checkpoint record identity.")
            pending = memoryview(payload)
            while pending:
                written = os.write(fd, pending)
                if written <= 0:
                    raise OSError("Incomplete checkpoint write.")
                pending = pending[written:]
            os.fsync(fd)
            info = _private_file(fd)
            if info.st_size != len(payload) or not os.path.samestat(
                info, self._record_info(name)
            ):
                raise OSError("Checkpoint record changed during write.")
            os.fsync(self._directory)
            _, readback_info, readback_digest = self._read_record(name, len(payload))
            if _version(info) != _version(readback_info) or readback_digest != digest:
                raise OSError("Checkpoint record readback failed.")
            self._records.append((info, digest))
            self._size += len(payload)
        finally:
            os.close(fd)
        self._verify()

    def _guard(self) -> None:
        if not self._active:
            raise OSError("Checkpoint store is closed.")
        if self._failed or self._completed:
            raise OSError("Checkpoint is failed or complete.")
        self._verify()

    def load(self) -> tuple[list[dict], dict]:
        """Load a partial run once. Completed or malformed runs are rejected."""
        try:
            if self._failed or self._completed or not self._resume or self._loaded:
                raise ValueError("Load is available once for a resume only.")
            self._verify_dirs()
            names = self._record_names()
            if not names or any(not _RECORD.fullmatch(name) for name in names):
                raise ValueError("Missing or invalid checkpoint records.")
            # A fresh resume has not yet populated its in-memory record list.
            return self._load_records(names)
        except BaseException:
            self._failed = True
            raise

    def _load_records(self, names: set[str]) -> tuple[list[dict], dict]:
        if sorted(names) != [f"{i:08d}.json" for i in range(len(names))]:
            raise ValueError("Checkpoint record sequence has gaps.")
        records, audits, identities = [], [], []
        total, previous, metadata = 0, _ZERO, None
        for seq, name in enumerate(sorted(names)):
            record, info, digest = self._read_record(
                name, MAX_CHECKPOINT_BYTES - total, sync=True
            )
            total += info.st_size
            record.pop("checksum")
            if (
                set(record)
                != {"version", "run_id", "sequence", "previous", "kind", "value"}
                or type(record["version"]) is not int
                or record["version"] != 1
                or record["run_id"] != self._run_id
                or type(record["sequence"]) is not int
                or record["sequence"] != seq
                or record["previous"] != previous
                or type(record["value"]) is not dict
            ):
                raise ValueError("Invalid checkpoint record envelope.")
            if seq == 0 and record["kind"] == "metadata":
                metadata = record["value"]
            elif seq > 0 and record["kind"] == "audit":
                identity = _identity(record["value"])
                _unique_identity(identity, identities)
                identities.append(identity)
                audits.append(record["value"])
            else:
                raise ValueError(
                    "Checkpoint is complete or has an invalid record kind."
                )
            records.append((info, digest))
            previous = digest.hex()
        if metadata is None:
            raise ValueError("Checkpoint metadata is missing.")
        self._require_sealable(total, len(records), previous)
        self._records, self._size, self._identities = records, total, identities
        self._started, self._loaded = True, True
        self._verify()
        os.fsync(self._directory)
        self._verify()
        return audits, metadata

    def start(self, run_metadata: dict) -> None:
        try:
            self._guard()
            if self._resume or self._started:
                raise ValueError("Start is available once for a new checkpoint only.")
            if type(run_metadata) is not dict:
                raise ValueError("Checkpoint metadata must be an object.")
            metadata = _decode(_encode(run_metadata))
            self._append_record("metadata", metadata)
            self._started = True
        except BaseException:
            self._failed = True
            raise

    def append(self, audit: dict) -> None:
        try:
            self._guard()
            if not self._started:
                raise ValueError("Checkpoint must be started or loaded first.")
            if type(audit) is not dict:
                raise ValueError("Checkpoint audit must be an object.")
            # Derive identity from the same detached value that is published.
            audit = _decode(_encode(audit))
            identity = _identity(audit)
            _unique_identity(identity, self._identities)
            self._append_record("audit", audit)
            self._identities.append(identity)
        except BaseException:
            self._failed = True
            raise

    def complete(self) -> None:
        """Seal after successful output publication. Never remove records."""
        try:
            self._guard()
            if not self._started:
                raise ValueError("Checkpoint must be started or loaded first.")
            # Verify all content, not just file metadata, before sealing.
            total = 0
            for i, (original, digest) in enumerate(self._records):
                _, info, actual = self._read_record(
                    f"{i:08d}.json", MAX_CHECKPOINT_BYTES - total
                )
                if _version(info) != _version(original) or actual != digest:
                    raise OSError("Checkpoint record content changed.")
                total += info.st_size
            self._append_record("complete", {"audits": len(self._identities)})
            self._completed = True
        except BaseException:
            self._failed = True
            raise


@contextmanager
def open_checkpoint(
    output_dir: Path, run_id: str, *, resume: bool
) -> Iterator[CheckpointStore]:
    """Open a private run under an existing canonical, trusted output directory.

    New runs exclusively create their directory. The process umask must
    permit all owner directory permissions on first creation. A masked
    directory is preserved empty rather than repaired by path.
    Resume requires an existing
    partial run and an explicit load(). A nonblocking directory lock excludes
    cooperating writers. Failures preserve all files for manual inspection.
    Ancestor renames cannot be prohibited, but operations use pinned descriptors
    and reject observed changes to their path bindings.
    A forked child cannot use the store. If the writer crashes while a child
    still holds inherited descriptors, its lock can persist until that child exits.
    """
    if sys.platform not in {"darwin", "linux"}:
        raise OSError("Checkpoints require macOS or verified local Linux storage.")
    validate_run_id(run_id)
    if type(resume) is not bool:
        raise ValueError("Expected a boolean resume flag.")
    output = output_dir.absolute()
    if ".." in output.parts or output.resolve(strict=True) != output:
        raise ValueError("Checkpoint output directory must be canonical and unlinked.")
    with _pin_output(output) as ancestors:
        parent = ancestors[-1][1]
        _trusted_directory(parent, output, parent=True)
        _verify_ancestors(ancestors)
        name = "checkpoint-" + run_id
        created = None
        if not resume:
            os.mkdir(name, 0o700, dir_fd=parent)
            created = os.stat(name, dir_fd=parent, follow_symlinks=False)
            os.fsync(parent)
            if created.st_mode & 0o700 != 0o700:
                raise OSError(
                    "New checkpoint directory needs owner read, write and search access. "
                    "Check the umask and preserve the directory for inspection."
                )
        _verify_ancestors(ancestors)
        owner_pid = os.getpid()
        directory = os.open(
            name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
        )
        try:
            import fcntl

            _same_mount(parent, directory)
            _trusted_directory(directory, output / name, parent=False)
            if created is not None and not os.path.samestat(
                created, os.fstat(directory)
            ):
                raise OSError("New checkpoint directory changed.")
            locked = False
            try:
                fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                store = CheckpointStore(
                    output, parent, output / name, directory, run_id, resume, ancestors
                )
                try:
                    store._verify_dirs()
                    if not resume and store._record_names():
                        raise OSError("New checkpoint directory is not empty.")
                    yield store
                finally:
                    store._active = False
            finally:
                # flock is shared across fork. Only the acquiring process may
                # explicitly unlock; a child must leave the parent's lock alone.
                if locked and os.getpid() == owner_pid:
                    fcntl.flock(directory, fcntl.LOCK_UN)
        finally:
            if os.getpid() == owner_pid:
                os.close(directory)
