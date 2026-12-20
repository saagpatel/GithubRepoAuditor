"""Bounded refresh uses the process's pinned working directory for output I/O."""

from __future__ import annotations

import os
import re
import stat
import hashlib
import ctypes
import sys
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

from github_repo_auditor.local_identity import (
    _descriptor_identity,
    local_project_identity,
)
from github_repo_auditor.queue_directory import parse_output_identity

_REFRESH = ContextVar("refresh_output_directory", default=None)
_STAGED = ContextVar("refresh_staged_metadata", default=None)
_STAGE_EVIDENCE = ContextVar("refresh_stage_evidence", default=None)
_STAGE_DIRS = ContextVar("refresh_stage_directories", default=None)
_CREATED_STAGE_DIRS = ContextVar("refresh_created_stage_directories", default=None)
_HISTORY = ContextVar("refresh_history_directory", default=None)
_RUN_DATE = ContextVar("refresh_run_date", default=None)
_REPORT_EFFECTS = ContextVar("refresh_report_effects", default=None)


class RefreshOutputUncertain(RuntimeError):
    """A replacement occurred but durability could not be confirmed."""


def _utc_today():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).date()


def refresh_run_date():
    return _RUN_DATE.get() or _utc_today()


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


@contextmanager
def guard_refresh_report_outputs(username: str | None = None):
    """Track the legacy report writer's potentially partial output sequence."""
    if _REFRESH.get() is None:
        yield
        return
    from github_repo_auditor.bound_github import BoundOriginViolation

    state = [False, None, {}, None, None, {}]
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
    """Bind existing report destinations before discovery and analysis."""
    state = _REPORT_EFFECTS.get()
    if state is None:
        return
    directory = _HISTORY.get() if history else _REFRESH.get()
    if directory is None:
        return
    parent = Path("history") if history else Path(".")
    for name in os.listdir(directory[0] if history else directory[1]):
        fd = directory[0] if history else directory[1]
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not history and name == "history" and stat.S_ISDIR(info.st_mode):
            fd = os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory[1]
            )
            try:
                if not os.path.samestat(info, os.fstat(fd)):
                    raise ValueError("Bound report history directory changed.")
                state[3] = _descriptor_identity(fd)
                state[5] = _history_children(fd)
                for child, identity in state[5].items():
                    state[2][Path("history") / child] = identity
            finally:
                os.close(fd)
        if stat.S_ISREG(info.st_mode):
            if info.st_nlink != 1:
                raise ValueError("Bound report refuses linked destinations.")
            state[2][parent / name] = [
                info.st_dev,
                info.st_ino,
                info.st_uid,
                info.st_gid,
                info.st_mode,
                info.st_nlink,
                info.st_ctime_ns,
            ]
    workspace = _WORKSPACE.get()
    if not history and workspace is not None:
        for name in ("project-registry.md", "PORTFOLIO-AUDIT-REPORT.md"):
            path = workspace[0] / name
            identity = publication_file_identity(path)
            if identity is not None:
                state[2][_report_destination_key(path)] = identity


def _report_destination_key(path: Path) -> Path:
    output = _REFRESH.get()
    if output is not None and path.is_absolute() and path.parent == output[0]:
        return Path(path.name)
    return path


def verify_report_destination(path: Path) -> None:
    state = _REPORT_EFFECTS.get()
    if state is not None and publication_file_identity(path) != state[2].get(
        _report_destination_key(path)
    ):
        raise ValueError("Bound report destination changed during analysis.")


def record_refresh_destination(path: Path) -> None:
    """Record the new identity after a verified in-place publication."""
    state = _REPORT_EFFECTS.get()
    if state is not None:
        state[2][_report_destination_key(path)] = publication_file_identity(path)


def bind_refresh_report(path: Path, content: bytes) -> None:
    state = _REPORT_EFFECTS.get()
    if state is None:
        raise ValueError("Bound report requires an active output guard.")
    state[4] = (path, content)
    verify_bound_report_input()


def verify_bound_report_input() -> None:
    state = _REPORT_EFFECTS.get()
    if state is None or state[4] is None:
        return
    path, content = state[4]
    verify_report_destination(path)
    if publication_read(path, max_bytes=len(content)) != content:
        raise ValueError("Bound report bytes changed before dependent publication.")


