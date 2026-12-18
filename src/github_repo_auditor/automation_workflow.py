"""Content-generation + orchestration wiring for bounded automation (Arc D, phase 3b).

This is the last mile of Safe Automation: it binds the gated executor (phase 3a,
``automation_executor.py``) to the existing context-recovery content primitives,
and drives the full lifecycle loop —
``load -> filter-approved -> plan -> execute -> mark-executed -> save``.

Design rules carried from the earlier phases:

* Content is derived FRESH at execution time (recovery's ``_build_context_sections``
  + ``_suggested_catalog_seed``), so nothing goes stale between proposal and run.
* A context-PR plan produces the SAME managed block as the direct-apply recovery
  path — it reuses recovery's section builder rather than reimplementing it, so
  the two render paths can never diverge.
* The executor owns every git/gh safety rail (approval gate, never-default-branch,
  never-force, skip-dirty, dry-run-default, fail-fast). This module only builds
  the plan/seed and routes approved proposals to it.
* A context-PR is skipped when the repo has no GitHub slug — we never fabricate
  a head/base ref from the local display name.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, Callable

from github_repo_auditor.automation_executor import (
    AutomationExecutionError,
    ProposalPublicationUncertain,
    ResolvedPlanMismatch,
    CommandRunner,
    ExecutionPlan,
    ExecutionResult,
    default_command_runner,
    _execute_catalog_seed,
    _execute_context_pr,
)
from github_repo_auditor.automation_proposals import (
    ACTION_CATALOG_SEED,
    ACTION_CONTEXT_PR,
    AutomationProposal,
    canonical_queue_path,
    ProposalApprovalError,
    executable_proposals,
    load_proposals,
    mark_executed,
    save_proposals,
    require_recorded_approval,
    reserve_approval,
    release_approval_reservation,
    proposal_queue_lock,
    require_bound_queue_path,
    proposal_queue_identity,
    parse_proposals_bytes,
    prepare_proposals,
    read_regular_queue_snapshot,
    require_available_approval,
    require_single_apply_target,
)
from github_repo_auditor.portfolio_context_recovery import (
    _catalog_repo_key,
    _suggested_catalog_seed,
    write_managed_context_block,
)
from github_repo_auditor.portfolio_truth_types import (
    PortfolioTruthProject,
    PortfolioTruthSnapshot,
)
from github_repo_auditor.replacement_metadata import require_writable_regular_file
from github_repo_auditor.queue_directory import pin_queue_directory, queue_location
from github_repo_auditor.write_authority import checkout_authority_path, decide

CONTRACT_VERSION = "automation_workflow_v1"

# Auto-PR branch defaults. ``default_branch`` is the PR base / the branch the
# executor refuses to commit onto. It resolves in precedence order: an explicit
# caller override, then the repo's own detected default branch
# (``identity.default_branch``), then this portfolio-wide fallback. Passing ""
# (the new default) means "auto-detect per repo".
DEFAULT_BRANCH_PREFIX = "auto/context-"
DEFAULT_DEFAULT_BRANCH = "main"


class ProposalQueueChanged(ProposalApprovalError):
    """The queue changed before a pending effect could be authorized."""


# Collapse any run of characters git/gh would dislike into a single hyphen.
_BRANCH_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _branch_slug(project: PortfolioTruthProject) -> str:
    """A safe, lowercased branch fragment from the repo slug (never flag-like)."""
    full = project.identity.repo_full_name
    raw = full.split("/")[-1] if full else project.identity.display_name
    slug = _BRANCH_UNSAFE.sub("-", raw).strip("-_.").lower()
    return slug or "repo"


def _write_pinned_context(project: PortfolioTruthProject, tree: Path) -> None:
    from github_repo_auditor.portfolio_context_contract import (
        SUPPORTING_CONTEXT_FILES,
        analyze_project_context,
    )
    from github_repo_auditor.portfolio_truth_sources import _detect_stack

    context_names = [
        item.name
        for item in tree.iterdir()
        if item.name in SUPPORTING_CONTEXT_FILES
        or item.name in {"AGENTS.md", "CLAUDE.md"}
    ]
    analysis = analyze_project_context(tree, context_names)
    pinned = replace(
        project,
        derived=replace(
            project.derived,
            stack=_detect_stack(tree),
            context_quality=analysis.context_quality,
        ),
    )
    write_managed_context_block(pinned, tree, public_only=True)


def build_context_pr_plan(
    project: PortfolioTruthProject,
    *,
    workspace_root: Path,
    branch_prefix: str = DEFAULT_BRANCH_PREFIX,
    default_branch: str = "",
) -> ExecutionPlan:
    """Build the ``ExecutionPlan`` for a context-improvement auto-PR.

    The plan's ``apply_change`` regenerates the managed context block from the
    project's current repository signals; the executor handles all git/gh
    mechanics (and every safety rail) around it. The PR base resolves in
    precedence order: explicit ``default_branch`` arg, the repo's detected
    default branch, then the portfolio-wide fallback.
    """
    authority_reason = decide(
        project, workspace_root=workspace_root, allow_topology_only=True
    ).blocker
    if authority_reason:
        raise AutomationExecutionError(authority_reason)
    repo_path = workspace_root / checkout_authority_path(project)
    state = project.repository_state
    authority = state.get("checkout_authority") or {}
    selected = authority.get("selection", {}).get("selected_path")
    if selected:
        candidates = [
            c for c in authority.get("checkouts", []) if c.get("path") == selected
        ]
    else:
        candidates = [
            c
            for c in state.get("worktrees", [])
            if c.get("state") == "observed"
            and not c.get("bare")
            and (workspace_root / c.get("path", "")).resolve() == repo_path.resolve()
        ]
    checkout_head = str(candidates[0].get("head") or "") if len(candidates) == 1 else ""
    resolved_branch = (
        default_branch or project.identity.default_branch or DEFAULT_DEFAULT_BRANCH
    )
    display = project.identity.repo_full_name.rsplit("/", 1)[-1]
    commit_message = f"docs(context): refresh managed context block for {display}"
    pr_body = (
        f"Automated managed-context refresh for **{display}**.\n\n"
        f"Regenerates the managed context block in "
        f"`{project.derived.primary_context_file}` from current repository "
        "signals. Generated by the GithubRepoAuditor bounded-automation "
        "executor (Arc D) — review before merge."
    )
    return ExecutionPlan(
        repo_path=repo_path,
        default_branch=resolved_branch,
        branch_name=f"{branch_prefix}{_branch_slug(project)}",
        commit_message=commit_message,
        pr_title=commit_message,
        pr_body=pr_body,
        apply_change=partial(_write_pinned_context, project),
        has_git=project.identity.has_git,
        repo_full_name=project.identity.repo_full_name,
        context_file=project.derived.primary_context_file,
        checkout_head=checkout_head,
    )


def build_catalog_seeds_for(
    project: PortfolioTruthProject,
) -> dict[str, dict[str, str]]:
    """Build the catalog-seed payload (keyed by catalog repo key) for one project."""
    seed = _suggested_catalog_seed(project)
    if not seed:
        return {}
    return {_catalog_repo_key(project): seed}


def _index_projects(
    snapshot: PortfolioTruthSnapshot,
) -> tuple[dict[str, PortfolioTruthProject], dict[str, PortfolioTruthProject]]:
    """Index projects by GitHub slug and by display name (mirrors risk keying)."""
    by_slug: dict[str, PortfolioTruthProject] = {}
    by_name: dict[str, PortfolioTruthProject] = {}
    for project in snapshot.projects:
        if project.identity.repo_full_name:
            by_slug[project.identity.repo_full_name] = project
        by_name[project.identity.display_name] = project
    counts: dict[str, int] = {}
    for project in snapshot.projects:
        counts[project.identity.display_name] = (
            counts.get(project.identity.display_name, 0) + 1
        )
    by_name = {name: project for name, project in by_name.items() if counts[name] == 1}
    return by_slug, by_name


def _resolve_project(
    proposal: AutomationProposal,
    by_slug: dict[str, PortfolioTruthProject],
    by_name: dict[str, PortfolioTruthProject],
    workspace_root: Path,
) -> PortfolioTruthProject | None:
    if proposal.repo_full_name and proposal.repo_full_name in by_slug:
        return by_slug[proposal.repo_full_name]
    if proposal.repo_full_name:
        return None
    candidate = by_name.get(proposal.display_name)
    # A name-only approval cannot authorize a subsequently discovered remote.
    if proposal.action_type == ACTION_CONTEXT_PR:
        return candidate
    if (
        candidate is None
        or candidate.identity.repo_full_name
        or not proposal.local_project_path
    ):
        return None
    from github_repo_auditor.local_identity import require_local_identity

    require_local_identity(proposal.local_project_path, proposal.local_project_identity)
    try:
        root = workspace_root.resolve(strict=True)
        target = (root / candidate.identity.path).resolve(strict=True)
        target.relative_to(root)
    except (OSError, ValueError):
        return None
    return candidate if str(target) == proposal.local_project_path else None


def _require_simple_catalog_target(
    catalog_path: Path, project: PortfolioTruthProject, target: str
) -> None:
    """Refuse writes whose catalog identity depends on aliases or YAML sharing."""
    import yaml

    from github_repo_auditor.portfolio_catalog import _normalize_key, load_catalog_yaml
    from github_repo_auditor.portfolio_context_recovery import _catalog_snapshot

    raw, _ = _catalog_snapshot(catalog_path)
    if raw is None:
        return
    try:
        content = raw.decode("utf-8")
        if any(
            isinstance(token, (yaml.tokens.AnchorToken, yaml.tokens.AliasToken))
            for token in yaml.scan(content)
        ):
            raise ProposalApprovalError(
                "Catalog YAML anchors and aliases require manual handling."
            )
        data = load_catalog_yaml(content) or {}
        if not isinstance(data, dict):
            raise ValueError("Catalog root must be a mapping.")
        repos = data.get("repos") or {}
        if not isinstance(repos, dict):
            raise ValueError("Catalog repos must be a mapping.")
        identities = {
            _normalize_key(value)
            for value in (
                target,
                project.identity.path,
                project.identity.repo_full_name,
                project.identity.repo_full_name.rsplit("/", 1)[-1],
            )
            if value
        }
        for key, entry in repos.items():
            if not isinstance(key, str) or not isinstance(entry, dict):
                continue
            aliases = entry.get("aliases") or []
            if not isinstance(aliases, list) or any(
                not isinstance(a, str) for a in aliases
            ):
                raise ValueError("Catalog aliases must be strings in a list.")
            if aliases and (
                _normalize_key(key) in identities
                or any(_normalize_key(alias) in identities for alias in aliases)
            ):
                raise ProposalApprovalError(
                    "Catalog target uses aliases; handle it manually."
                )
    except yaml.YAMLError as error:
        raise ValueError(f"Malformed catalog YAML: {error}") from error


def _verify_workspace_checkout_group(
    project: PortfolioTruthProject | None,
    workspace_root: Path,
    catalog_key: str | None = None,
) -> None:
    """Reject new independent clones before using a slug's checkout authority."""
    from github_repo_auditor.portfolio_truth_sources import (
        bounded_proposal_discovery,
        discover_workspace_projects,
    )

    if project is None or (not project.identity.repo_full_name and catalog_key is None):
        return
    try:
        observations: list[dict[str, Any]] = []
        with bounded_proposal_discovery():
            projects = discover_workspace_projects(
                workspace_root, catalog_data={}, checkout_observations=observations
            )
        if catalog_key is not None:
            from github_repo_auditor.portfolio_catalog import _normalize_key

            key = _normalize_key(catalog_key)
            candidates = [
                p
                for p in projects
                if key
                in {
                    _normalize_key(str(value))
                    for value in (
                        p.get("name"),
                        p.get("path"),
                        p.get("repo_full_name"),
                        str(p.get("repo_full_name") or "").rsplit("/", 1)[-1],
                    )
                    if value
                }
            ]
            if (
                len(candidates) != 1
                or candidates[0].get("path") != project.identity.path
            ):
                raise ValueError("catalog key matches multiple or changed projects")
        if not project.identity.repo_full_name:
            return
        target_slug = project.identity.repo_full_name.casefold()
        selected_path = checkout_authority_path(project)
        for observation in observations:
            if observation.get("has_git") is not True:
                continue
            names = observation.get("_remote_repo_full_names")
            if (
                observation.get("remote_observed") is not True
                or not isinstance(names, (tuple, list))
                or any(not isinstance(name, str) or not name for name in names)
                or type(observation.get("has_remotes")) is not bool
                or observation["has_remotes"] != bool(names)
                or (
                    observation.get("repo_full_name")
                    and str(observation["repo_full_name"]).casefold()
                    not in {name.casefold() for name in names}
                )
            ):
                raise ValueError("workspace Git remote identity is unknown")
            identities = {name.casefold() for name in names}
            if target_slug in identities and (
                observation.get("path") != selected_path or identities != {target_slug}
            ):
                raise ValueError("workspace Git remote identity is ambiguous")
        matches = [
            p
            for p in projects
            if str(p.get("repo_full_name") or "").casefold()
            == project.identity.repo_full_name.casefold()
        ]
        if len(matches) != 1:
            raise ValueError("repository group changed")
        authority = matches[0].get("checkout_authority") or {}
        if authority.get("checkout_count") != 1 or (
            authority.get("selection") or {}
        ).get("selected_path") != checkout_authority_path(project):
            raise ValueError("repository checkout group changed")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ProposalApprovalError(
            "Workspace checkout group changed; refresh the proposal."
        ) from error


