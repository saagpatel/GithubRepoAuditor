"""Tests for the Arc D phase-3b automation workflow (content-gen + orchestrator).

This is the wiring layer: it binds the gated executor (phase 3a) to the
recovery content primitives and drives the
load -> filter-approved -> plan -> execute -> mark-executed -> save loop.

The executor's own safety rails are covered in ``test_automation_executor.py``;
here we verify the *wiring* — that approved proposals get a correct plan/seed,
that only real applies transition + persist, and that the slug / resolution
policies hold.  No real git or network is touched: every command goes through an
injected ``FakeRunner``.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from github_repo_auditor.automation_executor import (
    AutomationExecutionError,
    CommandResult,
)
from github_repo_auditor.automation_proposals import (
    ACTION_CATALOG_SEED,
    ACTION_CONTEXT_PR,
    STATUS_APPROVED,
    STATUS_EXECUTED,
    STATUS_PENDING,
    STATUS_REJECTED,
    AutomationProposal,
    load_proposals,
    save_proposals,
)
from github_repo_auditor.automation_workflow import (
    build_catalog_seeds_for,
    build_context_pr_plan,
    execute_approved_proposals,
)
from github_repo_auditor.portfolio_catalog import (
    catalog_entry_for_repo,
    load_portfolio_catalog,
)
from github_repo_auditor.portfolio_context_contract import MANAGED_CONTEXT_START
from github_repo_auditor.portfolio_truth_types import (
    DeclaredFields,
    DerivedFields,
    IdentityFields,
    PortfolioTruthProject,
    PortfolioTruthSnapshot,
)

NOW = "2026-04-14T12:00:00+00:00"


class FakeRunner:
    """Records every command, returns canned results keyed by the first 2 args."""

    def __init__(
        self, results: dict[tuple[str, ...], CommandResult] | None = None
    ) -> None:
        self.calls: list[tuple[list[str], Path]] = []
        self._results = results or {}

    def __call__(self, args: list[str], cwd: Path) -> CommandResult:
        self.calls.append((list(args), cwd))
        return self._results.get(tuple(args[:2]), CommandResult(returncode=0))

    @property
    def command_args(self) -> list[list[str]]:
        return [args for args, _ in self.calls]


def _project(
    *,
    display_name: str = "MyRepo",
    path: str = "MyRepo",
    repo_full_name: str = "owner/MyRepo",
    has_git: bool = True,
    primary_context_file: str = "AGENTS.md",
    default_branch: str = "",
    repository_state: dict | None = None,
) -> PortfolioTruthProject:
    return PortfolioTruthProject(
        identity=IdentityFields(
            project_key=display_name.lower(),
            display_name=display_name,
            path=path,
            top_level_dir=path,
            group_key="g",
            group_label="G",
            section_marker="m",
            section_label="M",
            has_git=has_git,
            repo_full_name=repo_full_name,
            default_branch=default_branch,
        ),
        declared=DeclaredFields(purpose=f"{display_name} does things."),
        derived=DerivedFields(
            context_quality="minimum-viable",
            primary_context_file=primary_context_file,
            activity_status="active",
            archived=False,
            path_confidence="high",
        ),
        repository_state=repository_state or {},
    )


def _checkout_authority(
    *,
    canonical_path: str = "MyRepo",
    representative_path: str = "MyRepo",
    origin: str = "owner/MyRepo",
    state: str = "selected",
    reason_code: str = "single_clone_topology",
) -> dict:
    other_path = (
        f"{canonical_path}-linked"
        if representative_path == canonical_path
        else canonical_path
    )
    representative = {
        "path": representative_path,
        "state": "observed",
        "relation": "representative",
        "head": "1" * 40,
        "branch": "main",
        "dirty": False,
        "dirty_path_count": 0,
        "bare": False,
    }
    other = {
        "path": other_path if state == "selected" else f"Archive/{canonical_path}",
        "state": "observed",
        "relation": (
            "linked_worktree" if state == "selected" else "independent_full_clone"
        ),
        "head": ("1" if state == "selected" else "2") * 40,
        "branch": "feature",
        "dirty": False,
        "dirty_path_count": 0,
        "bare": False,
    }
    return {
        "schema_version": "CheckoutCollisionV1",
        "origin": origin,
        "canonical_project_path": canonical_path,
        "checkout_count": 2,
        "full_clone_count": 1 if state == "selected" else 2,
        "declared_checkout_paths": [representative_path] if state == "selected" else [],
        "declared_path_evidence": [
            {
                "source_path": "Repo/AGENTS.md",
                "target_checkout_path": representative_path,
            }
        ]
        if state == "selected"
        else [],
        "unresolved_declared_paths": [],
        "selection": {
            "state": state,
            "reason_code": reason_code,
            "reason": "fixture authority",
            "representative_path": representative_path,
            "selected_path": representative_path if state == "selected" else None,
            "rationale": "fixture selection",
        },
        "checkouts": [representative, other],
        "discarded_checkouts": [other],
    }


def _snapshot(*projects: PortfolioTruthProject) -> PortfolioTruthSnapshot:
    from datetime import datetime, timezone

    return PortfolioTruthSnapshot(
        schema_version="0.5.0",
        generated_at=datetime(2026, 4, 14, tzinfo=timezone.utc),
        workspace_root="/ws",
        source_summary={},
        precedence_matrix={},
        warnings=[],
        projects=list(projects),
    )


def _proposal(
    *,
    action_type: str = ACTION_CONTEXT_PR,
    display_name: str = "MyRepo",
    repo_full_name: str = "owner/MyRepo",
    status: str = STATUS_APPROVED,
) -> AutomationProposal:
    return AutomationProposal(
        proposal_id=f"{action_type}:{repo_full_name or display_name}",
        action_type=action_type,
        display_name=display_name,
        repo_full_name=repo_full_name,
        description="d",
        status=status,
        created_at=NOW,
    )


def _write(proposals_path: Path, *proposals: AutomationProposal) -> None:
    save_proposals(proposals_path, proposals)


# --- build_context_pr_plan -------------------------------------------------


def test_context_pr_plan_carries_repo_path_and_safe_branch() -> None:
    project = _project(path="nested/MyRepo", repo_full_name="owner/My Repo")
    plan = build_context_pr_plan(project, workspace_root=Path("/ws"))

    assert plan.repo_path == Path("/ws/nested/MyRepo")
    assert plan.default_branch == "main"
    assert plan.has_git is True
    # Spaced/odd slug is sanitized to a safe, lowercased, non-flag branch name.
    assert plan.branch_name == "auto/context-my-repo"
    assert not plan.branch_name.startswith("-")


def test_context_pr_plan_respects_branch_prefix_and_default_branch() -> None:
    plan = build_context_pr_plan(
        _project(),
        workspace_root=Path("/ws"),
        branch_prefix="bot/ctx-",
        default_branch="trunk",
    )
    assert plan.branch_name == "bot/ctx-myrepo"
    assert plan.default_branch == "trunk"


def test_context_pr_plan_uses_repo_detected_default_branch() -> None:
    # No explicit override: the repo's own detected default branch drives the
    # PR base instead of the blanket "main".
    plan = build_context_pr_plan(
        _project(default_branch="develop"),
        workspace_root=Path("/ws"),
    )
    assert plan.default_branch == "develop"


def test_context_pr_plan_explicit_branch_overrides_repo_default() -> None:
    # An explicit caller override wins over the repo's detected default branch.
    plan = build_context_pr_plan(
        _project(default_branch="develop"),
        workspace_root=Path("/ws"),
        default_branch="trunk",
    )
    assert plan.default_branch == "trunk"


def test_context_pr_plan_blocks_unknown_checkout_authority() -> None:
    project = _project(
        repository_state={
            "checkout_authority": _checkout_authority(
                state="unknown",
                reason_code="conflicting_full_clone_heads",
            )
        }
    )

    with pytest.raises(
        AutomationExecutionError,
        match="checkout-authority-unknown:conflicting_full_clone_heads",
    ):
        build_context_pr_plan(project, workspace_root=Path("/ws"))


def test_context_pr_plan_treats_selected_path_mismatch_as_malformed() -> None:
    project = _project(
        repository_state={
            "checkout_authority": _checkout_authority(
                canonical_path="Archive/MyRepo",
                representative_path="Archive/MyRepo",
                reason_code="equivalent_full_clones",
            )
        }
    )

    with pytest.raises(
        AutomationExecutionError,
        match="checkout-authority-malformed",
    ):
        build_context_pr_plan(project, workspace_root=Path("/ws"))


def test_context_pr_plan_uses_selected_checkout_without_replacing_identity() -> None:
    project = _project(
        display_name="Repo",
        path="Repo",
        repo_full_name="owner/Repo",
        repository_state={
            "checkout_authority": _checkout_authority(
                canonical_path="Repo",
                representative_path="_codex-worktrees/repo-main",
                origin="owner/Repo",
            )
        },
    )

    plan = build_context_pr_plan(project, workspace_root=Path("/ws"))

    assert project.identity.display_name == "Repo"
    assert project.identity.path == "Repo"
    assert plan.repo_path == Path("/ws/_codex-worktrees/repo-main")


def test_context_pr_plan_rejects_malformed_authority_variants() -> None:
    variants = []

    missing_field = _checkout_authority()
    missing_field.pop("origin")
    variants.append(missing_field)

    invalid_type = _checkout_authority()
    invalid_type["selection"] = "selected"
    variants.append(invalid_type)

    invalid_count = _checkout_authority()
    invalid_count["checkout_count"] = 3
    variants.append(invalid_count)

    malformed_record = _checkout_authority()
    del malformed_record["checkouts"][0]["head"]
    variants.append(malformed_record)

    unknown_discarded = _checkout_authority()
    unknown_discarded["checkouts"][1].update(
        {
            "state": "unknown",
            "head": None,
            "branch": None,
            "dirty": None,
            "dirty_path_count": None,
            "bare": None,
        }
    )
    variants.append(unknown_discarded)

    dirty_discarded = _checkout_authority()
    dirty_discarded["checkouts"][1].update({"dirty": True, "dirty_path_count": 1})
    variants.append(dirty_discarded)

    for authority in variants:
        project = _project(repository_state={"checkout_authority": deepcopy(authority)})
        with pytest.raises(
            AutomationExecutionError,
            match="checkout-authority-malformed",
        ):
            build_context_pr_plan(project, workspace_root=Path("/ws"))


def test_context_pr_plan_apply_change_writes_managed_block(tmp_path: Path) -> None:
    project = _project(path="MyRepo")
    repo_path = tmp_path / "MyRepo"
    repo_path.mkdir()
    plan = build_context_pr_plan(project, workspace_root=tmp_path)

    plan.apply_change(repo_path)

    written = (repo_path / "AGENTS.md").read_text()
    assert MANAGED_CONTEXT_START in written


def test_context_pr_plan_apply_change_preserves_existing_text(tmp_path: Path) -> None:
    project = _project(path="MyRepo")
    repo_path = tmp_path / "MyRepo"
    repo_path.mkdir()
    (repo_path / "AGENTS.md").write_text("# Hand-written intro\n\nKeep me.\n")
    plan = build_context_pr_plan(project, workspace_root=tmp_path)

    plan.apply_change(repo_path)

    written = (repo_path / "AGENTS.md").read_text()
    assert "Keep me." in written
    assert MANAGED_CONTEXT_START in written


# --- build_catalog_seeds_for -----------------------------------------------


def test_catalog_seeds_keyed_by_qualified_repository_name() -> None:
    project = _project(
        display_name="Signal & Noise", repo_full_name="owner/signal-noise"
    )
    seeds = build_catalog_seeds_for(project)

    assert set(seeds) == {"remote:owner/signal-noise"}
    assert seeds["remote:owner/signal-noise"]["owner"]


def test_recovery_seed_omits_operator_declarations() -> None:
    project = replace(
        _project(),
        declared=DeclaredFields(
            owner="group-owner",
            lifecycle_state="manual-only",
            operating_path="archive",
            category="learning",
            tool_provenance="codex",
            automation_eligible=True,
        ),
    )
    assert build_catalog_seeds_for(project) == {
        "remote:owner/myrepo": {"review_cadence": "weekly"}
    }


@pytest.mark.parametrize(
    ("checkout_name", "operator_key", "aliases"),
    [
        ("Repo", "Repo", []),
        ("RemoteCopy", "Repo", []),
        ("Repo", "Group/Repo", []),
        ("Repo", "REMOTE:Owner/Repo", []),
        ("Repo", "OperatorEntry", ["REMOTE:OWNER/Repo"]),
    ],
)
def test_qualified_seed_fills_gaps_on_the_operator_entry(
    tmp_path: Path, checkout_name: str, operator_key: str, aliases: list[str]
) -> None:
    proposals = tmp_path / "proposals.json"
    _write(
        proposals,
        _proposal(
            action_type=ACTION_CATALOG_SEED,
            display_name="Repo",
            repo_full_name="owner/Repo",
        ),
    )
    catalog_path = tmp_path / "catalog.yaml"
    declaration = {
        "aliases": aliases,
        "notes": "operator notes",
        "owner": "operator",
        "automation_eligible": True,
    }
    catalog_path.write_text(yaml.safe_dump({"repos": {operator_key: declaration}}))
    project = _project(
        display_name=checkout_name,
        path=f"Group/{checkout_name}",
        repo_full_name="owner/Repo",
    )
    [result] = execute_approved_proposals(
        proposals_path=proposals,
        snapshot=_snapshot(project),
        workspace_root=tmp_path,
        catalog_path=catalog_path,
        executed_at=NOW,
        dry_run=False,
    )
    assert result.outcome == "applied"

    metadata = {
        "path": project.identity.path,
        "name": checkout_name,
        "full_name": "owner/Repo",
    }

    def reload_entry() -> dict:
        return catalog_entry_for_repo(metadata, load_portfolio_catalog(catalog_path))

    entry = reload_entry()
    assert entry["notes"] == "operator notes"
    assert entry["automation_eligible"] is True
    assert entry["owner"] == "operator"
    assert entry["lifecycle_state"] == "active"

    catalog = yaml.safe_load(catalog_path.read_text())
    catalog["repos"][operator_key]["automation_eligible"] = False
    catalog_path.write_text(yaml.safe_dump(catalog))
    assert reload_entry()["automation_eligible"] is False
    assert entry["catalog_key"] == operator_key
    assert list(catalog["repos"]) == [operator_key]


# --- execute_approved_proposals: gate + dry-run ----------------------------


def test_execute_ignores_non_approved(tmp_path: Path) -> None:
    proposals_path = tmp_path / "pending-proposals.json"
    _write(
        proposals_path,
        _proposal(status=STATUS_PENDING),
        _proposal(action_type=ACTION_CATALOG_SEED, status=STATUS_REJECTED),
    )
    results = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
    )
    assert results == []


def test_execute_dry_run_does_not_mutate_queue(tmp_path: Path) -> None:
    proposals_path = tmp_path / "pending-proposals.json"
    _write(proposals_path, _proposal())
    (tmp_path / "MyRepo").mkdir()

    results = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        runner=FakeRunner(),
    )

    assert [r.outcome for r in results] == ["dry-run"]
    # Queue is untouched — proposal stays APPROVED, never transitions.
    assert load_proposals(proposals_path)[0].status == STATUS_APPROVED


# --- execute_approved_proposals: real context-PR run -----------------------


def test_execute_context_pr_applies_and_persists_executed(tmp_path: Path) -> None:
    proposals_path = tmp_path / "pending-proposals.json"
    _write(proposals_path, _proposal())
    (tmp_path / "MyRepo").mkdir()
    runner = FakeRunner(
        {("gh", "pr"): CommandResult(0, "https://github.com/owner/MyRepo/pull/1\n")}
    )

    results = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=runner,
    )

    assert [r.outcome for r in results] == ["applied"]
    assert results[0].reference == "https://github.com/owner/MyRepo/pull/1"
    # Managed block actually written on the new branch.
    assert MANAGED_CONTEXT_START in (tmp_path / "MyRepo" / "AGENTS.md").read_text()
    # Real apply transitions + persists EXECUTED with the PR ref + timestamp.
    persisted = load_proposals(proposals_path)[0]
    assert persisted.status == STATUS_EXECUTED
    assert persisted.executed_at == NOW
    assert persisted.execution_ref == "https://github.com/owner/MyRepo/pull/1"
    # Never commits onto the default branch — checks out a feature branch first.
    assert ["git", "checkout", "-b", "auto/context-myrepo"] in runner.command_args


def test_execute_failed_push_keeps_proposal_approved(tmp_path: Path) -> None:
    proposals_path = tmp_path / "pending-proposals.json"
    _write(proposals_path, _proposal())
    (tmp_path / "MyRepo").mkdir()
    runner = FakeRunner({("git", "push"): CommandResult(1, "", "remote rejected")})

    results = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=runner,
    )

    assert results[0].outcome == "failed"
    # Failed apply never transitions — operator can retry.
    assert load_proposals(proposals_path)[0].status == STATUS_APPROVED


# --- execute_approved_proposals: catalog-seed real run ---------------------


def test_execute_catalog_seed_applies_and_persists_executed(tmp_path: Path) -> None:
    proposals_path = tmp_path / "pending-proposals.json"
    _write(proposals_path, _proposal(action_type=ACTION_CATALOG_SEED))
    catalog_path = tmp_path / "catalog.yaml"

    results = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=catalog_path,
        executed_at=NOW,
        dry_run=False,
    )

    assert results[0].outcome == "applied"
    assert catalog_path.exists()  # seed merged into a real (reversible) catalog file
    persisted = load_proposals(proposals_path)[0]
    assert persisted.status == STATUS_EXECUTED
    assert persisted.execution_ref == str(catalog_path)


def test_execute_catalog_seed_blocks_unknown_checkout_authority(tmp_path: Path) -> None:
    proposals_path = tmp_path / "pending-proposals.json"
    _write(proposals_path, _proposal(action_type=ACTION_CATALOG_SEED))
    catalog_path = tmp_path / "catalog.yaml"
    project = _project(
        repository_state={
            "checkout_authority": _checkout_authority(
                state="unknown",
                reason_code="conflicting_full_clone_heads",
            )
        }
    )

    results = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(project),
        workspace_root=tmp_path,
        catalog_path=catalog_path,
        executed_at=NOW,
        dry_run=False,
    )

    assert results[0].outcome == "failed"
    assert results[0].detail == (
        "checkout-authority-unknown:conflicting_full_clone_heads"
    )
    assert not catalog_path.exists()
    assert load_proposals(proposals_path)[0].status == STATUS_APPROVED


# --- execute_approved_proposals: resolution + slug policy ------------------


def test_execute_resolves_spaced_repo_by_slug(tmp_path: Path) -> None:
    project = _project(
        display_name="Signal & Noise",
        path="Signal & Noise",
        repo_full_name="owner/signal-noise",
    )
    (tmp_path / "Signal & Noise").mkdir()
    proposals_path = tmp_path / "pending-proposals.json"
    _write(
        proposals_path,
        _proposal(
            display_name="Old checkout name", repo_full_name="OWNER/Signal-Noise"
        ),
    )

    results = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(project),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=FakeRunner(),
    )

    assert results[0].outcome == "applied"


def test_execute_skips_context_pr_without_slug(tmp_path: Path) -> None:
    project = _project(repo_full_name="")
    (tmp_path / "MyRepo").mkdir()
    proposals_path = tmp_path / "pending-proposals.json"
    _write(proposals_path, _proposal(repo_full_name=""))

    results = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(project),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=FakeRunner(),
    )

    assert results[0].outcome == "skipped"
    assert results[0].detail == "no-repo-full-name"
    assert load_proposals(proposals_path)[0].status == STATUS_APPROVED


def test_execute_skips_proposal_with_no_matching_project(tmp_path: Path) -> None:
    proposals_path = tmp_path / "pending-proposals.json"
    _write(
        proposals_path, _proposal(display_name="Ghost", repo_full_name="owner/ghost")
    )

    results = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(_project()),  # different repo
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=FakeRunner(),
    )

    assert results[0].outcome == "skipped"
    assert results[0].detail == "project-not-found"


@pytest.mark.parametrize(
    ("qualified_name", "available", "detail"),
    [
        ("alpha/Shared", ["beta/Shared"], "project-not-found"),
        ("", ["alpha/Shared", "beta/Shared"], "ambiguous-project"),
    ],
)
@pytest.mark.parametrize("dry_run", [True, False])
def test_unresolved_catalog_proposal_skips_without_writing(
    tmp_path: Path,
    qualified_name: str,
    available: list[str],
    detail: str,
    dry_run: bool,
) -> None:
    queue = tmp_path / "proposals.json"
    catalog = tmp_path / "catalog.yaml"
    proposal = _proposal(
        action_type=ACTION_CATALOG_SEED,
        display_name="Shared",
        repo_full_name=qualified_name,
    )
    _write(queue, proposal)
    projects = [
        _project(display_name="Shared", path=slug, repo_full_name=slug)
        for slug in available
    ]
    [result] = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(*projects),
        workspace_root=tmp_path,
        catalog_path=catalog,
        executed_at=NOW,
        dry_run=dry_run,
    )
    assert result.proposal_id == proposal.proposal_id
    assert (result.outcome, result.detail) == ("skipped", detail)
    assert not catalog.exists()
    assert load_proposals(queue) == [proposal]


def test_execute_isolates_one_failure_from_the_rest_of_the_batch(
    tmp_path: Path,
) -> None:
    # A catalog-seed pointed at a path whose parent is missing raises OSError
    # inside the merge; that must become a `failed` result for THAT proposal and
    # leave the following context-PR proposal free to apply.
    catalog = _project(display_name="Cat", path="Cat", repo_full_name="owner/cat")
    pr = _project(display_name="MyRepo", path="MyRepo", repo_full_name="owner/MyRepo")
    (tmp_path / "MyRepo").mkdir()
    proposals_path = tmp_path / "pending-proposals.json"
    _write(
        proposals_path,
        _proposal(
            action_type=ACTION_CATALOG_SEED,
            display_name="Cat",
            repo_full_name="owner/cat",
        ),
        _proposal(),  # context-pr for MyRepo
    )

    results = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(catalog, pr),
        workspace_root=tmp_path,
        catalog_path=tmp_path
        / "missing-dir"
        / "catalog.yaml",  # parent absent -> OSError
        executed_at=NOW,
        dry_run=False,
        runner=FakeRunner(),
    )

    assert [r.outcome for r in results] == ["failed", "applied"]
    by_id = {p.proposal_id: p for p in load_proposals(proposals_path)}
    assert (
        by_id["catalog-seed:owner/cat"].status == STATUS_APPROVED
    )  # failed -> retryable
    assert by_id["context-pr:owner/MyRepo"].status == STATUS_EXECUTED