def mark_refresh_ghas_written(path: Path, content: bytes) -> None:
    """Record the GHAS artifact actually installed by this report invocation."""
    state = _REPORT_EFFECTS.get()
    if state is not None:
        state[1] = (path, hashlib.sha256(content).hexdigest(), len(content))


def mark_refresh_report_outputs_started() -> None:
    """Mark the boundary before invoking legacy output writers."""
    state = _REPORT_EFFECTS.get()
    if state is not None:
        state[0] = True


def report_effect_checkpoint():
    state = _REPORT_EFFECTS.get()
    return (state[0], state[2].copy()) if state is not None else None


def record_verified_report_rollback(checkpoint, restored_paths) -> None:
    """Forget only effects of a transaction whose rollback was fully verified."""
    state = _REPORT_EFFECTS.get()
    if state is None or checkpoint is None:
        return
    prior_effect, prior_destinations = checkpoint
    for path in restored_paths:
        key = _report_destination_key(path)
        if key in prior_destinations:
            prior_destinations[key] = publication_file_identity(path)
    state[0], state[2] = prior_effect, prior_destinations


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
        require_refresh_directory()
        yield
    finally:
        for stage_fd in stage_dirs.values():
            os.close(stage_fd)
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
    return _REFRESH.get()


def refresh_checkout_config() -> Path:
    """Select only the source snapshot's verified configuration."""
    if _REFRESH.get() is None:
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


@contextmanager
def pin_refresh_history():
    """Pin the selected output's history directory for the report phase."""
    output = _REFRESH.get()
    if output is None:
        yield
        return
    require_refresh_directory()
    state = _REPORT_EFFECTS.get()
    created = False
    try:
        fd = os.open(
            "history", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=output[1]
        )
    except FileNotFoundError:
        if state is not None and state[3] is not None:
            raise ValueError("Bound report history directory changed.") from None
        from github_repo_auditor.replacement_metadata import (
            require_private_access,
            require_verified_replacement_support,
        )

        require_verified_replacement_support()
        require_private_access(output[1], directory=True, parent=True)
        try:
            os.mkdir("history", 0o700, dir_fd=output[1])
            created = True
            mark_refresh_report_outputs_started()
        except FileExistsError:
            # The subsequent no-follow directory open verifies the existing entry.
            pass
        os.fsync(output[1])
        fd = os.open(
            "history", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=output[1]
        )
    token = None
    try:
        state = _REPORT_EFFECTS.get()
        if state is not None and (
            (created and state[3] is not None)
            or (not created and _descriptor_identity(fd) != state[3])
        ):
            raise ValueError("Bound report history directory changed.")
        if state is not None and _history_children(fd) != state[5]:
            raise ValueError("Bound report history children changed.")
        token = _HISTORY.set((fd, _descriptor_identity(fd)))
        require_refresh_history()
        yield
    finally:
        if token is not None:
            _HISTORY.reset(token)
        os.close(fd)


def refresh_history():
    return _HISTORY.get()


def require_refresh_history() -> None:
    history = _HISTORY.get()
    if history is None:
        return
    require_refresh_directory()
    output = _REFRESH.get()
    fd, identity = history
    observed = os.stat("history", dir_fd=output[1], follow_symlinks=False)
    if (
        not os.path.samestat(observed, os.fstat(fd))
        or _descriptor_identity(fd) != identity
    ):
        raise ValueError("Refresh history directory identity changed.")


def require_refresh_directory() -> None:
    pin = _REFRESH.get()
    if pin is None:
        return
    named, fd, identity = pin
    if (
        _descriptor_identity(fd) != identity
        or local_project_identity(str(named)) != identity
        or not os.path.samestat(os.stat("."), os.fstat(fd))
    ):
        raise ValueError("Refresh output directory identity changed.")


_STAGE_NAME = re.compile(r"\.ghra-publish-[0-9a-f]{32}")


