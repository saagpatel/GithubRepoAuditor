from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from github_repo_auditor.portfolio_context_contract import (
    MANAGED_CONTEXT_END,
    MANAGED_CONTEXT_START,
    friendly_missing_fields,
    render_managed_context_block,
    temporary_project_reason,
    upsert_managed_context_block,
)
from github_repo_auditor.replacement_metadata import (
    copy_replacement_metadata,
    private_replacement_file_at,
    verify_replacement_metadata,
)
from github_repo_auditor.portfolio_truth_types import (
    PortfolioTruthProject,
    PortfolioTruthSnapshot,
    display_activity_status,
)
from github_repo_auditor.write_authority import checkout_authority_path, decide

try:
    import yaml
except (
    ImportError
):  # pragma: no cover - repo already depends on PyYAML for catalog tests
    yaml = None

_UNBOUND_CATALOG = object()


@dataclass(frozen=True)
class ContextRecoveryTarget:
    priority_rank: int
    project_key: str
    display_name: str
    relative_path: str
    activity_status: str
    context_quality: str
    primary_context_file: str
    target_path: str
    status: str
    missing_fields: list[str] = field(default_factory=list)
    reason: str = ""
    suggested_catalog_seed: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ContextRecoveryPlan:
    generated_at: datetime
    workspace_root: str
    target_project_count: int
    projects: list[ContextRecoveryTarget]

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at.isoformat(),
            "workspace_root": self.workspace_root,
            "target_project_count": self.target_project_count,
            "projects": [asdict(project) for project in self.projects],
        }


@dataclass(frozen=True)
class ContextRecoveryApplyResult:
    updated_projects: list[str]
    skipped_projects: list[str]
    failed_projects: list[str]
    catalog_updated: bool
    catalog_error: str | None = None


def build_context_recovery_plan(
    snapshot: PortfolioTruthSnapshot,
    *,
    workspace_root: Path,
    allow_dirty: bool = False,
) -> ContextRecoveryPlan:
    targets: list[ContextRecoveryTarget] = []
    target_projects = [
        project
        for project in snapshot.projects
        if project.derived.activity_status in {"active", "recent"}
        and project.derived.context_quality in {"boilerplate", "none"}
    ]
    target_projects.sort(key=_recovery_priority)

    for index, project in enumerate(target_projects, start=1):
        execution_path = checkout_authority_path(project)
        project_path = workspace_root / execution_path
        reason = temporary_project_reason(
            project.identity.project_key, project.identity.display_name
        )
        status = "eligible"
        if reason:
            status = "excluded"
        else:
            authority_reason = decide(project, workspace_root=workspace_root).blocker
            if authority_reason:
                status = "skipped"
                reason = authority_reason
            if not allow_dirty:
                if status == "eligible":
                    dirty_reason = _dirty_worktree_reason(
                        project_path, project.identity.has_git
                    )
                    if dirty_reason:
                        status = "skipped"
                        reason = dirty_reason
            if status == "eligible":
                ambiguous_reason = _ambiguous_primary_context_reason(project_path)
                if ambiguous_reason:
                    status = "skipped"
                    reason = ambiguous_reason

        targets.append(
            ContextRecoveryTarget(
                priority_rank=index,
                project_key=project.identity.project_key,
                display_name=project.identity.display_name,
                relative_path=execution_path,
                activity_status=display_activity_status(
                    project.derived.activity_status, archived=project.derived.archived
                ),
                context_quality=project.derived.context_quality,
                primary_context_file=project.derived.primary_context_file,
                target_path=(
                    project_path / project.derived.primary_context_file
                ).as_posix(),
                status=status,
                missing_fields=_missing_fields_for_project(project),
                reason=reason,
                suggested_catalog_seed=_suggested_catalog_seed(project),
            )
        )

    return ContextRecoveryPlan(
        generated_at=datetime.now(timezone.utc),
        workspace_root=workspace_root.as_posix(),
        target_project_count=len(target_projects),
        projects=targets,
    )


def write_context_recovery_plan_artifacts(
    plan: ContextRecoveryPlan,
    *,
    output_dir: Path,
) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = plan.generated_at.strftime("%Y-%m-%dT%H%M%SZ")
    json_path = output_dir / f"context-recovery-plan-{stamp}.json"
    markdown_path = output_dir / f"context-recovery-plan-{stamp}.md"
    json_path.write_text(json.dumps(plan.to_dict(), indent=2) + "\n")
    markdown_path.write_text(render_context_recovery_plan_markdown(plan))
    return json_path, markdown_path


def _read_checkout_text(root: Path, relative: Path) -> str | None:
    """Read a regular file without following links anywhere in the checkout."""
    if (
        relative.is_absolute()
        or not relative.parts
        or any(p in {".", ".."} for p in relative.parts)
    ):
        raise ValueError("Invalid checkout input path.")
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in relative.parts[:-1]:
            try:
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                )
            except FileNotFoundError:
                return None
            os.close(directory)
            directory = child
        try:
            fd = os.open(
                relative.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory,
            )
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "r", errors="replace") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Checkout input must be a regular unlinked file.")
            return stream.read()
    finally:
        os.close(directory)


