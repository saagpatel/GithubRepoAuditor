"""Bounded refresh uses the process's pinned working directory for output I/O."""

from __future__ import annotations

import os
import re
import stat
import hashlib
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

    state = [False, None, {}, None, None]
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
        if hashlib.sha256(publication_read(expected)).hexdigest() != state[1][1]:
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
                state[3] = _descriptor_identity(fd)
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
    if publication_read(path) != content:
        raise ValueError("Bound report bytes changed before dependent publication.")


def mark_refresh_ghas_written(path: Path, content: bytes) -> None:
    """Record the GHAS artifact actually installed by this report invocation."""
    state = _REPORT_EFFECTS.get()
    if state is not None:
        state[1] = (path, hashlib.sha256(content).hexdigest())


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
        if token is not None:
            _REFRESH.reset(token)
        os.close(fd)


def refresh_directory():
    return _REFRESH.get()


def refresh_checkout_config() -> Path:
    """Select only the source snapshot's verified configuration."""
    if _REFRESH.get() is None:
        return Path("config")
    import re
    import stat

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
    created = False
    try:
        fd = os.open(
            "history", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=output[1]
        )
    except FileNotFoundError:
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
        token = _HISTORY.set((fd, _descriptor_identity(fd)))
        require_refresh_history()
        capture_report_destinations(history=True)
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
    if (
        stage_fingerprint(path) != fingerprint
        or hashlib.sha256(publication_read(path)).hexdigest() != digest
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
        fingerprint = stage_fingerprint(staged)
        _STAGED.get()[staged] = (
            target,
            target_metadata,
            metadata_source,
            source_metadata,
            fingerprint,
            hashlib.sha256(content).hexdigest(),
        )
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
    replaced = False
    try:
        binding = publication_replace(staged, path)
        replaced = True
        if binding is None:
            raise ValueError("Bound publication did not return a verified binding.")
        publication_sync(path.parent)
        verify_bound_report_input()
        publication_unlink(staged)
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


def capture_publication_binding(path: Path):
    """Capture a pinned file's bytes, identity and access controls, including absence."""
    identity = publication_file_identity(path)
    if identity is None:
        return (None, None, None)
    content = publication_read(path)
    access = publication_access_fingerprint(path)
    if publication_file_identity(path) != identity:
        raise ValueError("Publication input changed during observation.")
    return (identity, access, content)


def verify_publication_binding(path: Path, binding) -> None:
    if capture_publication_binding(path) != binding:
        raise ValueError("Publication input or output changed.")


def publish_refresh_outputs(
    outputs: list[tuple[Path, bytes, Path | None]],
    *,
    expected_inputs: dict[Path, bytes | None] | None = None,
    expected_destinations: dict[Path, object] | None = None,
) -> None:
    """Stage a bound output group before publishing, tracking partial effects.

    Callers must bound output count and payload sizes before invoking this primitive.
    """
    staged = []
    published = False
    try:
        destinations = dict(expected_destinations or {})

        def verify_destinations():
            for path, binding in destinations.items():
                verify_publication_binding(path, binding)

        verify_destinations()
        for target, content, metadata_source in outputs:
            staged.append(
                (
                    stage_refresh_bytes(
                        target, content, metadata_source=metadata_source
                    ),
                    target,
                )
            )
        inputs = dict(expected_inputs or {})
        installed = {}

        def verify_inputs():
            for path, expected in inputs.items():
                current = publication_read(path) if publication_exists(path) else None
                if current != expected:
                    raise ValueError("Refresh input changed before publication.")

        for (source, target), (_, content, _) in zip(staged, outputs):
            verify_inputs()
            verify_destinations()
            identity, access = replace_refresh_and_sync(source, target)
            published = True
            installed[target] = (identity, access, content)
            destinations.pop(target, None)
            if target in inputs:
                inputs[target] = content
        verify_inputs()
        verify_destinations()
        for target, binding in installed.items():
            verify_publication_binding(target, binding)
    except (OSError, ValueError, RuntimeError) as error:
        if published and not isinstance(error, RefreshOutputUncertain):
            raise RefreshOutputUncertain(
                "A refresh output was published but the group is incomplete."
            ) from error
        if not isinstance(error, RefreshOutputUncertain):
            for source, _ in staged:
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
    pending = [(Path("."), 0)]
    count = 0
    while pending:
        directory, depth = pending.pop()
        if depth > 8:
            raise ValueError("Bound refresh output exceeds the directory depth limit.")
        with os.scandir(directory) as entries:
            for entry in entries:
                count += 1
                if count > 20000:
                    raise ValueError("Bound refresh output exceeds the entry limit.")
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    pending.append((Path(entry.path), depth + 1))
                elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError(
                        "Bound refresh refuses linked or nonregular output."
                    )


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
    name, fd = publication_location(path)
    if fd is None:
        return path.read_bytes()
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


def _verified_file_replace(
    source: Path,
    target: Path,
    *,
    fingerprint: list[int],
    digest: str,
    access: str,
    verify_destination=None,
) -> tuple[list[int], str]:
    """Rename a verified open file and prove the installed inode was that file."""
    from github_repo_auditor.replacement_metadata import access_metadata_fingerprint

    source_name, source_fd = publication_location(source)
    target_name, target_fd = publication_location(target)
    if source_fd is None or target_fd is None or fingerprint is None:
        raise ValueError("Publication requires a pinned stage.")
    fd = os.open(
        source_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=source_fd
    )
    replaced = False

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

    def verify_file(*, installed):
        before = os.fstat(fd)
        observed = identity(before)
        if (
            observed[:6] != fingerprint[2:8]
            or (not installed and observed[6] != fingerprint[8])
            or not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
        ):
            raise ValueError("Publication file identity changed.")
        if access is not None and access_metadata_fingerprint(fd) != access:
            raise ValueError("Publication file access controls changed.")
        hashed = hashlib.sha256()
        offset = 0
        while chunk := os.pread(fd, 1024 * 1024, offset):
            hashed.update(chunk)
            offset += len(chunk)
        if hashed.hexdigest() != digest or identity(os.fstat(fd)) != observed:
            raise ValueError("Publication file content changed.")
        named = os.stat(
            target_name if installed else source_name,
            dir_fd=target_fd if installed else source_fd,
            follow_symlinks=False,
        )
        if identity(named) != observed:
            raise ValueError("Publication filename no longer names its verified file.")
        return observed

    try:
        verify_file(installed=False)
        if verify_destination is not None:
            verify_destination()
        os.replace(source_name, target_name, src_dir_fd=source_fd, dst_dir_fd=target_fd)
        replaced = True
        mark_refresh_report_outputs_started()
        installed_identity = verify_file(installed=True)
        state = _REPORT_EFFECTS.get()
        if state is not None:
            state[2][_report_destination_key(target)] = installed_identity
        return installed_identity, access
    except (OSError, ValueError) as error:
        if replaced:
            raise RefreshOutputUncertain(
                "Installed publication identity is uncertain; preserve evidence."
            ) from error
        raise
    finally:
        os.close(fd)


def publication_replace(source: Path, target: Path) -> tuple[list[int], str] | None:
    source_name, source_fd = publication_location(source)
    _, target_fd = publication_location(target)
    if source_fd is None and target_fd is None:
        source.replace(target)
        return None
    from github_repo_auditor.replacement_metadata import verify_replacement_metadata

    publication_exists(source)
    publication_exists(target)
    staged = _STAGED.get()
    if staged is None or source not in staged:
        raise ValueError("Publication stage has no original binding.")
    (
        expected_target,
        target_metadata,
        metadata_source,
        source_metadata,
        fingerprint,
        digest,
    ) = staged[source]
    if expected_target != target:
        raise ValueError("Publication stage belongs to another target.")
    target_name, target_fd = publication_location(target)
    access = publication_access_fingerprint(source)

    def verify_destination():
        verify_bound_report_input()
        if metadata_source is not None:
            name, fd = publication_location(metadata_source)
            verify_replacement_metadata(name, source_metadata, dir_fd=fd)
        verify_replacement_metadata(target_name, target_metadata, dir_fd=target_fd)
        verify_report_destination(target)

    binding = _verified_file_replace(
        source,
        target,
        fingerprint=fingerprint,
        digest=digest,
        access=access,
        verify_destination=verify_destination,
    )
    staged.pop(source, None)
    return binding


def restore_verified_backup(
    source: Path, target: Path, *, fingerprint, digest, access, verify_recovery=None
):
    """Move a journal-verified backup without adopting a replacement file."""
    original = publication_file_identity(target)

    def verify_destination():
        if verify_recovery is not None:
            verify_recovery()
        if publication_file_identity(target) != original:
            raise ValueError("Recovery destination changed before replacement.")

    binding = _verified_file_replace(
        source,
        target,
        fingerprint=fingerprint,
        digest=digest,
        access=access,
        verify_destination=verify_destination,
    )
    staged = _STAGED.get()
    if staged is not None:
        staged.pop(source, None)
    return binding


def publication_unlink(path: Path) -> None:
    name, fd = publication_location(path)
    if fd is None:
        path.unlink(missing_ok=True)
        return
    if publication_exists(path):
        staged = _STAGED.get()
        if staged is not None and path in staged:
            _, _, _, _, fingerprint, digest = staged[path]
            if (
                stage_fingerprint(path) != fingerprint
                or hashlib.sha256(publication_read(path)).hexdigest() != digest
            ):
                raise ValueError("Changed publication stage must be preserved.")
        os.unlink(name, dir_fd=fd)
    if _STAGE_NAME.fullmatch(path.parent.name):
        directory = path.parent
        _remove_empty_stage_directory(directory)
        if _STAGED.get() is not None:
            _STAGED.get().pop(path, None)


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