def _verify_catalog_project(
    project: PortfolioTruthProject | None,
    workspace_root: Path,
    *,
    approved_local_path: str | None = None,
    approved_local_identity: object = None,
) -> None:
    """Recheck the bounded identity immediately before a catalog effect."""
    from github_repo_auditor.portfolio_truth_sources import (
        _gather_git_facts,
        _git_worktree_paths,
        _observe_checkout,
        bounded_proposal_discovery,
    )

    if project is None:
        raise ProposalApprovalError(
            "Catalog project identity changed; refresh the proposal."
        )
    try:
        root = workspace_root.resolve(strict=True)
        path = root / project.identity.path
        if path.resolve(strict=True) != path or not path.is_dir():
            raise ValueError("project path changed")
        if approved_local_path is not None and str(path) != approved_local_path:
            raise ValueError("approved local path changed")
        if approved_local_path is not None:
            from github_repo_auditor.local_identity import require_local_identity

            require_local_identity(approved_local_path, approved_local_identity)
        path.relative_to(root)
        with bounded_proposal_discovery():
            facts = _gather_git_facts(path)
            if bool(facts.get("has_git")) != project.identity.has_git:
                raise ValueError("repository kind changed")
            if not project.identity.has_git:
                if project.identity.repo_full_name:
                    raise ValueError("repository identity changed")
                return
            if facts.get("remote_observed") is not True:
                raise ValueError("remote enumeration failed")
            expected_slug = project.identity.repo_full_name
            if (
                str(facts.get("repo_full_name") or "").casefold()
                != expected_slug.casefold()
            ):
                raise ValueError("remote identity changed")
            if not expected_slug and facts.get("has_remotes") is not False:
                raise ValueError("local repository acquired a remote")
            if expected_slug:
                from github_repo_auditor.git_transport_identity import (
                    github_transport_slug,
                    observe_remote_transports,
                )

                remotes = observe_remote_transports(path, timeout=5)
                if not any(
                    github_transport_slug(url).casefold() == expected_slug.casefold()
                    for remote in remotes.values()
                    for url in remote.fetch
                ):
                    raise ValueError("approved remote is unavailable")
            paths = _git_worktree_paths(path)
            if len(paths) != 1 or paths[0].resolve() != path:
                raise ValueError("worktree topology changed")
            observed = _observe_checkout(path, workspace_root=root)
            state = project.repository_state
            if expected_slug:
                authority = state.get("checkout_authority") or {}
                checkouts = authority.get("checkouts") or []
                if not authority:
                    checkouts = state.get("worktrees") or []
                expected_head = (
                    checkouts[0].get("head") if len(checkouts) == 1 else None
                )
            else:
                expected_head = (state.get("local_checkout_topology") or {}).get("head")
                if not expected_head:
                    worktrees = state.get("worktrees") or []
                    if (
                        len(worktrees) == 1
                        and worktrees[0].get("state") == "observed"
                        and worktrees[0].get("bare") is False
                        and Path(worktrees[0].get("path", "")).resolve() == path
                    ):
                        expected_head = worktrees[0].get("head")
            if (
                not expected_head
                or observed.get("state") != "observed"
                or observed.get("bare") is not False
                or observed.get("head") != expected_head
            ):
                raise ValueError("checkout observation changed")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ProposalApprovalError(
            "Catalog project identity changed or is unavailable; refresh the proposal."
        ) from error