def validate_managed_context_target(project_path: Path, name: str) -> None:
    """Accept only a direct, regular context file within the checkout."""
    if name not in {"AGENTS.md", "CLAUDE.md"}:
        raise ValueError("Unsupported managed context filename.")
    target = project_path / name
    try:
        info = target.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Managed context target must be a regular unlinked file.")


def validate_managed_context_inputs(project_path: Path, name: str) -> None:
    validate_managed_context_target(project_path, name)
    _read_checkout_text(project_path, Path("README.md"))


def write_managed_context_block(
    project: PortfolioTruthProject, project_path: Path, *, public_only: bool = False
) -> None:
    """Refresh the managed context block in a project's primary context file.

    The single source of truth for the read -> render -> upsert -> write sequence,
    shared by ``apply_context_recovery_plan`` (direct apply) and the Arc D
    automation executor's context-PR path so the two render byte-identical blocks.
    """
    name = project.derived.primary_context_file
    validate_managed_context_target(project_path, name)
    managed_block = render_managed_context_block(
        _build_context_sections(project, project_path, public_only=public_only)
    )
    directory = os.open(project_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        from github_repo_auditor.replacement_metadata import (
            require_replacement_mount,
            require_verified_replacement_support,
        )

        require_verified_replacement_support()
        require_replacement_mount(directory)
        fd = os.open(
            name,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=directory,
        )
        with os.fdopen(fd, "r+", errors="replace") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(
                    "Managed context target must be a regular unlinked file."
                )
            existing_text = stream.read()
            updated = upsert_managed_context_block(existing_text, managed_block)
            stream.seek(0)
            stream.write(updated)
            stream.truncate()
    finally:
        os.close(directory)


def apply_context_recovery_plan(
    snapshot: PortfolioTruthSnapshot,
    plan: ContextRecoveryPlan,
    *,
    workspace_root: Path,
    catalog_path: Path | None = None,
    limit: int | None = None,
) -> ContextRecoveryApplyResult:
    project_index = {
        project.identity.project_key: project for project in snapshot.projects
    }
    eligible_targets = [
        target for target in plan.projects if target.status == "eligible"
    ]
    if limit is not None:
        eligible_targets = eligible_targets[:limit]

    updated: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    catalog_seeds: dict[str, dict[str, str]] = {}
    candidates = []

    for target in eligible_targets:
        project = project_index[target.project_key]
        try:
            authority_reason = decide(project, workspace_root=workspace_root).blocker
            if authority_reason:
                raise RuntimeError(authority_reason)
            candidates.append((target, project))
        except Exception:
            failed.append(target.project_key)

    if candidates:
        from github_repo_auditor.replacement_metadata import (
            require_verified_replacement_support,
        )

        require_verified_replacement_support()

    catalog_parent_identity = None
    catalog_identity = _UNBOUND_CATALOG
    if catalog_path:
        from github_repo_auditor.automation_proposals import canonical_queue_path

        catalog_path = canonical_queue_path(catalog_path)
        proposed = {
            _catalog_repo_key(project): target.suggested_catalog_seed
            for target, project in candidates
            if target.suggested_catalog_seed
        }
        if proposed:
            with pin_catalog_parent(catalog_path) as (fd, catalog_parent_identity):
                _, _, catalog_identity = _prepare_catalog_seeds(
                    catalog_path, proposed, dir_fd=fd
                )

    for target, project in candidates:
        project_path = workspace_root / checkout_authority_path(project)
        try:
            authority_reason = decide(project, workspace_root=workspace_root).blocker
            if authority_reason:
                raise RuntimeError(authority_reason)
            write_managed_context_block(project, project_path)
            updated.append(target.project_key)
            if target.suggested_catalog_seed:
                catalog_seeds[_catalog_repo_key(project)] = (
                    target.suggested_catalog_seed
                )
        except Exception:
            failed.append(target.project_key)

    catalog_updated = False
    catalog_error = None
    if catalog_path and catalog_seeds:
        try:
            catalog_updated = (
                _merge_catalog_seeds(
                    catalog_path,
                    catalog_seeds,
                    catalog_is_pinned=True,
                    expected_parent_identity=catalog_parent_identity,
                    expected_catalog_identity=catalog_identity,
                )
                is not None
            )
        except Exception as error:
            catalog_error = str(error)

    for target in plan.projects:
        if target.status in {"skipped", "excluded"}:
            skipped.append(target.project_key)

    return ContextRecoveryApplyResult(
        updated_projects=updated,
        skipped_projects=skipped,
        failed_projects=failed,
        catalog_updated=catalog_updated,
        catalog_error=catalog_error,
    )


# Utility: renders ContextRecoveryPlan as human-readable Markdown.
# Called by write_context_recovery_plan_artifacts() which is wired to CLI.
def render_context_recovery_plan_markdown(plan: ContextRecoveryPlan) -> str:
    eligible = [project for project in plan.projects if project.status == "eligible"]
    skipped = [project for project in plan.projects if project.status == "skipped"]
    excluded = [project for project in plan.projects if project.status == "excluded"]
    lines = [
        "# Context Recovery Plan",
        "",
        f"> Generated: {plan.generated_at.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%SZ')}",
        f"> Target cohort size: {plan.target_project_count}",
        "",
        "## Summary",
        "",
        f"- Eligible for automated recovery now: `{len(eligible)}`",
        f"- Skipped because of local safety rules: `{len(skipped)}`",
        f"- Excluded as temporary/generated: `{len(excluded)}`",
        "",
        "## Frozen Target Cohort",
        "",
        "| Rank | Project | Status | Current Context | Action | Missing Fields |",
        "|------|---------|--------|-----------------|--------|----------------|",
    ]
    for target in plan.projects:
        action = target.status
        if target.reason:
            action = f"{target.status} ({target.reason})"
        lines.append(
            f"| {target.priority_rank} | {target.display_name} | {target.activity_status} | {target.context_quality} | "
            f"{action} | {', '.join(target.missing_fields) or '—'} |"
        )
    return "\n".join(lines) + "\n"


def _recovery_priority(project: PortfolioTruthProject) -> tuple[int, int, str]:
    activity_rank = 0 if project.derived.activity_status == "active" else 1
    section_rank = 0 if project.identity.section_marker == "Standalone Projects" else 1
    return (activity_rank, section_rank, project.identity.display_name.lower())


def _dirty_worktree_reason(project_path: Path, has_git: bool) -> str:
    if not has_git:
        return ""
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=project_path,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return "git-status-unavailable"
    if result.returncode != 0:
        return "git-status-unavailable"
    return "dirty-worktree" if result.stdout.strip() else ""


def _ambiguous_primary_context_reason(project_path: Path) -> str:
    claude_path = project_path / "CLAUDE.md"
    agents_path = project_path / "AGENTS.md"
    if not claude_path.exists() or not agents_path.exists():
        return ""
    claude_text = claude_path.read_text(errors="replace").strip()
    if claude_text in {"", "@AGENTS.md"}:
        return ""
    if MANAGED_CONTEXT_START in claude_text:
        return ""
    agents_text = agents_path.read_text(errors="replace").strip()
    if not agents_text or MANAGED_CONTEXT_START in agents_text:
        return ""
    return "ambiguous-primary-context"


def _missing_fields_for_project(project: PortfolioTruthProject) -> list[str]:
    return friendly_missing_fields(
        type(
            "InlineAnalysis",
            (),
            {
                "missing_fields": [
                    label
                    for present, label in (
                        (
                            project.derived.project_summary_present,
                            "what the project is",
                        ),
                        (project.derived.current_state_present, "current state"),
                        (project.derived.stack_present, "stack"),
                        (project.derived.run_instructions_present, "how to run"),
                        (project.derived.known_risks_present, "known risks"),
                        (
                            project.derived.next_recommended_move_present,
                            "next recommended move",
                        ),
                    )
                    if not present
                ]
            },
        )()
    )


def _suggested_catalog_seed(project: PortfolioTruthProject) -> dict[str, str]:
    seed = {
        "owner": project.declared.owner or "d",
        "lifecycle_state": project.declared.lifecycle_state or "active",
        "review_cadence": project.declared.review_cadence
        or (
            ("weekly" if project.derived.activity_status == "active" else "monthly")
            if project.derived.last_meaningful_activity_at is not None
            else ""
        ),
        "intended_disposition": project.declared.intended_disposition
        or _infer_disposition(project),
    }
    category = project.declared.category or ""
    tool_provenance = project.declared.tool_provenance or ""
    if category and category != "unknown":
        seed["category"] = category
    if tool_provenance and tool_provenance != "unknown":
        seed["tool_provenance"] = tool_provenance
    return {key: value for key, value in seed.items() if value}


def _infer_disposition(project: PortfolioTruthProject) -> str:
    lower_name = project.identity.display_name.lower()
    if any(token in lower_name for token in ("sandbox", "eval", "stress", "terrarium")):
        return "experiment"
    return "maintain"


def _catalog_repo_key(project: PortfolioTruthProject) -> str:
    return project.identity.display_name


def _merge_catalog_seeds(
    catalog_path: Path,
    seeds: dict[str, dict[str, str]],
    *,
    before_write: Callable[[], None] | None = None,
    verify_before_write: Callable[[], None] | None = None,
    catalog_projects: list[tuple[bool, dict[str, str]]] | None = None,
    catalog_is_pinned: bool = False,
    expected_parent_identity: dict | None = None,
    expected_catalog_identity=_UNBOUND_CATALOG,
) -> str | None:
    from github_repo_auditor.replacement_metadata import (
        require_verified_replacement_support,
    )

    require_verified_replacement_support()
    if yaml is None:
        raise ValueError("YAML support is required to update the portfolio catalog")
    from github_repo_auditor.automation_proposals import canonical_queue_path

    if not catalog_is_pinned:
        catalog_path = canonical_queue_path(catalog_path)

    # Different proposal queues can target the same catalog. Serialize on the
    # canonical catalog path as well as the caller's queue lock.
    if not catalog_path.parent.is_dir():
        raise FileNotFoundError(f"Catalog parent does not exist: {catalog_path.parent}")
    with pin_catalog_parent(catalog_path, expected_parent_identity) as (parent_fd, _):
        from github_repo_auditor.replacement_metadata import (
            require_replacement_mount,
            require_private_access,
        )

        require_replacement_mount(parent_fd)
        require_private_access(parent_fd, directory=True, parent=True)

        lock_name = f".{catalog_path.name}.lock"
        try:
            lock_fd = os.open(
                lock_name,
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
                0o600,
                dir_fd=parent_fd,
            )
        except FileNotFoundError:
            # Concurrent creation on macOS can return ENOENT even though the
            # other creator installed the lock. Never retry through a pathname.
            lock_fd = os.open(lock_name, os.O_RDWR | os.O_NOFOLLOW, dir_fd=parent_fd)

        def verify_lock() -> None:
            if not os.path.samestat(
                os.fstat(lock_fd),
                os.stat(lock_name, dir_fd=parent_fd, follow_symlinks=False),
            ):
                raise ValueError("Portfolio catalog lock changed.")
            require_private_access(lock_fd, directory=False)

        def verify_write() -> None:
            if verify_before_write is not None:
                verify_before_write()
            verify_lock()

        try:
            verify_lock()
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            verify_lock()
            return _merge_catalog_seeds_locked(
                catalog_path,
                seeds,
                parent_fd=parent_fd,
                before_write=before_write,
                verify_before_write=verify_write,
                catalog_projects=catalog_projects,
                expected_catalog_identity=expected_catalog_identity,
            )
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)


