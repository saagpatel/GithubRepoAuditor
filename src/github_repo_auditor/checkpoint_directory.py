"""Pinned private directories and cooperative locks for audit checkpoints.

The output path must be canonical and on a verified local writable filesystem.
All operations use pinned descriptors. Observed path, permission, ACL, or mount
changes fail closed. A same-user process can still change files or rename paths
between checks. The isolated worker owns all descriptors and releases abandoned
contexts on session exit. The analysis parent never inherits the locks.
"""

from __future__ import annotations

import os
import re
import stat
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from sys import exc_info, modules, platform as _host_platform

from github_repo_auditor import checkpoint_session as session
from github_repo_auditor import linux_publication_mount
from github_repo_auditor.checkpoint_session import _require_checkpoint_worker
from github_repo_auditor.replacement_metadata import require_ownership_mount
from github_repo_auditor.report_exports import _trusted_directory

_RUN_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}", re.ASCII)


def validate_run_id(run_id: str) -> None:
    """Validate an identifier before accessing the filesystem."""
    if type(run_id) is not str or not _RUN_ID.fullmatch(run_id):
        raise ValueError(
            "Expected a lowercase ASCII run ID of 1–64 letters, digits or hyphens, starting with a letter or digit."
        )


def _task():
    # The synchronous service has no event loop. Importing asyncio just to
    # check can preload a prohibited interpreter adapter on Python 3.14.
    # If a caller already uses asyncio, retain the task ownership check.
    asyncio = modules.get("asyncio")
    if asyncio is None:
        return None
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def _owner():
    observed = False
    try:
        owner = os.getpid(), threading.current_thread(), _task()
        observed = True
        return owner
    finally:
        if not observed:
            session._fail_if_checkpoint_grants_uncertain()


def _same_owner(left, right) -> bool:
    return (
        left is not None
        and right is not None
        and left[0] == right[0]
        and left[1] is right[1]
        and left[2] is right[2]
    )


@dataclass
class _Resource:
    state: str
    fd: int = -1
    context: AbstractContextManager[int] | None = None


@contextmanager
def _owned_descriptor(*args, **kwargs) -> Iterator[int]:
    """Own the OS descriptor through the entire borrowed lifetime."""
    owner_pid = os.getpid()
    fd = -1
    try:
        fd = os.open(*args, **kwargs)
        yield fd
    finally:
        # A forked process must leave the parent's descriptor and lock alone.
        if fd >= 0 and os.getpid() == owner_pid:
            if session._require_safe_checkpoint_cleanup():
                os.close(fd)


class _DeferredCleanupErrors:
    """Attempt every release, then propagate the first failure."""

    def __init__(self):
        self.error = None
        self.traceback = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if exc_value is not None and self.error is None:
            self.error, self.traceback = exc_value, traceback
        return exc_value is not None

    def raise_first(self) -> None:
        if self.error is not None:
            raise self.error.with_traceback(self.traceback)