def execute_approved_proposals(
    *,
    proposals_path: Path,
    snapshot: PortfolioTruthSnapshot,
    workspace_root: Path,
    catalog_path: Path,
    executed_at: str,
    dry_run: bool = True,
    runner: CommandRunner = default_command_runner,
    branch_prefix: str = DEFAULT_BRANCH_PREFIX,
    default_branch: str = "",
    expected_proposals_sha256: str | None = None,
    expected_catalog_sha256: str | None = None,
    expected_truth_sha256: str | None = None,
    expected_plan_sha256: str | None = None,
    expected_output_identity: str | None = None,
    standalone_queue_snapshot_sha256: str | None = None,
) -> list[ExecutionResult]:
    """Pin the physical queue directory for every public execution entry point."""
    if not dry_run:
        from github_repo_auditor.replacement_metadata import (
            require_verified_replacement_support,
        )

        require_verified_replacement_support()
    if expected_proposals_sha256 is not None:
        if (
            expected_output_identity is None
            or expected_truth_sha256 is None
            or (not dry_run and expected_plan_sha256 is None)
        ):
            raise ProposalDigestRejected(
                "Bound execution requires truth and an apply plan digest."
            )
    elif (
        expected_truth_sha256 is not None
        or expected_plan_sha256 is not None
        or expected_output_identity is not None
    ):
        raise ProposalDigestRejected("Bound execution requires a proposal digest.")
    if standalone_queue_snapshot_sha256 is not None:
        if expected_proposals_sha256 is not None:
            raise ProposalDigestRejected("Conflicting queue bindings.")
        expected_proposals_sha256 = standalone_queue_snapshot_sha256
    path = (
        require_bound_queue_path(proposals_path)
        if expected_proposals_sha256 is not None
        else canonical_queue_path(proposals_path)
    )
    if not path.parent.exists():
        if expected_proposals_sha256 is not None:
            _capture_expected_proposals(path, expected_proposals_sha256)
        return []
    from github_repo_auditor.queue_directory import parse_output_identity

    identity = (
        parse_output_identity(expected_output_identity)
        if expected_output_identity is not None
        else None
    )
    with pin_queue_directory(path, identity):
        return _execute_approved_proposals(
            proposals_path=path,
            snapshot=snapshot,
            workspace_root=workspace_root,
            catalog_path=catalog_path,
            executed_at=executed_at,
            dry_run=dry_run,
            runner=runner,
            branch_prefix=branch_prefix,
            default_branch=default_branch,
            expected_proposals_sha256=expected_proposals_sha256,
            expected_catalog_sha256=expected_catalog_sha256,
            expected_truth_sha256=expected_truth_sha256,
            expected_plan_sha256=expected_plan_sha256,
        )


