"""Bounded refresh uses the process's pinned working directory for output I/O."""

from __future__ import annotations

import os
import re
import stat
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
_HISTORY = ContextVar("refresh_history_directory", default=None)
_REPORT_EFFECTS = ContextVar("refresh_report_effects", default=None)


class RefreshOutputUncertain(RuntimeError):
    """A replacement occurred but durability could not be confirmed."""


@contextmanager
def guard_refresh_report_outputs():
    """Track the legacy report writer's potentially partial output sequence."""
    if _REFRESH.get() is None:
        yield
        return
    state = [False]
    token = _REPORT_EFFECTS.set(state)
    try:
        yield
    except (Exception, SystemExit) as error:
        if isinstance(error, SystemExit) and error.code in (None, 0):
            raise
        if state[0] and not isinstance(error, RefreshOutputUncertain):
            raise RefreshOutputUncertain(
                "Report output may be partially published; reconcile before retrying."
            ) from error
        raise
    finally:
        _REPORT_EFFECTS.reset(token)


def mark_refresh_report_outputs_started() -> None:
    """Mark the boundary before invoking legacy output writers."""
    state = _REPORT_EFFECTS.get()
    if state is not None:
        state[0] = True


@contextmanager
def pin_refresh_directory(expected: str):
    """Pin the CLI's working directory; callers must use relative output names."""
    identity = parse_output_identity(expected)
    named = Path.cwd()
    fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    token = None
    staged_token = None
    try:
        if (
            _descriptor_identity(fd) != identity
            or local_project_identity(str(named)) != identity
        ):
            raise ValueError("Refresh output directory identity changed.")
        token = _REFRESH.set((named, fd, identity))
        staged_token = _STAGED.set({})
        require_refresh_directory()
        yield
    finally:
        if staged_token is not None:
            _STAGED.reset(staged_token)
        if token is not None:
            _REFRESH.reset(token)
        os.close(fd)


def refresh_directory():
    return _REFRESH.get()


def refresh_checkout_config() -> Path:
    if _REFRESH.get() is None:
        return Path("config")
    checkout = os.environ.get("GHRA_PRODUCER_REPO_ROOT")
    if (
        not checkout
        or not Path(checkout).is_absolute()
        or str(Path(checkout).resolve()) != checkout
    ):
        raise ValueError(
            "Bound refresh checkout configuration does not match the producer."
        )
    directory = Path(checkout) / "config"
    for path in (
        directory,
        directory / "portfolio-catalog.yaml",
        directory / "scorecards.yaml",
        directory.parent / "audit-config.yaml",
    ):
        if path.resolve() != path or path.is_symlink():
            raise ValueError("Bound refresh requires canonical checkout configuration.")
    if (
        not (directory / "portfolio-catalog.yaml").is_file()
        or not (directory / "scorecards.yaml").is_file()
    ):
        raise ValueError("Bound refresh requires the checkout catalog and scorecards.")
    return directory


@contextmanager
def pin_refresh_history():
    """Pin the selected output's history directory for the report phase."""
    output = _REFRESH.get()
    if output is None:
        yield
        return
    require_refresh_directory()
    try:
        fd = os.open(
            "history", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=output[1]
        )
    except FileNotFoundError:
        try:
            os.mkdir("history", 0o700, dir_fd=output[1])
        except FileExistsError:
            # The subsequent no-follow directory open verifies the existing entry.
            pass
        os.fsync(output[1])
        fd = os.open(
            "history", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=output[1]
        )
    token = None
    try:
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


def stage_refresh_bytes(
    target: Path, content: bytes, *, metadata_source: Path | None = None
) -> Path:
    """Stage privately, preserving and verifying the destination access controls."""
    from github_repo_auditor.replacement_metadata import (
        copy_replacement_metadata,
        private_replacement_file_at,
        verify_replacement_metadata,
    )

    name, parent_fd = publication_location(target)
    if parent_fd is None or not isinstance(name, str):
        raise ValueError("A pinned publication directory is required.")
    publication_exists(target)
    staged = target.parent / f".{target.name}.{uuid4().hex}.tmp"
    with private_replacement_file_at(parent_fd) as (fd, private_fd):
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
        verify_replacement_metadata(name, target_metadata, dir_fd=parent_fd)
        publication_location(target)
        os.link(
            "replacement",
            staged.name,
            src_dir_fd=private_fd,
            dst_dir_fd=parent_fd,
            follow_symlinks=False,
        )
        os.unlink("replacement", dir_fd=private_fd)
    _STAGED.get()[staged] = (target, target_metadata, metadata_source, source_metadata)
    return staged


