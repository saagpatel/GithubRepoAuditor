"""Bounded refresh uses the process's pinned working directory for output I/O."""

from __future__ import annotations

import os
import asyncio
import threading
from dataclasses import dataclass
import errno
import re
import stat
import hashlib
import json
import fcntl
import ctypes
import sys
import struct
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

from github_repo_auditor.local_identity import (
    _descriptor_identity,
    local_project_identity,
    valid_local_identity,
)
from github_repo_auditor.queue_directory import parse_output_identity

_REFRESH = ContextVar("refresh_output_directory", default=None)
_DETACHED_OUTPUT = ContextVar("refresh_detached_output", default=False)
_STAGED = ContextVar("refresh_staged_metadata", default=None)
_STAGE_EVIDENCE = ContextVar("refresh_stage_evidence", default=None)
_STAGE_DIRS = ContextVar("refresh_stage_directories", default=None)
_CREATED_STAGE_DIRS = ContextVar("refresh_created_stage_directories", default=None)
_VAULT = ContextVar("refresh_retention_vault", default=None)
_HOME_LOCK = ContextVar("refresh_unbound_home_lock", default=None)
_HISTORY = ContextVar("refresh_history_directory", default=None)
_RUN_DATE = ContextVar("refresh_run_date", default=None)
_REPORT_EFFECTS = ContextVar("refresh_report_effects", default=None)


@dataclass
class _ScopeLease:
    pid: int
    thread: threading.Thread
    task: object
    ancestor: _ScopeLease | None
    token: object = None
    active: bool = True


_LEASE: ContextVar[_ScopeLease | None] = ContextVar("refresh_scope_lease", default=None)


def _task():
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def _current_lease():
    lease = _LEASE.get()
    current = lease
    while current is not None:
        if (
            not current.active
            or current.pid != os.getpid()
            or current.thread is not threading.current_thread()
            or current.task is not _task()
        ):
            raise ValueError("Expired or foreign refresh scope.")
        current = current.ancestor
    if lease is not None:
        # Tokens belong to the exact Context that created them. A copied
        # Context can share the lease object but cannot reset this token.
        _LEASE.reset(lease.token)
        lease.token = _LEASE.set(lease)
    return lease


def _scope_get(variable):
    _current_lease()
    return variable.get()


class _OwnedScope:
    """Keep descriptor cleanup in the context that acquired the lease."""

    def __init__(self, manager):
        self.manager = manager
        self.lease = None
        self.state = "new"

    def __enter__(self):
        if self.state != "new":
            raise ValueError("Refresh scope is single-use.")
        ancestor = _current_lease()
        self.state = "entering"
        self.lease = _ScopeLease(
            os.getpid(), threading.current_thread(), _task(), ancestor
        )
        self.lease.token = _LEASE.set(self.lease)
        try:
            value = self.manager.__enter__()
        except BaseException:
            _LEASE.reset(self.lease.token)
            self.lease.active = False
            self.state = "closed"
            raise
        self.state = "entered"
        return value

    def __exit__(self, exc_type, exc, traceback):
        if self.state != "entered" or _current_lease() is not self.lease:
            raise ValueError("Expired or foreign refresh scope.")
        _LEASE.reset(self.lease.token)
        self.lease.active = False
        self.state = "closed"
        return self.manager.__exit__(exc_type, exc, traceback)


def _leased_scope(manager):
    def scoped(*args, **kwargs):
        return _OwnedScope(manager(*args, **kwargs))

    return scoped


class RefreshOutputUncertain(RuntimeError):
    """A replacement occurred but durability could not be confirmed."""


def _utc_today():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).date()


def refresh_run_date():
    return _scope_get(_RUN_DATE) or _utc_today()


@_leased_scope
@contextmanager
def pin_refresh_run_date():
    from datetime import date, timedelta

    today = _utc_today()
    supplied = os.environ.get("GHRA_REFRESH_RUN_DATE")
    if supplied is None:
        selected = today
    else:
        try:
            selected = date.fromisoformat(supplied)
        except ValueError as error:
            raise ValueError("Invalid bound refresh date.") from error
        if selected.isoformat() != supplied or selected not in {
            today,
            today - timedelta(days=1),
        }:
            raise ValueError(
                "Bound refresh date must be today or the previous UTC day."
            )
    token = _RUN_DATE.set(selected)
    try:
        yield selected
    finally:
        _RUN_DATE.reset(token)


@_leased_scope
@contextmanager
def guard_refresh_report_outputs(username: str | None = None):
    """Track the legacy report writer's potentially partial output sequence."""
    if _scope_get(_REFRESH) is None:
        yield
        return
    from github_repo_auditor.bound_github import BoundOriginViolation

    state = [False, None, {}, None, None, {}, None]
    token = _REPORT_EFFECTS.set(state)

    def verify_ghas():
        if username is None:
            return
        expected = Path(f"ghas-alerts-{username}-{refresh_run_date().isoformat()}.json")
        if (
            state[1] is None
            or state[1][0] != expected
            or not publication_exists(expected)
        ):
            raise ValueError("Bound report did not publish its expected GHAS output.")
        if (
            hashlib.sha256(
                publication_read(expected, max_bytes=state[1][2])
            ).hexdigest()
            != state[1][1]
        ):
            raise ValueError("Bound report GHAS output changed after publication.")

    try:
        try:
            capture_report_destinations()
            yield state
        except SystemExit as error:
            if error.code in (None, 0):
                verify_ghas()
                verify_bound_report_input()
            raise
        verify_ghas()
        verify_bound_report_input()
    except (Exception, SystemExit, BoundOriginViolation) as error:
        if isinstance(error, SystemExit) and error.code in (None, 0):
            raise
        if state[0] and not isinstance(error, RefreshOutputUncertain):
            raise RefreshOutputUncertain(
                "Report output may be partially published; reconcile before retrying."
            ) from error
        raise
    finally:
        _REPORT_EFFECTS.reset(token)


def _history_children(fd):
    result = {}
    for name in os.listdir(fd):
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Bound history refuses linked or nonregular children.")
        result[name] = [
            info.st_dev,
            info.st_ino,
            info.st_uid,
            info.st_gid,
            info.st_mode,
            info.st_nlink,
            info.st_ctime_ns,
        ]
    return result


def capture_report_destinations(*, history: bool = False) -> None:
    """Capture once, then verify the maintained report snapshots on reentry."""
    state = _scope_get(_REPORT_EFFECTS)
    if state is None:
        return
    directory = _scope_get(_HISTORY) if history else _scope_get(_REFRESH)
    if directory is None:
        return
    require_refresh_directory()
    require_refresh_workspace()
    if history:
        require_refresh_history()
        if (
            state[6] is None
            or _descriptor_identity(directory[0]) != state[3]
            or _history_children(directory[0]) != state[5]
        ):
            raise ValueError("Bound report history snapshot changed.")
        return

    observed = {}
    history_identity = None
    history_children = {}
    for name in os.listdir(directory[1]):
        info = os.stat(name, dir_fd=directory[1], follow_symlinks=False)
        if name == "history" and stat.S_ISDIR(info.st_mode):
            fd = os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory[1]
            )
            try:
                if not os.path.samestat(info, os.fstat(fd)):
                    raise ValueError("Bound report history directory changed.")
                history_identity = _descriptor_identity(fd)
                history_children = _history_children(fd)
            finally:
                os.close(fd)
        if stat.S_ISREG(info.st_mode):
            if info.st_nlink != 1:
                raise ValueError("Bound report refuses linked destinations.")
            observed[Path(name)] = _file_identity(info)
    workspace = _scope_get(_WORKSPACE)
    workspace_identity = workspace[2] if workspace is not None else None
    if workspace is not None:
        for name in ("project-registry.md", "PORTFOLIO-AUDIT-REPORT.md"):
            path = workspace[0] / name
            identity = publication_file_identity(path)
            if identity is not None:
                observed[_report_destination_key(path)] = identity

    if state[6] is not None:
        expected = {
            path: identity
            for path, identity in state[2].items()
            if identity is not None
            and (
                path.parent == Path(".")
                or (
                    workspace is not None
                    and path.is_absolute()
                    and path.parent == workspace[0]
                )
            )
        }
        if (
            state[6]["workspace"] != workspace_identity
            or observed != expected
            or history_identity != state[3]
            or history_children != state[5]
        ):
            raise ValueError("Bound report destination snapshot changed.")
        return

    state[6] = {"workspace": workspace_identity}
    state[3], state[5] = history_identity, history_children
    state[2].update(observed)
    for child, identity in history_children.items():
        state[2][Path("history") / child] = identity


def _report_destination_key(path: Path) -> Path:
    output = _scope_get(_REFRESH)
    if output is not None and path.is_absolute() and path.parent == output[0]:
        return Path(path.name)
    return path


def verify_report_destination(path: Path) -> None:
    state = _scope_get(_REPORT_EFFECTS)
    if state is not None and publication_file_identity(path) != state[2].get(
        _report_destination_key(path)
    ):
        raise ValueError("Bound report destination changed during analysis.")


def _record_verified_history_child(path: Path, identity) -> None:
    """Update only the verified child, leaving every other history snapshot intact."""
    state = _scope_get(_REPORT_EFFECTS)
    history = _scope_get(_HISTORY)
    if state is None or history is None:
        return
    name, parent = publication_location(path)
    if parent is None or not os.path.samestat(os.fstat(parent), os.fstat(history[0])):
        return
    if identity is None:
        state[5].pop(name, None)
    else:
        state[5][name] = identity
    state[2][Path("history") / name] = identity


def _record_verified_destination(path: Path, identity) -> None:
    state = _scope_get(_REPORT_EFFECTS)
    if state is not None:
        state[2][_report_destination_key(path)] = identity
        _record_verified_history_child(path, identity)


def record_refresh_destination(path: Path) -> None:
    """Record the new identity after a verified in-place publication."""
    if _scope_get(_REPORT_EFFECTS) is not None:
        _record_verified_destination(path, publication_file_identity(path))


def bind_refresh_report(path: Path, content: bytes) -> None:
    state = _scope_get(_REPORT_EFFECTS)
    if state is None:
        raise ValueError("Bound report requires an active output guard.")
    state[4] = (path, content)
    verify_bound_report_input()


def verify_bound_report_input() -> None:
    state = _scope_get(_REPORT_EFFECTS)
    if state is None or state[4] is None:
        return
    path, content = state[4]
    verify_report_destination(path)
    if publication_read(path, max_bytes=len(content)) != content:
        raise ValueError("Bound report bytes changed before dependent publication.")


def mark_refresh_ghas_written(path: Path, content: bytes) -> None:
    """Record the GHAS artifact actually installed by this report invocation."""
    state = _scope_get(_REPORT_EFFECTS)
    if state is not None:
        state[1] = (path, hashlib.sha256(content).hexdigest(), len(content))


def mark_refresh_report_outputs_started() -> None:
    """Mark the boundary before invoking legacy output writers."""
    state = _scope_get(_REPORT_EFFECTS)
    if state is not None:
        state[0] = True


def report_effect_checkpoint():
    state = _scope_get(_REPORT_EFFECTS)
    return (state[0], state[2].copy()) if state is not None else None


def record_verified_report_rollback(checkpoint, restored_paths) -> None:
    """Forget only effects of a transaction whose rollback was fully verified."""
    state = _scope_get(_REPORT_EFFECTS)
    if state is None or checkpoint is None:
        return
    prior_effect, prior_destinations = checkpoint
    restored = []
    for path in restored_paths:
        key = _report_destination_key(path)
        identity = publication_file_identity(path)
        if key in prior_destinations:
            prior_destinations[key] = identity
        restored.append((path, identity))
    state[0], state[2] = prior_effect, prior_destinations
    for path, identity in restored:
        _record_verified_history_child(path, identity)


@_leased_scope
@contextmanager
def pin_refresh_directory(expected: str):
    """Pin the CLI's working directory; callers must use relative output names."""
    identity = parse_output_identity(expected)
    named = Path.cwd()
    fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    token = None
    staged_token = None
    evidence_token = None
    dirs_token = None
    created_token = None
    vault_token = None
    vault_state = {}
    stage_dirs = {}
    try:
        from github_repo_auditor.replacement_metadata import require_replacement_mount

        require_replacement_mount(fd)
        if (
            _descriptor_identity(fd) != identity
            or local_project_identity(str(named)) != identity
        ):
            raise ValueError("Refresh output directory identity changed.")
        token = _REFRESH.set((named, fd, identity))
        staged_token = _STAGED.set({})
        evidence_token = _STAGE_EVIDENCE.set({})
        dirs_token = _STAGE_DIRS.set(stage_dirs)
        created_token = _CREATED_STAGE_DIRS.set(set())
        vault_token = _VAULT.set(vault_state)
        require_refresh_directory()
        yield
    finally:
        for stage_fd in stage_dirs.values():
            os.close(stage_fd)
        if "fd" in vault_state:
            os.close(vault_state["fd"])
            os.close(vault_state["home_fd"])
        if vault_token is not None:
            _VAULT.reset(vault_token)
        if dirs_token is not None:
            _STAGE_DIRS.reset(dirs_token)
        if created_token is not None:
            _CREATED_STAGE_DIRS.reset(created_token)
        if staged_token is not None:
            _STAGED.reset(staged_token)
        if evidence_token is not None:
            _STAGE_EVIDENCE.reset(evidence_token)
        if token is not None:
            _REFRESH.reset(token)
        os.close(fd)


def refresh_directory():
    return _scope_get(_REFRESH)


def refresh_checkout_config() -> Path:
    """Select only the source snapshot's verified configuration."""
    if _scope_get(_REFRESH) is None:
        return Path("config")
    checkout = os.environ.get("GHRA_PRODUCER_REPO_ROOT", "")
    root_value = os.environ.get("PCC_VERIFIED_CONFIG_ROOT", "")
    source_identity = os.environ.get("PCC_VERIFIED_SOURCE_IDENTITY", "")
    try:
        root = Path(root_value)
        checkout_path = Path(checkout)
        if (
            not root_value
            or not root.is_absolute()
            or str(root.resolve(strict=True)) != root_value
            or not checkout
            or not checkout_path.is_absolute()
            or str(checkout_path.resolve(strict=True)) != checkout
            or re.fullmatch(r"(0|[1-9][0-9]*):([1-9][0-9]*)", source_identity) is None
        ):
            raise ValueError
        source = root / "src"
        if (
            Path(__file__).resolve(strict=True)
            != source / "github_repo_auditor/refresh_directory.py"
        ):
            raise ValueError
        fd = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if f"{info.st_dev}:{info.st_ino}" != source_identity:
                raise ValueError
        finally:
            os.close(fd)
        directory = root / "config"
        if directory.resolve(strict=True) != directory or not directory.is_dir():
            raise ValueError
        for path, required in (
            (directory / "portfolio-catalog.yaml", True),
            (directory / "scorecards.yaml", True),
            (directory / "project-registry-overrides.json", False),
            (directory / "notion-config.json", False),
            (root / "audit-config.yaml", False),
        ):
            try:
                info = path.lstat()
            except FileNotFoundError:
                if required:
                    raise ValueError from None
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError
    except (OSError, RuntimeError, ValueError):
        raise ValueError(
            "Bound refresh requires the verified source snapshot configuration."
        ) from None
    return directory


_HISTORY_STAGE = ".ghra-history-stage"