def _execute_approved_proposals(
    *,
    proposals_path: Path,
    snapshot: PortfolioTruthSnapshot,
    workspace_root: Path,
    catalog_path: Path,
    executed_at: str,
    dry_run: bool = True,
    runner: CommandRunner = default_command_runner,
    branch_prefix: str = DEFAULT_BRANCH_PREFIX,
    default_branch: str = "",
    expected_proposals_sha256: str | None = None,
    expected_catalog_sha256: str | None = None,
    expected_truth_sha256: str | None = None,
    expected_plan_sha256: str | None = None,
) -> list[ExecutionResult]:
    snapshot_digest = getattr(snapshot, "catalog_source_sha256", None)
    snapshot_path = getattr(snapshot, "catalog_source_path", None)
    if snapshot_digest is not None:
        if snapshot_path != str(catalog_path.resolve()) or (
            expected_catalog_sha256 is not None
            and expected_catalog_sha256 != snapshot_digest
        ):
            expected_catalog_sha256 = "unavailable"
        else:
            expected_catalog_sha256 = snapshot_digest
    # Preview is read-only: in particular it must not create a lock file or
    # missing queue directory. Queue writes are atomic, and an apply below
    # takes the shared lock before reading its authoritative state.
    if dry_run:
        if expected_proposals_sha256 is not None:
            if expected_truth_sha256 is not None:
                verify_expected_truth(proposals_path, expected_truth_sha256)
            payload, proposals = _capture_expected_proposals(
                proposals_path, expected_proposals_sha256
            )
            return _execute_approved_proposals_locked(
                proposals_path=proposals_path,
                proposals=proposals,
                proposal_bytes=payload,
                snapshot=snapshot,
                workspace_root=workspace_root,
                catalog_path=catalog_path,
                executed_at=executed_at,
                dry_run=True,
                runner=runner,
                branch_prefix=branch_prefix,
                default_branch=default_branch,
                expected_catalog_sha256=expected_catalog_sha256,
                expected_truth_sha256=expected_truth_sha256,
                expected_plan_sha256=expected_plan_sha256,
            )
        return _execute_approved_proposals_locked(
            proposals_path=proposals_path,
            snapshot=snapshot,
            workspace_root=workspace_root,
            catalog_path=catalog_path,
            executed_at=executed_at,
            dry_run=True,
            runner=runner,
            branch_prefix=branch_prefix,
            default_branch=default_branch,
            expected_catalog_sha256=expected_catalog_sha256,
            expected_truth_sha256=expected_truth_sha256,
            expected_plan_sha256=expected_plan_sha256,
        )
    bound = expected_proposals_sha256 is not None
    if bound:
        proposals_path = require_bound_queue_path(proposals_path)
    with proposal_queue_lock(proposals_path, pinned=bound) as (
        locked_queue_path,
        queue_key,
    ):
        if bound:
            require_bound_queue_path(proposals_path)
        if expected_truth_sha256 is not None:
            verify_expected_truth(locked_queue_path, expected_truth_sha256)
        if expected_proposals_sha256 is not None:
            payload, proposals, queue_identity = _read_expected_queue_snapshot(
                locked_queue_path, expected_proposals_sha256
            )
        else:
            try:
                payload, queue_identity = read_regular_queue_snapshot(locked_queue_path)
            except FileNotFoundError:
                payload, queue_identity = None, None
            proposals = (
                parse_proposals_bytes(payload, path=locked_queue_path)
                if payload is not None
                else []
            )
        if proposal_queue_identity(locked_queue_path) != queue_identity:
            raise ProposalApprovalError(
                "Proposal queue changed after reading its snapshot."
            )
        if payload is not None:
            parse_proposals_bytes(
                payload, path=locked_queue_path, require_current_contract=True
            )
        require_single_apply_target(proposals)
        if queue_identity is not None:
            try:
                name, directory_fd = queue_location(locked_queue_path)
                require_writable_regular_file(name, dir_fd=directory_fd)
            except FileNotFoundError as error:
                raise ProposalApprovalError(
                    "Proposal queue changed after reading its snapshot."
                ) from error
        return _execute_approved_proposals_locked(
            proposals_path=locked_queue_path,
            queue_key=queue_key,
            queue_identity=queue_identity,
            proposals=proposals,
            proposal_bytes=payload,
            snapshot=snapshot,
            workspace_root=workspace_root,
            catalog_path=catalog_path,
            executed_at=executed_at,
            dry_run=dry_run,
            runner=runner,
            branch_prefix=branch_prefix,
            default_branch=default_branch,
            expected_catalog_sha256=expected_catalog_sha256,
            expected_truth_sha256=expected_truth_sha256,
            expected_plan_sha256=expected_plan_sha256,
        )