@contextmanager
def pin_catalog_parent(path: Path, expected: dict | None = None):
    from github_repo_auditor.local_identity import (
        _descriptor_identity,
        local_project_identity,
    )

    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        identity = _descriptor_identity(fd)
        if identity != local_project_identity(str(path.parent)) or (
            expected is not None and identity != expected
        ):
            raise ValueError("Portfolio catalog directory changed; preview again.")
        yield fd, identity
    finally:
        os.close(fd)


def _merge_catalog_seeds_locked(
    catalog_path: Path,
    seeds: dict[str, dict[str, str]],
    *,
    parent_fd: int,
    before_write: Callable[[], None] | None,
    verify_before_write: Callable[[], None] | None = None,
    catalog_projects: list[tuple[bool, dict[str, str]]] | None,
    expected_catalog_identity=_UNBOUND_CATALOG,
) -> str | None:
    def verify_parent() -> None:
        if not os.path.samestat(
            os.fstat(parent_fd), catalog_path.parent.stat(follow_symlinks=False)
        ):
            raise ValueError("Portfolio catalog directory changed.")

    replaced = False
    try:
        verify_parent()
        content, mode, identity = _prepare_catalog_seeds(
            catalog_path, seeds, catalog_projects=catalog_projects, dir_fd=parent_fd
        )
        if expected_catalog_identity is not _UNBOUND_CATALOG and (
            identity != expected_catalog_identity
        ):
            raise ValueError(
                "Portfolio catalog changed after preflight; reconcile the update."
            )
        verify_parent()
        if _catalog_snapshot(catalog_path, dir_fd=parent_fd)[1] != identity:
            raise ValueError("Portfolio catalog changed while preparing the update.")
        if (
            identity is not None
            and hashlib.sha256(content.encode()).hexdigest() == identity[2]
        ):
            return None
        with private_replacement_file_at(parent_fd) as (fd, directory_fd):
            encoded = content.encode("utf-8")
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(encoded)
                stream.flush()
                metadata = copy_replacement_metadata(
                    catalog_path.name, fd, dir_fd=parent_fd
                )
                os.fsync(fd)
            if before_write is not None:
                before_write()
            from github_repo_auditor.queue_directory import (
                verify_pinned_queue_directory,
            )

            if verify_before_write is not None:
                verify_before_write()
            verify_pinned_queue_directory()
            verify_parent()
            if _catalog_snapshot(catalog_path, dir_fd=parent_fd)[1] != identity:
                raise OSError(
                    "Portfolio catalog changed before replacement; reconcile before retrying."
                )
            verify_replacement_metadata(catalog_path.name, metadata, dir_fd=parent_fd)
            os.replace(
                "replacement",
                catalog_path.name,
                src_dir_fd=directory_fd,
                dst_dir_fd=parent_fd,
            )
            replaced = True
            os.fsync(parent_fd)
            return hashlib.sha256(encoded).hexdigest()
    except (OSError, ValueError) as error:
        if replaced:
            from github_repo_auditor.automation_executor import (
                ProposalPublicationUncertain,
            )

            raise ProposalPublicationUncertain(
                "Catalog was replaced but durability is uncertain; reconcile before retrying."
            ) from error
        raise