def _create_private_history(output_fd: int) -> int:
    """Install a newly created, held empty directory without clobbering."""
    from github_repo_auditor.replacement_metadata import (
        require_private_access,
        require_replacement_mount,
    )

    home_fd = _scope_get(_HOME_LOCK)
    if home_fd is None:
        raise ValueError("The retention home lock is required.")
    require_replacement_mount(home_fd)
    require_private_access(home_fd, directory=True, parent=True)
    if os.fstat(home_fd).st_dev != os.fstat(output_fd).st_dev:
        raise ValueError("History staging requires the same verified volume.")
    # A previous interrupted attempt is never adopted or removed.
    try:
        os.mkdir(_HISTORY_STAGE, 0o700, dir_fd=home_fd)
    except FileExistsError as error:
        error.add_note("Preserve the private history stage for manual reconciliation.")
        raise
    fd = None
    installed = False
    try:
        named = os.stat(_HISTORY_STAGE, dir_fd=home_fd, follow_symlinks=False)
        fd = os.open(
            _HISTORY_STAGE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=home_fd
        )
        if not os.path.samestat(named, os.fstat(fd)):
            raise ValueError("Private history stage changed.")
        identity = _descriptor_identity(fd)

        def verify_stage():
            require_private_access(fd, directory=True)
            _require_clean_retention_directory(fd)
            if (
                _descriptor_identity(fd) != identity
                or _history_children(fd)
                or not os.path.samestat(
                    os.fstat(fd),
                    os.stat(_HISTORY_STAGE, dir_fd=home_fd, follow_symlinks=False),
                )
                or not os.path.samestat(
                    os.fstat(home_fd), os.stat(_retention_home(), follow_symlinks=False)
                )
            ):
                raise ValueError("Private history stage changed.")

        verify_stage()
        os.fsync(fd)
        os.fsync(home_fd)
        require_refresh_directory()
        _guard_pinned_pending_target(Path("history"), output_fd)
        verify_stage()
        _move_unbound_no_clobber(home_fd, _HISTORY_STAGE, output_fd, "history")
        installed = True
        mark_refresh_report_outputs_started()
        os.fsync(home_fd)
        os.fsync(output_fd)
        require_refresh_directory()
        require_private_access(fd, directory=True)
        if (
            _descriptor_identity(fd) != identity
            or _history_children(fd)
            or not os.path.samestat(
                os.fstat(fd),
                os.stat("history", dir_fd=output_fd, follow_symlinks=False),
            )
        ):
            raise ValueError("Installed history directory changed.")
        result, fd = fd, None
        return result
    except BaseException as error:
        if installed and isinstance(error, Exception):
            raise RefreshOutputUncertain(
                "History directory installation durability is uncertain."
            ) from error
        error.add_note("Preserve any private history stage for manual reconciliation.")
        raise
    finally:
        if fd is not None:
            os.close(fd)


@_leased_scope
@contextmanager
def pin_refresh_history():
    """Pin the selected output's history directory for the report phase."""
    output = _scope_get(_REFRESH)
    if output is None:
        yield
        return
    require_refresh_directory()
    state = _scope_get(_REPORT_EFFECTS)
    created = False
    fd = None
    token = None
    try:
        with _lock_unbound_text_home():
            try:
                fd = os.open(
                    "history",
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=output[1],
                )
            except FileNotFoundError:
                if state is not None and state[3] is not None:
                    raise ValueError(
                        "Bound report history directory changed."
                    ) from None
                from github_repo_auditor.replacement_metadata import (
                    require_private_access,
                    require_verified_replacement_support,
                )

                require_verified_replacement_support()
                require_private_access(output[1], directory=True, parent=True)
                _guard_pinned_pending_target(Path("history"), output[1])
                require_refresh_directory()
                fd = _create_private_history(output[1])
                created = True
            require_refresh_directory()
            if not os.path.samestat(
                os.fstat(fd),
                os.stat("history", dir_fd=output[1], follow_symlinks=False),
            ):
                raise ValueError("Bound report history directory changed.")
            try:
                os.fsync(output[1])
            except OSError as error:
                raise RefreshOutputUncertain(
                    "History directory durability is uncertain."
                ) from error
            if not os.path.samestat(
                os.fstat(fd),
                os.stat("history", dir_fd=output[1], follow_symlinks=False),
            ):
                raise ValueError("Bound report history directory changed.")
            if state is not None and (
                (created and state[3] is not None)
                or (not created and _descriptor_identity(fd) != state[3])
            ):
                raise ValueError("Bound report history directory changed.")
            if state is not None and _history_children(fd) != state[5]:
                raise ValueError("Bound report history children changed.")
            identity = _descriptor_identity(fd)
            token = _HISTORY.set((fd, identity))
            require_refresh_history()
            if created and state is not None:
                # Remember only the directory this scope created and verified.
                state[3] = identity
    except BaseException as error:
        if token is not None:
            _HISTORY.reset(token)
        if fd is not None:
            os.close(fd)
        if (
            created
            and isinstance(error, Exception)
            and not isinstance(error, RefreshOutputUncertain)
        ):
            raise RefreshOutputUncertain(
                "History directory creation outcome is uncertain."
            ) from error
        raise
    try:
        yield
    finally:
        if token is not None:
            _HISTORY.reset(token)
        os.close(fd)


def refresh_history():
    return _scope_get(_HISTORY)


def require_refresh_history() -> None:
    history = _scope_get(_HISTORY)
    if history is None:
        return
    require_refresh_directory()
    output = _scope_get(_REFRESH)
    fd, identity = history
    observed = os.stat("history", dir_fd=output[1], follow_symlinks=False)
    if (
        not os.path.samestat(observed, os.fstat(fd))
        or _descriptor_identity(fd) != identity
    ):
        raise ValueError("Refresh history directory identity changed.")


def require_refresh_directory() -> None:
    pin = _scope_get(_REFRESH)
    if pin is None:
        return
    named, fd, identity = pin
    if (
        _descriptor_identity(fd) != identity
        or local_project_identity(str(named)) != identity
        or (
            not _scope_get(_DETACHED_OUTPUT)
            and not os.path.samestat(os.stat("."), os.fstat(fd))
        )
    ):
        raise ValueError("Refresh output directory identity changed.")


@_leased_scope
@contextmanager
def _pin_detached_text_output(parent: Path, fd: int, *, inspection=False):
    """Borrow a checked parent for a single unbound text publication without chdir."""
    if _scope_get(_REFRESH) is not None:
        raise ValueError("A detached text output cannot replace an active refresh.")
    identity = _descriptor_identity(fd)
    stages = {}
    vault = {"inspection": inspection}
    tokens = (
        (_DETACHED_OUTPUT, _DETACHED_OUTPUT.set(True)),
        (_REFRESH, _REFRESH.set((parent, fd, identity))),
        (_STAGED, _STAGED.set({})),
        (_STAGE_EVIDENCE, _STAGE_EVIDENCE.set({})),
        (_STAGE_DIRS, _STAGE_DIRS.set(stages)),
        (_CREATED_STAGE_DIRS, _CREATED_STAGE_DIRS.set(set())),
        (_VAULT, _VAULT.set(vault)),
    )
    try:
        require_refresh_directory()
        yield
    finally:
        for stage_fd in stages.values():
            os.close(stage_fd)
        if "fd" in vault:
            os.close(vault["fd"])
            os.close(vault["home_fd"])
        for variable, token in reversed(tokens):
            variable.reset(token)


_STAGE_NAME = re.compile(r"\.ghra-publish-[0-9a-f]{32}")
RETENTION_MAX_SLOTS = 256
# Admission enforces this budget before each operation. An external replacement
# racing the atomic move may exceed it. Such a payload is preserved, the result
# is uncertain, and subsequent writes require manual reconciliation.
RETENTION_MAX_BYTES = 512 * 1024 * 1024
_RETENTION_RECORD_LIMIT = 32 * 1024
_RETENTION_OVERHEAD = 4 * _RETENTION_RECORD_LIMIT


def _retention_home() -> Path:
    return Path.home()


def _directory_identity(fd: int) -> list[int]:
    info = os.fstat(fd)
    return [info.st_dev, info.st_ino, info.st_uid, info.st_mode]


def _physical_directory_ancestors(fd: int) -> set[tuple[int, int]]:
    """Walk physical parents from a borrowed directory descriptor."""
    seen = set()

    def visit(current):
        info = os.fstat(current)
        identity = (info.st_dev, info.st_ino)
        if identity in seen or len(seen) >= 256:
            raise ValueError("Directory ancestry is ambiguous or exceeds its limit.")
        seen.add(identity)
        parent = os.open(
            "..", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current
        )
        try:
            if not os.path.samestat(info, os.fstat(parent)):
                visit(parent)
        finally:
            os.close(parent)

    visit(fd)
    return seen


def _require_clean_retention_directory(fd: int) -> None:
    """Directory attributes cannot be charged to an individual retained file."""
    from github_repo_auditor.replacement_metadata import _darwin_xattrs

    if _darwin_xattrs(ctypes.CDLL(None, use_errno=True), fd):
        raise ValueError(
            "Private retention directories cannot contain extended attributes."
        )


def _guard_unbound_retention_target(parent_fd: int, name: str, *, leaf_fd=None) -> None:
    """Check the actual parent and, for writes, the opened leaf before mutation."""
    home_fd = _scope_get(_HOME_LOCK)
    if home_fd is None:
        raise ValueError("The retention home lock is required.")
    reserved = ".ghra-private-retention"
    if os.path.samestat(os.fstat(parent_fd), os.fstat(home_fd)) and (
        unicodedata.normalize("NFD", name).casefold()
        in {
            unicodedata.normalize("NFD", item).casefold()
            for item in (reserved, _HISTORY_STAGE)
        }
    ):
        raise ValueError("Private retention cannot be an unbound write target.")
    # The history stage is protected even when the retention vault does not exist.
    try:
        history_fd = os.open(
            _HISTORY_STAGE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=home_fd
        )
    except FileNotFoundError:
        history_fd = None
    if history_fd is not None:
        try:
            stage = os.fstat(history_fd)
            stage_identity = (stage.st_dev, stage.st_ino)
            if stage_identity in _physical_directory_ancestors(parent_fd):
                raise ValueError("Private retention cannot be an unbound write target.")
            try:
                leaf = (
                    os.fstat(leaf_fd)
                    if leaf_fd is not None
                    else os.stat(name, dir_fd=parent_fd)
                )
            except FileNotFoundError:
                leaf = None
            if leaf is not None and (leaf.st_dev, leaf.st_ino) == stage_identity:
                raise ValueError("Private retention cannot be an unbound write target.")
            with os.scandir(history_fd) as entries:
                if next(entries, None) is not None:
                    raise ValueError(
                        "Private history stage requires manual reconciliation."
                    )
        finally:
            os.close(history_fd)
    try:
        root_fd = os.open(
            reserved, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=home_fd
        )
    except FileNotFoundError:
        return
    try:
        info = os.fstat(root_fd)
        root_identity = (info.st_dev, info.st_ino)
        if root_identity in _physical_directory_ancestors(parent_fd):
            raise ValueError("Private retention cannot be an unbound write target.")
        try:
            leaf = (
                os.fstat(leaf_fd)
                if leaf_fd is not None
                else os.stat(name, dir_fd=parent_fd)
            )
            named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if (leaf.st_dev, leaf.st_ino) == root_identity:
            raise ValueError("Private retention cannot be an unbound write target.")
        if leaf.st_nlink > 1 or stat.S_ISLNK(named.st_mode) or leaf_fd is not None:
            for slot in _retention_names(root_fd, RETENTION_MAX_SLOTS):
                if not _STAGE_NAME.fullmatch(slot):
                    continue
                slot_fd = os.open(
                    slot, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd
                )
                try:
                    if os.path.samestat(leaf, os.fstat(slot_fd)):
                        raise ValueError(
                            "Private retention cannot be an unbound write target."
                        )
                    for child in (
                        "payload",
                        "record.json",
                        "binding.json",
                        "intent.json",
                        "complete.json",
                    ):
                        try:
                            entry = os.stat(
                                child, dir_fd=slot_fd, follow_symlinks=False
                            )
                        except FileNotFoundError:
                            continue
                        if os.path.samestat(leaf, entry):
                            raise ValueError(
                                "Private retention cannot be an unbound write target."
                            )
                finally:
                    os.close(slot_fd)
    finally:
        os.close(root_fd)


@contextmanager
def _pin_unbound_parent(path: Path):
    """Keep the checked physical parent pinned through an unbound operation."""
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _guard_unbound_retention_target(fd, path.name)
        yield fd
    finally:
        os.close(fd)


@_leased_scope
@contextmanager
def _lock_unbound_text_home():
    """Serialize unbound mutations with retention, even before vault creation."""
    home = _retention_home()
    if not home.is_absolute() or home.resolve(strict=True) != home:
        raise ValueError("Private retention requires a canonical home.")
    held = _scope_get(_HOME_LOCK)
    if held is not None:
        if not os.path.samestat(os.fstat(held), os.stat(home, follow_symlinks=False)):
            raise ValueError("Private retention home changed.")
        yield
        return
    vault = _scope_get(_VAULT)
    if vault is not None and "home_fd" in vault:
        fd = vault["home_fd"]
        if not os.path.samestat(os.fstat(fd), os.stat(home, follow_symlinks=False)):
            raise ValueError("Private retention home changed.")
        token = _HOME_LOCK.set(fd)
        try:
            yield
        finally:
            _HOME_LOCK.reset(token)
        return
    fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not os.path.samestat(os.fstat(fd), os.stat(home, follow_symlinks=False)):
            raise ValueError("Private retention home changed.")
        token = _HOME_LOCK.set(fd)
        try:
            yield
        finally:
            _HOME_LOCK.reset(token)
    finally:
        os.close(fd)