def _execute_approved_proposals_locked(
    *,
    proposals_path: Path,
    queue_key: str | None = None,
    queue_identity: tuple[int, int, str] | None = None,
    proposals: list[AutomationProposal] | None = None,
    proposal_bytes: bytes | None = None,
    snapshot: PortfolioTruthSnapshot,
    workspace_root: Path,
    catalog_path: Path,
    executed_at: str,
    dry_run: bool = True,
    runner: CommandRunner = default_command_runner,
    branch_prefix: str = DEFAULT_BRANCH_PREFIX,
    default_branch: str = "",
    expected_catalog_sha256: str | None = None,
    expected_truth_sha256: str | None = None,
    expected_plan_sha256: str | None = None,
) -> list[ExecutionResult]:
    """Execute every APPROVED proposal in the queue, behind the executor's rails.

    Only proposals an operator has approved are acted on. Each one is routed by
    ``action_type`` to the right executor entry point with freshly-derived
    content. A real apply (``outcome == "applied"``) transitions the proposal to
    EXECUTED and the queue is persisted; dry runs, skips, and failures leave the
    queue untouched so the operator can re-run.
    """
    from github_repo_auditor.queue_directory import (
        require_observation_pin,
        require_queue_pin,
    )

    if dry_run:
        require_observation_pin(proposals_path)
    else:
        require_queue_pin(proposals_path)
    if proposals is None:
        proposals = (
            parse_proposals_bytes(proposal_bytes, path=proposals_path)
            if proposal_bytes is not None
            else load_proposals(proposals_path)
        )
    manual_only = False
    if dry_run:
        from github_repo_auditor.replacement_metadata import (
            require_verified_replacement_support,
        )

        try:
            require_verified_replacement_support()
        except OSError:
            # Informational previews cannot issue or consult approval authority.
            manual_only = True
    catalog_source = catalog_path
    catalog_error: Exception | None = None
    if any(
        proposal.action_type == ACTION_CATALOG_SEED
        for proposal in executable_proposals(proposals)
    ):
        try:
            catalog_path = canonical_queue_path(catalog_source)
        except (OSError, RuntimeError) as error:
            catalog_error = error
        if catalog_error is None:
            try:
                same_catalog = proposals_path.samefile(catalog_path)
            except OSError:
                same_catalog = proposals_path.resolve() == catalog_path.resolve()
            if same_catalog:
                raise ValueError(
                    "Proposal queue and portfolio catalog must be distinct files."
                )
    by_slug, by_name = _index_projects(snapshot)

    working = list(proposals)
    results: list[ExecutionResult] = []
    queue_drift = False

    def check_queue() -> None:
        if expected_truth_sha256 is not None:
            verify_expected_truth(proposals_path, expected_truth_sha256)
        try:
            current = proposal_queue_identity(proposals_path)
        except (OSError, ValueError, ProposalApprovalError) as error:
            raise ProposalQueueChanged(
                "Proposal queue changed; reconcile before retrying."
            ) from error
        if current != queue_identity:
            raise ProposalQueueChanged(
                "Proposal queue changed; reconcile before retrying."
            )

    for proposal in executable_proposals(proposals):
        project = None
        reservation_created = False

        def reserve_before_mutation() -> None:
            nonlocal reservation_created
            # Check capacity before consuming approval or making an external change.
            reference_bound = (
                f"https://github.com/{proposal.repo_full_name}/pull/" + "9" * 20
                if proposal.action_type == ACTION_CONTEXT_PR
                else str(catalog_path)
            )
            prepare_proposals(
                mark_executed(
                    working,
                    proposal.proposal_id,
                    executed_at=executed_at,
                    execution_ref=reference_bound,
                )
            )
            check_queue()
            _verify_workspace_checkout_group(
                project,
                workspace_root,
                proposal.display_name
                if proposal.action_type == ACTION_CATALOG_SEED
                else None,
            )
            if proposal.action_type == ACTION_CATALOG_SEED:
                check_catalog_snapshot()
                _require_simple_catalog_target(
                    catalog_path, project, proposal.display_name
                )
                _verify_catalog_project(
                    project,
                    workspace_root,
                    approved_local_path=(
                        proposal.local_project_path
                        if not proposal.repo_full_name
                        else None
                    ),
                    approved_local_identity=proposal.local_project_identity,
                )
            check_queue()
            name, directory_fd = queue_location(proposals_path)
            require_writable_regular_file(name, dir_fd=directory_fd)
            reserve_approval(
                proposals_path, proposal, queue_key=queue_key, catalog_path=catalog_path
            )
            reservation_created = True

        def check_catalog_snapshot() -> None:
            if expected_catalog_sha256 is None:
                raise ProposalApprovalError(
                    "Catalog snapshot has no source binding; refresh the proposal."
                )
            if not catalog_path.parent.is_dir():
                raise FileNotFoundError("Catalog parent does not exist.")
            from github_repo_auditor.portfolio_context_recovery import _catalog_snapshot

            _, identity = _catalog_snapshot(catalog_path)
            current = identity[2] if identity is not None else "missing"
            if current != expected_catalog_sha256:
                raise ProposalApprovalError(
                    "Portfolio catalog changed since discovery; refresh before retrying."
                )

        # One proposal's failure must never abandon the rest of the batch: a
        # safety-rail violation or a catalog I/O error becomes a `failed` result
        # for that proposal, and the loop continues.
        try:
            try:
                project = _resolve_project(proposal, by_slug, by_name, workspace_root)
            except (OSError, ValueError, RuntimeError) as error:
                raise ProposalApprovalError(
                    "Could not resolve proposal project; refresh the proposal."
                ) from error
            if not manual_only:
                require_recorded_approval(
                    proposals_path,
                    proposal,
                    queue_key=queue_key,
                    catalog_path=catalog_path,
                )
                require_available_approval(
                    proposals_path, proposal.proposal_id, queue_key=queue_key
                )
            if project is None:
                results.append(
                    ExecutionResult(
                        proposal.proposal_id,
                        "skipped",
                        "Manual handling required: project-not-found"
                        if manual_only
                        else "project-not-found",
                    )
                )
                continue
            _verify_workspace_checkout_group(
                project,
                workspace_root,
                proposal.display_name
                if proposal.action_type == ACTION_CATALOG_SEED
                else None,
            )
            if proposal.action_type == ACTION_CATALOG_SEED:
                if catalog_error is not None:
                    raise AutomationExecutionError(str(catalog_error))
                try:
                    current_catalog = canonical_queue_path(catalog_source)
                except (OSError, RuntimeError, ValueError) as error:
                    raise AutomationExecutionError(
                        f"Portfolio catalog target cannot be resolved: {error}"
                    ) from error
                if current_catalog != catalog_path:
                    raise AutomationExecutionError(
                        "Portfolio catalog target changed before dispatch."
                    )
                check_catalog_snapshot()
                if dry_run:
                    try:
                        _require_simple_catalog_target(
                            catalog_path, project, proposal.display_name
                        )
                    except ProposalApprovalError as error:
                        results.append(
                            ExecutionResult(
                                proposal.proposal_id,
                                "skipped",
                                f"Manual handling required: {error}",
                            )
                        )
                        continue
                _verify_catalog_project(
                    project,
                    workspace_root,
                    approved_local_path=(
                        proposal.local_project_path
                        if not proposal.repo_full_name
                        else None
                    ),
                    approved_local_identity=proposal.local_project_identity,
                )
            preflight = _preflight_proposal(
                proposal, project, snapshot=snapshot, workspace_root=workspace_root
            )
            if preflight is not None:
                result = preflight
                results.append(result)
                continue
            result = _dispatch_proposal(
                proposal,
                project,
                workspace_root=workspace_root,
                catalog_path=catalog_path,
                dry_run=dry_run,
                runner=runner,
                branch_prefix=branch_prefix,
                default_branch=default_branch,
                snapshot=snapshot,
                before_mutation=(None if dry_run else reserve_before_mutation),
                verify_before_write=check_queue,
                **(
                    {
                        "resolve_plan": True,
                        "expected_plan_sha256": expected_plan_sha256,
                    }
                    if expected_truth_sha256 is not None or manual_only
                    else {}
                ),
            )
        except ProposalPublicationUncertain:
            raise
        except ResolvedPlanMismatch as error:
            raise ProposalDigestRejected(str(error)) from error
        except ProposalQueueChanged as error:
            results.append(ExecutionResult(proposal.proposal_id, "failed", str(error)))
            queue_drift = True
            break
        except (
            AutomationExecutionError,
            OSError,
            ProposalApprovalError,
            subprocess.TimeoutExpired,
            ValueError,
        ) as error:
            detail = str(error).strip()
            if isinstance(error, subprocess.TimeoutExpired):
                detail = f"Command timed out: {error}"
            if reservation_created and isinstance(
                error, (OSError, subprocess.TimeoutExpired)
            ):
                raise ProposalPublicationUncertain(
                    f"Outcome may be uncertain; inspect the target state before retrying: {detail}"
                ) from error
            result = ExecutionResult(proposal.proposal_id, "failed", detail)

        if manual_only:
            result = ExecutionResult(
                proposal.proposal_id,
                "skipped",
                f"Manual handling required: {proposal.action_type} for {proposal.display_name}; "
                f"verified approval storage is unavailable. Preview: {result.detail}",
            )
        results.append(result)
        if result.outcome == "applied" and result.catalog_sha256 is not None:
            expected_catalog_sha256 = result.catalog_sha256
        if not dry_run and reservation_created and result.outcome == "skipped":
            try:
                release_approval_reservation(
                    proposals_path, proposal.proposal_id, queue_key=queue_key
                )
            except (OSError, ProposalApprovalError) as error:
                result = ExecutionResult(
                    proposal.proposal_id,
                    "failed",
                    f"Could not release approval reservation; reconcile before retrying: {error}",
                )
                results[-1] = result
        if result.outcome == "applied":
            try:
                working = mark_executed(
                    working,
                    proposal.proposal_id,
                    executed_at=executed_at,
                    execution_ref=result.reference,
                )
            except (ValueError, ProposalApprovalError) as error:
                raise ProposalPublicationUncertain(
                    "Effect completed but queue transition failed; reconcile before retrying."
                ) from error

    if queue_drift:
        if any(result.outcome == "applied" for result in results):
            raise ProposalPublicationUncertain(
                "Effect completed but the queue changed; reconcile before retrying."
            )
        return [
            ExecutionResult(
                result.proposal_id,
                "failed",
                "Effect may have completed but the queue changed; reconcile before retrying.",
            )
            if result.outcome == "applied"
            else result
            for result in results
        ]
    if any(result.outcome == "applied" for result in results):
        try:
            check_queue()
            save_proposals(
                proposals_path,
                working,
                resolve_path=False,
                expected_identity=queue_identity,
            )
        except (OSError, ProposalApprovalError, ValueError) as error:
            raise ProposalPublicationUncertain(
                f"Effect completed but queue persistence failed; reconcile before retrying: {error}"
            ) from error

    return results


