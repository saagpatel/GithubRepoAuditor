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
from pathlib import Path

import pytest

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
        "declared_checkout_paths": [],
        "declared_path_evidence": [],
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


def test_catalog_seeds_keyed_by_display_name() -> None:
    project = _project(
        display_name="Signal & Noise", repo_full_name="owner/signal-noise"
    )
    seeds = build_catalog_seeds_for(project)

    assert set(seeds) == {"Signal & Noise"}
    assert seeds["Signal & Noise"]["owner"]  # seed carries the derived owner field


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
        _proposal(display_name="Signal & Noise", repo_full_name="owner/signal-noise"),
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


def test_batch_capacity_rejects_real_limit_before_dispatch(tmp_path, monkeypatch):
    from dataclasses import replace

    from github_repo_auditor import automation_proposals as store
    from github_repo_auditor import automation_workflow as workflow

    path = tmp_path / "queue.json"
    proposal = _proposal()
    baseline = len(store.serialize_proposals([proposal], path=path).encode())
    proposal = replace(
        proposal,
        description=proposal.description
        + "x" * (store.MAX_PROPOSAL_QUEUE_BYTES - baseline),
    )
    store.save_proposals(path, [proposal])
    original = path.read_bytes()
    assert len(original) == store.MAX_PROPOSAL_QUEUE_BYTES
    calls = []
    monkeypatch.setattr(
        workflow, "_dispatch_proposal", lambda *a, **kw: calls.append(1)
    )
    with pytest.raises(store.ProposalQueueValidationError, match="size limit"):
        workflow.execute_approved_proposals(
            proposals_path=path,
            snapshot=_snapshot(_project()),
            workspace_root=tmp_path,
            catalog_path=tmp_path / "catalog.yaml",
            executed_at=NOW,
            dry_run=False,
        )
    assert not calls and path.read_bytes() == original


def test_batch_capacity_exact_boundary_and_partial_success(tmp_path, monkeypatch):
    from dataclasses import replace

    from github_repo_auditor import automation_proposals as store
    from github_repo_auditor import automation_workflow as workflow

    path = tmp_path / "queue.json"
    first = _proposal()
    second = replace(_proposal(action_type=ACTION_CATALOG_SEED), executed_at="x" * 5000)
    catalog = tmp_path / 'café-quoted-".yaml'
    proposals = [first, second]
    # The unchanged second row is larger than its executed form.
    projected = replace(
        first,
        status=STATUS_EXECUTED,
        executed_at=NOW,
        execution_ref="x" * (workflow.MAX_EXECUTION_REFERENCE_JSON_BYTES - 2),
    )
    expected = len(store.serialize_proposals([projected, second], path=path).encode())
    monkeypatch.setattr(store, "MAX_PROPOSAL_QUEUE_BYTES", expected)
    workflow._require_batch_fits(
        proposals,
        resolved_proposals=[(p, _project()) for p in proposals],
        path=path,
        catalog_path=catalog,
        executed_at=NOW,
    )
    monkeypatch.setattr(store, "MAX_PROPOSAL_QUEUE_BYTES", expected - 1)
    with pytest.raises(store.ProposalQueueValidationError, match="size limit"):
        workflow._require_batch_fits(
            proposals,
            resolved_proposals=[(p, _project()) for p in proposals],
            path=path,
            catalog_path=catalog,
            executed_at=NOW,
        )