def _catalog_snapshot(
    path: Path,
    *,
    dir_fd: int | None = None,
) -> tuple[bytes | None, tuple[int, int, str, int] | None]:
    try:
        fd = os.open(
            path.name if dir_fd is not None else path,
            os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=dir_fd,
        )
    except FileNotFoundError:
        return None, None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Portfolio catalog must be a regular file.")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            content = stream.read()
        identity = (
            info.st_dev,
            info.st_ino,
            hashlib.sha256(content).hexdigest(),
            stat.S_IMODE(info.st_mode),
        )
        return content, identity
    finally:
        os.close(fd)


def _prepare_catalog_seeds(
    catalog_path: Path,
    seeds: dict[str, dict[str, str]],
    *,
    catalog_projects: list[tuple[bool, dict[str, str]]] | None = None,
    dir_fd: int | None = None,
) -> tuple[str, int, tuple[int, int, str, int] | None]:
    if not catalog_path.parent.is_dir():
        raise FileNotFoundError(f"Catalog parent does not exist: {catalog_path.parent}")
    if yaml is None:
        raise ValueError("YAML support is required to update the portfolio catalog")
    from github_repo_auditor.portfolio_catalog import _normalize_key, load_catalog_yaml

    raw, identity = _catalog_snapshot(catalog_path, dir_fd=dir_fd)
    try:
        content = raw.decode("utf-8") if raw is not None else ""
        if any(
            isinstance(token, (yaml.tokens.AnchorToken, yaml.tokens.AliasToken))
            for token in yaml.scan(content)
        ):
            raise ValueError(
                "Catalog YAML anchors and aliases require manual handling."
            )
        data = load_catalog_yaml(content) if raw is not None else {}
    except yaml.YAMLError as error:
        raise ValueError(f"Malformed portfolio catalog YAML: {error}") from error
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("Portfolio catalog root must be a mapping")
    repos = data.setdefault("repos", {})
    if not isinstance(repos, dict):
        raise ValueError("Portfolio catalog repos must be a mapping")
    # Isolate the catalog section from any YAML alias elsewhere in the file.
    repos = copy.deepcopy(repos)
    data["repos"] = repos
    normalized_keys: dict[str, str] = {}
    aliases: set[str] = set()
    for key, entry in repos.items():
        if not isinstance(key, str) or not _normalize_key(key):
            raise ValueError(
                "Portfolio catalog repository keys must be nonempty strings"
            )
        normalized = _normalize_key(key)
        if normalized in normalized_keys:
            raise ValueError(
                "Portfolio catalog contains duplicate normalized repository keys"
            )
        normalized_keys[normalized] = key
        if isinstance(entry, dict):
            raw_aliases = entry.get("aliases") or []
            if not isinstance(raw_aliases, list):
                raise ValueError("Portfolio catalog aliases must be a list")
            aliases.update(_normalize_key(str(alias)) for alias in raw_aliases)
    original_matches = []
    if catalog_projects is not None:
        from github_repo_auditor.portfolio_catalog import (
            _normalize_repo_entries,
            catalog_entry_for_repo,
        )

        errors: list[str] = []
        original_repos = _normalize_repo_entries(repos, {}, errors, [])
        if errors:
            raise ValueError(f"Invalid portfolio catalog: {errors[0]}")
        original_matches = [
            _normalize_key(
                str(
                    catalog_entry_for_repo(metadata, {"repos": original_repos}).get(
                        "catalog_key"
                    )
                    or ""
                )
            )
            for _, metadata in catalog_projects
        ]
    seed_keys = [_normalize_key(key) for key in seeds]
    if len(set(seed_keys)) != len(seed_keys):
        raise ValueError(
            "Portfolio catalog seed targets have duplicate normalized keys"
        )
    for repo_key, seed in seeds.items():
        normalized = _normalize_key(repo_key)
        if normalized in aliases:
            raise ValueError(
                "Portfolio catalog target conflicts with a repository alias"
            )
        actual_key = normalized_keys.get(normalized, repo_key)
        existing = repos.get(actual_key)
        if actual_key in repos and not isinstance(existing, dict):
            raise ValueError("Portfolio catalog repository entry must be a mapping")
        if existing is None:
            existing = {}
        else:
            # YAML anchors can make separate repository entries share the same
            # mapping object. Copy the approved entry before filling fields so
            # sibling catalog keys never inherit this proposal's mutation.
            existing = copy.deepcopy(existing)
        for field_name, value in seed.items():
            if value and not existing.get(field_name):
                existing[field_name] = value
        repos[actual_key] = existing
    if catalog_projects is not None:
        from github_repo_auditor.portfolio_catalog import (
            _normalize_repo_entries,
            catalog_entry_for_repo,
        )

        errors: list[str] = []
        normalized_repos = _normalize_repo_entries(repos, {}, errors, [])
        if errors:
            raise ValueError(f"Invalid portfolio catalog: {errors[0]}")
        updated_keys = {
            _normalize_key(normalized_keys.get(key, original))
            for key, original in zip(seed_keys, seeds)
        }
        for (approved, metadata), original_key in zip(
            catalog_projects, original_matches
        ):
            match = catalog_entry_for_repo(metadata, {"repos": normalized_repos})
            matched_key = _normalize_key(str(match.get("catalog_key") or ""))
            if (
                (approved and matched_key not in updated_keys)
                or (original_key and matched_key != original_key)
                or (
                    not approved
                    and (matched_key != original_key or matched_key in updated_keys)
                )
            ):
                raise ValueError(
                    "Portfolio catalog update resolves to an unapproved or ambiguous project"
                )
    if raw is None or yaml.compose(content) is None:
        prefix = content
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"
        content = prefix + yaml.safe_dump(data, sort_keys=False)
    else:
        content = _edit_catalog_yaml(content, data, seeds, normalized_keys)
    mode = identity[3] if identity is not None else 0o600
    return content, mode, identity