class ProposalDigestRejected(ValueError):
    """Expected queue input was rejected before any proposal mutation."""


def verify_expected_truth(proposals_path: Path, expected: str) -> None:
    """Verify the exact displayed truth bytes through the pinned output directory."""
    import os
    import stat

    from github_repo_auditor.portfolio_truth_types import (
        MAX_PORTFOLIO_TRUTH_BYTES,
        TRUTH_LATEST_FILENAME,
    )
    from github_repo_auditor.strict_json import load_unique_json

    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ProposalDigestRejected("Expected truth SHA-256 is invalid.")
    try:
        name, directory_fd = queue_location(
            proposals_path.parent / TRUTH_LATEST_FILENAME
        )

        def open_truth(path, flags):
            return os.open(
                path, flags | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory_fd
            )

        with open(name, "rb", opener=open_truth) as stream:
            before = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_nlink != 1
                or before.st_size > MAX_PORTFOLIO_TRUTH_BYTES
            ):
                raise ValueError(
                    "Portfolio truth is not a supported regular file or exceeds the size limit."
                )
            digest = hashlib.sha256()
            chunks = []
            size = 0
            while chunk := stream.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_PORTFOLIO_TRUTH_BYTES:
                    raise ValueError("Portfolio truth exceeds the size limit.")
                digest.update(chunk)
                chunks.append(chunk)
            after = os.fstat(stream.fileno())
            named = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)

            def identity(info):
                return (
                    info.st_dev,
                    info.st_ino,
                    info.st_mode,
                    info.st_nlink,
                    info.st_size,
                    info.st_ctime_ns,
                )

            if identity(before) != identity(after) or identity(after) != identity(
                named
            ):
                raise ValueError("Portfolio truth changed during verification.")
            if digest.hexdigest() != expected:
                raise ProposalDigestRejected(
                    "Displayed portfolio truth changed; reload and preview again."
                )
            if not isinstance(load_unique_json(b"".join(chunks)), dict):
                raise ValueError("Portfolio truth must be an object.")
    except (OSError, ValueError, RecursionError, UnicodeError) as error:
        raise ProposalDigestRejected(str(error)) from error