class _DirectoryResources:
    """Own every acquired handle and lock until its release is confirmed."""

    def __init__(self):
        self.pid = os.getpid()
        self.handles: list[_Resource] = []
        self.finished = False

    def _require_certain(self) -> None:
        if self.finished or any(
            entry.state not in {"open", "locked"} for entry in self.handles
        ):
            raise OSError("Checkpoint resource disposal is unconfirmed.")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.dispose()
        return False

    def pin(self, *args, **kwargs) -> int:
        """Transfer a descriptor to the owner until close or disposal."""
        # Register before entering the syscall. An interrupted acquisition
        # remains in the ledger even if the descriptor never reached Python.
        self._require_certain()
        entry = _Resource("opening")
        self.handles.append(entry)
        entry.context = _owned_descriptor(*args, **kwargs)
        fd = entry.context.__enter__()
        entry.fd = fd
        entry.state = "open"
        return fd

    @contextmanager
    def temporary(self, *args, **kwargs) -> Iterator[int]:
        """Close a short-lived descriptor as soon as its scope ends."""
        fd = self.pin(*args, **kwargs)
        try:
            yield fd
        finally:
            self.close(fd)

    def close(self, fd: int) -> None:
        if not session._require_safe_checkpoint_cleanup():
            return
        if os.getpid() != self.pid:
            return
        entry = next(
            item
            for item in reversed(self.handles)
            if item.state == "open" and item.fd == fd
        )
        entry.state = "closing"
        if entry.context is None:
            raise OSError("Checkpoint descriptor ownership is unconfirmed.")
        entry.context.__exit__(None, None, None)
        entry.state = "closed"
        self.handles.remove(entry)

    def lock(self, fd: int) -> bool:
        import fcntl

        self._require_certain()
        entry = _Resource("locking", fd)
        self.handles.append(entry)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            entry.state = "closed"
            self.handles.remove(entry)
            return False
        entry.state = "locked"
        return True

    def unlock(self, fd: int) -> None:
        import fcntl

        if not session._require_safe_checkpoint_cleanup():
            return
        if os.getpid() != self.pid:
            return
        entry = next(
            item
            for item in reversed(self.handles)
            if item.state == "locked" and item.fd == fd
        )
        entry.state = "unlocking"
        fcntl.flock(fd, fcntl.LOCK_UN)
        entry.state = "closed"
        self.handles.remove(entry)

    def dispose(self) -> None:
        if not session._require_safe_checkpoint_cleanup():
            return
        if os.getpid() != self.pid:
            return
        errors = _DeferredCleanupErrors()
        for entry in reversed(self.handles.copy()):
            with errors:
                if entry.state == "locked":
                    self.unlock(entry.fd)
                elif entry.state == "open":
                    self.close(entry.fd)
        errors.raise_first()
        if self.handles:
            # Preserve an acquisition or verification exception. The
            # unfinished ledger still prevents the worker from returning.
            if exc_info()[0] is None:
                raise OSError("Checkpoint resource disposal is unconfirmed.")
            return
        self.finished = True


def _verify_named_directory(
    name: str, parent: int | None, fd: int, resources: _DirectoryResources
) -> None:
    named = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISDIR(named.st_mode) or not os.path.samestat(named, os.fstat(fd)):
        raise OSError("Checkpoint directory binding changed.")
    if sys.platform == "linux":
        # A bind mount can expose the same inode through a different mount.
        # Inspect the currently named object as well as the pinned descriptor.
        with resources.temporary(
            name,
            getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=parent,
        ) as named_fd:
            if not os.path.samestat(os.fstat(named_fd), os.fstat(fd)):
                raise OSError("Checkpoint directory binding changed.")
            _same_mount(named_fd, fd)


def _verify_ancestors(
    chain: list[tuple[str, int]], resources: _DirectoryResources
) -> None:
    for index, (name, fd) in enumerate(chain):
        parent = chain[index - 1][1] if index else None
        _verify_named_directory(name, parent, fd, resources)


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


def _require_owner_mode(info: os.stat_result) -> None:
    owner_access = stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & owner_access != owner_access
    ):
        raise OSError(
            "Checkpoint directory is not readable, writable and searchable by its owner."
        )


def _effective_access(path: str, mode: int, *, dir_fd: int) -> bool:
    options = {"dir_fd": dir_fd}
    if os.access in os.supports_effective_ids:
        options["effective_ids"] = True
    elif os.getuid() != os.geteuid() or os.getgid() != os.getegid():
        raise OSError("Cannot verify effective checkpoint directory access.")
    return os.access(path, mode, **options)


def _require_run_permissions(
    fd: int, *, mount_check: Callable[..., None] | None = None
) -> None:
    if sys.platform == "darwin":
        require_ownership_mount(fd, writable=True)
    else:
        (mount_check or linux_publication_mount.require_linux_mount)(fd, writable=True)
    _require_owner_mode(os.fstat(fd))
    if not _effective_access(".", os.R_OK | os.W_OK | os.X_OK, dir_fd=fd):
        raise OSError("Checkpoint directory is not readable, writable and searchable.")


def _require_no_linux_acls(fd: int) -> None:
    if sys.platform == "linux":
        attributes = os.listxattr(fd)
        if {"system.posix_acl_access", "system.posix_acl_default"}.intersection(
            attributes
        ):
            raise OSError("Checkpoint directory has an extended access or default ACL.")