def _stage_directory(path: Path, *, create: bool = False) -> tuple[int, int, str]:
    """Open a private transaction directory relative to its pinned parent."""
    from github_repo_auditor.replacement_metadata import require_private_access

    if not _STAGE_NAME.fullmatch(path.name):
        raise ValueError("Invalid publication stage directory.")
    parent = path.parent
    output = _REFRESH.get()
    workspace = _WORKSPACE.get()
    history = _HISTORY.get()
    require_refresh_directory()
    require_refresh_workspace()
    require_refresh_history()
    if output is not None and parent in {Path("."), output[0]}:
        parent_fd = output[1]
    elif workspace is not None and parent == workspace[0]:
        parent_fd = workspace[1]
    elif history is not None and parent == Path("history"):
        parent_fd = history[0]
    else:
        parent_fd = None
    if parent_fd is None:
        raise ValueError("A pinned stage parent is required.")
    dirs = _STAGE_DIRS.get()
    if dirs is None:
        raise ValueError("A pinned refresh is required.")
    created_info = None
    opened = None
    if create:
        from github_repo_auditor.replacement_metadata import require_replacement_mount

        require_replacement_mount(parent_fd)
        require_private_access(parent_fd, directory=True, parent=True)
        os.mkdir(path.name, 0o700, dir_fd=parent_fd)
    try:
        if create:
            created_info = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        fd = None if create else dirs.get(path)
        if fd is None:
            opened = os.open(
                path.name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=parent_fd,
            )
            fd = opened
        observed = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        if not os.path.samestat(observed, os.fstat(fd)) or (
            create and not os.path.samestat(created_info, observed)
        ):
            raise ValueError("Publication stage directory changed.")
        require_private_access(fd, directory=True)
        if create:
            os.fsync(parent_fd)
        dirs[path] = fd
        opened = None
        if create:
            _CREATED_STAGE_DIRS.get().add(path)
        return fd, parent_fd, path.name
    except BaseException as error:
        if create:
            try:
                if opened is None or created_info is None:
                    raise ValueError("New stage identity could not be established.")
                observed = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
                if not (
                    os.path.samestat(created_info, observed)
                    and os.path.samestat(observed, os.fstat(opened))
                ):
                    raise ValueError("New stage identity changed.")
                require_private_access(opened, directory=True)
                os.rmdir(path.name, dir_fd=parent_fd)
                os.fsync(parent_fd)
            except (OSError, ValueError) as cleanup_error:
                error.add_note(f"Reconcile publication stage {path}: {cleanup_error}")
        raise
    finally:
        if opened is not None:
            os.close(opened)