def _edit_catalog_yaml(
    content: str,
    expected: dict,
    seeds: dict[str, dict[str, str]],
    normalized_keys: dict[str, str],
) -> str:
    """Insert missing fields without rewriting unrelated YAML or comments."""
    from github_repo_auditor.portfolio_catalog import _normalize_key, load_catalog_yaml

    def refuse():
        raise ValueError("Catalog YAML layout requires manual handling.")

    def scalar(value):
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", value):
            if yaml.safe_load(value) == value:
                return value
        return json.dumps(value, ensure_ascii=False)

    def flow_insert(node, values):
        if node.start_mark.line != node.end_mark.line:
            refuse()
        start = node.start_mark.index
        if content[start] != "{":
            refuse()
        pairs = ", ".join(scalar(k) + ": " + scalar(v) for k, v in values.items())
        edits.append((start + 1, start + 1, pairs + (", " if node.value else "")))

    def mapping(node):
        if not isinstance(node, yaml.MappingNode):
            refuse()
        result = {}
        for key, value in node.value:
            if (
                not isinstance(key, yaml.ScalarNode)
                or key.tag != "tag:yaml.org,2002:str"
            ):
                refuse()
            result[key.value] = value
        return result

    original = load_catalog_yaml(content) or {}
    if original == expected:
        return content
    root = yaml.compose(content)
    roots = mapping(root)
    if "repos" not in roots:
        refuse()
    repos = roots["repos"]
    entries = mapping(repos)
    if repos.flow_style and repos.start_mark.line != repos.end_mark.line:
        refuse()
    newline = "\r\n" if "\r\n" in content else "\n"
    edits: list[tuple[int, int, str]] = []

    def insert_before_first(node, text: str, indent: int):
        first = node.value[0][0].start_mark
        start = content.rfind("\n", 0, first.index) + 1
        if content[start : first.index] != " " * indent:
            refuse()
        edits.append((start, start, " " * indent + text + newline))

    def replace_scalar(node, value):
        if (
            not isinstance(node, yaml.ScalarNode)
            or node.start_mark.line != node.end_mark.line
        ):
            refuse()
        start, end = node.start_mark.index, node.end_mark.index
        replacement = json.dumps(value, ensure_ascii=False)
        if start == end:
            if not start or content[start - 1] != ":":
                refuse()
            replacement = " " + replacement
        edits.append((start, end, replacement))

    additions = {}
    for seed_key, fields in seeds.items():
        key = normalized_keys.get(_normalize_key(seed_key), seed_key)
        if key not in entries:
            additions[key] = expected["repos"][key]
            continue
        entry = entries[key]
        values = mapping(entry)
        old = original["repos"][key]
        new = expected["repos"][key]
        if old == new:
            continue
        if entry.flow_style:
            added = {}
            for field_name, value in new.items():
                if field_name in old and old[field_name] == value:
                    continue
                if field_name in values:
                    replace_scalar(values[field_name], value)
                else:
                    added[field_name] = value
            if added:
                flow_insert(entry, added)
            continue
        if not entry.value:
            refuse()
        indent = entry.value[0][0].start_mark.column
        for field_name, value in new.items():
            if field_name in old and old[field_name] == value:
                continue
            if field_name in values:
                replace_scalar(values[field_name], value)
            else:
                insert_before_first(
                    entry,
                    scalar(field_name) + ": " + scalar(value),
                    indent,
                )
    if additions:
        if repos.flow_style:
            flow_insert(repos, additions)
        elif repos.value:
            indent = repos.value[0][0].start_mark.column
            for key, value in additions.items():
                insert_before_first(
                    repos,
                    json.dumps(key, ensure_ascii=False)
                    + ": "
                    + json.dumps(value, ensure_ascii=False),
                    indent,
                )
        else:
            refuse()
    for start, end, replacement in sorted(
        edits, key=lambda e: (e[0], e[1]), reverse=True
    ):
        content = content[:start] + replacement + content[end:]
    if load_catalog_yaml(content) != expected:
        refuse()
    return content