class _CheckpointDirectory:
    """An exclusively locked directory, usable only within its owning context.

    Borrow the fd only inside borrow_fd() and never close or retain it.
    Unsupported permission layouts
    are rejected without modifying existing files.
    """

    def __init__(self, output_dir: Path, run_id: str, *, resume: bool):
        validate_run_id(run_id)
        if type(resume) is not bool:
            raise ValueError("Expected a boolean resume flag.")
        self._output_dir, self._run_id, self._resume = output_dir, run_id, resume
        self._disposed = False
        self._state = "new"
        self._resources = _DirectoryResources()
        self._disposal_uncertain = False
        self._creation_mask_uncertain = False
        self._verification_uncertain = False
        self._verification_reentered = False
        self._verifying = False
        self._borrow_claims: set[object] = set()
        self._operation_depth = 0
        self._creation_pid = os.getpid()
        self._claim_lock = threading.Lock()
        self._owner = None
        self._context = None
        self._descriptor = None
        self._locked = False
        self._ancestors = None
        self._path = None

    @property
    def path(self) -> Path:
        return (
            self._path
            if self._path is not None
            else self._output_dir.absolute() / ("checkpoint-" + self._run_id)
        )

    @property
    def run_id(self) -> str:
        return self._run_id

    @contextmanager
    def _operation(self) -> Iterator[None]:
        # Pin the context across verification and the caller's operation.
        self._operation_depth += 1
        try:
            yield
        finally:
            self._operation_depth -= 1

    @contextmanager
    def borrow_fd(self) -> Iterator[int]:
        """Borrow the descriptor for the duration of a synchronous operation."""
        # Closed and foreign contexts cannot create a pending grant.
        if self._state != "active" or not self._locked or self._owner is None:
            raise OSError(
                "Checkpoint directory is closed or belongs to another writer."
            )
        _require_checkpoint_worker()
        if session._active and session._directories.get(id(self)) is not self:
            raise OSError("Checkpoint directory is not registered.")
        owner_observed = False
        try:
            owner = os.getpid(), threading.current_thread(), _task()
            owner_observed = True
        finally:
            if not owner_observed:
                session._fail_if_checkpoint_grants_uncertain()
        if not _same_owner(self._owner, owner):
            raise OSError("Checkpoint directory belongs to another writer.")
        claim = object()
        try:
            # Identity-only tickets are registered before validation and
            # retained through handoff and the entire borrowed lifetime.
            session._borrow_claims.add(claim)
            self._borrow_claims.add(claim)
            with self._operation():
                self.verify()
                if (
                    self._descriptor is None
                    or self._verification_uncertain
                    or self._disposal_uncertain
                ):
                    raise OSError(
                        "Checkpoint directory is closed or belongs to another writer."
                    )
                yield self._descriptor
        finally:
            self._borrow_claims.discard(claim)
            session._borrow_claims.discard(claim)

    def _fail_if_borrow_uncertain(self) -> None:
        # A raw descriptor cannot be revoked from a caller. The isolated
        # worker must stop if verification becomes uncertain while a grant
        # is pending or live, even if service code would catch the error.
        session._fail_if_checkpoint_grants_uncertain()

    def verify(self) -> None:
        with self._operation():
            if self._verifying:
                self._verification_reentered = self._verification_uncertain = True
                self._fail_if_borrow_uncertain()
                raise OSError("Checkpoint verification is already active.")
            self._verifying = True
            try:
                _require_checkpoint_worker()
                if (
                    self._state != "active"
                    or self._disposal_uncertain
                    or self._verification_uncertain
                    or not self._locked
                    or (
                        session._active
                        and session._directories.get(id(self)) is not self
                    )
                ):
                    raise OSError(
                        "Checkpoint directory is closed or belongs to another writer."
                    )
                if not _same_owner(self._owner, _owner()):
                    raise OSError("Checkpoint directory belongs to another writer.")
                if self._verification_uncertain:
                    raise OSError("Checkpoint verification was interrupted.")
                self._verify_candidate()
                if self._verification_uncertain:
                    raise OSError("Checkpoint verification was interrupted.")
            finally:
                self._verifying = False

    def _verify_candidate(self) -> None:
        # Once admitted, any failed verification remains fatal, even when
        # the caller catches it. Entry can reject a permission check cleanly
        # only after confirming the unwind of all acquired resources.
        with self._checking_bindings():
            self._check_candidate()

    @contextmanager
    def _checking_bindings(self) -> Iterator[None]:
        # Named checks can acquire temporary Linux descriptors even before
        # admission. Keep interruptions sticky, including nested checks.
        previous = self._verification_uncertain
        self._verification_uncertain = True
        confirmed = False
        try:
            yield
            confirmed = True
        finally:
            if confirmed:
                self._verification_uncertain = previous or self._verification_reentered
            else:
                self._fail_if_borrow_uncertain()

    def _verify_entry_ancestors(self, ancestors: list[tuple[str, int]]) -> None:
        with self._checking_bindings():
            _verify_ancestors(ancestors, self._resources)

    def _read_mount_proc(self, path: Path) -> bytes:
        # Acquisition and disposal belong to this directory even when the
        # mount validator raises or the service catches its exception.
        # Reject ordinary unavailable proc files before entering the uncertain
        # acquisition window. A subsequent open failure remains unconfirmed.
        path.stat()
        options = {}
        if os.access in os.supports_effective_ids:
            options["effective_ids"] = True
        elif os.getuid() != os.geteuid() or os.getgid() != os.getegid():
            raise OSError("Cannot verify effective proc file access.")
        if not os.access(path, os.R_OK, **options):
            raise PermissionError("Cannot read checkpoint mount information.")
        with self._resources.temporary(
            path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        ) as fd:
            chunks = []
            while chunk := os.read(fd, 65536):
                chunks.append(chunk)
            return b"".join(chunks)

    def _require_linux_mount(self, fd: int, *, writable: bool = False) -> None:
        linux_publication_mount.require_linux_mount(
            fd, writable=writable, _read_proc=self._read_mount_proc
        )

    def _trusted_directory(self, fd: int, path: Path, *, parent: bool) -> None:
        _trusted_directory(
            fd, path, parent=parent, mount_check=self._require_linux_mount
        )

    def _legacy_creation_mask(self) -> int:
        # A restrictive temporary mask cannot broaden access. Record the
        # obligation before the syscall, including interruption before its
        # return value is assigned. Only confirmed restoration clears it.
        if self._creation_mask_uncertain:
            raise OSError("Checkpoint creation mask is unconfirmed.")
        self._creation_mask_uncertain = True
        mask = os.umask(0o777)
        try:
            return mask
        finally:
            os.umask(mask)
            self._creation_mask_uncertain = False

    def _require_creation_permissions(self) -> None:
        if _host_platform == "linux":
            status = self._read_mount_proc(Path("/proc/self/status"))
            values = re.findall(rb"^Umask:[ \t]*([0-7]{4})$", status, re.MULTILINE)
            if len(values) != 1:
                raise OSError("Cannot verify checkpoint creation mask.")
            mask = int(values[0], 8)
        else:
            import ctypes

            query = getattr(ctypes.CDLL(None), "getumask", None)
            if query is None:
                # Older macOS releases have no read-only mask query.
                mask = self._legacy_creation_mask()
            else:
                query.argtypes = ()
                query.restype = ctypes.c_ushort
                mask = query()
        if mask & 0o700:
            raise PermissionError("Checkpoint creation mask removes owner access.")

    def _check_candidate(self) -> None:
        # Session revocation may run after the entering task has returned.
        # Caller operations check ownership in verify() before reaching here.
        if self._descriptor is None:
            raise OSError(
                "Checkpoint directory is closed or belongs to another writer."
            )
        parent = self._ancestors[-1][1]
        self._verify_entry_ancestors(self._ancestors)
        self._trusted_directory(parent, self._path.parent, parent=True)
        _require_no_linux_acls(parent)
        self._trusted_directory(self._descriptor, self._path, parent=False)
        with self._checking_bindings():
            _verify_named_directory(
                self._path.name, parent, self._descriptor, self._resources
            )
        _require_run_permissions(
            self._descriptor, mount_check=self._require_linux_mount
        )
        _require_no_linux_acls(self._descriptor)
        _same_mount(parent, self._descriptor)
        self._verify_entry_ancestors(self._ancestors)

    def _acquire(self, output: Path, ancestors: list[tuple[str, int]]) -> bool:
        parent = ancestors[-1][1]
        self._trusted_directory(parent, output, parent=True)
        _require_no_linux_acls(parent)
        self._verify_entry_ancestors(ancestors)
        if not self._resources.lock(parent):
            return False
        self._verify_entry_ancestors(ancestors)
        self._trusted_directory(parent, output, parent=True)
        _require_no_linux_acls(parent)
        name = "checkpoint-" + self._run_id
        if not self._resume:
            self._require_creation_permissions()
            os.mkdir(name, 0o700, dir_fd=parent)
            created = os.stat(name, dir_fd=parent, follow_symlinks=False)
            os.fsync(parent)
        else:
            created = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISDIR(created.st_mode):
                raise NotADirectoryError("Checkpoint target is not a directory.")
            _require_owner_mode(created)
            if not _effective_access(name, os.R_OK | os.W_OK | os.X_OK, dir_fd=parent):
                raise PermissionError("Checkpoint directory is inaccessible.")
        self._verify_entry_ancestors(ancestors)
        directory = self._resources.pin(
            name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
        )
        if not os.path.samestat(created, os.fstat(directory)):
            raise OSError("New checkpoint directory changed.")
        self._path = output / name
        self._ancestors, self._descriptor = ancestors, directory
        self._check_candidate()
        if not self._resources.lock(directory):
            return False
        self._check_candidate()
        self._resources.unlock(parent)
        return True

    @contextmanager
    def _open(self):
        with self._resources:
            _require_checkpoint_worker()
            if sys.platform not in {"darwin", "linux"}:
                raise OSError(
                    "Checkpoints require macOS or verified local Linux storage."
                )
            output = self._output_dir.absolute()
            if ".." in output.parts or output.resolve(strict=True) != output:
                raise ValueError(
                    "Checkpoint output directory must be canonical and unlinked."
                )
            if not stat.S_ISDIR(output.stat().st_mode):
                raise NotADirectoryError("Checkpoint output is not a directory.")
            # Preflight avoids opening inaccessible paths. The pinned handles
            # establish authority and remain owned until disposal is confirmed.
            options = {}
            if os.access in os.supports_effective_ids:
                options["effective_ids"] = True
            elif os.getuid() != os.geteuid() or os.getgid() != os.getegid():
                raise OSError("Cannot verify effective checkpoint directory access.")
            for component in (*reversed(output.parents), output):
                access = os.X_OK | (os.R_OK if component == output else 0)
                if not os.access(component, access, **options):
                    raise PermissionError(
                        "Checkpoint output directory is inaccessible."
                    )
            ancestors = []
            for index, name in enumerate(output.parts):
                parent = ancestors[-1][1] if ancestors else None
                access = os.O_RDONLY
                if index < len(output.parts) - 1:
                    access = getattr(os, "O_SEARCH", getattr(os, "O_PATH", os.O_RDONLY))
                fd = self._resources.pin(
                    name, access | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
                )
                ancestors.append((name, fd))
            _verify_ancestors(ancestors, self._resources)
            if not self._acquire(output, ancestors):
                raise BlockingIOError("Checkpoint directory is busy.")
            self._locked = True
            try:
                _require_checkpoint_worker()
                self._verify_candidate()
                try:
                    yield self
                finally:
                    if os.getpid() == self._resources.pid:
                        self._verify_candidate()
            finally:
                self._locked = False
                if os.getpid() == self._resources.pid:
                    _verify_ancestors(ancestors, self._resources)

    def __enter__(self):
        _require_checkpoint_worker()
        if os.getpid() != self._creation_pid:
            raise OSError("Checkpoint directory belongs to another writer.")
        if not self._claim_lock.acquire(blocking=False):
            raise OSError("Checkpoint directory context cannot be reused.")
        try:
            if self._state != "new":
                raise OSError("Checkpoint directory context cannot be reused.")
            self._state = "entering"
            self._owner = _owner()
            context = self._open()
            self._context = context
        finally:
            self._claim_lock.release()
        # An interrupt can arrive after the generator yields but before the
        # handoff. Keep the context bound and reject reentrant exit throughout.
        self._disposal_uncertain = True
        _bind_checkpoint_directory(self)
        try:
            result = context.__enter__()
        finally:
            if (
                self._resources.finished
                and not self._verification_uncertain
                and not self._creation_mask_uncertain
            ):
                self._context = None
                self._descriptor = None
                self._disposal_uncertain = False
                self._state = "closed"
                _forget_checkpoint_directory(self)
        self._disposal_uncertain = False
        self._state = "active"
        return result

    def _revoke(self, *, fatal: bool = False):
        # Session cleanup may run outside the task that entered the context.
        # Close the actual context, never a saved descriptor number.
        if not session._require_safe_checkpoint_cleanup():
            return
        if os.getpid() != self._creation_pid:
            return
        if self._state == "entering" and self._resources.finished:
            self._context = None
            self._descriptor = None
            self._disposal_uncertain = False
            self._state = "closed"
        if (
            self._disposal_uncertain
            or self._creation_mask_uncertain
            or self._state in ("entering", "closing")
        ):
            raise OSError("Checkpoint context disposal was interrupted.")
        if self._state == "active":
            self._state = "closing"
            if not fatal and (self._operation_depth or self._borrow_claims):
                self._state = "active"
                raise OSError("Checkpoint directory operation is still active.")
            self._close(None, None, None)
            self._state = "closed"
            self._disposed = True
        if self._verification_uncertain or not self._resources.finished:
            raise OSError("Checkpoint verification disposal was interrupted.")

    def __exit__(self, exc_type, exc_value, traceback):
        if self._disposed:
            return False
        owner = _owner()
        if self._owner is not None and owner[0] != self._owner[0]:
            # The child must leave the parent's shared flock and fd untouched.
            return False
        if (
            self._state != "active"
            or self._disposal_uncertain
            or not _same_owner(self._owner, owner)
            or self._context is None
        ):
            raise OSError("Checkpoint directory belongs to another writer.")
        self._state = "closing"
        if self._operation_depth or self._borrow_claims:
            self._state = "active"
            raise OSError("Checkpoint directory operation is still active.")
        result = self._close(exc_type, exc_value, traceback)
        self._state = "closed"
        if (
            not self._disposal_uncertain
            and not self._verification_uncertain
            and self._resources.finished
        ):
            _forget_checkpoint_directory(self)
        return result

    def _close(self, exc_type, exc_value, traceback):
        if not session._require_safe_checkpoint_cleanup():
            return False
        if os.getpid() != self._creation_pid:
            return False
        self._disposal_uncertain = True
        try:
            result = self._context.__exit__(exc_type, exc_value, traceback)
            self._disposal_uncertain = False
            return result
        finally:
            self._descriptor = None
            self._context = None