def write_refresh_text(path: Path, content: str) -> None:
    """Atomically replace a direct output child without following links."""
    if _REFRESH.get() is None:
        path.write_text(content, encoding="utf-8")
        return
    require_refresh_directory()
    if path.is_absolute() or path.parent != Path(".") or path.name in {"", ".", ".."}:
        raise ValueError("Bound refresh output must be a direct directory child.")
    staged = stage_refresh_bytes(path, content.encode("utf-8"))
    replace_refresh_and_sync(staged, path)


def replace_refresh_and_sync(staged: Path, path: Path) -> None:
    """Publish a staged output, classifying failures after replacement."""
    replaced = False
    try:
        publication_replace(staged, path)
        replaced = True
        publication_sync(path.parent)
    except (OSError, ValueError) as error:
        if replaced:
            raise RefreshOutputUncertain(
                "Refresh output durability is uncertain."
            ) from error
        raise
    finally:
        if not replaced:
            publication_unlink(staged)


def publish_refresh_outputs(
    outputs: list[tuple[Path, bytes, Path | None]],
    *,
    expected_inputs: dict[Path, bytes | None] | None = None,
) -> None:
    """Stage a bound output group before publishing, tracking partial effects."""
    staged = []
    published = False
    try:
        for target, content, metadata_source in outputs:
            staged.append(
                (
                    stage_refresh_bytes(
                        target, content, metadata_source=metadata_source
                    ),
                    target,
                )
            )
        for path, expected in (expected_inputs or {}).items():
            current = publication_read(path) if publication_exists(path) else None
            if current != expected:
                raise ValueError("Refresh input changed before publication.")
        for source, target in staged:
            replace_refresh_and_sync(source, target)
            published = True
    except (OSError, ValueError, RuntimeError) as error:
        if published and not isinstance(error, RefreshOutputUncertain):
            raise RefreshOutputUncertain(
                "A refresh output was published but the group is incomplete."
            ) from error
        raise
    finally:
        for source, _ in staged:
            try:
                publication_unlink(source)
            except (OSError, ValueError):
                # A remaining private stage is safe to reconcile with the output.
                pass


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


def publication_read(path: Path) -> bytes:
    name, fd = publication_location(path)
    if fd is None:
        return path.read_bytes()
    opened = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        info = os.fstat(opened)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Bound refresh refuses linked or nonregular destinations.")
        with os.fdopen(opened, "rb", closefd=False) as stream:
            return stream.read()
    finally:
        os.close(opened)


def publication_replace(source: Path, target: Path) -> None:
    source_name, source_fd = publication_location(source)
    target_name, target_fd = publication_location(target)
    if source_fd is None and target_fd is None:
        source.replace(target)
        return
    publication_exists(source)
    publication_exists(target)
    staged = _STAGED.get()
    if staged is not None and source in staged:
        from github_repo_auditor.replacement_metadata import verify_replacement_metadata

        expected_target, target_metadata, metadata_source, source_metadata = staged[
            source
        ]
        if expected_target != target:
            raise ValueError("Publication stage belongs to another target.")
        verify_replacement_metadata(target_name, target_metadata, dir_fd=target_fd)
        if metadata_source is not None:
            name, fd = publication_location(metadata_source)
            verify_replacement_metadata(name, source_metadata, dir_fd=fd)
    os.replace(source_name, target_name, src_dir_fd=source_fd, dst_dir_fd=target_fd)
    if staged is not None:
        staged.pop(source, None)


def publication_unlink(path: Path) -> None:
    name, fd = publication_location(path)
    if fd is None:
        path.unlink(missing_ok=True)
        return
    if publication_exists(path):
        os.unlink(name, dir_fd=fd)


def publication_sync(directory: Path) -> None:
    output = _REFRESH.get()
    workspace = _WORKSPACE.get()
    if output is not None:
        require_refresh_directory()
        require_refresh_workspace()
        require_refresh_history()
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