def _build_context_sections(
    project: PortfolioTruthProject, project_path: Path, *, public_only: bool = False
) -> dict[str, str]:
    primary_sections = _read_markdown_sections(
        project_path / project.derived.primary_context_file
    )
    readme_sections = _read_markdown_sections(project_path / "README.md")
    summary = _first_nonempty(
        primary_sections.get("what this project is"),
        primary_sections.get("project summary"),
        primary_sections.get("overview"),
        primary_sections.get("purpose"),
        _usable_summary(primary_sections.get("__preamble__", "")),
        readme_sections.get("project summary"),
        readme_sections.get("overview"),
        readme_sections.get("product shape"),
        readme_sections.get("product goal"),
        _usable_summary(readme_sections.get("__preamble__", "")),
        "" if public_only else project.declared.purpose,
        "No project summary is recorded in the tracked context or README."
        if public_only
        else f"{project.identity.display_name} is an active local project in the ~/Projects portfolio.",
    )
    current_state = _first_nonempty(
        primary_sections.get("current state"),
        primary_sections.get("status"),
        primary_sections.get("current phase"),
        readme_sections.get("current state"),
        readme_sections.get("status"),
        readme_sections.get("current phase"),
        "No current state is recorded in the tracked context or README."
        if public_only
        else (
            f"Portfolio truth currently marks this project as `{project.derived.activity_status}` with "
            f"`{project.derived.context_quality}` context. Phase 104 recovered minimum-viable context so future "
            f"sessions can resume without rediscovery."
        ),
    )
    stack = _first_nonempty(
        primary_sections.get("stack"),
        primary_sections.get("tech stack"),
        readme_sections.get("stack"),
        readme_sections.get("tech stack"),
        _stack_fallback(project, project_path),
    )
    run_instructions = _first_nonempty(
        primary_sections.get("how to run"),
        primary_sections.get("quick start"),
        primary_sections.get("build run"),
        primary_sections.get("local setup"),
        primary_sections.get("local development"),
        primary_sections.get("commands"),
        primary_sections.get("usage"),
        readme_sections.get("how to run"),
        readme_sections.get("quick start"),
        readme_sections.get("local setup"),
        readme_sections.get("local development"),
        readme_sections.get("commands"),
        readme_sections.get("runner commands"),
        readme_sections.get("usage"),
        _run_fallback(project_path),
    )
    run_instructions = _correct_run_instructions(run_instructions, project_path)
    known_risks = _first_nonempty(
        primary_sections.get("known risks"),
        primary_sections.get("known issues"),
        primary_sections.get("intentional limits"),
        primary_sections.get("do not"),
        readme_sections.get("known risks"),
        readme_sections.get("intentional limits"),
        readme_sections.get("known issues"),
        _risk_fallback(project, project_path),
    )
    next_move = _first_nonempty(
        primary_sections.get("next recommended move"),
        primary_sections.get("next step"),
        primary_sections.get("next steps"),
        readme_sections.get("next recommended move"),
        readme_sections.get("next step"),
        readme_sections.get("next steps"),
        (
            "Use this context plus the README and supporting docs to resume the next active task, then promote the "
            "repo beyond minimum-viable by capturing a dedicated handoff, roadmap, or discovery artifact."
        ),
    )
    return {
        "project_summary": summary.strip(),
        "current_state": current_state.strip(),
        "stack": stack.strip(),
        "run_instructions": run_instructions.strip(),
        "known_risks": known_risks.strip(),
        "next_recommended_move": next_move.strip(),
    }