# Hold concrete directory contexts until their disposal is proven. No caller
# supplied callbacks participate in worker teardown.


def _bind_checkpoint_directory(directory: object) -> None:
    if type(directory) is not _CheckpointDirectory:
        raise OSError("Invalid checkpoint directory.")
    _require_checkpoint_worker()
    if id(directory) in session._directories:
        raise OSError("Checkpoint directory is already bound.")
    session._directories[id(directory)] = directory


def _forget_checkpoint_directory(directory: object) -> None:
    if type(directory) is not _CheckpointDirectory:
        raise OSError("Invalid checkpoint directory.")
    _require_checkpoint_worker()
    if (
        not _same_owner(directory._owner, _owner())
        or directory._state != "closed"
        or directory._context is not None
        or directory._descriptor is not None
        or directory._locked
        or directory._disposal_uncertain
        or directory._creation_mask_uncertain
        or directory._borrow_claims
        or directory._verification_uncertain
        or not directory._resources.finished
    ):
        raise OSError("Checkpoint directory disposal is not confirmed.")
    if session._directories.pop(id(directory), None) is not directory:
        raise OSError("Checkpoint directory is not bound.")


def _dispose_checkpoint_directories() -> None:
    # Revocations must all be attempted even if one raises a control-flow
    # exception. Re-raise the first failure after draining the live registry.
    if not session._require_safe_checkpoint_cleanup():
        return
    errors = _DeferredCleanupErrors()
    for directory in reversed(session._directories.values()):
        with errors:
            _CheckpointDirectory._revoke(directory)
    errors.raise_first()
    session._directories.clear()


def _fatal_checkpoint_shutdown() -> None:
    # Revoke service authority before touching live grants. Attempt normal
    # context closure and final binding checks where possible, then drain
    # independently confirmed resources. An in-flight or interrupted close
    # is never retried. Process exit releases anything still unconfirmed.
    try:
        if session._fatal_shutdown_started:
            os._exit(74)
        session._fatal_shutdown_started = True
        session._active = False
        # No Python-level cleanup is safe if another thread may be active.
        # The unconditional process exit below releases the remaining handles.
        if not session._require_safe_checkpoint_cleanup():
            return
        errors = _DeferredCleanupErrors()
        for directory in reversed(tuple(session._directories.values())):
            with errors:
                _CheckpointDirectory._revoke(directory, fatal=True)
            with errors:
                directory._resources.dispose()
    finally:
        os._exit(74)


def _open_checkpoint_directory(
    output_dir: Path, run_id: str, *, resume: bool
) -> _CheckpointDirectory:
    """Open a private directory within the isolated checkpoint worker only."""
    return _CheckpointDirectory(output_dir, run_id, resume=resume)