def _verify_proposals_digest(payload: bytes | None, expected: str) -> bytes:
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ProposalDigestRejected(
            "Expected proposal SHA-256 must be 64 lowercase hexadecimal characters."
        )
    if payload is None:
        raise ProposalDigestRejected("Expected proposals file is missing.")
    actual = hashlib.sha256(payload).hexdigest()
    if actual != expected:
        raise ProposalDigestRejected(
            "Proposal queue SHA-256 does not match the expected digest."
        )
    return payload


def _read_expected_queue_snapshot(
    proposals_path: Path, expected: str
) -> tuple[bytes, list[AutomationProposal], tuple[int, int, str]]:
    try:
        try:
            payload, identity = read_regular_queue_snapshot(proposals_path)
        except FileNotFoundError:
            payload, identity = None, None
        payload = _verify_proposals_digest(payload, expected)
        assert identity is not None
        return payload, parse_proposals_bytes(payload, path=proposals_path), identity
    except ProposalDigestRejected:
        raise
    except (OSError, ValueError) as error:
        raise ProposalDigestRejected(str(error)) from error


def _capture_expected_proposals(
    proposals_path: Path, expected: str
) -> tuple[bytes, list[AutomationProposal]]:
    try:
        path = require_bound_queue_path(proposals_path)
    except (OSError, ValueError, ProposalApprovalError) as error:
        raise ProposalDigestRejected(str(error)) from error
    payload, proposals, _ = _read_expected_queue_snapshot(path, expected)
    return payload, proposals