def _guard_unbound_pending_target(path: Path, parent_fd: int) -> None:
    """Check a pinned unbound name without creating a vault."""
    home_fd = _scope_get(_HOME_LOCK)
    if home_fd is None:
        raise ValueError("The retention home lock is required.")
    try:
        os.stat(".ghra-private-retention", dir_fd=home_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    parent = path.parent.resolve(strict=True)
    with _pin_detached_text_output(parent, parent_fd, inspection=True):
        _retention_vault(require_existing=True)
        _require_target_unencumbered(Path(path.name))


def _guard_pinned_pending_target(path: Path, parent_fd: int) -> None:
    """Inspect an already pinned output without creating or adopting a vault."""
    home_fd = _scope_get(_HOME_LOCK)
    if home_fd is None:
        raise ValueError("The retention home lock is required.")
    _guard_unbound_retention_target(parent_fd, path.name)
    try:
        os.stat(".ghra-private-retention", dir_fd=home_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    state = _scope_get(_VAULT)
    if state is None:
        raise ValueError("A pinned refresh is required for retention inspection.")
    previous = state.get("inspection", False)
    state["inspection"] = True
    try:
        _retention_vault(require_existing=True)
        _require_target_unencumbered(path)
    finally:
        state["inspection"] = previous


def _retention_vault(*, require_existing=False):
    """Pin the fixed private vault. Never follow links or adopt a changed root."""
    from github_repo_auditor.replacement_metadata import (
        require_private_access,
        require_replacement_mount,
    )

    state = _scope_get(_VAULT)
    output = _scope_get(_REFRESH)
    if state is None or output is None:
        raise ValueError("A pinned refresh is required for private retention.")
    home = _retention_home()
    if not home.is_absolute() or home.resolve(strict=True) != home:
        raise ValueError("Private retention requires a canonical home.")
    root = home / ".ghra-private-retention"
    excluded = [output[0], Path(__file__).resolve().parents[2]]
    workspace = _scope_get(_WORKSPACE)
    if workspace is not None:
        excluded.append(workspace[0])
    checkout = os.environ.get("GHRA_PRODUCER_REPO_ROOT")
    if checkout:
        excluded.append(Path(checkout))
    if state.get("inspection"):
        require_existing = True
        excluded = []
    for path in excluded:
        if not path.is_absolute() or path.resolve(strict=True) != path:
            raise ValueError(
                "Private retention requires canonical excluded directories."
            )

    home_fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if "fd" not in state:
            # The home inode is the common lock anchor before the vault exists.
            held = _scope_get(_HOME_LOCK)
            if held is None:
                fcntl.flock(home_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            elif not os.path.samestat(os.fstat(held), os.fstat(home_fd)):
                raise ValueError("Private retention home changed.")
            else:
                # Keep the shared lock alive for the entire vault lifetime.
                os.dup2(held, home_fd, inheritable=False)
        if not os.path.samestat(
            os.fstat(home_fd), os.stat(home, follow_symlinks=False)
        ):
            raise ValueError("Private retention home changed.")
        require_replacement_mount(home_fd)
        require_private_access(home_fd, directory=True, parent=True)
        home_ancestors = _physical_directory_ancestors(home_fd)
        excluded_ancestors = []
        for path in excluded:
            excluded_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                info = os.fstat(excluded_fd)
                if (info.st_dev, info.st_ino) in home_ancestors:
                    raise ValueError(
                        "Private retention must be outside protected directories."
                    )
                excluded_ancestors.append(_physical_directory_ancestors(excluded_fd))
            finally:
                os.close(excluded_fd)
        try:
            existing_root = os.open(
                root.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=home_fd
            )
        except FileNotFoundError:
            existing_root = None
        if require_existing and existing_root is None:
            raise ValueError("Private retention root changed.")
        if existing_root is not None:
            try:
                info = os.fstat(existing_root)
                if any(
                    (info.st_dev, info.st_ino) in ancestors
                    for ancestors in excluded_ancestors
                ):
                    raise ValueError(
                        "Private retention must be outside protected directories."
                    )
            finally:
                os.close(existing_root)
        if (
            not state.get("inspection")
            and os.fstat(home_fd).st_dev != os.fstat(output[1]).st_dev
        ):
            raise ValueError("Private retention must share the output volume.")
        if (
            not state.get("inspection")
            and workspace is not None
            and os.fstat(home_fd).st_dev != os.fstat(workspace[1]).st_dev
        ):
            raise ValueError("Private retention must share the workspace volume.")
        if "fd" not in state:
            if not require_existing:
                try:
                    os.mkdir(root.name, 0o700, dir_fd=home_fd)
                except FileExistsError:
                    existing = os.stat(root.name, dir_fd=home_fd, follow_symlinks=False)
                    if not stat.S_ISDIR(existing.st_mode):
                        raise ValueError("Private retention root is not a directory.")
            fd = os.open(
                root.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=home_fd
            )
            try:
                require_replacement_mount(fd)
                require_private_access(fd, directory=True)
                _require_clean_retention_directory(fd)
                if os.fstat(fd).st_dev != os.fstat(
                    home_fd
                ).st_dev or not os.path.samestat(
                    os.fstat(fd),
                    os.stat(root.name, dir_fd=home_fd, follow_symlinks=False),
                ):
                    raise ValueError("Private retention volume or identity changed.")
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # A previous mkdir may have succeeded even if its home sync failed.
                os.fsync(home_fd)
                if not os.path.samestat(
                    os.fstat(fd),
                    os.stat(root.name, dir_fd=home_fd, follow_symlinks=False),
                ):
                    raise ValueError("Private retention root changed.")
                state.update(
                    fd=fd,
                    home_fd=home_fd,
                    root=root,
                    identity=_directory_identity(fd),
                    home_identity=_directory_identity(home_fd),
                )
                home_fd = None
            except BaseException:
                os.close(fd)
                raise
        else:
            if (
                root != state["root"]
                or _directory_identity(home_fd) != state["home_identity"]
            ):
                raise ValueError("Private retention home changed.")
        fd = state["fd"]
        named = os.stat(root.name, dir_fd=state["home_fd"], follow_symlinks=False)
        if (
            not os.path.samestat(named, os.fstat(fd))
            or _directory_identity(fd) != state["identity"]
        ):
            raise ValueError("Private retention root changed.")
        require_private_access(fd, directory=True)
        _require_clean_retention_directory(fd)
        return root, fd
    finally:
        if home_fd is not None:
            os.close(home_fd)


def retained_vault_identity() -> list[int]:
    """Return the pinned physical identity of the private retention root."""
    _, fd = _retention_vault()
    return _directory_identity(fd)


def _absolute_publication_path(path: Path) -> Path:
    if path.is_absolute():
        return path
    output = _scope_get(_REFRESH)
    if output is None:
        raise ValueError("A pinned refresh is required.")
    return output[0] / path


def _retained_fd_sizes(fd: int) -> tuple[int, int]:
    """Count data and all copied ACL/xattr bytes using bounded metadata readers."""
    from github_repo_auditor.replacement_metadata import (
        _darwin_acl_bytes,
        _darwin_xattrs,
    )

    before = os.fstat(fd)
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise ValueError("Private retention requires a single-link regular file.")
    libc = ctypes.CDLL(None, use_errno=True)
    attributes = _darwin_xattrs(libc, fd)
    acl = _darwin_acl_bytes(libc, fd)
    metadata_size = sum(len(key) + len(value) for key, value in attributes.items())
    metadata_size += len(acl) if acl else 0
    after = os.fstat(fd)
    if (before.st_dev, before.st_ino, before.st_size, before.st_ctime_ns) != (
        after.st_dev,
        after.st_ino,
        after.st_size,
        after.st_ctime_ns,
    ):
        raise ValueError("Private retention metadata changed.")
    return before.st_size, metadata_size


def _retained_path_sizes(path: Path) -> tuple[int, int]:
    name, parent = publication_location(path)
    if parent is None:
        raise ValueError("A pinned publication directory is required.")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        info = os.fstat(fd)
        sizes = _retained_fd_sizes(fd)
        if not os.path.samestat(
            info, os.stat(name, dir_fd=parent, follow_symlinks=False)
        ):
            raise ValueError("Private retention file changed.")
        return sizes
    finally:
        os.close(fd)


def _write_retention_record(fd: int, name: str, value: dict) -> None:
    data = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    if len(data) > _RETENTION_RECORD_LIMIT:
        raise ValueError("Private retention record exceeds its limit.")
    record = os.open(
        name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd
    )
    try:
        with os.fdopen(record, "wb", closefd=False) as stream:
            stream.write(data)
            stream.flush()
        os.fsync(record)
        data_size, metadata_size = _retained_fd_sizes(record)
        if data_size + metadata_size > _RETENTION_RECORD_LIMIT:
            raise ValueError("Private retention record exceeds its limit.")
    finally:
        os.close(record)
    os.fsync(fd)


def _read_retention_record(fd: int, name: str) -> dict:
    from github_repo_auditor.replacement_metadata import require_private_access

    record = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        require_private_access(record, directory=False)
        before = os.fstat(record)
        size, metadata = _retained_fd_sizes(record)
        if size + metadata > _RETENTION_RECORD_LIMIT:
            raise ValueError("Private retention record exceeds its limit.")
        data = os.read(record, _RETENTION_RECORD_LIMIT + 1)
        if (
            len(data) != before.st_size
            or os.fstat(record).st_ctime_ns != before.st_ctime_ns
        ):
            raise ValueError("Private retention record changed.")

        def unique_pairs(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("Duplicate private retention field.")
                result[key] = value
            return result

        value = json.loads(data, object_pairs_hook=unique_pairs)
        if not isinstance(value, dict):
            raise ValueError("Invalid private retention record.")
        return value
    finally:
        os.close(record)


def _sync_retention_records(fd: int, root_fd: int, names: tuple[str, ...]):
    """Establish durability of the exact verified records before reusing them."""
    from github_repo_auditor.replacement_metadata import require_private_access

    allowed = {"record.json", "binding.json", "intent.json", "complete.json"}
    if (
        not names
        or len(names) > 4
        or not set(names) <= allowed
        or len(set(names)) != len(names)
    ):
        raise ValueError("Invalid private retention record set.")
    held = []

    def visit(index):
        if index == len(names):
            os.fsync(fd)
            os.fsync(root_fd)
            for name, record_fd, info, value in held:
                after = os.fstat(record_fd)
                named = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if (
                    not os.path.samestat(info, named)
                    or not os.path.samestat(info, after)
                    or (info.st_size, info.st_ctime_ns)
                    != (after.st_size, after.st_ctime_ns)
                    or _read_retention_record(fd, name) != value
                ):
                    raise ValueError(
                        "Private retention record changed during synchronization."
                    )
            return
        name = names[index]
        record_fd = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd
        )
        try:
            require_private_access(record_fd, directory=False)
            info = os.fstat(record_fd)
            value = _read_retention_record(fd, name)
            if not os.path.samestat(
                info, os.stat(name, dir_fd=fd, follow_symlinks=False)
            ):
                raise ValueError("Private retention record changed.")
            os.fsync(record_fd)
            held.append((name, record_fd, info, value))
            visit(index + 1)
        finally:
            os.close(record_fd)

    visit(0)
    return tuple(
        (name, _file_identity(info), info.st_size, value)
        for name, _, info, value in held
    )


def _verify_retention_record_snapshot(fd: int, snapshot) -> None:
    if tuple(name for name, _, _, _ in snapshot) != (
        "record.json",
        "binding.json",
        "intent.json",
    ):
        raise ValueError("Invalid private retention record snapshot.")
    for name, identity, size, value in snapshot:
        before = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if (
            before.st_size != size
            or _file_identity(before) != identity
            or _read_retention_record(fd, name) != value
            or _file_identity(os.stat(name, dir_fd=fd, follow_symlinks=False))
            != identity
        ):
            raise ValueError("Private retention record changed before publication.")


def _require_pre_effect_records(
    source: Path, target: Path, role: str, snapshot
) -> None:
    """Recheck the exact synced records and slot after the authority callback."""
    fd, _, _ = _stage_directory(source.parent)
    if snapshot is None:
        raise ValueError("Private retention records were not synchronized.")
    _verify_retention_record_snapshot(fd, snapshot)
    record = _slot_record(fd, source.parent.name)
    _require_retention_target(record, target, private=True)
    _, state = _classify_retained_slot(
        retained_slot_id(source), target=target, role=role
    )
    required = "prepared_retirement" if role == "retirement" else "prepared_stage"
    if state != required or "complete.json" in _retention_names(fd, 5):
        raise ValueError("Private retention is no longer prepared.")
    _verify_retention_record_snapshot(fd, snapshot)


def _valid_retention_evidence(value) -> bool:
    return (
        isinstance(value, (list, tuple))
        and len(value) == 3
        and isinstance(value[0], (list, tuple))
        and len(value[0]) == 7
        and all(type(item) is int and item >= 0 for item in value[0])
        and all(
            isinstance(item, str) and re.fullmatch(r"[0-9a-f]{64}", item)
            for item in value[1:]
        )
    )


def _slot_record(fd: int, name: str) -> dict:
    record = _read_retention_record(fd, "record.json")
    fields = {
        "version",
        "slot",
        "role",
        "target",
        "target_parent_identity",
        "vault_identity",
        "directory_identity",
        "reserved_bytes",
        "incoming_size",
        "incoming_metadata",
        "incoming_digest",
        "destination_evidence",
        "destination_size",
        "destination_metadata",
    }
    sizes = (
        "incoming_size",
        "incoming_metadata",
        "destination_size",
        "destination_metadata",
    )
    if (
        set(record) != fields
        or any(type(record.get(key)) is not int or record[key] < 0 for key in sizes)
        or type(record.get("reserved_bytes")) is not int
        or record["reserved_bytes"]
        != _RETENTION_OVERHEAD + sum(record[key] for key in sizes)
        or not isinstance(record.get("target"), str)
        or not Path(record["target"]).is_absolute()
        or not valid_local_identity(record.get("target_parent_identity"))
        or not isinstance(record.get("incoming_digest"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", record["incoming_digest"])
        or (
            record.get("destination_evidence") is not None
            and not _valid_retention_evidence(record["destination_evidence"])
        )
    ):
        raise ValueError("Invalid private retention record.")
    if (
        record.get("version") != 1
        or record.get("slot") != name.removeprefix(".ghra-publish-")
        or record.get("vault_identity") != retained_vault_identity()
        or record.get("directory_identity") != _directory_identity(fd)
        or record.get("role") not in {"stage", "retirement"}
        or record["reserved_bytes"] < _RETENTION_OVERHEAD
    ):
        raise ValueError("Private retention record identity changed.")
    if record["reserved_bytes"] > RETENTION_MAX_BYTES:
        raise ValueError("Private retention capacity exceeded.")
    return record


def _retention_names(fd: int, limit: int) -> list[str]:
    """Bound enumeration even if an unexpected directory is very large."""
    names = []
    with os.scandir(fd) as entries:
        for entry in entries:
            if len(names) >= limit:
                raise ValueError("Private retention contains too many entries.")
            names.append(entry.name)
    return names


def _slot_intent(fd: int, record: dict):
    if "intent.json" not in _retention_names(fd, 5):
        return None
    intent = _read_retention_record(fd, "intent.json")
    if (
        set(intent) != {"mode", "target", "evidence", "size", "metadata", "extra_bytes"}
        or intent["target"] != record["target"]
        or intent["mode"] not in {"exclusive", "exchange", "retirement"}
        or any(
            type(intent[key]) is not int or intent[key] < 0
            for key in ("size", "metadata", "extra_bytes")
        )
        or (
            intent["mode"] == "exclusive"
            and (intent["evidence"] is not None or intent["size"] or intent["metadata"])
        )
        or (
            intent["mode"] != "exclusive"
            and not _valid_retention_evidence(intent["evidence"])
        )
        or (record["role"] == "retirement") != (intent["mode"] == "retirement")
    ):
        raise ValueError("Invalid private retention intent.")
    extra = (
        max(
            0,
            intent["size"]
            + intent["metadata"]
            - record["destination_size"]
            - record["destination_metadata"],
        )
        if intent["mode"] == "exchange"
        else 0
    )
    if intent["extra_bytes"] != extra:
        raise ValueError("Invalid private retention reservation.")
    return intent


def _retention_state_digest(record, binding, intent) -> str:
    data = json.dumps([record, binding, intent], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def _require_retention_target(
    record: dict, target: Path, *, private=False, sync_parent=False
) -> None:
    """Bind a recorded target to its current pinned physical parent."""
    from github_repo_auditor.replacement_metadata import require_private_access

    if record["target"] != str(_absolute_publication_path(target)):
        raise ValueError("Private retention target changed.")
    _, fd = publication_location(target)
    if fd is None or _descriptor_identity(fd) != record["target_parent_identity"]:
        raise ValueError("Private retention target parent changed.")
    if private or sync_parent:
        require_private_access(fd, directory=True, parent=True)
    if sync_parent:
        os.fsync(fd)


def _record_retention_intent(
    source: Path, target: Path, *, mode: str, evidence, sizes=(0, 0)
) -> None:
    fd, root_fd, _ = _stage_directory(source.parent)
    record = _slot_record(fd, source.parent.name)
    _require_retention_target(record, target, private=True)
    size, metadata = sizes
    extra = (
        max(
            0,
            size
            + metadata
            - record["destination_size"]
            - record["destination_metadata"],
        )
        if mode == "exchange"
        else 0
    )
    intent = {
        "mode": mode,
        "target": record["target"],
        "evidence": evidence,
        "size": size,
        "metadata": metadata,
        "extra_bytes": extra,
    }
    # Normalize tuples to the persisted representation before comparing.
    intent = json.loads(json.dumps(intent))
    # Revalidate the entire vault even when retrying an existing intent.
    _, total = _retention_usage(root_fd)
    existing = _slot_intent(fd, record)
    if existing is not None:
        if existing != intent or "complete.json" in _retention_names(fd, 5):
            raise ValueError("Private retention intent changed.")
    else:
        if total + extra > RETENTION_MAX_BYTES:
            raise ValueError("Private retention capacity exceeded.")
        _write_retention_record(fd, "intent.json", intent)
    snapshot = _sync_retention_records(
        fd, root_fd, ("record.json", "binding.json", "intent.json")
    )
    if (
        _slot_record(fd, source.parent.name) != record
        or _slot_intent(fd, record) != intent
    ):
        raise ValueError("Private retention intent changed during synchronization.")
    return snapshot


def _complete_retention(source: Path) -> None:
    fd, _, _ = _stage_directory(source.parent)
    record = _slot_record(fd, source.parent.name)
    binding = _read_retention_record(fd, "binding.json")
    intent = _slot_intent(fd, record)
    if intent is None:
        raise ValueError("Private retention intent is missing.")
    _write_retention_record(
        fd,
        "complete.json",
        {
            "state_digest": _retention_state_digest(record, binding, intent),
        },
    )


def _prepared_retirement(target: Path, expected) -> Path | None:
    """Reuse a proven pre-effect retirement instead of stranding its reservation."""
    root, root_fd = _retention_vault()
    target_key = _retention_target_key(target)
    match = None
    for name in _retention_names(root_fd, RETENTION_MAX_SLOTS):
        if not _STAGE_NAME.fullmatch(name):
            raise ValueError("Private retention contains an unrecognized entry.")
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        try:
            record = _slot_record(fd, name)
            if (
                record["role"] != "retirement"
                or _retention_record_target_key(record) != target_key
            ):
                continue
            children = set(_retention_names(fd, 5))
            if "complete.json" in children or "payload" in children:
                continue
            if record["target"] != str(_absolute_publication_path(target)):
                raise ValueError(
                    "An alternate spelling of this retirement is already reserved."
                )
            binding = _read_retention_record(fd, "binding.json")
            if binding != {"evidence": list(expected)}:
                continue
            _validate_retained_slot(record["slot"], allow_prepared_retirement=True)
            if match is not None:
                raise ValueError(
                    "Multiple prepared private retirements require reconciliation."
                )
            match = root / name / "payload"
        finally:
            os.close(fd)
    return match


def _record_target_path(record: dict) -> Path:
    """Use the matching pinned parent, including a workspace nested under output."""
    path = Path(record["target"])
    output = _scope_get(_REFRESH)
    workspace = _scope_get(_WORKSPACE)
    history = _scope_get(_HISTORY)
    identity = record["target_parent_identity"]
    candidates = []
    if output is not None:
        if history is not None and path.parent == output[0] / "history":
            candidates.append(Path("history") / path.name)
        if path.parent == output[0]:
            candidates.append(Path(path.name))
    if workspace is not None and path.parent == workspace[0]:
        candidates.append(workspace[0] / path.name)
    for candidate in candidates:
        if _absolute_publication_path(candidate) != path:
            continue
        try:
            _, fd = publication_location(candidate)
        except ValueError:
            continue
        if fd is not None and _descriptor_identity(fd) == identity:
            return candidate
    return path


def _retention_target_key(target: Path):
    _, target_fd = publication_location(target)
    if target_fd is None:
        raise ValueError("A pinned publication target is required.")
    return _retention_record_target_key(
        {"target_parent_identity": _descriptor_identity(target_fd), "target": target}
    )


def _retention_record_target_key(record):
    return tuple(
        sorted(record["target_parent_identity"].items())
    ), unicodedata.normalize("NFD", Path(record["target"]).name).casefold()


def _require_target_unencumbered(target: Path, *, own_slot=None) -> None:
    """Release a target only after all matching transitions are durably complete."""
    target_key = _retention_target_key(target)
    root, root_fd = _retention_vault()
    for name in _retention_names(root_fd, RETENTION_MAX_SLOTS):
        if not _STAGE_NAME.fullmatch(name):
            raise ValueError("Private retention contains an unrecognized entry.")
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        try:
            record = _slot_record(fd, name)
            if _retention_record_target_key(record) != target_key:
                continue
            slot_path = root / name
            dirs = _scope_get(_STAGE_DIRS)
            already_open = slot_path in dirs
            try:
                _, state = _classify_retained_slot(record["slot"], sync_complete=True)
                if state in {"complete", "prepared_stage"}:
                    continue
                if state == "prepared_retirement" and own_slot == record["slot"]:
                    continue
                raise ValueError("An earlier publication requires reconciliation.")
            finally:
                if not already_open and slot_path in dirs:
                    os.close(dirs.pop(slot_path))
        finally:
            os.close(fd)


def _record_target_evidence(record: dict):
    """Read a target only when its original parent is pinned in this refresh."""
    path = _record_target_path(record)
    output = _scope_get(_REFRESH)
    workspace = _scope_get(_WORKSPACE)
    history = _scope_get(_HISTORY)
    in_scope = output is not None and (
        (not path.is_absolute() and path.parent == Path("."))
        or (history is not None and path.parent == Path("history"))
        or (
            workspace is not None and path.is_absolute() and path.parent == workspace[0]
        )
        or (path.is_absolute() and path.parent == output[0])
    )
    if not in_scope:
        raise ValueError("Private retention target is not pinned.")
    _, fd = publication_location(path)
    if fd is None or _descriptor_identity(fd) != record["target_parent_identity"]:
        raise ValueError("Private retention target parent changed.")
    return _bound_file_evidence(path)


def _retention_payload_allowance(record: dict, intent) -> int:
    incoming = record["incoming_size"] + record["incoming_metadata"]
    if intent is not None and intent["mode"] == "exchange":
        return max(incoming, intent["size"] + intent["metadata"])
    return incoming


def _require_moved_payload_budget(path: Path) -> None:
    """Refuse completion of an oversized racing file without removing it."""
    fd, _, _ = _stage_directory(path.parent)
    record = _slot_record(fd, path.parent.name)
    intent = _slot_intent(fd, record)
    if intent is None or intent["mode"] not in {"exchange", "retirement"}:
        raise ValueError("Private retention move has no bound allowance.")
    size, metadata = _retained_path_sizes(path)
    if size + metadata > intent["size"] + intent["metadata"]:
        raise ValueError(
            f"Racing private payload exceeds its allowance ({size + metadata} bytes); "
            "manual reconciliation is required."
        )


def _retention_usage(root_fd: int) -> tuple[int, int]:
    """Account for physical data before admitting any further retention write.

    A racing file can exceed the durable intent's allowance after an atomic
    move. Count the actual bytes even in that case and refuse further writes.
    The intent and payload remain on disk as evidence across process restarts.
    """
    from github_repo_auditor.replacement_metadata import require_private_access

    names = _retention_names(root_fd, RETENTION_MAX_SLOTS)
    total = 0
    excess = False
    for name in names:
        if not _STAGE_NAME.fullmatch(name):
            raise ValueError("Private retention contains an unrecognized entry.")
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        try:
            require_private_access(fd, directory=True)
            _require_clean_retention_directory(fd)
            if not os.path.samestat(
                os.stat(name, dir_fd=root_fd, follow_symlinks=False), os.fstat(fd)
            ):
                raise ValueError("Private retention slot changed.")
            record = _slot_record(fd, name)
            intent = _slot_intent(fd, record)
            reserved = record["reserved_bytes"] + (
                intent["extra_bytes"] if intent else 0
            )
            actual = 0
            payload_bytes = 0
            for child in _retention_names(fd, 5):
                child_fd = os.open(
                    child, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd
                )
                try:
                    info = os.fstat(child_fd)
                    if (
                        not stat.S_ISREG(info.st_mode)
                        or info.st_nlink != 1
                        or info.st_uid != os.getuid()
                        or not os.path.samestat(
                            info, os.stat(child, dir_fd=fd, follow_symlinks=False)
                        )
                    ):
                        raise ValueError("Private retention entry changed.")
                    size, metadata = _retained_fd_sizes(child_fd)
                    if child != "payload" and size + metadata > _RETENTION_RECORD_LIMIT:
                        raise ValueError("Private retention record exceeds its limit.")
                    actual += size + metadata
                    if child == "payload":
                        payload_bytes = size + metadata
                finally:
                    os.close(child_fd)
            allowance = _retention_payload_allowance(record, intent)
            if actual > reserved or payload_bytes > allowance:
                excess = True
            else:
                slot_path = _retention_vault()[0] / name
                dirs = _scope_get(_STAGE_DIRS)
                already_open = slot_path in dirs
                try:
                    _classify_retained_slot(record["slot"])
                finally:
                    if not already_open and slot_path in dirs:
                        os.close(dirs.pop(slot_path))
            total += max(reserved, actual)
        finally:
            os.close(fd)
    if excess or total > RETENTION_MAX_BYTES:
        raise ValueError(
            f"Private retention exceeds its reservation or capacity "
            f"({total} accounted bytes); manual reconciliation is required."
        )
    return len(names), total


def _new_retention_slot(
    target: Path,
    *,
    role: str,
    incoming_size: int,
    incoming_digest: str,
    incoming_metadata: int = 0,
    destination_evidence=None,
    destination_size: int = 0,
    destination_metadata: int = 0,
) -> Path:
    """Reserve capacity before creating any publication payload."""
    if (_scope_get(_VAULT) or {}).get("inspection"):
        raise ValueError("Read-only retention inspection cannot reserve a slot.")
    sizes = (incoming_size, incoming_metadata, destination_size, destination_metadata)
    reserve = _RETENTION_OVERHEAD + sum(sizes)
    if min(sizes) < 0 or reserve > RETENTION_MAX_BYTES:
        raise ValueError("Private retention capacity exceeded.")
    from github_repo_auditor.replacement_metadata import (
        require_private_access,
        require_replacement_mount,
    )

    _, target_fd = publication_location(target)
    if target_fd is None:
        raise ValueError("A pinned publication directory is required.")
    require_replacement_mount(target_fd)
    require_private_access(target_fd, directory=True, parent=True)
    root, root_fd = _retention_vault()
    if os.fstat(target_fd).st_dev != os.fstat(root_fd).st_dev:
        raise ValueError("Private retention must share the publication volume.")
    count, total = _retention_usage(root_fd)
    if count >= RETENTION_MAX_SLOTS or total + reserve > RETENTION_MAX_BYTES:
        raise ValueError("Private retention capacity exceeded.")
    slot = uuid4().hex
    name = ".ghra-publish-" + slot
    os.mkdir(name, 0o700, dir_fd=root_fd)
    try:
        os.fsync(root_fd)
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
    except BaseException as error:
        error.add_note("Preserved private publication slot for manual reconciliation.")
        raise
    try:
        require_private_access(fd, directory=True)
        _require_clean_retention_directory(fd)
        if not os.path.samestat(
            os.stat(name, dir_fd=root_fd, follow_symlinks=False), os.fstat(fd)
        ):
            raise ValueError("Private retention slot changed.")
        _write_retention_record(
            fd,
            "record.json",
            {
                "version": 1,
                "slot": slot,
                "role": role,
                "target": str(_absolute_publication_path(target)),
                "target_parent_identity": _descriptor_identity(target_fd),
                "vault_identity": retained_vault_identity(),
                "directory_identity": _directory_identity(fd),
                "reserved_bytes": reserve,
                "incoming_size": incoming_size,
                "incoming_metadata": incoming_metadata,
                "destination_size": destination_size,
                "destination_metadata": destination_metadata,
                "incoming_digest": incoming_digest,
                "destination_evidence": destination_evidence,
            },
        )
    finally:
        os.close(fd)
    return root / name / "payload"


def _stage_directory(path: Path, *, create: bool = False) -> tuple[int, int, str]:
    """Open only a slot in the pinned private retention vault."""
    from github_repo_auditor.replacement_metadata import require_private_access

    if create or not _STAGE_NAME.fullmatch(path.name):
        raise ValueError("Invalid publication stage directory.")
    if path.parent != _retention_home() / ".ghra-private-retention":
        raise ValueError("Publication stage is outside private retention.")
    root, root_fd = _retention_vault()
    if path.parent != root:
        raise ValueError("Publication stage is outside private retention.")
    dirs = _scope_get(_STAGE_DIRS)
    if dirs is None:
        raise ValueError("A pinned refresh is required.")
    fd = dirs.get(path)
    opened = fd is None
    if opened:
        fd = os.open(
            path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd
        )
    try:
        require_private_access(fd, directory=True)
        _require_clean_retention_directory(fd)
        if not os.path.samestat(
            os.stat(path.name, dir_fd=root_fd, follow_symlinks=False), os.fstat(fd)
        ):
            raise ValueError("Publication stage directory changed.")
        _slot_record(fd, path.name)
        if opened:
            dirs[path] = fd
        return fd, root_fd, path.name
    except BaseException:
        if opened:
            os.close(fd)
        raise


def retained_slot_id(path: Path) -> str:
    """Return a validated logical slot identifier, never a caller-supplied path."""
    if path.name != "payload":
        raise ValueError("Invalid private retention payload.")
    _stage_directory(path.parent)
    return path.parent.name.removeprefix(".ghra-publish-")


def _classify_retained_slot(
    slot_id: str, *, target=None, role=None, sync_complete=False
) -> tuple[Path, str]:
    """Classify only states established by the same durable slot evidence."""
    if not isinstance(slot_id, str) or not re.fullmatch(r"[0-9a-f]{32}", slot_id):
        raise ValueError("Invalid private retention slot.")
    root, _ = _retention_vault()
    directory = root / (".ghra-publish-" + slot_id)
    fd, root_fd, _ = _stage_directory(directory)
    record = _slot_record(fd, directory.name)
    if (
        target is not None
        and record["target"] != str(_absolute_publication_path(Path(target)))
    ) or (role is not None and record["role"] != role):
        raise ValueError("Private retention target or role changed.")
    if target is not None:
        _require_retention_target(record, Path(target))
    children = set(_retention_names(fd, 5))
    if not {"record.json", "binding.json"} <= children or not children <= {
        "record.json",
        "binding.json",
        "intent.json",
        "complete.json",
        "payload",
    }:
        raise ValueError("Private retention contains an incomplete or unknown slot.")
    binding = _read_retention_record(fd, "binding.json")
    if set(binding) != {"evidence"} or not _valid_retention_evidence(
        binding["evidence"]
    ):
        raise ValueError("Invalid private retention binding.")
    incoming = binding["evidence"]
    if incoming[2] != record["incoming_digest"]:
        raise ValueError("Private retention content binding changed.")
    intent = _slot_intent(fd, record)
    complete = "complete.json" in children
    if complete:
        if intent is None or _read_retention_record(fd, "complete.json") != {
            "state_digest": _retention_state_digest(record, binding, intent)
        }:
            raise ValueError("Private retention completion changed.")
    path = directory / "payload"
    actual = _bound_file_evidence(path) if "payload" in children else None
    sizes = _retained_path_sizes(path) if actual is not None else None
    incoming_sizes = (record["incoming_size"], record["incoming_metadata"])
    if (
        intent is not None
        and intent["mode"] == "retirement"
        and (
            intent["evidence"] != incoming
            or (intent["size"], intent["metadata"]) != incoming_sizes
        )
    ):
        raise ValueError("Private retirement binding changed.")

    intact = actual == tuple(incoming) and sizes == incoming_sizes
    displaced = (
        intent is not None
        and intent["mode"] == "exchange"
        and _same_renamed_evidence(actual, intent["evidence"])
        and sizes == (intent["size"], intent["metadata"])
    )
    retired = _same_renamed_evidence(actual, incoming) and sizes == incoming_sizes
    if complete:
        mode = intent["mode"]
        valid = (
            (mode == "exclusive" and actual is None)
            or (mode == "exchange" and displaced)
            or (mode == "retirement" and retired)
        )
        if valid:
            if sync_complete:
                _sync_retention_records(
                    fd,
                    root_fd,
                    ("record.json", "binding.json", "intent.json", "complete.json"),
                )
                if (
                    _slot_record(fd, directory.name) != record
                    or _read_retention_record(fd, "binding.json") != binding
                    or _slot_intent(fd, record) != intent
                    or _classify_retained_slot(slot_id)[1] != "complete"
                ):
                    raise ValueError(
                        "Private retention completion changed during synchronization."
                    )
            return path, "complete"
    elif record["role"] == "stage" and intact:
        return path, "prepared_stage"
    elif record["role"] == "retirement" and actual is None:
        if _record_target_evidence(record) == tuple(incoming):
            return path, "prepared_retirement"
    elif intent is not None:
        mode = intent["mode"]
        effected = (
            (mode == "exclusive" and actual is None)
            or (mode == "exchange" and displaced)
            or (mode == "retirement" and retired)
        )
        if effected:
            installed = _record_target_evidence(record)
            if (mode == "retirement" and installed is None) or (
                mode != "retirement" and _same_renamed_evidence(installed, incoming)
            ):
                return path, "effected_pending"
    raise ValueError(
        "Private retention payload is missing or its identity or content changed."
    )


def _validate_retained_slot(
    slot_id: str,
    *,
    target=None,
    role=None,
    allow_prepared_retirement=False,
) -> Path:
    """Validate a slot without adopting unavailable target evidence."""
    path, state = _classify_retained_slot(slot_id, target=target, role=role)
    if state == "prepared_retirement" and not allow_prepared_retirement:
        raise ValueError("Private retention payload has not been retired.")
    return path


def _require_completed_retained_slot(slot_id: str, *, target: Path, role: str) -> Path:
    """Require a durable completion marker, including after the final callback."""
    path, state = _classify_retained_slot(
        slot_id, target=target, role=role, sync_complete=True
    )
    if state != "complete":
        raise ValueError("Private retention completion is missing or changed.")
    return path


def resolve_retained_slot(slot_id: str, *, target=None, role=None) -> Path:
    """Resolve a journal's logical slot only within the pinned, verified vault."""
    return _validate_retained_slot(slot_id, target=target, role=role)


def _sync_verified_file(path: Path, expected) -> None:
    """Sync the exact verified file, then prove its name and bytes still match."""
    name, parent_fd = publication_location(path)
    if parent_fd is None or expected is None:
        raise ValueError("A pinned publication file is required.")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    try:
        info = os.fstat(fd)
        identity = [
            info.st_dev,
            info.st_ino,
            info.st_uid,
            info.st_gid,
            info.st_mode,
            info.st_nlink,
            info.st_ctime_ns,
        ]
        if identity != expected[0] or _bound_file_evidence(path) != expected:
            raise ValueError("Publication file changed before synchronization.")
        os.fsync(fd)
        after = os.fstat(fd)
        if (
            not os.path.samestat(info, after)
            or after.st_ctime_ns != info.st_ctime_ns
            or _bound_file_evidence(path) != expected
        ):
            raise ValueError("Publication file changed during synchronization.")
    finally:
        os.close(fd)


def _complete_verified_retention(
    source: Path, target: Path, *, verify_authority=None
) -> None:
    """Sync the actual effect and its evidence before committing completion."""
    slot = retained_slot_id(source)
    fd, root_fd, _ = _stage_directory(source.parent)
    record = _slot_record(fd, source.parent.name)
    intent = _slot_intent(fd, record)
    if intent is None or "complete.json" in _retention_names(fd, 5):
        raise ValueError("Private retention transition is not pending.")
    binding = _read_retention_record(fd, "binding.json")
    incoming = binding["evidence"]

    def verify_effect():
        _require_retention_target(record, target, private=True)
        _validate_retained_slot(slot, target=target, role=record["role"])
        actual = _bound_file_evidence(source)
        installed = _bound_file_evidence(target)
        if intent["mode"] == "exclusive":
            valid = actual is None and _same_renamed_evidence(installed, incoming)
        elif intent["mode"] == "exchange":
            valid = _same_renamed_evidence(
                actual, intent["evidence"]
            ) and _same_renamed_evidence(installed, incoming)
        else:
            valid = _same_renamed_evidence(actual, incoming) and installed is None
        if not valid:
            raise ValueError("Private retention transition is not positively verified.")
        return actual, installed

    actual, installed = verify_effect()
    if actual is not None:
        _sync_verified_file(source, actual)
    if installed is not None:
        _sync_verified_file(target, installed)
    _require_retention_target(record, target, private=True)
    os.fsync(fd)
    os.fsync(root_fd)
    _require_retention_target(record, target, private=True, sync_parent=True)
    _sync_retention_records(fd, root_fd, ("record.json", "binding.json", "intent.json"))
    if verify_authority is not None:
        verify_authority()
    _require_retention_target(record, target, private=True)
    if verify_effect() != (actual, installed):
        raise ValueError("Private retention transition changed during synchronization.")
    _complete_retention(source)
    _require_completed_retained_slot(slot, target=target, role=record["role"])
    if verify_effect() != (actual, installed):
        raise ValueError("Private retention transition changed during completion.")
    return source


def finalize_retained_slot(
    slot_id: str, *, target: Path, role: str, verify_authority
) -> Path:
    """Durably record only an already-effected, independently authorized transition.

    Prepared operations remain retryable through their normal paths. Missing or
    ambiguous evidence requires manual reconciliation. Completed slots are
    validated idempotently and do not require the target to remain unchanged.
    """
    if not callable(verify_authority) or role not in {"stage", "retirement"}:
        raise ValueError("A bound retention authority is required.")
    path = _validate_retained_slot(slot_id, target=target, role=role)
    fd, root_fd, _ = _stage_directory(path.parent)
    record = _slot_record(fd, path.parent.name)
    intent = _slot_intent(fd, record)
    if intent is None:
        raise ValueError("Private retention has no completed transition.")
    _retention_usage(root_fd)
    verify_authority()
    if "complete.json" in _retention_names(fd, 5):
        _sync_retention_records(
            fd, root_fd, ("record.json", "binding.json", "intent.json", "complete.json")
        )
        verify_authority()
        return _require_completed_retained_slot(slot_id, target=target, role=role)
    return _complete_verified_retention(path, target, verify_authority=verify_authority)


def _remove_empty_stage_directory(directory: Path) -> None:
    """Retain even empty slots for explicit operator cleanup."""
    fd, parent_fd, _ = _stage_directory(directory)
    if not set(_retention_names(fd, 5)) <= {
        "record.json",
        "binding.json",
        "intent.json",
        "complete.json",
        "payload",
    }:
        raise ValueError("Publication stage contains unexpected entries.")
    os.fsync(fd)
    os.fsync(parent_fd)


def stage_fingerprint(path: Path) -> list[int] | None:
    """Return the private stage's durable directory and file identity."""
    if not _STAGE_NAME.fullmatch(path.parent.name):
        return None
    fd, _, _ = _stage_directory(path.parent)
    info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
    directory = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Publication stage is not a regular private file.")
    return [
        directory.st_dev,
        directory.st_ino,
        info.st_dev,
        info.st_ino,
        info.st_uid,
        info.st_gid,
        info.st_mode,
        info.st_nlink,
        info.st_ctime_ns,
    ]


def publication_file_identity(path: Path) -> list[int] | None:
    name, fd = publication_location(path)
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Publication target is not a regular single-link file.")
    return [
        info.st_dev,
        info.st_ino,
        info.st_uid,
        info.st_gid,
        info.st_mode,
        info.st_nlink,
        info.st_ctime_ns,
    ]


def publication_access_fingerprint(path: Path) -> str:
    """Read access controls through the same pinned directory as publication."""
    from github_repo_auditor.replacement_metadata import access_metadata_fingerprint

    name, parent_fd = publication_location(path)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    try:
        return access_metadata_fingerprint(fd)
    finally:
        os.close(fd)


def _file_identity(info):
    return [
        info.st_dev,
        info.st_ino,
        info.st_uid,
        info.st_gid,
        info.st_mode,
        info.st_nlink,
        info.st_ctime_ns,
    ]


def _held_regular_digest(fd: int, *, max_bytes: int = RETENTION_MAX_BYTES):
    """Hash bounded bytes from a stable, held regular file."""
    before = os.fstat(fd)
    if (
        not stat.S_ISREG(before.st_mode)
        or before.st_nlink != 1
        or before.st_size > max_bytes
    ):
        raise ValueError("Publication exceeds its size limit or is not a regular file.")
    digest = hashlib.sha256()
    offset = 0
    while offset < before.st_size:
        chunk = os.pread(fd, min(1024 * 1024, before.st_size - offset), offset)
        if not chunk:
            raise ValueError("Publication file changed during verification.")
        digest.update(chunk)
        offset += len(chunk)
    if (
        _file_identity(os.fstat(fd)) != _file_identity(before)
        or os.fstat(fd).st_size != before.st_size
    ):
        raise ValueError("Publication file changed during verification.")
    return _file_identity(before), before.st_size, digest.hexdigest()


def _bound_file_evidence(path: Path):
    """Read identity, access controls and bytes from one held file."""
    from github_repo_auditor.replacement_metadata import access_metadata_fingerprint

    name, parent_fd = publication_location(path)
    if parent_fd is None:
        raise ValueError("A pinned publication directory is required.")
    try:
        fd = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd
        )
    except FileNotFoundError:
        return None
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_uid != os.getuid()
            or getattr(before, "st_flags", 0)
            or before.st_size > RETENTION_MAX_BYTES
        ):
            raise ValueError(
                "Publication file is not a supported regular private file."
            )
        access = access_metadata_fingerprint(fd)
        digest = hashlib.sha256()
        offset = 0
        while offset < before.st_size:
            chunk = os.pread(fd, min(1024 * 1024, before.st_size - offset), offset)
            if not chunk:
                raise ValueError("Publication file changed during verification.")
            digest.update(chunk)
            offset += len(chunk)
        observed = _file_identity(before)
        if (
            _file_identity(os.fstat(fd)) != observed
            or _file_identity(os.stat(name, dir_fd=parent_fd, follow_symlinks=False))
            != observed
        ):
            raise ValueError("Publication file changed during verification.")
        return observed, access, digest.hexdigest()
    finally:
        os.close(fd)


def _same_renamed_evidence(actual, expected) -> bool:
    return (
        actual is not None
        and expected is not None
        and actual[0][:6] == expected[0][:6]
        and list(actual[1:]) == list(expected[1:])
    )


def _rename_bound_stage(
    source_name, source_fd, target_name, target_fd, *, exchange: bool
):
    """Atomically install without clobbering, or exchange while retaining the old file."""
    from github_repo_auditor.replacement_metadata import (
        _darwin_volume_interfaces,
        require_replacement_mount,
        require_verified_replacement_support,
    )

    require_verified_replacement_support()
    if sys.platform != "darwin":
        raise OSError("Atomic publication is unsupported on this platform.")
    require_replacement_mount(source_fd)
    require_replacement_mount(target_fd)
    if os.fstat(source_fd).st_dev != os.fstat(target_fd).st_dev:
        raise OSError("Atomic publication requires one verified volume.")
    flag = 0x00000002 if exchange else 0x00000004
    capability = 0x00040000 if exchange else 0x00080000
    for fd in (source_fd, target_fd):
        supported, known = _darwin_volume_interfaces(fd)
        if supported & known & capability != capability:
            raise OSError("Atomic publication capability is unverified.")
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        rename = libc.renameatx_np
    except AttributeError as error:
        raise OSError("Atomic publication is unavailable.") from error
    rename.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    rename.restype = ctypes.c_int
    if rename(
        source_fd, os.fsencode(source_name), target_fd, os.fsencode(target_name), flag
    ):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def stage_original_identity(path: Path) -> list[int] | None:
    staged = _scope_get(_STAGED)
    if staged is None or path not in staged:
        raise ValueError("Publication stage has no original binding.")
    from github_repo_auditor.replacement_metadata import verify_replacement_metadata

    target, metadata, *_ = staged[path]
    name, parent_fd = publication_location(target)
    verify_replacement_metadata(name, metadata, dir_fd=parent_fd)
    return list(metadata.identity) if metadata is not None else None


def verified_stage_binding(path: Path) -> tuple[list[int], str]:
    """Return the original stage binding only after checking its current bytes."""
    staged = _scope_get(_STAGED)
    if staged is None or path not in staged:
        raise ValueError("Publication stage has no original binding.")
    _, _, _, _, fingerprint, digest = staged[path]
    evidence = _scope_get(_STAGE_EVIDENCE)
    if (
        evidence is None
        or path not in evidence
        or stage_fingerprint(path) != fingerprint
        or _bound_file_evidence(path) != evidence[path][0]
        or evidence[path][0][2] != digest
    ):
        raise ValueError("Publication stage content or identity changed.")
    return fingerprint, digest


def _require_output_destination(path: Path) -> None:
    """A retained child is readable evidence and never an output destination."""
    if _STAGE_NAME.fullmatch(path.parent.name):
        raise ValueError(
            "Private retention control records and payloads cannot be an output destination."
        )
    publication_location(path)


def _frozen_access_fingerprint(info, acl, attrs):
    digest = hashlib.sha256(b"ghra-access-metadata-v2\0")
    digest.update(
        struct.pack(">QQQ", info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))
    )
    values = [b"0" if acl is None else b"1" + acl]
    for key, value in attrs:
        values.extend((key, value))
    for value in values:
        digest.update(len(value).to_bytes(8, "big"))
        digest.update(value)
    return digest.hexdigest()


def _freeze_replacement_metadata(path: Path):
    """Capture bounded access-control bytes from one verified writable file."""
    from github_repo_auditor.replacement_metadata import (
        ReplacementMetadata,
        _darwin_acl_bytes,
        _darwin_xattrs,
        _identity,
        _require_replaceable,
        access_metadata_fingerprint,
    )

    name, parent = publication_location(path)
    if parent is None:
        raise ValueError("A pinned publication directory is required.")
    try:
        fd = os.open(name, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        _require_replaceable(info, fd)
        libc = ctypes.CDLL(None, use_errno=True)
        acl = _darwin_acl_bytes(libc, fd)
        attrs = tuple(sorted(_darwin_xattrs(libc, fd).items()))
        access = _frozen_access_fingerprint(info, acl, attrs)
        if access_metadata_fingerprint(fd) != access:
            raise ValueError("Publication metadata changed while capturing.")
        if _identity(os.fstat(fd)) != _identity(info) or _identity(
            os.stat(name, dir_fd=parent, follow_symlinks=False)
        ) != _identity(info):
            raise ValueError("Publication metadata changed while capturing.")
        return ReplacementMetadata(_identity(info), access), acl, attrs
    finally:
        os.close(fd)


def _frozen_metadata_size(snapshot) -> int:
    if snapshot is None:
        return 0
    _, acl, attrs = snapshot
    return len(acl or b"") + sum(len(key) + len(value) for key, value in attrs)


def _apply_frozen_metadata(fd: int, snapshot) -> None:
    """Apply only the captured metadata, then verify the resulting controls."""
    from github_repo_auditor.replacement_metadata import access_metadata_fingerprint

    metadata, acl, attrs = snapshot
    _, _, uid, gid, mode, *_ = metadata.identity
    current = os.fstat(fd)
    if (current.st_uid, current.st_gid) != (uid, gid):
        os.fchown(fd, uid, gid)
    os.fchmod(fd, stat.S_IMODE(mode))
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        if acl is not None:
            copy = libc.acl_copy_int
            copy.argtypes = (ctypes.c_void_p,)
            copy.restype = ctypes.c_void_p
            buffer = ctypes.create_string_buffer(acl)
            native = copy(buffer)
            if not native:
                raise OSError(ctypes.get_errno(), "Could not restore frozen ACL.")
            try:
                setter = libc.acl_set_fd_np
                setter.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_int)
                setter.restype = ctypes.c_int
                if setter(fd, native, 0x100):
                    raise OSError(ctypes.get_errno(), "Could not restore frozen ACL.")
            finally:
                libc.acl_free.argtypes = (ctypes.c_void_p,)
                libc.acl_free(native)
        setter = libc.fsetxattr
        setter.argtypes = (
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_uint32,
            ctypes.c_int,
        )
        setter.restype = ctypes.c_int
        for key, value in attrs:
            buffer = ctypes.create_string_buffer(value)
            if setter(fd, key, buffer, len(value), 0, 0):
                raise OSError(ctypes.get_errno(), "Could not restore frozen attribute.")
    else:
        # The verified backend rejects non-Darwin platforms. This branch permits
        # isolated tests to exercise the same frozen-byte contract.
        if acl is not None:
            raise OSError("Cannot restore frozen ACL on this platform.")
        for key, value in attrs:
            os.setxattr(fd, key, value)
    if access_metadata_fingerprint(fd) != metadata.access:
        raise OSError("Could not preserve frozen file access controls.")


def stage_refresh_bytes(
    target: Path, content: bytes, *, metadata_source: Path | None = None
) -> Path:
    """Admit every new stage under the same home lock as publication."""
    _require_output_destination(target)
    _, parent = publication_location(target)
    if parent is None:
        raise ValueError("A pinned publication directory is required.")
    with _lock_unbound_text_home():
        _guard_pinned_pending_target(target, parent)
        return _stage_refresh_bytes(target, content, metadata_source=metadata_source)


def _stage_refresh_bytes(
    target: Path, content: bytes, *, metadata_source: Path | None = None
) -> Path:
    """Stage bytes in bounded private retention; failures preserve partial state."""
    from github_repo_auditor.replacement_metadata import (
        require_verified_replacement_support,
        verify_replacement_metadata,
        access_metadata_fingerprint,
        require_writable_regular_file,
    )

    require_verified_replacement_support()
    _require_output_destination(target)
    name, parent_fd = publication_location(target)
    if parent_fd is None or not isinstance(name, str):
        raise ValueError("A pinned publication directory is required.")
    publication_exists(target)
    verify_report_destination(target)
    destination = _bound_file_evidence(target)
    for path in ([target] if destination is not None else []) + (
        [metadata_source] if metadata_source is not None else []
    ):
        source_name, source_fd = publication_location(path)
        if source_fd is None or not isinstance(source_name, str):
            raise ValueError("A pinned publication directory is required.")
        info = os.stat(source_name, dir_fd=source_fd, follow_symlinks=False)
        if not info.st_mode & stat.S_IWUSR:
            raise PermissionError("Publication metadata source is read-only.")
        require_writable_regular_file(source_name, dir_fd=source_fd)
    target_snapshot = _freeze_replacement_metadata(target) if destination else None
    source_snapshot = (
        _freeze_replacement_metadata(metadata_source)
        if metadata_source is not None
        else None
    )
    if metadata_source is not None and source_snapshot is None:
        raise OSError("Publication backup metadata is unavailable.")
    target_size = _retained_path_sizes(target)[0] if destination else 0
    target_metadata_size = _frozen_metadata_size(target_snapshot)
    selected_snapshot = (
        source_snapshot if metadata_source is not None else target_snapshot
    )
    incoming_metadata_size = _frozen_metadata_size(selected_snapshot)
    digest = hashlib.sha256(content).hexdigest()
    staged = _new_retention_slot(
        target,
        role="stage",
        incoming_size=len(content),
        incoming_digest=digest,
        destination_evidence=destination,
        destination_size=target_size,
        destination_metadata=target_metadata_size,
        incoming_metadata=incoming_metadata_size,
    )
    private_fd, _, _ = _stage_directory(staged.parent)
    _scope_get(_CREATED_STAGE_DIRS).add(staged.parent)
    fd = None
    try:
        fd = os.open(
            staged.name,
            os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
            dir_fd=private_fd,
        )
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(content)
            stream.flush()
        target_metadata = target_snapshot[0] if target_snapshot is not None else None
        source_metadata = source_snapshot[0] if source_snapshot is not None else None
        if selected_snapshot is not None:
            _apply_frozen_metadata(fd, selected_snapshot)
        if metadata_source is not None:
            source_name, source_fd = publication_location(metadata_source)
            verify_replacement_metadata(source_name, source_metadata, dir_fd=source_fd)
        os.fsync(fd)
        os.fsync(private_fd)
        verify_replacement_metadata(name, target_metadata, dir_fd=parent_fd)
        info = os.fstat(fd)
        created_identity = [
            info.st_dev,
            info.st_ino,
            info.st_uid,
            info.st_gid,
            info.st_mode,
            info.st_nlink,
            info.st_ctime_ns,
        ]
        created_access = access_metadata_fingerprint(fd)
        selected_metadata = (
            source_metadata if metadata_source is not None else target_metadata
        )
        if selected_metadata is not None and created_access != selected_metadata.access:
            raise ValueError("Created publication access controls changed.")
        fingerprint = stage_fingerprint(staged)
        source_evidence = _bound_file_evidence(staged)
        target_evidence = _bound_file_evidence(target)
        if (
            source_evidence is None
            or source_evidence[0] != created_identity
            or source_evidence[1] != created_access
            or fingerprint[2:] != created_identity
            or source_evidence[2] != digest
            or _retained_fd_sizes(fd) != (len(content), incoming_metadata_size)
            or target_evidence != destination
            or (list(target_metadata.identity) if target_metadata else None)
            != (target_evidence[0] if target_evidence else None)
        ):
            raise ValueError("Publication stage or destination changed.")
        _write_retention_record(
            private_fd, "binding.json", {"evidence": source_evidence}
        )
        _scope_get(_STAGED)[staged] = (
            target,
            target_metadata,
            metadata_source,
            source_metadata,
            fingerprint,
            digest,
        )
        _scope_get(_STAGE_EVIDENCE)[staged] = (source_evidence, target_evidence)
        return staged
    except BaseException as error:
        error.add_note("Preserved private publication slot for manual reconciliation.")
        raise
    finally:
        if fd is not None:
            os.close(fd)


def _move_unbound_no_clobber(
    source_fd: int, stage: str, target_fd: int, name: str
) -> None:
    """Move a new file atomically without replacing an existing destination."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        operation, flag = "renameatx_np", 0x00000004
    elif sys.platform == "linux":
        operation, flag = "renameat2", 1
    else:
        raise OSError("Atomic no-clobber text publication is unavailable.")
    try:
        rename = getattr(libc, operation)
    except AttributeError as error:
        raise OSError("Atomic no-clobber text publication is unavailable.") from error
    rename.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    rename.restype = ctypes.c_int
    if rename(source_fd, os.fsencode(stage), target_fd, os.fsencode(name), flag):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _move_new_text_stage(parent_fd: int, stage: str, name: str) -> None:
    _move_unbound_no_clobber(parent_fd, stage, parent_fd, name)


def _text_stage_name(name: str) -> str:
    key = unicodedata.normalize("NFD", name).casefold()
    return ".ghra-text-" + hashlib.sha256(os.fsencode(key)).hexdigest()


def _create_unbound_text(
    parent_fd: int, name: str, content: bytes, verify_parent, *, parent: Path
) -> None:
    """Install a new private file without replacing an existing entry."""
    if len(content) > RETENTION_MAX_BYTES:
        raise ValueError("Private text stage exceeds its size limit.")
    # A failed attempt leaves at most one private stage for this destination.
    temporary = _text_stage_name(name)
    _guard_unbound_retention_target(parent_fd, temporary)
    _guard_unbound_pending_target(parent / temporary, parent_fd)
    try:
        fd = os.open(
            temporary,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent_fd,
        )
    except FileExistsError as error:
        error.add_note(f"Private text stage {temporary} requires manual handling.")
        raise
    installed = False
    try:
        _require_private_new_text(fd)
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(content)
            stream.flush()
        os.fsync(fd)
        if not os.path.samestat(
            os.fstat(fd), os.stat(temporary, dir_fd=parent_fd, follow_symlinks=False)
        ):
            raise ValueError("Private text stage changed.")
        _require_private_new_text(fd)
        verify_parent()
        _move_new_text_stage(parent_fd, temporary, name)
        installed = True
        if not os.path.samestat(
            os.fstat(fd), os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        ):
            raise RefreshOutputUncertain("New text publication identity changed.")
        info = os.fstat(fd)
        if info.st_size != len(content):
            raise ValueError("New text publication size changed.")
        offset = 0
        while offset < len(content):
            chunk = os.pread(fd, min(1024 * 1024, len(content) - offset), offset)
            if not chunk or chunk != content[offset : offset + len(chunk)]:
                raise ValueError("New text publication content changed.")
            offset += len(chunk)
        if os.fstat(fd).st_ctime_ns != info.st_ctime_ns:
            raise ValueError("New text publication changed during verification.")
        _require_private_new_text(fd)
        os.fsync(parent_fd)
        verify_parent()
        if (
            not os.path.samestat(
                os.fstat(fd), os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            )
            or os.fstat(fd).st_ctime_ns != info.st_ctime_ns
        ):
            raise ValueError("New text publication changed during synchronization.")
    except BaseException as error:
        if installed:
            raise RefreshOutputUncertain(
                "New text publication outcome is uncertain; preserve the target."
            ) from error
        error.add_note(
            f"Preserve any remaining private text stage {temporary} for manual handling."
        )
        raise
    finally:
        os.close(fd)


def _require_private_new_text(fd: int) -> None:
    """Require descriptor-proven owner-only access before writing report bytes."""
    if sys.platform == "darwin":
        from github_repo_auditor.replacement_metadata import require_private_access

        require_private_access(fd, directory=False)
        return
    if sys.platform != "linux":
        raise OSError("Private text file access cannot be verified on this platform.")
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise OSError("Private text file has unsafe ownership or permissions.")
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        fstatfs = libc.fstatfs
    except AttributeError as error:
        raise OSError("Private text filesystem cannot be verified.") from error
    fstatfs.argtypes = (ctypes.c_int, ctypes.c_void_p)
    fstatfs.restype = ctypes.c_int
    buffer = (ctypes.c_long * 32)()
    if fstatfs(fd, ctypes.byref(buffer)):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    # Local Linux filesystems with POSIX mode and ACL semantics.
    if buffer[0] & 0xFFFFFFFF not in {0xEF53, 0x01021994, 0x58465342, 0x9123683E}:
        raise OSError("Private text filesystem cannot be verified.")
    try:
        os.getxattr(fd, "system.posix_acl_access")
    except OSError as error:
        if error.errno != errno.ENODATA:
            raise
    else:
        raise OSError("Private text file must not have an access ACL.")
    if (
        not os.path.samestat(info, os.fstat(fd))
        or os.fstat(fd).st_ctime_ns != info.st_ctime_ns
    ):
        raise OSError("Private text file changed during access verification.")


def _verify_requested_parent(requested: Path, resolved: Path, parent_fd: int) -> None:
    """Re-resolve the original spelling against the held physical parent."""
    if requested.resolve(strict=False) != resolved or not os.path.samestat(
        os.fstat(parent_fd), os.stat(resolved.parent, follow_symlinks=False)
    ):
        raise ValueError("Text publication parent changed.")


def write_refresh_text(path: Path, content: str) -> None:
    """Publish text atomically, retaining existing files before replacement."""
    if _scope_get(_REFRESH) is not None:
        write_pinned_refresh_text(path, content)
        return
    encoded = content.encode("utf-8")
    resolved = path.resolve(strict=False)
    with _lock_unbound_text_home(), _pin_unbound_parent(resolved) as parent_fd:
        try:
            named = os.stat(resolved.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            _guard_unbound_retention_target(parent_fd, resolved.name)
            _guard_unbound_pending_target(resolved, parent_fd)

            def verify_parent():
                _verify_requested_parent(path, resolved, parent_fd)

            _create_unbound_text(
                parent_fd, resolved.name, encoded, verify_parent, parent=resolved.parent
            )
            return
        if not stat.S_ISREG(named.st_mode):
            raise ValueError("Text publication requires a regular file.")
        fd = os.open(
            resolved.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent_fd
        )
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or _file_identity(
                named
            ) != _file_identity(opened):
                raise ValueError("Text publication file changed.")
            _guard_unbound_retention_target(parent_fd, resolved.name, leaf_fd=fd)
            with _pin_detached_text_output(resolved.parent, parent_fd):
                _retention_vault()  # Reuse the held home lock and pin the vault.

                def verify_original():
                    _verify_requested_parent(path, resolved, parent_fd)
                    current = os.stat(
                        resolved.name, dir_fd=parent_fd, follow_symlinks=False
                    )
                    if _file_identity(os.fstat(fd)) != _file_identity(
                        named
                    ) or _file_identity(current) != _file_identity(named):
                        raise ValueError("Text publication file changed.")

                verify_original()
                target = Path(resolved.name)
                observed = _bound_file_evidence(target)
                if observed is None or observed[0] != _file_identity(named):
                    raise ValueError("Text publication file changed.")
                staged = stage_refresh_bytes(target, encoded)
                binding = publication_replace(
                    staged, target, verify_authority=verify_original
                )
                try:
                    _verify_requested_parent(path, resolved, parent_fd)
                    if binding is None or _bound_file_evidence(target) != (
                        binding[0],
                        binding[1],
                        hashlib.sha256(encoded).hexdigest(),
                    ):
                        raise ValueError("Installed text publication changed.")
                except (OSError, ValueError, RuntimeError) as error:
                    raise RefreshOutputUncertain(
                        "Text publication outcome is uncertain; preserve the target."
                    ) from error
        finally:
            os.close(fd)


def write_pinned_refresh_text(path: Path, content: str) -> None:
    """Publish text only through the pinned output directory."""
    require_refresh_directory()
    if path.is_absolute() or path.parent != Path(".") or path.name in {"", ".", ".."}:
        raise ValueError("Bound refresh output must be a direct directory child.")
    staged = stage_refresh_bytes(path, content.encode("utf-8"))
    replace_refresh_and_sync(staged, path)


def _verify_published_slot(source: Path, displaced) -> None:
    """Refuse a recreated or changed payload after publication and sync."""
    actual = _bound_file_evidence(source)
    if (displaced is None and actual is not None) or (
        displaced is not None and not _same_renamed_evidence(actual, displaced)
    ):
        raise ValueError("Published private retention changed.")
    resolve_retained_slot(retained_slot_id(source), target=None, role="stage")


def replace_refresh_and_sync(
    staged: Path, path: Path, *, verify_authority=None
) -> tuple[list[int], str]:
    """Publish a staged output, classifying failures after replacement."""
    bindings = _scope_get(_STAGED)
    if (
        _scope_get(_REFRESH) is None
        or bindings is None
        or staged not in bindings
        or publication_key(bindings[staged][0]) != publication_key(path)
    ):
        raise ValueError("Publication stage has no matching active binding.")
    verified_stage_binding(staged)
    displaced = _scope_get(_STAGE_EVIDENCE)[staged][1]
    digest = bindings[staged][-1]
    replaced = False
    try:
        binding = publication_replace(staged, path, verify_authority=verify_authority)
        replaced = True
        if binding is None:
            raise ValueError("Bound publication did not return a verified binding.")
        publication_sync(path.parent)
        _verify_published_slot(staged, displaced)
        if _bound_file_evidence(path) != (binding[0], binding[1], digest):
            raise ValueError("Installed publication changed during synchronization.")
        verify_bound_report_input()
        return binding
    except BaseException as error:
        if (
            replaced
            and isinstance(error, Exception)
            and not isinstance(error, RefreshOutputUncertain)
        ):
            raise RefreshOutputUncertain(
                "Refresh output durability is uncertain."
            ) from error
        if not replaced and not isinstance(error, RefreshOutputUncertain):
            try:
                publication_unlink(staged)
            except (OSError, ValueError) as cleanup_error:
                error.add_note(f"Reconcile publication stage {staged}: {cleanup_error}")
        raise


def publication_key(path: Path):
    """Identify a logical child by its pinned parent, independent of spelling."""
    name, fd = publication_location(path)
    if fd is None:
        return str(path)
    parent = os.fstat(fd)
    return parent.st_dev, parent.st_ino, name


def capture_publication_binding(path: Path, *, max_bytes: int | None = None):
    """Capture a pinned file's bytes, identity and access controls, including absence."""
    identity = publication_file_identity(path)
    if identity is None:
        return (None, None, None)
    content = publication_read(path, max_bytes=max_bytes)
    access = publication_access_fingerprint(path)
    if publication_file_identity(path) != identity:
        raise ValueError("Publication input changed during observation.")
    return (identity, access, content)


def verify_publication_binding(path: Path, binding) -> None:
    identity, access, content = binding
    if publication_file_identity(path) != identity:
        raise ValueError("Publication input or output changed.")
    if identity is None:
        return
    if (
        content is None
        or publication_read(path, max_bytes=len(content)) != content
        or publication_access_fingerprint(path) != access
        or publication_file_identity(path) != identity
    ):
        raise ValueError("Publication input or output changed.")


def _publication_content_digest(path: Path, limit: int):
    """Read a bounded digest through the pinned parent without collecting bytes."""
    name, parent = publication_location(path)
    if parent is None:
        raise ValueError("A pinned publication directory is required.")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        identity, size, digest = _held_regular_digest(fd, max_bytes=limit)
        current_name, current_parent = publication_location(path)
        if (
            current_parent is None
            or current_name != name
            or not os.path.samestat(os.fstat(parent), os.fstat(current_parent))
            or _file_identity(os.stat(name, dir_fd=parent, follow_symlinks=False))
            != identity
        ):
            raise ValueError("Publication input or output changed.")
        return size, digest
    finally:
        os.close(fd)


def _expected_binding_evidence(binding):
    """Convert a caller's full binding to an equivalent streaming comparison."""
    identity, access, content = binding
    if identity is None:
        if access is not None or content is not None:
            raise ValueError("Invalid publication binding.")
        return None
    if access is None or not isinstance(content, bytes):
        raise ValueError("Invalid publication binding.")
    return identity, access, hashlib.sha256(content).hexdigest()


def publish_refresh_outputs(
    outputs: list[tuple[Path, bytes, Path | None]],
    *,
    expected_inputs: dict[Path, bytes | None] | None = None,
    expected_destinations: dict[Path, object] | None = None,
) -> None:
    """Stage a bound group after admitting its complete retention cost."""
    if _scope_get(_REFRESH) is None:
        raise ValueError("A pinned refresh is required.")
    keyed_outputs = {}
    spellings = {}

    def checked_key(path):
        key = publication_key(path)
        comparison = (*key[:2], unicodedata.normalize("NFD", key[2]).casefold())
        previous = spellings.setdefault(comparison, key)
        if previous != key:
            raise ValueError("Duplicate or conflicting publication aliases.")
        return key

    for target, content, metadata_source in outputs:
        _require_output_destination(target)
        key = checked_key(target)
        if key in keyed_outputs:
            raise ValueError("Duplicate publication output.")
        keyed_outputs[key] = (target, content, metadata_source)

    for key, (_, _, metadata_source) in keyed_outputs.items():
        if metadata_source is not None:
            source_key = checked_key(metadata_source)
            if source_key != key and source_key in keyed_outputs:
                raise ValueError("Publication metadata depends on another output.")

    def keyed_bindings(bindings, convert):
        result = {}
        for path, binding in (bindings or {}).items():
            key = checked_key(path)
            value = convert(binding)
            if key in result and result[key][1] != value:
                raise ValueError("Duplicate or conflicting publication aliases.")
            result[key] = (path, value)
        return result

    def input_digest(content):
        return (
            None
            if content is None
            else (len(content), hashlib.sha256(content).hexdigest())
        )

    inputs = keyed_bindings(expected_inputs, input_digest)
    destinations = keyed_bindings(expected_destinations, _expected_binding_evidence)

    def verify_inputs():
        for path, expected in inputs.values():
            if expected is None:
                if publication_exists(path):
                    raise ValueError("Refresh input changed before publication.")
            elif (
                not publication_exists(path)
                or _publication_content_digest(path, expected[0]) != expected
            ):
                raise ValueError("Refresh input changed before publication.")

    def verify_destinations():
        for path, evidence in destinations.values():
            if _bound_file_evidence(path) != evidence:
                raise ValueError("Publication input or output changed.")

    # The vault pins the common home lock through the entire refresh scope.
    # No payload or predecessor content is collected during admission.
    metadata_bindings = {}
    if keyed_outputs:
        from github_repo_auditor.replacement_metadata import (
            require_private_access,
            require_replacement_mount,
            require_writable_regular_file,
        )

        _, root_fd = _retention_vault()
        count, used = _retention_usage(root_fd)
        if count + len(keyed_outputs) > RETENTION_MAX_SLOTS:
            raise ValueError("Private retention capacity exceeded.")
        for target, _, _ in keyed_outputs.values():
            _require_target_unencumbered(target)
        for key, (target, _, _) in keyed_outputs.items():
            if key not in destinations:
                destinations[key] = (target, _bound_file_evidence(target))
        total = 0
        for key, (target, content, metadata_source) in keyed_outputs.items():
            name, parent = publication_location(target)
            if parent is None or not isinstance(name, str):
                raise ValueError("A pinned publication directory is required.")
            require_replacement_mount(parent)
            require_private_access(parent, directory=True, parent=True)
            if os.fstat(parent).st_dev != os.fstat(root_fd).st_dev:
                raise ValueError("Private retention must share the publication volume.")
            destination = destinations[key][1]
            for path in ([target] if destination is not None else []) + (
                [metadata_source] if metadata_source is not None else []
            ):
                source_name, source_fd = publication_location(path)
                if source_fd is None or not isinstance(source_name, str):
                    raise ValueError("A pinned publication directory is required.")
                info = os.stat(source_name, dir_fd=source_fd, follow_symlinks=False)
                if not info.st_mode & stat.S_IWUSR:
                    raise PermissionError("Publication metadata source is read-only.")
                require_writable_regular_file(source_name, dir_fd=source_fd)
            target_snapshot = (
                _freeze_replacement_metadata(target) if destination else None
            )
            if destination is not None and (
                target_snapshot is None
                or list(target_snapshot[0].identity) != destination[0]
            ):
                raise ValueError("Publication destination changed.")
            source_snapshot = (
                _freeze_replacement_metadata(metadata_source)
                if metadata_source is not None
                else None
            )
            if metadata_source is not None and source_snapshot is None:
                raise OSError("Publication backup metadata is unavailable.")
            selected = (
                source_snapshot if metadata_source is not None else target_snapshot
            )
            target_size = (
                _retained_path_sizes(target)[0] if destination is not None else 0
            )
            total += (
                _RETENTION_OVERHEAD
                + len(content)
                + target_size
                + _frozen_metadata_size(target_snapshot)
                + _frozen_metadata_size(selected)
            )
            metadata_bindings[key] = (
                (target, target_snapshot[0] if target_snapshot else None),
                (metadata_source, source_snapshot[0] if source_snapshot else None),
            )
        if used + total > RETENTION_MAX_BYTES:
            raise ValueError("Private retention capacity exceeded.")

    def verify_metadata():
        from github_repo_auditor.replacement_metadata import verify_replacement_metadata

        for pair in metadata_bindings.values():
            for path, expected in pair:
                if path is not None:
                    name, parent = publication_location(path)
                    verify_replacement_metadata(name, expected, dir_fd=parent)

    staged = []
    published = False
    installed = []
    published_slots = []

    def verify_authority():
        verify_inputs()
        verify_destinations()
        verify_metadata()
        for target, evidence in installed:
            if _bound_file_evidence(target) != evidence:
                raise ValueError("Installed publication changed.")
        for source, displaced in published_slots:
            _verify_published_slot(source, displaced)

    try:
        verify_authority()
        for key, (target, content, metadata_source) in keyed_outputs.items():
            verify_authority()
            staged.append(
                (
                    key,
                    stage_refresh_bytes(
                        target, content, metadata_source=metadata_source
                    ),
                )
            )
        for key, source in staged:
            verify_authority()
            target, content, _ = keyed_outputs[key]
            displaced = _scope_get(_STAGE_EVIDENCE)[source][1]
            identity, access = replace_refresh_and_sync(
                source, target, verify_authority=verify_authority
            )
            published_slots.append((source, displaced))
            published = True
            digest = hashlib.sha256(content).hexdigest()
            installed.append((target, (identity, access, digest)))
            destinations.pop(key, None)
            metadata_bindings.pop(key, None)
            if key in inputs:
                inputs[key] = (inputs[key][0], (len(content), digest))
        verify_authority()
    except (OSError, ValueError, RuntimeError) as error:
        if published and not isinstance(error, RefreshOutputUncertain):
            raise RefreshOutputUncertain(
                "A refresh output was published but the group is incomplete."
            ) from error
        if not isinstance(error, RefreshOutputUncertain):
            for _, source in staged:
                if source not in (_scope_get(_STAGED) or {}):
                    continue
                try:
                    publication_unlink(source)
                except (OSError, ValueError) as cleanup_error:
                    error.add_note(
                        f"Reconcile publication stage {source}: {cleanup_error}"
                    )
        raise


def validate_refresh_output_tree() -> None:
    """Refuse linked output entries before legacy report writers run."""
    if _scope_get(_REFRESH) is None:
        return
    require_refresh_directory()
    count = 0

    def directory_identity(info):
        return info.st_dev, info.st_ino, info.st_mode, info.st_ctime_ns

    def walk(fd, depth):
        nonlocal count
        if depth > 8:
            raise ValueError("Bound refresh output exceeds the directory depth limit.")
        initial = directory_identity(os.fstat(fd))
        with os.scandir(fd) as entries:
            for entry in entries:
                count += 1
                if count > 20000:
                    raise ValueError("Bound refresh output exceeds the entry limit.")
                info = os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    child = os.open(
                        entry.name,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=fd,
                    )
                    try:
                        expected = directory_identity(info)
                        if directory_identity(os.fstat(child)) != expected:
                            raise ValueError("Bound refresh directory changed.")
                        walk(child, depth + 1)
                        if (
                            directory_identity(
                                os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
                            )
                            != expected
                        ):
                            raise ValueError("Bound refresh directory changed.")
                    finally:
                        os.close(child)
                elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError(
                        "Bound refresh refuses linked or nonregular output."
                    )
        if directory_identity(os.fstat(fd)) != initial:
            raise ValueError("Bound refresh directory changed.")

    walk(_scope_get(_REFRESH)[1], 0)
    require_refresh_directory()


def require_refresh_destination(path: Path) -> None:
    """Refuse linked workspace destinations in a bound publication."""
    if _scope_get(_REFRESH) is None or not path.is_absolute():
        return
    require_refresh_directory()
    if path.resolve() != path:
        raise ValueError("Bound refresh requires canonical nonlinked destinations.")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Bound refresh refuses linked or nonregular destinations.")


_WORKSPACE = ContextVar("refresh_workspace_directory", default=None)


@_leased_scope
@contextmanager
def pin_refresh_workspace(path: Path, *, registry=None, report=None, legacy=None):
    """Pin the two compatibility outputs alongside the reviewed output directory."""
    if _scope_get(_REFRESH) is None:
        yield
        return
    if not path.is_absolute() or str(path.resolve(strict=True)) != str(path):
        raise ValueError("Bound refresh requires a canonical workspace directory.")
    expected_registry = path / "project-registry.md"
    expected_report = path / "PORTFOLIO-AUDIT-REPORT.md"
    if (
        registry is not None
        and registry != expected_registry
        or report is not None
        and report != expected_report
        or legacy is not None
        and legacy != expected_registry
    ):
        raise ValueError("Bound refresh requires the standard workspace output paths.")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    token = None
    try:
        from github_repo_auditor.replacement_metadata import require_replacement_mount

        require_replacement_mount(fd)
        identity = _descriptor_identity(fd)
        if local_project_identity(str(path)) != identity:
            raise ValueError("Refresh workspace directory identity changed.")
        token = _WORKSPACE.set((path, fd, identity))
        require_refresh_workspace()
        # Validate both existing destinations before reading or publishing either.
        publication_exists(expected_registry)
        publication_exists(expected_report)
        yield
    finally:
        if token is not None:
            _WORKSPACE.reset(token)
        os.close(fd)


def refresh_workspace():
    return _scope_get(_WORKSPACE)


def require_refresh_workspace() -> None:
    pin = _scope_get(_WORKSPACE)
    if pin is not None:
        path, fd, identity = pin
        if (
            _descriptor_identity(fd) != identity
            or local_project_identity(str(path)) != identity
        ):
            raise ValueError("Refresh workspace directory identity changed.")


def publication_location(path: Path) -> tuple[str | Path, int | None]:
    output = _scope_get(_REFRESH)
    if output is None:
        return path, None
    require_refresh_directory()
    require_refresh_workspace()
    require_refresh_history()
    if _STAGE_NAME.fullmatch(path.parent.name):
        if path.name != "payload":
            raise ValueError(
                "Private retention control records are not publication targets."
            )
        fd, _, _ = _stage_directory(path.parent)
        return path.name, fd
    history = _scope_get(_HISTORY)
    if (
        history is not None
        and path.parent == Path("history")
        and path.name not in {"", ".", ".."}
    ):
        return path.name, history[0]
    if path.parent == Path(".") and not path.is_absolute():
        return path.name, output[1]
    if path.is_absolute() and path.parent == output[0]:
        return path.name, output[1]
    workspace = _scope_get(_WORKSPACE)
    if (
        workspace is not None
        and path.is_absolute()
        and path.parent == workspace[0]
        and (
            path.name in {"project-registry.md", "PORTFOLIO-AUDIT-REPORT.md"}
            or re.fullmatch(
                r"\.(?:project-registry\.md|PORTFOLIO-AUDIT-REPORT\.md)\.[0-9a-f]{32}\.tmp",
                path.name,
            )
        )
    ):
        return path.name, workspace[1]
    raise ValueError("Publication path is outside the pinned directories.")


def publication_exists(path: Path) -> bool:
    if _scope_get(_REFRESH) is not None:
        require_refresh_directory()
        require_refresh_workspace()
        require_refresh_history()
    name, fd = publication_location(path)
    if fd is None:
        return path.exists()
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Bound refresh refuses linked or nonregular destinations.")
    return True


def publication_read(path: Path, *, max_bytes: int | None = None) -> bytes:
    if max_bytes is not None and max_bytes < 0:
        raise ValueError("Publication size limit must be nonnegative.")
    name, fd = publication_location(path)
    if fd is None:
        if max_bytes is None:
            return path.read_bytes()
        with path.open("rb") as stream:
            content = stream.read(max_bytes + 1)
        if len(content) > max_bytes:
            raise ValueError("Bound refresh input exceeds its size limit.")
        return content
    opened = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        info = os.fstat(opened)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Bound refresh refuses linked or nonregular destinations.")
        if max_bytes is not None and info.st_size > max_bytes:
            raise ValueError("Bound refresh input exceeds its size limit.")
        with os.fdopen(opened, "rb", closefd=False) as stream:
            content = stream.read() if max_bytes is None else stream.read(max_bytes + 1)
        after = os.fstat(opened)
        if (info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_ctime_ns,
        ) or (max_bytes is not None and len(content) > max_bytes):
            raise ValueError("Bound refresh input changed or exceeded its size limit.")
        current_name, current_fd = publication_location(path)
        if (
            current_fd is None
            or current_name != name
            or _descriptor_identity(current_fd) != _descriptor_identity(fd)
        ):
            raise ValueError("Bound refresh input parent changed.")
        named = os.stat(current_name, dir_fd=current_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(named.st_mode)
            or named.st_nlink != 1
            or (named.st_dev, named.st_ino, named.st_size, named.st_ctime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_ctime_ns)
        ):
            raise ValueError("Bound refresh input changed or exceeded its size limit.")
        final_name, final_fd = publication_location(path)
        if (
            final_fd is None
            or final_name != name
            or _descriptor_identity(final_fd) != _descriptor_identity(fd)
        ):
            raise ValueError("Bound refresh input parent changed.")
        return content
    finally:
        os.close(opened)


def _retire_private_file(path: Path, expected, *, renamed: bool = False) -> None:
    """Verify and preserve a private file for manual cleanup."""
    if not _STAGE_NAME.fullmatch(path.parent.name):
        raise ValueError("A private publication stage is required.")
    fd, _, _ = _stage_directory(path.parent)
    actual = _bound_file_evidence(path)
    if not (
        _same_renamed_evidence(actual, expected) if renamed else actual == expected
    ):
        raise ValueError("Changed publication stage must be preserved.")
    _stage_directory(path.parent)
    os.fsync(fd)


def _verified_file_replace(
    source: Path,
    target: Path,
    *,
    fingerprint,
    digest,
    access,
    destination_evidence,
    verify_destination=None,
) -> tuple[list[int], str]:
    """Install a verified stage without discarding an unverified destination."""
    if _scope_get(_REFRESH) is None or not _STAGE_NAME.fullmatch(source.parent.name):
        raise ValueError("A pinned private publication stage is required.")
    _require_output_destination(target)
    resolve_retained_slot(retained_slot_id(source), target=target, role="stage")
    source_name, source_fd = publication_location(source)
    target_name, target_fd = publication_location(target)
    if source_fd is None or target_fd is None or fingerprint is None:
        raise ValueError("Publication requires a pinned stage.")
    if stage_fingerprint(source) != fingerprint:
        raise ValueError("Publication stage parent or file identity changed.")
    incoming = _bound_file_evidence(source)
    if (
        incoming is None
        or incoming[0] != fingerprint[2:]
        or incoming[1:] != (access, digest)
    ):
        raise ValueError("Publication stage content or access changed.")
    if _bound_file_evidence(target) != destination_evidence:
        raise ValueError("Publication destination changed before replacement.")
    if verify_destination is not None:
        verify_destination()
    _stage_directory(source.parent)
    if destination_evidence is None:
        record_snapshot = _record_retention_intent(
            source, target, mode="exclusive", evidence=None
        )
    else:
        record_snapshot = _record_retention_intent(
            source,
            target,
            mode="exchange",
            evidence=destination_evidence,
            sizes=_retained_path_sizes(target),
        )
    _require_target_unencumbered(target)
    if (
        _bound_file_evidence(source) != incoming
        or _bound_file_evidence(target) != destination_evidence
    ):
        raise ValueError("Publication changed before replacement.")
    if verify_destination is not None:
        verify_destination()
    _require_pre_effect_records(source, target, "stage", record_snapshot)
    record = _slot_record(_stage_directory(source.parent)[0], source.parent.name)
    if (
        _bound_file_evidence(source) != incoming
        or _bound_file_evidence(target) != destination_evidence
    ):
        raise ValueError("Publication changed before replacement.")
    _require_retention_target(record, target, private=True)
    replaced = False
    try:
        _rename_bound_stage(
            source_name,
            source_fd,
            target_name,
            target_fd,
            exchange=destination_evidence is not None,
        )
        replaced = True
        mark_refresh_report_outputs_started()
        if destination_evidence is not None:
            _require_moved_payload_budget(source)
        # Keep a displaced file in the private stage until both directories and
        # both file bindings have been verified. Never reverse an uncertain swap.
        os.fsync(source_fd)
        os.fsync(target_fd)
        installed = _bound_file_evidence(target)
        if not _same_renamed_evidence(installed, incoming):
            raise ValueError("Installed publication changed.")
        displaced = _bound_file_evidence(source)
        if destination_evidence is None:
            if displaced is not None:
                raise ValueError("Unexpected entry in retired publication stage.")
        else:
            if not _same_renamed_evidence(displaced, destination_evidence):
                raise ValueError("Displaced publication changed; preserve both files.")
            _retire_private_file(source, destination_evidence, renamed=True)
        _remove_empty_stage_directory(source.parent)
        _complete_verified_retention(source, target)
        _verify_published_slot(source, destination_evidence)
        if not _same_renamed_evidence(_bound_file_evidence(target), incoming):
            raise ValueError("Installed publication changed during synchronization.")
        _record_verified_destination(target, installed[0])
        return installed[0], installed[1]
    except (OSError, ValueError, RuntimeError) as error:
        if replaced:
            raise RefreshOutputUncertain(
                "Publication outcome is uncertain; preserve the target and stage."
            ) from error
        raise


def _replace_unbound_publication(source: Path, target: Path) -> None:
    """Move new files exclusively; retain verified predecessors for replacements."""
    if source.name in {"", ".", ".."} or target.name in {"", ".", ".."}:
        raise ValueError("Publication requires file names.")
    source_parent = source.parent.resolve(strict=True)
    target_parent = target.parent.resolve(strict=True)
    source_path = source_parent / source.name
    target_path = target_parent / target.name
    with (
        _lock_unbound_text_home(),
        _pin_unbound_parent(source) as source_fd,
        _pin_unbound_parent(target) as target_fd,
    ):

        def verify_parents():
            _verify_requested_parent(source, source_path, source_fd)
            _verify_requested_parent(target, target_path, target_fd)

        verify_parents()
        _guard_unbound_pending_target(source_path, source_fd)
        _guard_unbound_pending_target(target_path, target_fd)
        fd = os.open(
            source.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=source_fd
        )
        try:
            original = os.fstat(fd)
            if not stat.S_ISREG(original.st_mode) or original.st_nlink != 1:
                raise ValueError("Publication requires a single-link regular source.")

            def verify_source():
                verify_parents()
                named = os.stat(source.name, dir_fd=source_fd, follow_symlinks=False)
                current = os.fstat(fd)
                if (
                    _file_identity(current) != _file_identity(original)
                    or _file_identity(named) != _file_identity(original)
                    or current.st_size != original.st_size
                ):
                    raise ValueError("Publication source changed.")

            try:
                target_info = os.stat(
                    target.name, dir_fd=target_fd, follow_symlinks=False
                )
            except FileNotFoundError:
                target_info = None
            if target_info is None:
                source_binding = _held_regular_digest(fd)
                if source_binding[0] != _file_identity(original):
                    raise ValueError("Publication source changed.")
                os.fsync(fd)
                verify_source()
                if _held_regular_digest(fd) != source_binding:
                    raise ValueError("Publication source changed.")
                verify_source()
                _move_unbound_no_clobber(source_fd, source.name, target_fd, target.name)
                try:
                    os.fsync(source_fd)
                    os.fsync(target_fd)
                    _verify_requested_parent(target, target_path, target_fd)
                    installed = _held_regular_digest(fd)
                    named = os.stat(
                        target.name, dir_fd=target_fd, follow_symlinks=False
                    )
                    if (
                        installed[0][:6] != source_binding[0][:6]
                        or installed[1:] != source_binding[1:]
                        or _file_identity(named) != installed[0]
                    ):
                        raise ValueError("Installed publication changed.")
                except (OSError, ValueError, RuntimeError) as error:
                    raise RefreshOutputUncertain(
                        "Publication outcome is uncertain; preserve the target."
                    ) from error
                return
            if (
                not stat.S_ISREG(target_info.st_mode)
                or os.path.samestat(original, target_info)
                or not os.path.samestat(os.fstat(source_fd), os.fstat(target_fd))
            ):
                raise ValueError(
                    "Replacement requires distinct files in one directory."
                )
            with _pin_detached_text_output(target_parent, target_fd):
                _, root_fd = _retention_vault()
                source_name, target_name = Path(source.name), Path(target.name)
                source_evidence = _bound_file_evidence(source_name)
                target_evidence = _bound_file_evidence(target_name)
                if (
                    source_evidence is None
                    or target_evidence is None
                    or source_evidence[0] != _file_identity(original)
                    or target_evidence[0] != _file_identity(target_info)
                ):
                    raise ValueError("Publication source or destination changed.")
                target_snapshot = _freeze_replacement_metadata(target_name)
                if target_snapshot is None:
                    raise ValueError("Publication metadata changed.")
                source_size, source_metadata_size = _retained_path_sizes(source_name)
                target_size, _ = _retained_path_sizes(target_name)
                count, used = _retention_usage(root_fd)
                reserve = (
                    2 * _RETENTION_OVERHEAD
                    + 2 * source_size
                    + target_size
                    + 2 * _frozen_metadata_size(target_snapshot)
                    + source_metadata_size
                )
                if (
                    count + 2 > RETENTION_MAX_SLOTS
                    or used + reserve > RETENTION_MAX_BYTES
                ):
                    raise ValueError("Private retention capacity exceeded.")
                content = publication_read(source_name, max_bytes=RETENTION_MAX_BYTES)

                def verify_authority():
                    verify_source()
                    if (
                        _bound_file_evidence(source_name) != source_evidence
                        or _bound_file_evidence(target_name) != target_evidence
                    ):
                        raise ValueError("Publication source or destination changed.")

                verify_authority()
                staged = stage_refresh_bytes(target_name, content)
                binding = publication_replace(
                    staged, target_name, verify_authority=verify_authority
                )
                try:

                    def verify_installed():
                        verify_source()
                        if binding is None or _bound_file_evidence(target_name) != (
                            binding[0],
                            binding[1],
                            source_evidence[2],
                        ):
                            raise ValueError("Installed publication changed.")

                    verify_installed()
                    retire_verified_publication(
                        source_name,
                        identity=source_evidence[0],
                        access=source_evidence[1],
                        digest=source_evidence[2],
                        verify_authority=verify_installed,
                    )
                    _verify_requested_parent(target, target_path, target_fd)
                    if binding is None or _bound_file_evidence(target_name) != (
                        binding[0],
                        binding[1],
                        source_evidence[2],
                    ):
                        raise ValueError("Installed publication changed.")
                except (OSError, ValueError, RuntimeError) as error:
                    raise RefreshOutputUncertain(
                        "Publication outcome is uncertain; preserve both files."
                    ) from error
        finally:
            os.close(fd)


def publication_replace(
    source: Path, target: Path, *, verify_authority=None
) -> tuple[list[int], str] | None:
    if _scope_get(_REFRESH) is None:
        if _STAGE_NAME.fullmatch(source.parent.name):
            raise ValueError("A pinned refresh is required for a private stage.")
        if verify_authority is not None:
            raise ValueError("A pinned refresh is required for publication authority.")
        _replace_unbound_publication(source, target)
        return None
    staged = _scope_get(_STAGED)
    evidence = _scope_get(_STAGE_EVIDENCE)
    if (
        staged is None
        or evidence is None
        or source not in staged
        or source not in evidence
    ):
        raise ValueError("Publication stage has no original binding.")
    (
        expected_target,
        target_metadata,
        metadata_source,
        source_metadata,
        fingerprint,
        digest,
    ) = staged[source]
    if publication_key(expected_target) != publication_key(target):
        raise ValueError("Publication stage belongs to another target.")
    from github_repo_auditor.replacement_metadata import verify_replacement_metadata

    source_evidence, target_evidence = evidence[source]
    target_name, target_fd = publication_location(target)

    def verify_destination():
        verify_bound_report_input()
        if metadata_source is not None:
            name, fd = publication_location(metadata_source)
            verify_replacement_metadata(name, source_metadata, dir_fd=fd)
        verify_replacement_metadata(target_name, target_metadata, dir_fd=target_fd)
        verify_report_destination(target)
        if verify_authority is not None:
            verify_authority()

    binding = _verified_file_replace(
        source,
        target,
        fingerprint=fingerprint,
        digest=digest,
        access=source_evidence[1],
        destination_evidence=target_evidence,
        verify_destination=verify_destination,
    )
    staged.pop(source, None)
    evidence.pop(source, None)
    return binding


def restore_verified_backup(
    source: Path,
    target: Path,
    *,
    fingerprint,
    digest,
    access,
    destination_evidence,
    verify_recovery=None,
):
    """Move a journal-verified backup without discarding an unverified target."""
    if _scope_get(_REFRESH) is None:
        raise ValueError("A pinned refresh is required for recovery.")
    return _verified_file_replace(
        source,
        target,
        fingerprint=fingerprint,
        digest=digest,
        access=access,
        destination_evidence=destination_evidence,
        verify_destination=verify_recovery,
    )


def _require_stage_fingerprint(path: Path, expected) -> None:
    if stage_fingerprint(path) != expected:
        raise ValueError("Publication stage parent or file identity changed.")


def retire_verified_publication(
    path: Path,
    *,
    identity,
    digest,
    access,
    stage_fingerprint=None,
    verify_authority=None,
):
    """Retire an authenticated file through a private, no-clobber quarantine.

    A racing replacement is retained in quarantine for reconciliation. It is
    never deleted or blindly moved back over a newly created destination.
    """
    if (
        _scope_get(_REFRESH) is None
        or identity is None
        or digest is None
        or access is None
    ):
        raise ValueError("A pinned, complete retirement binding is required.")
    is_stage = _STAGE_NAME.fullmatch(path.parent.name) is not None
    if stage_fingerprint is not None:
        if not is_stage:
            raise ValueError("Publication stage parent or file identity changed.")
        _require_stage_fingerprint(path, stage_fingerprint)
    elif is_stage:
        raise ValueError("A journal binding is required to retire a recovered stage.")
    expected = (identity, access, digest)
    if _bound_file_evidence(path) != expected:
        raise ValueError("Publication retirement binding changed.")
    source_name, source_fd = publication_location(path)
    if is_stage:
        # The authenticated payload already has private retention custody.
        # Moving it would invalidate the original slot's durable binding.
        slot = retained_slot_id(path)
        resolve_retained_slot(slot, role="stage")
        fd, root_fd, _ = _stage_directory(path.parent)
        _retention_usage(root_fd)
        names = set(_retention_names(fd, 5))
        records = tuple(
            name
            for name in ("record.json", "binding.json", "intent.json", "complete.json")
            if name in names
        )
        _sync_retention_records(fd, root_fd, records)
        _sync_verified_file(path, expected)
        os.fsync(source_fd)
        os.fsync(root_fd)
        if verify_authority is not None:
            verify_authority()
        resolve_retained_slot(slot, role="stage")
        if _bound_file_evidence(path) != expected:
            raise ValueError("Publication retirement binding changed.")
        return
    size, metadata_size = _retained_path_sizes(path)
    parked = _prepared_retirement(path, expected)
    _require_target_unencumbered(
        path, own_slot=retained_slot_id(parked) if parked is not None else None
    )
    if parked is None:
        parked = _new_retention_slot(
            path,
            role="retirement",
            incoming_size=size,
            incoming_metadata=metadata_size,
            incoming_digest=digest,
        )
        private_fd, _, _ = _stage_directory(parked.parent)
        _write_retention_record(private_fd, "binding.json", {"evidence": expected})
    else:
        private_fd, _, _ = _stage_directory(parked.parent)
    _scope_get(_CREATED_STAGE_DIRS).add(parked.parent)
    record_snapshot = _record_retention_intent(
        parked, path, mode="retirement", evidence=expected, sizes=(size, metadata_size)
    )
    moved = False
    try:
        _require_target_unencumbered(path, own_slot=retained_slot_id(parked))
        if _bound_file_evidence(path) != expected:
            raise ValueError("Publication retirement binding changed.")
        if verify_authority is not None:
            verify_authority()
        _require_pre_effect_records(parked, path, "retirement", record_snapshot)
        record = _slot_record(private_fd, parked.parent.name)
        if _bound_file_evidence(path) != expected:
            raise ValueError("Publication retirement binding changed.")
        _require_retention_target(record, path, private=True)
        checked_fd, _, _ = _stage_directory(parked.parent)
        if not os.path.samestat(os.fstat(checked_fd), os.fstat(private_fd)):
            raise ValueError("Private retention slot changed.")
        _rename_bound_stage(
            source_name, source_fd, parked.name, private_fd, exchange=False
        )
        moved = True
        mark_refresh_report_outputs_started()
        _require_moved_payload_budget(parked)
        os.fsync(source_fd)
        os.fsync(private_fd)
        if not _same_renamed_evidence(_bound_file_evidence(parked), expected):
            raise ValueError("Quarantined publication changed.")
        _retire_private_file(parked, expected, renamed=True)
        _remove_empty_stage_directory(parked.parent)
        if publication_exists(path):
            raise ValueError("Retired publication destination was recreated.")
        _complete_verified_retention(parked, path)
        resolve_retained_slot(retained_slot_id(parked), target=path, role="retirement")
        if not _same_renamed_evidence(_bound_file_evidence(parked), expected):
            raise ValueError("Retired publication changed during synchronization.")
        if publication_exists(path):
            raise ValueError("Retired publication destination was recreated.")
        _record_verified_destination(path, None)
    except (OSError, ValueError, RuntimeError) as error:
        if moved:
            raise RefreshOutputUncertain(
                "Publication retirement is uncertain; preserve private retention."
            ) from error
        error.add_note("Preserved private publication slot for manual reconciliation.")
        raise


def publication_unlink(path: Path) -> None:
    if _scope_get(_REFRESH) is None:
        if _STAGE_NAME.fullmatch(path.parent.name):
            raise ValueError("A pinned refresh is required for a private stage.")
        with _lock_unbound_text_home():
            try:
                parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            except FileNotFoundError:
                return
            try:
                parent = path.parent.resolve(strict=True)
                _guard_unbound_retention_target(parent_fd, path.name)
                _guard_unbound_pending_target(parent / path.name, parent_fd)
                try:
                    os.unlink(path.name, dir_fd=parent_fd)
                except FileNotFoundError:
                    return
            finally:
                os.close(parent_fd)
        return
    staged = _scope_get(_STAGED)
    evidence = _scope_get(_STAGE_EVIDENCE)
    if (
        not _STAGE_NAME.fullmatch(path.parent.name)
        or staged is None
        or path not in staged
        or evidence is None
        or path not in evidence
    ):
        raise ValueError("Only a bound active stage may be unlinked.")
    _, _, _, _, fingerprint, _ = staged[path]
    if stage_fingerprint(path) != fingerprint:
        raise ValueError("Changed publication stage must be preserved.")
    _retire_private_file(path, evidence[path][0])
    _remove_empty_stage_directory(path.parent)
    staged.pop(path, None)
    evidence.pop(path, None)


def publication_sync(directory: Path) -> None:
    output = _scope_get(_REFRESH)
    workspace = _scope_get(_WORKSPACE)
    if output is not None:
        require_refresh_directory()
        require_refresh_workspace()
        require_refresh_history()
        if _STAGE_NAME.fullmatch(directory.name):
            fd, parent_fd, _ = _stage_directory(directory)
            os.fsync(fd)
            os.fsync(parent_fd)
            return
        history = _scope_get(_HISTORY)
        if history is not None and directory == Path("history"):
            os.fsync(history[0])
            return
        if directory == Path(".") or directory == output[0]:
            os.fsync(output[1])
            return
        if workspace is not None and directory == workspace[0]:
            os.fsync(workspace[1])
            return
        raise ValueError("Publication directory is outside the pinned directories.")
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def active_stage_directories() -> set[Path]:
    """Return only private directories created by this refresh."""
    return set(_scope_get(_CREATED_STAGE_DIRS) or ())


def verify_owned_stage_directory(path: Path) -> bool:
    """Verify only an active private slot; checkout entries are never exempted."""
    for owned in active_stage_directories():
        if owned.absolute() != path.absolute():
            continue
        resolve_retained_slot(owned.name.removeprefix(".ghra-publish-"))
        return True
    return False