def _remove_empty_stage_directory(directory: Path) -> None:
    stage_fd, parent_fd, dirname = _stage_directory(directory)
    if os.listdir(stage_fd):
        raise ValueError("Publication stage contains unexpected entries.")
    os.fsync(stage_fd)
    # Recheck the named directory after syncing and before removing it.
    _stage_directory(directory)
    os.rmdir(dirname, dir_fd=parent_fd)
    os.fsync(parent_fd)
    _STAGE_DIRS.get().pop(directory)
    if _CREATED_STAGE_DIRS.get() is not None:
        _CREATED_STAGE_DIRS.get().discard(directory)
    os.close(stage_fd)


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

        def identity(info):
            return [
                info.st_dev,
                info.st_ino,
                info.st_uid,
                info.st_gid,
                info.st_mode,
                info.st_nlink,
                info.st_ctime_ns,
            ]

        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError("Publication file is not a regular single-link file.")
        access = access_metadata_fingerprint(fd)
        digest = hashlib.sha256()
        offset = 0
        while offset < before.st_size:
            chunk = os.pread(fd, min(1024 * 1024, before.st_size - offset), offset)
            if not chunk:
                raise ValueError("Publication file changed during verification.")
            digest.update(chunk)
            offset += len(chunk)
        observed = identity(before)
        if (
            identity(os.fstat(fd)) != observed
            or identity(os.stat(name, dir_fd=parent_fd, follow_symlinks=False))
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
        and actual[1:] == expected[1:]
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
    staged = _STAGED.get()
    if staged is None or path not in staged:
        raise ValueError("Publication stage has no original binding.")
    from github_repo_auditor.replacement_metadata import verify_replacement_metadata

    target, metadata, *_ = staged[path]
    name, parent_fd = publication_location(target)
    verify_replacement_metadata(name, metadata, dir_fd=parent_fd)
    return list(metadata.identity) if metadata is not None else None


def verified_stage_binding(path: Path) -> tuple[list[int], str]:
    """Return the original stage binding only after checking its current bytes."""
    staged = _STAGED.get()
    if staged is None or path not in staged:
        raise ValueError("Publication stage has no original binding.")
    _, _, _, _, fingerprint, digest = staged[path]
    evidence = _STAGE_EVIDENCE.get()
    if (
        evidence is None
        or path not in evidence
        or stage_fingerprint(path) != fingerprint
        or _bound_file_evidence(path) != evidence[path][0]
        or evidence[path][0][2] != digest
    ):
        raise ValueError("Publication stage content or identity changed.")
    return fingerprint, digest


def stage_refresh_bytes(
    target: Path, content: bytes, *, metadata_source: Path | None = None
) -> Path:
    """Keep a private, descriptor-relative stage until durable retirement."""
    from github_repo_auditor.replacement_metadata import (
        require_verified_replacement_support,
        copy_replacement_metadata,
        verify_replacement_metadata,
    )

    require_verified_replacement_support()
    name, parent_fd = publication_location(target)
    if parent_fd is None or not isinstance(name, str):
        raise ValueError("A pinned publication directory is required.")
    publication_exists(target)
    verify_report_destination(target)
    directory = target.parent / (".ghra-publish-" + uuid4().hex)
    private_fd, _, _ = _stage_directory(directory, create=True)
    staged = directory / target.name
    fd = None
    try:
        fd = os.open(
            name,
            os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
            dir_fd=private_fd,
        )
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(content)
            stream.flush()
        target_metadata = copy_replacement_metadata(name, fd, dir_fd=parent_fd)
        source_metadata = None
        if metadata_source is not None:
            source_name, source_fd = publication_location(metadata_source)
            source_metadata = copy_replacement_metadata(
                source_name, fd, dir_fd=source_fd
            )
            if source_metadata is None:
                raise OSError("Publication backup metadata is unavailable.")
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
        from github_repo_auditor.replacement_metadata import access_metadata_fingerprint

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
            or source_evidence[2] != hashlib.sha256(content).hexdigest()
            or (list(target_metadata.identity) if target_metadata else None)
            != (target_evidence[0] if target_evidence else None)
        ):
            raise ValueError("Publication stage or destination changed.")
        _STAGED.get()[staged] = (
            target,
            target_metadata,
            metadata_source,
            source_metadata,
            fingerprint,
            hashlib.sha256(content).hexdigest(),
        )
        _STAGE_EVIDENCE.get()[staged] = (source_evidence, target_evidence)
        return staged
    except BaseException as error:
        try:
            _stage_directory(directory)
            if fd is not None:
                observed = os.stat(name, dir_fd=private_fd, follow_symlinks=False)
                if not os.path.samestat(observed, os.fstat(fd)):
                    raise ValueError("New stage file identity changed.")
                os.unlink(name, dir_fd=private_fd)
            # Remove the directory only when it is still the created, empty stage.
            _remove_empty_stage_directory(directory)
        except (OSError, ValueError) as cleanup_error:
            error.add_note(f"Reconcile publication stage {directory}: {cleanup_error}")
        raise
    finally:
        if fd is not None:
            os.close(fd)


def write_refresh_text(path: Path, content: str) -> None:
    """Atomically replace a direct output child without following links."""
    if _REFRESH.get() is None:
        path.write_text(content, encoding="utf-8")
        return
    write_pinned_refresh_text(path, content)


def write_pinned_refresh_text(path: Path, content: str) -> None:
    """Publish text only through the pinned output directory."""
    require_refresh_directory()
    if path.is_absolute() or path.parent != Path(".") or path.name in {"", ".", ".."}:
        raise ValueError("Bound refresh output must be a direct directory child.")
    staged = stage_refresh_bytes(path, content.encode("utf-8"))
    replace_refresh_and_sync(staged, path)


def replace_refresh_and_sync(staged: Path, path: Path) -> tuple[list[int], str]:
    """Publish a staged output, classifying failures after replacement."""
    bindings = _STAGED.get()
    if (
        _REFRESH.get() is None
        or bindings is None
        or staged not in bindings
        or publication_key(bindings[staged][0]) != publication_key(path)
    ):
        raise ValueError("Publication stage has no matching active binding.")
    verified_stage_binding(staged)
    replaced = False
    try:
        binding = publication_replace(staged, path)
        replaced = True
        if binding is None:
            raise ValueError("Bound publication did not return a verified binding.")
        publication_sync(path.parent)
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