def _read_markdown_sections(path: Path) -> dict[str, str]:
    text = _read_checkout_text(path.parent, Path(path.name))
    if text is None:
        return {}
    text = _strip_managed_context_block(text)
    return _split_markdown_sections(text)


def _split_markdown_sections(text: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {"__preamble__": []}
    current = "__preamble__"
    in_fenced_code = False
    for line in text.splitlines():
        if re.match(r"^\s{0,3}```", line):
            in_fenced_code = not in_fenced_code
            sections.setdefault(current, []).append(line)
            continue
        match = (
            None if in_fenced_code else re.match(r"^\s{0,3}#{1,6}\s+(.+?)\s*$", line)
        )
        if match:
            current = _normalize_heading(match.group(1))
            sections.setdefault(current, [])
            continue
        sections.setdefault(current, []).append(line)
    return {heading: "\n".join(lines).strip() for heading, lines in sections.items()}


def _normalize_heading(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def _stack_fallback(project: PortfolioTruthProject, project_path: Path) -> str:
    lines = []
    known_stack = [item for item in project.derived.stack if item.lower() != "unknown"]
    if known_stack:
        lines.append(f"- Primary stack: {', '.join(known_stack)}")
    package_json = project_path / "package.json"
    if package_json.is_file():
        lines.append("- JavaScript package manager: npm-compatible workflow")
    if (project_path / "Cargo.toml").is_file():
        lines.append("- Rust workspace contract is defined in `Cargo.toml`.")
    if (project_path / "runner.py").is_file():
        lines.append("- The repo includes a Python runner for task execution.")
    return (
        "\n".join(lines)
        or "- Stack still needs a deeper explicit handoff beyond this minimum context."
    )


_PM_LOCKFILES = {
    "pnpm": "pnpm-lock.yaml",
    "yarn": "yarn.lock",
    "bun": "bun.lockb",
}
_CI_PM_MARKERS = {
    "pnpm": ("pnpm install", "pnpm/action-setup", "pnpm test", "pnpm run"),
    "yarn": ("yarn install --frozen", "yarn install --immutable"),
    "bun": ("bun install",),
}


def _detect_package_manager(project_path: Path) -> str | None:
    """Detect canonical JS package manager from lockfile, then CI workflow, then default to npm.

    Returns None for non-JS projects.
    """
    for pm, lockfile in _PM_LOCKFILES.items():
        if (project_path / lockfile).is_file():
            return pm
    workflows_dir = project_path / ".github" / "workflows"
    if workflows_dir.is_dir():
        for ext in ("*.yml", "*.yaml"):
            for workflow in workflows_dir.glob(ext):
                try:
                    text = _read_checkout_text(
                        project_path, workflow.relative_to(project_path)
                    )
                except OSError:
                    continue
                if text is None:
                    continue
                for pm, markers in _CI_PM_MARKERS.items():
                    if any(marker in text for marker in markers):
                        return pm
    if (project_path / "package.json").is_file():
        return "npm"
    return None


_PRESCRIPTIVE_CMD_PATTERN = re.compile(
    r"\b(npm|yarn|pnpm|bun)\s+(install|run|test|build|exec|ci|add)\b",
    re.IGNORECASE,
)
_USE_ONLY_PATTERN = re.compile(
    r"(?im)^.*\buse\s+[`'\"]?(?:npm|yarn|pnpm|bun)[`'\"]?\s+only.*$\n?",
)
_MANUAL_MARKER = "<!-- manual:run-instructions -->"


def _correct_run_instructions(text: str, project_path: Path) -> str:
    """Rewrite run-instruction text when its prescribed package manager contradicts detection.

    Pass-through when:
    - The operator-marker `<!-- manual:run-instructions -->` is present (intentional override).
    - No JS package manager is detected (non-JS project).
    - Detected manager is npm (default fallback, no contradiction possible).
    - No contradicting prescriptive language is found.

    Otherwise: rewrite `X install/run/test/...` commands to use the detected manager,
    drop "use X only" lines, and prepend a breadcrumb so operators can audit the correction.
    """
    if _MANUAL_MARKER in text:
        return text
    detected = _detect_package_manager(project_path)
    if not detected or detected == "npm":
        return text
    contradictions: set[str] = set()
    for match in _PRESCRIPTIVE_CMD_PATTERN.finditer(text):
        pm = match.group(1).lower()
        if pm != detected:
            contradictions.add(pm)
    if _USE_ONLY_PATTERN.search(text):
        contradictions.add("explicit")
    if not contradictions:
        return text
    corrected = _PRESCRIPTIVE_CMD_PATTERN.sub(
        lambda m: (
            f"{detected} {m.group(2)}" if m.group(1).lower() != detected else m.group(0)
        ),
        text,
    )
    corrected = _USE_ONLY_PATTERN.sub("", corrected)
    breadcrumb = (
        f"[corrected: detected {detected} (lockfile or CI workflow); "
        f"previous text mentioned a different package manager and was rewritten]\n\n"
    )
    return breadcrumb + corrected.lstrip()


def _run_fallback(project_path: Path) -> str:
    if (project_path / "package.json").is_file():
        return "- Install dependencies with `npm install`.\n- Start local development with `npm run dev`.\n- Review the repo README for any required verification commands before shipping."
    if (project_path / "Cargo.toml").is_file():
        return "- Use `cargo run` for the normal local app loop.\n- Run the repo verification commands from the README before calling the build healthy."
    if (project_path / "runner.py").is_file():
        return "- Use `python3 runner.py` for the main local entrypoint.\n- Review the README command examples before recording or comparing runs."
    return "- Review the README and top-level scripts before the next session; this repo does not yet expose one canonical run command inside the new context block."


def _risk_fallback(project: PortfolioTruthProject, project_path: Path) -> str:
    lines = [
        "- This repo only has minimum-viable recovery context today; deeper handoff details may still live in the README and supporting docs."
    ]
    if not project.identity.has_git:
        lines.append(
            "- This project is not tracked as a local git repository, so change detection and dirty-worktree safety checks are weaker."
        )
    if project_path.name != project_path.name.strip():
        lines.append(
            "- The on-disk folder name still carries whitespace drift that can make scripted paths easier to misread."
        )
    return "\n".join(lines)


def _first_nonempty(*values: str) -> str:
    for value in values:
        if value and str(value).strip():
            return str(value).strip()
    return ""


def _usable_summary(value: str) -> str:
    stripped = value.strip()
    if re.fullmatch(r"@[-A-Za-z0-9_./ ]+\.md", stripped):
        return ""
    return stripped


def _strip_managed_context_block(text: str) -> str:
    start = text.find(MANAGED_CONTEXT_START)
    end = text.find(MANAGED_CONTEXT_END)
    if start == -1 or end == -1 or end <= start:
        return text
    end += len(MANAGED_CONTEXT_END)
    before = text[:start].rstrip()
    after = text[end:].lstrip()
    pieces = [piece for piece in (before, after) if piece]
    return "\n\n".join(pieces)