@pytest.mark.parametrize("reference", ["x" * 2046, "é" * 400, "x" * 2047])
def test_applied_reference_is_preserved_or_digested_without_retry(
    tmp_path, monkeypatch, reference
):
    import hashlib
    import json
    from dataclasses import asdict

    from github_repo_auditor import automation_workflow as workflow
    from github_repo_auditor.automation_executor import ExecutionResult

    path = tmp_path / "queue.json"
    proposal = _proposal()
    _write(path, proposal)
    result = ExecutionResult(
        proposal.proposal_id, "applied", "Opened.", reference=reference
    )
    calls = []

    def dispatch(*args, **kwargs):
        calls.append(1)
        return result

    monkeypatch.setattr(workflow, "_dispatch_proposal", dispatch)
    results = workflow.execute_approved_proposals(
        proposals_path=path,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
    )
    persisted = load_proposals(path)[0]
    assert calls == [1] and persisted.status == STATUS_EXECUTED
    assert results[0].reference == reference
    if (
        len(json.dumps(reference, ensure_ascii=True).encode())
        <= workflow.MAX_EXECUTION_REFERENCE_JSON_BYTES
    ):
        assert persisted.execution_ref == reference and results[0].detail == "Opened."
    else:
        encoded = json.dumps(
            asdict(result), sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode()
        assert (
            persisted.execution_ref
            == "oversized-result-json-sha256:" + hashlib.sha256(encoded).hexdigest()
        )
        assert "oversized-result digest" in results[0].detail


def test_catalog_reference_is_preflighted_before_any_dispatch(tmp_path, monkeypatch):
    from github_repo_auditor import automation_proposals as store
    from github_repo_auditor import automation_workflow as workflow

    path = tmp_path / "queue.json"
    _write(path, _proposal(), _proposal(action_type=ACTION_CATALOG_SEED))
    original = path.read_bytes()
    calls = []
    monkeypatch.setattr(
        workflow, "_dispatch_proposal", lambda *a, **kw: calls.append(1)
    )
    with pytest.raises(store.ProposalQueueValidationError, match="Catalog reference"):
        workflow.execute_approved_proposals(
            proposals_path=path,
            snapshot=_snapshot(_project()),
            workspace_root=tmp_path,
            catalog_path=tmp_path / ("é" * 400),
            executed_at=NOW,
            dry_run=False,
        )
    assert not calls and path.read_bytes() == original


def test_preview_does_not_require_space_for_execution_results(tmp_path, monkeypatch):
    from github_repo_auditor import automation_workflow as workflow
    from github_repo_auditor.automation_executor import ExecutionResult

    path = tmp_path / "queue.json"
    proposal = _proposal()
    _write(path, proposal)
    original = path.read_bytes()
    monkeypatch.setattr(
        workflow,
        "_require_batch_fits",
        lambda *a, **kw: pytest.fail("Preview must not reserve execution space."),
    )
    monkeypatch.setattr(
        workflow,
        "_dispatch_proposal",
        lambda *a, **kw: ExecutionResult(proposal.proposal_id, "dry-run", "Preview."),
    )
    results = workflow.execute_approved_proposals(
        proposals_path=path,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=True,
    )
    assert [result.outcome for result in results] == ["dry-run"]
    assert path.read_bytes() == original


def test_catalog_reservation_uses_exact_serialized_path_at_boundary(
    tmp_path, monkeypatch
):
    from dataclasses import replace

    from github_repo_auditor import automation_proposals as store
    from github_repo_auditor import automation_workflow as workflow

    path = tmp_path / "queue.json"
    catalog = Path('café-"'.replace("/", "_"))
    proposal = _proposal(action_type=ACTION_CATALOG_SEED)
    projected = replace(
        proposal, status=STATUS_EXECUTED, executed_at=NOW, execution_ref=str(catalog)
    )
    exact = len(store.serialize_proposals([projected], path=path).encode())
    monkeypatch.setattr(store, "MAX_PROPOSAL_QUEUE_BYTES", exact)
    workflow._require_batch_fits(
        [proposal],
        resolved_proposals=[(proposal, _project())],
        path=path,
        catalog_path=catalog,
        executed_at=NOW,
    )
    monkeypatch.setattr(store, "MAX_PROPOSAL_QUEUE_BYTES", exact - 1)
    with pytest.raises(store.ProposalQueueValidationError, match="size limit"):
        workflow._require_batch_fits(
            [proposal],
            resolved_proposals=[(proposal, _project())],
            path=path,
            catalog_path=catalog,
            executed_at=NOW,
        )


def test_compact_legacy_queue_can_shrink_on_success(tmp_path, monkeypatch):
    import json
    from dataclasses import replace

    from github_repo_auditor import automation_proposals as store
    from github_repo_auditor import automation_workflow as workflow
    from github_repo_auditor.automation_executor import ExecutionResult

    path = tmp_path / "queue.json"
    proposal = replace(_proposal(), execution_ref="x")
    payload = {
        "contract_version": store.CONTRACT_VERSION,
        "proposals": [proposal.to_dict()],
    }
    compact = json.dumps(payload, separators=(",", ":"))
    payload["proposals"][0]["execution_ref"] += "x" * (
        store.MAX_PROPOSAL_QUEUE_BYTES - len(compact.encode())
    )
    encoded = json.dumps(payload, separators=(",", ":")).encode()
    assert len(encoded) == store.MAX_PROPOSAL_QUEUE_BYTES
    path.write_bytes(encoded)
    loaded = store.load_proposals(path)
    assert (
        len(store._serialize_proposals(loaded).encode())
        > store.MAX_PROPOSAL_QUEUE_BYTES
    )
    calls = []

    def dispatch(*args, **kwargs):
        calls.append(1)
        return ExecutionResult(
            proposal.proposal_id, "applied", "Opened.", reference="url"
        )

    monkeypatch.setattr(workflow, "_dispatch_proposal", dispatch)
    results = workflow.execute_approved_proposals(
        proposals_path=path,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
    )
    persisted = store.load_proposals(path)[0]
    assert calls == [1] and results[0].outcome == "applied"
    assert persisted.status == STATUS_EXECUTED and persisted.execution_ref == "url"


@pytest.mark.parametrize("old_references", [("x" * 5000, "x" * 6000), ("", "x" * 6000)])
def test_preflight_measures_largest_nonempty_success_subset(
    tmp_path, monkeypatch, old_references
):
    import itertools
    from dataclasses import replace

    from github_repo_auditor import automation_proposals as store
    from github_repo_auditor import automation_workflow as workflow

    path = tmp_path / "queue.json"
    catalog = tmp_path / "catalog.yaml"
    rows = [
        replace(
            _proposal(action_type=ACTION_CATALOG_SEED),
            proposal_id=f"id{i}",
            execution_ref=ref,
        )
        for i, ref in enumerate(old_references)
    ]
    sizes = []
    for subset in itertools.product((False, True), repeat=len(rows)):
        if not any(subset):
            continue
        result = rows
        for selected, row in zip(subset, rows, strict=True):
            if selected:
                result = store.mark_executed(
                    result, row.proposal_id, executed_at=NOW, execution_ref=str(catalog)
                )
        sizes.append(len(store._serialize_proposals(result).encode()))
    maximum = max(sizes)
    monkeypatch.setattr(store, "MAX_PROPOSAL_QUEUE_BYTES", maximum)
    workflow._require_batch_fits(
        rows,
        resolved_proposals=[(p, _project()) for p in rows],
        path=path,
        catalog_path=catalog,
        executed_at=NOW,
    )
    monkeypatch.setattr(store, "MAX_PROPOSAL_QUEUE_BYTES", maximum - 1)
    with pytest.raises(store.ProposalQueueValidationError, match="size limit"):
        workflow._require_batch_fits(
            rows,
            resolved_proposals=[(p, _project()) for p in rows],
            path=path,
            catalog_path=catalog,
            executed_at=NOW,
        )


def test_applied_then_save_failure_is_specific_persistence_error(tmp_path, monkeypatch):
    from github_repo_auditor import automation_workflow as workflow
    from github_repo_auditor.automation_executor import ExecutionResult

    path = tmp_path / "queue.json"
    proposal = _proposal()
    _write(path, proposal)
    original = path.read_bytes()
    calls = []

    def dispatch(*args, **kwargs):
        calls.append("applied")
        return ExecutionResult(
            proposal.proposal_id, "applied", "Opened.", reference="url"
        )

    def denied(*args, **kwargs):
        raise PermissionError("private-path-marker")

    monkeypatch.setattr(workflow, "_dispatch_proposal", dispatch)
    monkeypatch.setattr(workflow, "save_proposals", denied)
    with pytest.raises(workflow.ProposalQueuePersistenceError) as failure:
        workflow.execute_approved_proposals(
            proposals_path=path,
            snapshot=_snapshot(_project()),
            workspace_root=tmp_path,
            catalog_path=tmp_path / "catalog.yaml",
            executed_at=NOW,
            dry_run=False,
        )
    assert isinstance(failure.value.__cause__, PermissionError)
    assert calls == ["applied"] and path.read_bytes() == original


def test_missing_project_does_not_reserve_space_for_skipped_action(tmp_path):
    from dataclasses import replace

    from github_repo_auditor import automation_proposals as store

    path = tmp_path / "queue.json"
    missing = _proposal(display_name="Missing", repo_full_name="owner/Missing")
    catalog_proposal = _proposal(action_type=ACTION_CATALOG_SEED)
    baseline = len(store._serialize_proposals([missing, catalog_proposal]).encode())
    missing = replace(
        missing,
        description=missing.description
        + "x" * (store.MAX_PROPOSAL_QUEUE_BYTES - 1024 - baseline),
    )
    store.save_proposals(path, [missing, catalog_proposal])
    assert path.stat().st_size == store.MAX_PROPOSAL_QUEUE_BYTES - 1024
    catalog = tmp_path / "catalog.yaml"
    results = execute_approved_proposals(
        proposals_path=path,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=catalog,
        executed_at=NOW,
        dry_run=False,
    )
    assert [result.outcome for result in results] == ["skipped", "applied"]
    persisted = store.load_proposals(path)
    assert persisted[0].status == STATUS_APPROVED
    assert persisted[1].status == STATUS_EXECUTED
    assert persisted[1].execution_ref == str(catalog)
    assert path.stat().st_size <= store.MAX_PROPOSAL_QUEUE_BYTES


def test_all_guaranteed_skips_do_not_require_write_capacity(tmp_path, monkeypatch):
    import json
    from dataclasses import replace

    from github_repo_auditor import automation_proposals as store

    path = tmp_path / "queue.json"
    missing = _proposal(display_name="Missing", repo_full_name="owner/Missing")
    no_slug = replace(_proposal(), proposal_id="no-slug", repo_full_name="")
    payload = {"proposals": [missing.to_dict(), no_slug.to_dict()]}
    compact = json.dumps(payload, separators=(",", ":")).encode()
    monkeypatch.setattr(store, "MAX_PROPOSAL_QUEUE_BYTES", len(compact))
    path.write_bytes(compact)
    results = execute_approved_proposals(
        proposals_path=path,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
    )
    assert [result.outcome for result in results] == ["skipped", "skipped"]
    assert path.read_bytes() == compact