def publish_refresh_outputs(
    outputs: list[tuple[Path, bytes, Path | None]],
    *,
    expected_inputs: dict[Path, bytes | None] | None = None,
    expected_destinations: dict[Path, object] | None = None,
) -> None:
    """Stage a bound group. Callers must bound output count and payload sizes."""
    if _REFRESH.get() is None:
        raise ValueError("A pinned refresh is required.")
    keyed_outputs = {}
    comparison_keys = set()
    for target, content, metadata_source in outputs:
        key = publication_key(target)
        comparison = (*key[:2], unicodedata.normalize("NFD", key[2]).casefold())
        if key in keyed_outputs or comparison in comparison_keys:
            raise ValueError("Duplicate publication output.")
        comparison_keys.add(comparison)
        keyed_outputs[key] = (target, content, metadata_source)

    def keyed_bindings(bindings):
        result = {}
        for path, binding in (bindings or {}).items():
            key = publication_key(path)
            if key in result and result[key][1] != binding:
                raise ValueError("Conflicting publication aliases.")
            result[key] = (path, binding)
        return result

    inputs = keyed_bindings(expected_inputs)
    destinations = keyed_bindings(expected_destinations)

    def verify_inputs():
        for path, expected in inputs.values():
            if expected is None:
                if publication_exists(path):
                    raise ValueError("Refresh input changed before publication.")
                continue
            current = (
                publication_read(path, max_bytes=len(expected))
                if publication_exists(path)
                else None
            )
            if current != expected:
                raise ValueError("Refresh input changed before publication.")

    def verify_destinations():
        for path, binding in destinations.values():
            verify_publication_binding(path, binding)

    staged = []
    published = False
    installed = []
    try:
        verify_inputs()
        verify_destinations()
        for key, (target, content, metadata_source) in keyed_outputs.items():
            staged.append(
                (
                    key,
                    stage_refresh_bytes(
                        target, content, metadata_source=metadata_source
                    ),
                )
            )
        for key, source in staged:
            verify_inputs()
            verify_destinations()
            target, content, _ = keyed_outputs[key]
            identity, access = replace_refresh_and_sync(source, target)
            published = True
            installed.append((target, (identity, access, content)))
            destinations.pop(key, None)
            if key in inputs:
                inputs[key] = (inputs[key][0], content)
        verify_inputs()
        verify_destinations()
        for target, binding in installed:
            verify_publication_binding(target, binding)
    except (OSError, ValueError, RuntimeError) as error:
        if published and not isinstance(error, RefreshOutputUncertain):
            raise RefreshOutputUncertain(
                "A refresh output was published but the group is incomplete."
            ) from error
        if not isinstance(error, RefreshOutputUncertain):
            for _, source in staged:
                if source not in (_STAGED.get() or {}):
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
    if _REFRESH.get() is None:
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

    walk(_REFRESH.get()[1], 0)
    require_refresh_directory()


def require_refresh_destination(path: Path) -> None:
    """Refuse linked workspace destinations in a bound publication."""
    if _REFRESH.get() is None or not path.is_absolute():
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


@contextmanager
def pin_refresh_workspace(path: Path, *, registry=None, report=None, legacy=None):
    """Pin the two compatibility outputs alongside the reviewed output directory."""
    if _REFRESH.get() is None:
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
    return _WORKSPACE.get()


def require_refresh_workspace() -> None:
    pin = _WORKSPACE.get()
    if pin is not None:
        path, fd, identity = pin
        if (
            _descriptor_identity(fd) != identity
            or local_project_identity(str(path)) != identity
        ):
            raise ValueError("Refresh workspace directory identity changed.")


def publication_location(path: Path) -> tuple[str | Path, int | None]:
    output = _REFRESH.get()
    if output is None:
        return path, None
    require_refresh_directory()
    require_refresh_workspace()
    require_refresh_history()
    if _STAGE_NAME.fullmatch(path.parent.name):
        fd, _, _ = _stage_directory(path.parent)
        if path.name in {"", ".", ".."}:
            raise ValueError("Invalid publication stage name.")
        return path.name, fd
    history = _HISTORY.get()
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
    workspace = _WORKSPACE.get()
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
    if _REFRESH.get() is not None:
        require_refresh_directory()
        require_refresh_workspace()
        require_refresh_history()
    try:
        name, fd = publication_location(path)
    except FileNotFoundError:
        if _STAGE_NAME.fullmatch(path.parent.name):
            return False
        raise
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
        return content
    finally:
        os.close(opened)