def _preflight_proposal(
    proposal: AutomationProposal,
    project: PortfolioTruthProject | None,
    *,
    snapshot: PortfolioTruthSnapshot,
    workspace_root: Path,
) -> ExecutionResult | None:
    """Return a known pre-effect skip/block before consuming an approval."""
    if project is None:
        return ExecutionResult(proposal.proposal_id, "skipped", "project-not-found")
    if proposal.action_type in {ACTION_CONTEXT_PR, ACTION_CATALOG_SEED}:
        authority_reason = decide(
            project,
            workspace_root=workspace_root,
            allow_topology_only=True,
            allow_local_topology=proposal.action_type == ACTION_CATALOG_SEED,
        ).blocker
        if authority_reason:
            return ExecutionResult(proposal.proposal_id, "failed", authority_reason)
    if proposal.action_type == ACTION_CATALOG_SEED:
        from github_repo_auditor.portfolio_catalog import _normalize_key

        catalog_key = _catalog_repo_key(project)
        matching_projects = [
            candidate
            for candidate in snapshot.projects
            if _normalize_key(catalog_key)
            in {
                _normalize_key(value)
                for value in (
                    candidate.identity.display_name,
                    candidate.identity.path,
                    candidate.identity.repo_full_name,
                    candidate.identity.repo_full_name.rsplit("/", 1)[-1],
                )
                if value
            }
        ]
        if catalog_key != proposal.display_name:
            return ExecutionResult(
                proposal.proposal_id,
                "failed",
                "catalog-target-changed: approved catalog key does not match the current project name",
            )
        if len(matching_projects) != 1:
            return ExecutionResult(
                proposal.proposal_id,
                "failed",
                "catalog-target-ambiguous: catalog key does not identify exactly one project",
            )
    if proposal.action_type == ACTION_CONTEXT_PR and not proposal.repo_full_name:
        return ExecutionResult(proposal.proposal_id, "skipped", "no-repo-full-name")
    if proposal.action_type not in {ACTION_CONTEXT_PR, ACTION_CATALOG_SEED}:
        return ExecutionResult(
            proposal.proposal_id,
            "skipped",
            f"unknown-action:{proposal.action_type}",
        )
    return None


def _dispatch_proposal(
    proposal: AutomationProposal,
    project: PortfolioTruthProject | None,
    *,
    workspace_root: Path,
    catalog_path: Path,
    dry_run: bool,
    runner: CommandRunner,
    branch_prefix: str,
    default_branch: str,
    snapshot: PortfolioTruthSnapshot,
    before_mutation: Callable[[], None] | None,
    resolve_plan: bool = False,
    expected_plan_sha256: str | None = None,
    verify_before_write: Callable[[], None] | None = None,
) -> ExecutionResult:
    """Route one APPROVED proposal to the right executor entry point.

    Returns a ``skipped`` result for the policy cases (no matching project, a
    context-PR without a GitHub slug, an unknown action); otherwise it builds
    fresh content and calls the executor, whose own result/exception it surfaces.
    """
    if project is None:
        return ExecutionResult(proposal.proposal_id, "skipped", "project-not-found")

    if proposal.action_type in {ACTION_CONTEXT_PR, ACTION_CATALOG_SEED}:
        authority_reason = decide(
            project,
            workspace_root=workspace_root,
            allow_topology_only=True,
            allow_local_topology=proposal.action_type == ACTION_CATALOG_SEED,
        ).blocker
        if authority_reason:
            raise AutomationExecutionError(authority_reason)

    if proposal.action_type == ACTION_CONTEXT_PR:
        # A context-PR needs a real GitHub slug for the head/base refs; we never
        # fabricate one from the local display name (decided 2026-06-06).
        if not proposal.repo_full_name:
            return ExecutionResult(proposal.proposal_id, "skipped", "no-repo-full-name")
        plan = build_context_pr_plan(
            project,
            workspace_root=workspace_root,
            branch_prefix=branch_prefix,
            default_branch=default_branch,
        )
        return _execute_context_pr(
            proposal,
            plan,
            dry_run=dry_run,
            runner=runner,
            before_mutation=before_mutation,
            verify_before_write=verify_before_write,
            **(
                {
                    "resolve_plan": True,
                    "expected_plan_sha256": expected_plan_sha256,
                }
                if resolve_plan
                else {}
            ),
        )

    if proposal.action_type == ACTION_CATALOG_SEED:
        return _execute_catalog_seed(
            proposal,
            catalog_path=catalog_path,
            seeds=build_catalog_seeds_for(project),
            dry_run=dry_run,
            before_mutation=before_mutation,
            verify_before_write=verify_before_write,
            catalog_is_pinned=True,
            **(
                {"resolve_plan": True, "expected_plan_sha256": expected_plan_sha256}
                if resolve_plan
                else {}
            ),
            catalog_projects=[
                (
                    candidate is project,
                    {
                        "name": candidate.identity.display_name,
                        "full_name": candidate.identity.repo_full_name
                        or candidate.identity.display_name,
                        "path": candidate.identity.path,
                    },
                )
                for candidate in snapshot.projects
            ],
        )

    return ExecutionResult(
        proposal.proposal_id, "skipped", f"unknown-action:{proposal.action_type}"
    )