def _retire_private_file(path: Path, expected, *, renamed: bool = False) -> None:
    """Remove a verified file in a private stage, preserving any unexpected entry."""
    if not _STAGE_NAME.fullmatch(path.parent.name):
        raise ValueError("A private publication stage is required.")
    fd, _, _ = _stage_directory(path.parent)
    actual = _bound_file_evidence(path)
    if not (
        _same_renamed_evidence(actual, expected) if renamed else actual == expected
    ):
        raise ValueError("Changed publication stage must be preserved.")
    _stage_directory(path.parent)
    # The private directory is the ownership boundary for this unlink.
    os.unlink(path.name, dir_fd=fd)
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
    if _REFRESH.get() is None or not _STAGE_NAME.fullmatch(source.parent.name):
        raise ValueError("A pinned private publication stage is required.")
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
        state = _REPORT_EFFECTS.get()
        if state is not None:
            state[2][_report_destination_key(target)] = installed[0]
        return installed[0], installed[1]
    except (OSError, ValueError, RuntimeError) as error:
        if replaced:
            raise RefreshOutputUncertain(
                "Publication outcome is uncertain; preserve the target and stage."
            ) from error
        raise


def publication_replace(
    source: Path, target: Path, *, verify_authority=None
) -> tuple[list[int], str] | None:
    if _REFRESH.get() is None:
        if _STAGE_NAME.fullmatch(source.parent.name):
            raise ValueError("A pinned refresh is required for a private stage.")
        source.replace(target)
        return None
    staged = _STAGED.get()
    evidence = _STAGE_EVIDENCE.get()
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
    if _REFRESH.get() is None:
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
    if _REFRESH.get() is None or identity is None or digest is None or access is None:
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
    parent = path.parent.parent if is_stage else path.parent
    directory = parent / (".ghra-publish-" + uuid4().hex)
    private_fd, _, _ = _stage_directory(directory, create=True)
    parked = directory / "retired"
    moved = False
    try:
        if _bound_file_evidence(path) != expected:
            raise ValueError("Publication retirement binding changed.")
        if verify_authority is not None:
            verify_authority()
        _rename_bound_stage(
            source_name, source_fd, "retired", private_fd, exchange=False
        )
        moved = True
        mark_refresh_report_outputs_started()
        os.fsync(source_fd)
        os.fsync(private_fd)
        if not _same_renamed_evidence(_bound_file_evidence(parked), expected):
            raise ValueError("Quarantined publication changed.")
        _retire_private_file(parked, expected, renamed=True)
        _remove_empty_stage_directory(directory)
        if is_stage:
            _remove_empty_stage_directory(path.parent)
    except (OSError, ValueError, RuntimeError) as error:
        if moved:
            raise RefreshOutputUncertain(
                f"Publication retirement is uncertain; preserve quarantine {directory}."
            ) from error
        try:
            _remove_empty_stage_directory(directory)
        except (OSError, ValueError) as cleanup_error:
            error.add_note(f"Reconcile publication stage {directory}: {cleanup_error}")
        raise


def publication_unlink(path: Path) -> None:
    if _REFRESH.get() is None:
        if _STAGE_NAME.fullmatch(path.parent.name):
            raise ValueError("A pinned refresh is required for a private stage.")
        path.unlink(missing_ok=True)
        return
    staged = _STAGED.get()
    evidence = _STAGE_EVIDENCE.get()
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
    output = _REFRESH.get()
    workspace = _WORKSPACE.get()
    if output is not None:
        require_refresh_directory()
        require_refresh_workspace()
        require_refresh_history()
        if _STAGE_NAME.fullmatch(directory.name):
            fd, parent_fd, _ = _stage_directory(directory)
            os.fsync(fd)
            os.fsync(parent_fd)
            return
        history = _HISTORY.get()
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
    return set(_CREATED_STAGE_DIRS.get() or ())


def verify_owned_stage_directory(path: Path) -> bool:
    """Verify an ignored checkout directory belongs to this active transaction."""
    for owned in active_stage_directories():
        if owned.absolute() != path.absolute():
            continue
        fd, _, _ = _stage_directory(owned)
        expected = {
            stage.name for stage in (_STAGED.get() or {}) if stage.parent == owned
        }
        if not set(os.listdir(fd)) <= expected:
            raise ValueError("Publication stage contains unexpected entries.")
        return True
    return False
