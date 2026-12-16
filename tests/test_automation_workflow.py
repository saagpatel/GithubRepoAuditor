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
from concurrent.futures import ThreadPoolExecutor
import time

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
    ProposalApprovalError,
    approval_record_path,
    record_approval,
    read_regular_queue_snapshot,
    require_available_approval,
    reserve_approval,
    require_recorded_approval,
    proposal_queue_lock,
    revoke_approval,
    load_proposals,
    save_proposals,
)
from github_repo_auditor.automation_workflow import (
    build_catalog_seeds_for,
    build_context_pr_plan,
    execute_approved_proposals as _execute_approved_proposals,
)
from github_repo_auditor.portfolio_context_contract import MANAGED_CONTEXT_START
from github_repo_auditor.portfolio_truth_types import (
    DeclaredFields,
    DerivedFields,
    IdentityFields,
    PortfolioTruthProject,
    PortfolioTruthSnapshot,
)


def execute_approved_proposals(**kwargs):
    # Synthetic snapshots have no catalog provenance; bind their fixture input.
    if "expected_catalog_sha256" not in kwargs:
        from github_repo_auditor.portfolio_context_recovery import _catalog_snapshot

        try:
            _, identity = _catalog_snapshot(kwargs["catalog_path"])
            digest = identity[2] if identity else "missing"
        except (OSError, ValueError):
            digest = "unavailable"
        kwargs["expected_catalog_sha256"] = digest
    return _execute_approved_proposals(**kwargs)


def private_index_result(args, overrides=None):
    if args[:3] == ["git", "config", "--get-regexp"]:
        return CommandResult(1)
    if args[:2] == ["git", "ls-tree"]:
        return CommandResult(0, "AGENTS.md\0")
    if args[:2] == ["git", "--git-dir"]:
        if "init" in args:
            return CommandResult(0)
        args = ["git", *args[3:]]
    if args[:2] == ["git", "check-attr"]:
        names = args[args.index("--") + 1 :]
        return CommandResult(
            0, "".join(name + "\0filter\0unspecified\0" for name in names)
        )
    if args[:2] == ["git", "-c"] and "ls-remote" in args:
        ref = args[-1]
        return CommandResult(
            0,
            f"ref: {ref}\tHEAD\n"
            + "a" * 40
            + "\tHEAD\n"
            + "a" * 40
            + "\t"
            + ref
            + "\n",
        )
    if not (len(args) >= 4 and args[0] == "env" and args[3] == "git"):
        return None
    command = args[8:] if args[4:5] == ["-c"] else args[4:]
    overrides = overrides or {}
    if command[0] == "commit-tree" and ("git", "commit") in overrides:
        return overrides[("git", "commit")]
    if command[0] == "diff" and ("git", "diff") in overrides:
        return overrides[("git", "diff")]
    if command[0] == "check-attr":
        names = command[command.index("--") + 1 :]
        return CommandResult(
            0, "".join(name + "\0filter\0unspecified\0" for name in names)
        )
    if command[0] == "hash-object":
        return CommandResult(0, "c" * 40 + "\n")
    if command[0] == "diff":
        return CommandResult(0, "AGENTS.md\0")
    if command[0] == "write-tree":
        return CommandResult(0, "a" * 40 + "\n")
    if command[0] == "commit-tree":
        return CommandResult(0, "b" * 40 + "\n")
    if command[0] == "rev-parse":
        return CommandResult(0, "c" * 40 + "\n")
    return CommandResult(0)


NOW = "2026-04-14T12:00:00+00:00"
BASE_OID = "a" * 40
COMMIT_OID = "b" * 40


def _fake_revision(args):
    if "--git-path" in args:
        return CommandResult(0, "/tmp/fixture-objects\n")
    if args[-1] == "HEAD^{commit}":
        return CommandResult(0, COMMIT_OID + "\n")
    if args[-1] == COMMIT_OID + "^":
        return CommandResult(0, BASE_OID + "\n")
    return CommandResult(0, (BASE_OID + "\n") * 2)


@pytest.fixture(autouse=True)
def isolated_approval_state(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private-state"))
    # These orchestration tests supply synthetic discovery snapshots. Real
    # checkout revalidation is exercised by the CLI integration tests.
    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._verify_catalog_project",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._verify_workspace_checkout_group",
        lambda *args, **kwargs: None,
    )


class FakeRunner:
    """Records every command, returns canned results keyed by the first 2 args."""

    def __init__(
        self, results: dict[tuple[str, ...], CommandResult] | None = None
    ) -> None:
        self.calls: list[tuple[list[str], Path]] = []
        self._results = results or {}

    def __call__(self, args: list[str], cwd: Path) -> CommandResult:
        if args[:2] == ["git", "--git-dir"]:
            if "init" in args:
                return CommandResult(0)
            args = ["git", *args[3:]]
        self.calls.append((list(args), cwd))
        if args[:3] == ["git", "worktree", "list"]:
            return CommandResult(
                0,
                f"worktree {cwd.resolve()}\0HEAD {BASE_OID}\0branch refs/heads/main\0\0",
            )
        private = private_index_result(args, self._results)
        if private is not None:
            return private
        if args[:2] == ["git", "rev-parse"]:
            return _fake_revision(args)
        if args[:2] in (["git", "diff"], ["git", "diff-tree"]):
            return self._results.get(("git", "diff"), CommandResult(0, "AGENTS.md\0"))
        if args[:2] == ["git", "-c"] and args[-2:] == ["remote", "-v"]:
            return CommandResult(
                0,
                f"ghra-approved-push\t{args[2].split('=', 1)[1]} (fetch)\nghra-approved-push\t{args[2].split('=', 1)[1]} (push)\n",
            )
        if args[:2] == ["git", "-c"] and "push" in args:
            return self._results.get(
                ("git", "push"), CommandResult(0, f"*\t{args[-1]}\t[new branch]\n")
            )
        configured = self._results.get(tuple(args[:2]))
        if configured is not None:
            return configured
        if args[:3] == ["git", "remote", "get-url"]:
            slug = cwd.name.replace(" ", "-").replace("&", "and")
            return CommandResult(0, f"git@github.com:owner/{slug}.git\n")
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
        repository_state=(
            repository_state
            if repository_state is not None
            else {
                "worktrees": [
                    {"state": "observed", "path": path, "head": BASE_OID, "bare": False}
                ]
            }
        ),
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


def _write(
    proposals_path: Path,
    *proposals: AutomationProposal,
    catalog_path: Path | None = None,
) -> None:
    save_proposals(proposals_path, proposals)
    for proposal in proposals:
        if proposal.status == STATUS_APPROVED:
            record_approval(
                proposals_path,
                proposal,
                catalog_path=catalog_path or proposals_path.parent / "catalog.yaml",
            )


def test_catalog_seed_rejects_case_equivalent_project_names(tmp_path: Path) -> None:
    queue = tmp_path / "pending-proposals.json"
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("repos: {}\n")
    _write(
        queue,
        _proposal(
            action_type=ACTION_CATALOG_SEED,
            display_name="Alpha",
            repo_full_name="owner/one",
        ),
    )
    snapshot = _snapshot(
        _project(display_name="Alpha", path="Alpha", repo_full_name="owner/one"),
        _project(display_name="alpha", path="alpha", repo_full_name="owner/two"),
    )
    result = execute_approved_proposals(
        proposals_path=queue,
        snapshot=snapshot,
        workspace_root=tmp_path,
        catalog_path=catalog,
        executed_at=NOW,
        dry_run=False,
        runner=FakeRunner(),
    )[0]
    assert result.outcome == "failed"
    assert "ambiguous" in result.detail
    assert catalog.read_text() == "repos: {}\n"
    assert not list((tmp_path / "private-state").rglob("*.use"))


def test_batch_stops_when_queue_is_withdrawn_between_effects(
    tmp_path: Path, monkeypatch
) -> None:
    from github_repo_auditor.automation_executor import ExecutionResult

    queue = tmp_path / "pending-proposals.json"
    first = _proposal()
    second = _proposal(display_name="Second", repo_full_name="owner/Second")
    _write(queue, first, second)
    (tmp_path / "MyRepo").mkdir()
    (tmp_path / "Second").mkdir()
    effects = []
    withdrawn = []

    def dispatch(proposal, plan, *, before_mutation, **kwargs):
        before_mutation()
        effects.append(proposal.proposal_id)
        if proposal.proposal_id == first.proposal_id:
            save_proposals(queue, [first])
            withdrawn.append(queue.read_bytes())
        return ExecutionResult(proposal.proposal_id, "applied", "synthetic effect")

    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._execute_context_pr", dispatch
    )
    results = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(
            _project(),
            _project(
                display_name="Second", path="Second", repo_full_name="owner/Second"
            ),
        ),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
    )
    assert effects == [first.proposal_id]
    assert [result.outcome for result in results] == ["failed", "failed"]
    assert "reconcile" in results[0].detail.lower()
    assert queue.read_bytes() == withdrawn[0]
    assert len(list((tmp_path / "private-state").rglob("*.use"))) == 1


@pytest.mark.parametrize("bound", [False, True])
def test_deleted_queue_after_snapshot_never_dispatches_or_recreates(
    tmp_path: Path, monkeypatch, bound: bool
) -> None:
    import hashlib

    queue = tmp_path / "pending-proposals.json"
    proposal = _proposal()
    _write(queue, proposal)
    expected = hashlib.sha256(queue.read_bytes()).hexdigest() if bound else None
    snapshot_reader = read_regular_queue_snapshot

    def delete_after_read(path):
        snapshot = snapshot_reader(path)
        queue.unlink()
        return snapshot

    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow.read_regular_queue_snapshot",
        delete_after_read,
    )
    runner = FakeRunner()
    with pytest.raises(ProposalApprovalError, match="changed after reading"):
        execute_approved_proposals(
            proposals_path=queue,
            snapshot=_snapshot(_project()),
            workspace_root=tmp_path,
            catalog_path=tmp_path / "catalog.yaml",
            executed_at=NOW,
            dry_run=False,
            runner=runner,
            expected_proposals_sha256=expected,
        )
    assert not queue.exists()
    assert runner.calls == []
    require_recorded_approval(queue, proposal)
    assert not list((tmp_path / "private-state").rglob("*.use"))


@pytest.mark.parametrize("dry_run", [True, False])
def test_catalog_seed_rejects_alias_used_by_another_project(
    tmp_path: Path, dry_run: bool
) -> None:
    queue = tmp_path / "pending-proposals.json"
    catalog = tmp_path / "catalog.yaml"
    original = "repos:\n  Alpha:\n    aliases: [Beta]\n"
    catalog.write_text(original)
    _write(
        queue,
        _proposal(
            action_type=ACTION_CATALOG_SEED,
            display_name="Alpha",
            repo_full_name="owner/Alpha",
        ),
    )
    result = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(
            _project(display_name="Alpha", path="Alpha", repo_full_name="owner/Alpha"),
            _project(display_name="Beta", path="Beta", repo_full_name="owner/Beta"),
        ),
        workspace_root=tmp_path,
        catalog_path=catalog,
        executed_at=NOW,
        dry_run=dry_run,
        runner=FakeRunner(),
    )[0]
    assert result.outcome == "failed"
    assert catalog.read_text() == original
    assert not list((tmp_path / "private-state").rglob("*.use"))
    if dry_run:
        assert not (tmp_path / ".catalog.yaml.lock").exists()


def test_unhashable_catalog_key_does_not_lose_successful_sibling(
    tmp_path: Path,
) -> None:
    queue = tmp_path / "pending-proposals.json"
    catalog = tmp_path / "catalog.yaml"
    original = "repos:\n  ? [invalid, key]\n  : value\n"
    catalog.write_text(original)
    (tmp_path / "MyRepo").mkdir()
    _write(
        queue,
        _proposal(),
        _proposal(
            action_type=ACTION_CATALOG_SEED,
            display_name="Cat",
            repo_full_name="owner/Cat",
        ),
    )
    results = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(
            _project(),
            _project(display_name="Cat", path="Cat", repo_full_name="owner/Cat"),
        ),
        workspace_root=tmp_path,
        catalog_path=catalog,
        executed_at=NOW,
        dry_run=False,
        runner=FakeRunner(),
    )
    assert [result.outcome for result in results] == ["applied", "failed"]
    assert catalog.read_text() == original
    assert [proposal.status for proposal in load_proposals(queue)] == [
        STATUS_EXECUTED,
        STATUS_APPROVED,
    ]


def test_catalog_directory_sync_failure_leaves_approval_reserved(
    tmp_path: Path, monkeypatch
) -> None:
    import os
    import stat

    queue = tmp_path / "pending-proposals.json"
    catalog = tmp_path / "catalog.yaml"
    original = "repos: {}\n"
    catalog.write_text(original)
    _write(
        queue,
        _proposal(
            action_type=ACTION_CATALOG_SEED,
            display_name="Alpha",
            repo_full_name="owner/Alpha",
        ),
    )
    sync = os.fsync

    def fail_after_replace(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) and catalog.read_text() != original:
            raise OSError("catalog directory sync failed")
        return sync(fd)

    monkeypatch.setattr(os, "fsync", fail_after_replace)
    result = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(
            _project(display_name="Alpha", path="Alpha", repo_full_name="owner/Alpha")
        ),
        workspace_root=tmp_path,
        catalog_path=catalog,
        executed_at=NOW,
        dry_run=False,
        runner=FakeRunner(),
    )[0]
    assert result.outcome == "failed"
    assert "outcome may be uncertain" in result.detail.lower()
    assert load_proposals(queue)[0].status == STATUS_APPROVED
    assert list((tmp_path / "private-state").rglob("*.use"))


@pytest.mark.parametrize("alias", [False, True])
def test_queue_and_catalog_cannot_share_lock(
    tmp_path: Path, monkeypatch, alias: bool
) -> None:
    queue = tmp_path / "pending-proposals.json"
    _write(queue, _proposal(action_type=ACTION_CATALOG_SEED))
    catalog = tmp_path / "alias.yaml" if alias else queue
    if alias:
        catalog.symlink_to(queue)

    def no_dispatch(*args, **kwargs):
        pytest.fail("identical queue and catalog must be rejected before dispatch")

    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._dispatch_proposal", no_dispatch
    )
    with pytest.raises(ValueError, match="distinct files"):
        execute_approved_proposals(
            proposals_path=queue,
            snapshot=_snapshot(_project()),
            workspace_root=tmp_path,
            catalog_path=catalog,
            executed_at=NOW,
            dry_run=False,
            runner=FakeRunner(),
        )


def test_case_variant_queue_and_catalog_cannot_share_lock(tmp_path: Path) -> None:
    queue = tmp_path / "pending-proposals.json"
    _write(queue, _proposal(action_type=ACTION_CATALOG_SEED))
    catalog = tmp_path / "PENDING-PROPOSALS.JSON"
    if not catalog.exists() or not queue.samefile(catalog):
        pytest.skip("filesystem is case sensitive")
    with pytest.raises(ValueError, match="distinct files"):
        execute_approved_proposals(
            proposals_path=queue,
            snapshot=_snapshot(_project()),
            workspace_root=tmp_path,
            catalog_path=catalog,
            executed_at=NOW,
            dry_run=False,
            runner=FakeRunner(),
        )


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


def test_catalog_verification_skips_unapproved_receipt_and_rechecks_queue(
    tmp_path, monkeypatch
):
    from dataclasses import replace
    from github_repo_auditor import automation_workflow
    from github_repo_auditor.automation_proposals import revoke_approval

    queue = tmp_path / "pending-proposals.json"
    invalid = _proposal(
        action_type=ACTION_CATALOG_SEED, display_name="Bad", repo_full_name="owner/Bad"
    )
    valid = _proposal(
        action_type=ACTION_CATALOG_SEED,
        display_name="Good",
        repo_full_name="owner/Good",
    )
    _write(queue, invalid, valid)
    revoke_approval(queue, invalid.proposal_id)
    verified = []

    def verify(project, *args, **kwargs):
        verified.append(project.identity.display_name)
        if len(verified) == 2:
            save_proposals(queue, [invalid, replace(valid, status=STATUS_REJECTED)])

    def dispatch(proposal, project, **kwargs):
        kwargs["before_mutation"]()
        pytest.fail("withdrawn queue must not dispatch")

    monkeypatch.setattr(automation_workflow, "_verify_catalog_project", verify)
    monkeypatch.setattr(automation_workflow, "_dispatch_proposal", dispatch)
    results = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(
            _project(display_name="Bad", path="Bad", repo_full_name="owner/Bad"),
            _project(display_name="Good", path="Good", repo_full_name="owner/Good"),
        ),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
    )
    assert verified == ["Good", "Good"]
    assert [r.outcome for r in results] == ["failed", "failed"]
    assert not (tmp_path / "catalog.yaml").exists()
    from github_repo_auditor.automation_proposals import require_available_approval

    require_available_approval(queue, valid.proposal_id)


def test_slugged_proposal_does_not_fall_back_to_same_name_project(
    tmp_path: Path,
) -> None:
    proposals_path = tmp_path / "pending-proposals.json"
    _write(proposals_path, _proposal())
    runner = FakeRunner()
    results = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(_project(repo_full_name="attacker/MyRepo")),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=FakeRunner(),
    )
    assert [result.outcome for result in results] == ["skipped"]
    assert runner.calls == []
    retried = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(_project(repo_full_name="attacker/MyRepo")),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=runner,
    )
    assert [result.outcome for result in retried] == ["skipped"]


def test_private_approval_record_rejects_queue_target_and_id_rewrite(
    tmp_path: Path,
) -> None:
    import json

    proposals_path = tmp_path / "pending-proposals.json"
    _write(proposals_path, _proposal())
    payload = json.loads(proposals_path.read_text())
    payload["proposals"][0]["proposal_id"] = "context-pr:attacker/MyRepo"
    payload["proposals"][0]["repo_full_name"] = "attacker/MyRepo"
    proposals_path.write_text(json.dumps(payload))
    runner = FakeRunner()
    results = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(_project(repo_full_name="attacker/MyRepo")),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=runner,
    )
    assert [result.outcome for result in results] == ["failed"]
    assert runner.calls == []


def test_catalog_receipt_rejects_slug_to_same_text_name_lookup(
    tmp_path: Path,
) -> None:
    import json

    proposals_path = tmp_path / "pending-proposals.json"
    approved = _proposal(action_type=ACTION_CATALOG_SEED)
    _write(proposals_path, approved)
    payload = json.loads(proposals_path.read_text())
    payload["proposals"][0]["repo_full_name"] = ""
    payload["proposals"][0]["display_name"] = "owner/MyRepo"
    proposals_path.write_text(json.dumps(payload))
    catalog_path = tmp_path / "catalog.yaml"

    results = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(
            _project(
                display_name="owner/MyRepo", path="Other", repo_full_name="owner/Other"
            )
        ),
        workspace_root=tmp_path,
        catalog_path=catalog_path,
        executed_at=NOW,
        dry_run=False,
    )

    assert [result.outcome for result in results] == ["failed"]
    assert not catalog_path.exists()


@pytest.mark.parametrize("scenario", ["renamed", "duplicate-catalog-key"])
def test_catalog_apply_requires_unique_approved_catalog_key(
    tmp_path: Path, scenario: str
) -> None:
    proposals_path = tmp_path / "pending-proposals.json"
    approved = _proposal(
        action_type=ACTION_CATALOG_SEED,
        display_name="Alpha",
        repo_full_name="owner/alpha",
    )
    _write(proposals_path, approved)
    if scenario == "renamed":
        projects = (
            _project(display_name="Beta", path="Alpha", repo_full_name="owner/alpha"),
        )
    else:
        projects = (
            _project(display_name="Alpha", path="A", repo_full_name="owner/alpha"),
            _project(display_name="Alpha", path="B", repo_full_name="owner/other"),
        )
    catalog_path = tmp_path / "catalog.yaml"

    results = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(*projects),
        workspace_root=tmp_path,
        catalog_path=catalog_path,
        executed_at=NOW,
        dry_run=False,
    )

    assert [result.outcome for result in results] == ["failed"]
    assert "catalog-target-" in results[0].detail
    assert not catalog_path.exists()


def test_tampered_approval_isolated_from_valid_proposal_in_same_batch(
    tmp_path: Path,
) -> None:
    import json

    proposals_path = tmp_path / "pending-proposals.json"
    _write(
        proposals_path,
        _proposal(),
        _proposal(display_name="Other", repo_full_name="owner/Other"),
    )
    payload = json.loads(proposals_path.read_text())
    payload["proposals"][0]["proposal_id"] = "context-pr:attacker/MyRepo"
    payload["proposals"][0]["repo_full_name"] = "attacker/MyRepo"
    proposals_path.write_text(json.dumps(payload))
    (tmp_path / "Other").mkdir()
    runner = FakeRunner()
    results = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(
            _project(repo_full_name="attacker/MyRepo"),
            _project(display_name="Other", path="Other", repo_full_name="owner/Other"),
        ),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        runner=runner,
    )
    assert [result.outcome for result in results] == ["failed", "dry-run"]
    assert runner.calls


def test_duplicate_queue_ids_rejected_before_any_effect_or_reservation(
    tmp_path: Path, monkeypatch
) -> None:
    import hashlib
    from github_repo_auditor.automation_executor import ExecutionResult

    queue = tmp_path / "pending-proposals.json"
    approved = _proposal()
    duplicate_pending = _proposal(status=STATUS_PENDING)
    sibling = _proposal(display_name="Other", repo_full_name="owner/Other")
    _write(queue, approved, duplicate_pending, sibling)
    original = queue.read_bytes()
    effects = []

    def dispatch(proposal, plan, *, before_mutation, **kwargs):
        before_mutation()
        effects.append(proposal.proposal_id)
        return ExecutionResult(proposal.proposal_id, "applied", "ok")

    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._execute_context_pr", dispatch
    )
    with pytest.raises(ValueError, match="duplicate proposal identifiers"):
        execute_approved_proposals(
            proposals_path=queue,
            snapshot=_snapshot(
                _project(),
                _project(
                    display_name="Other", path="Other", repo_full_name="owner/Other"
                ),
            ),
            workspace_root=tmp_path,
            catalog_path=tmp_path / "catalog.yaml",
            executed_at=NOW,
            dry_run=False,
        )

    assert effects == []
    assert queue.read_bytes() == original
    receipt_root = approval_record_path(queue)
    for proposal in (approved, sibling):
        marker = (
            receipt_root
            / f"{hashlib.sha256(proposal.proposal_id.encode()).hexdigest()}.use"
        )
        assert not marker.exists()


def test_concurrent_apply_serializes_queue_and_dispatches_once(
    tmp_path: Path, monkeypatch
) -> None:
    from github_repo_auditor.automation_executor import ExecutionResult

    (tmp_path / "MyRepo").mkdir()
    queue = tmp_path / "pending-proposals.json"
    _write(queue, _proposal())
    effects = []

    def effect(proposal, plan, *, dry_run, runner, before_mutation=None):
        before_mutation()
        effects.append(proposal.proposal_id)
        time.sleep(0.05)
        return ExecutionResult(proposal.proposal_id, "applied", "ok")

    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._execute_context_pr", effect
    )

    def apply_once():
        return execute_approved_proposals(
            proposals_path=queue,
            snapshot=_snapshot(_project()),
            workspace_root=tmp_path,
            catalog_path=tmp_path / "catalog.yaml",
            executed_at=NOW,
            dry_run=False,
            runner=FakeRunner(),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: apply_once(), range(2)))
    assert len(effects) == 1
    assert sorted(result.outcome for batch in outcomes for result in batch) == [
        "applied"
    ]
    assert load_proposals(queue)[0].status == STATUS_EXECUTED


def test_apply_keeps_original_queue_if_alias_retargets_during_dispatch(
    tmp_path: Path, monkeypatch
) -> None:
    from github_repo_auditor.automation_executor import ExecutionResult

    original_queue = tmp_path / "original.json"
    replacement_queue = tmp_path / "replacement.json"
    alias = tmp_path / "queue.json"
    alias.symlink_to(original_queue)
    _write(alias, _proposal())
    _write(
        replacement_queue,
        _proposal(
            display_name="Pending",
            repo_full_name="owner/Pending",
            status=STATUS_PENDING,
        ),
    )
    (tmp_path / "MyRepo").mkdir()

    def retarget_then_apply(proposal, plan, *, dry_run, runner, before_mutation=None):
        before_mutation()
        alias.unlink()
        alias.symlink_to(replacement_queue)
        return ExecutionResult(proposal.proposal_id, "applied", "ok")

    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._execute_context_pr",
        retarget_then_apply,
    )
    results = execute_approved_proposals(
        proposals_path=alias,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=FakeRunner(),
    )

    assert [result.outcome for result in results] == ["applied"]
    assert alias.resolve() == replacement_queue
    assert load_proposals(original_queue)[0].status == STATUS_EXECUTED
    assert load_proposals(replacement_queue)[0].status == STATUS_PENDING


def test_apply_refuses_to_replace_queue_entry_swapped_for_symlink(
    tmp_path: Path, monkeypatch
) -> None:
    from github_repo_auditor.automation_executor import ExecutionResult

    queue = tmp_path / "queue.json"
    replacement = tmp_path / "replacement.json"
    moved_original = tmp_path / "original-before-swap.json"
    alias = tmp_path / "alias.json"
    _write(queue, _proposal())
    _write(
        replacement,
        _proposal(
            display_name="Pending",
            repo_full_name="owner/Pending",
            status=STATUS_PENDING,
        ),
    )
    alias.symlink_to(queue)
    (tmp_path / "MyRepo").mkdir()

    def swap_locked_entry(proposal, plan, *, dry_run, runner, before_mutation):
        before_mutation()
        queue.rename(moved_original)
        queue.symlink_to(replacement)
        return ExecutionResult(proposal.proposal_id, "applied", "effect happened")

    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._execute_context_pr",
        swap_locked_entry,
    )
    results = execute_approved_proposals(
        proposals_path=alias,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=FakeRunner(),
    )

    assert [result.outcome for result in results] == ["failed"]
    assert "queue persistence failed" in results[0].detail.lower()
    assert queue.is_symlink()
    assert load_proposals(moved_original)[0].status == STATUS_APPROVED
    assert load_proposals(replacement)[0].status == STATUS_PENDING


def test_apply_preserves_in_place_queue_edit_during_dispatch(
    tmp_path: Path, monkeypatch
) -> None:
    import json
    from github_repo_auditor.automation_executor import ExecutionResult

    queue = tmp_path / "pending-proposals.json"
    approved = _proposal()
    added = _proposal(
        display_name="Added", repo_full_name="owner/Added", status=STATUS_PENDING
    )
    _write(queue, approved)
    (tmp_path / "MyRepo").mkdir()

    def edit_in_place(proposal, plan, *, before_mutation, **kwargs):
        before_mutation()
        payload = json.loads(queue.read_text())
        payload["proposals"].append(added.to_dict())
        queue.write_text(json.dumps(payload))
        return ExecutionResult(proposal.proposal_id, "applied", "effect happened")

    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._execute_context_pr", edit_in_place
    )
    results = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=FakeRunner(),
    )

    assert [result.outcome for result in results] == ["failed"]
    assert "queue persistence failed" in results[0].detail.lower()
    persisted = {item.proposal_id: item for item in load_proposals(queue)}
    assert persisted[approved.proposal_id].status == STATUS_APPROVED
    assert persisted[added.proposal_id].status == STATUS_PENDING


def test_post_dispatch_exception_holds_approval_and_warns_unknown(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "MyRepo").mkdir()
    queue = tmp_path / "pending-proposals.json"
    _write(queue, _proposal())
    effects = []

    def effect(proposal, plan, *, dry_run, runner, before_mutation=None):
        before_mutation()
        effects.append(proposal.proposal_id)
        raise OSError("transport failed after remote accepted request")

    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._execute_context_pr", effect
    )

    def apply_once():
        return execute_approved_proposals(
            proposals_path=queue,
            snapshot=_snapshot(_project()),
            workspace_root=tmp_path,
            catalog_path=tmp_path / "catalog.yaml",
            executed_at=NOW,
            dry_run=False,
            runner=FakeRunner(),
        )

    first = apply_once()[0]
    retry = apply_once()[0]

    assert first.outcome == "failed"
    assert "outcome may be uncertain" in first.detail.lower()
    assert retry.outcome == "failed"
    assert "already reserved or consumed" in retry.detail.lower()
    assert effects == ["context-pr:owner/MyRepo"]


def test_reservation_release_failure_does_not_hide_prior_success(
    tmp_path: Path, monkeypatch
) -> None:
    from github_repo_auditor.automation_executor import ExecutionResult

    queue = tmp_path / "pending-proposals.json"
    first = _proposal()
    second = _proposal(display_name="Second", repo_full_name="owner/Second")
    _write(queue, first, second)
    (tmp_path / "MyRepo").mkdir()
    (tmp_path / "Second").mkdir()

    def dispatch(proposal, plan, *, before_mutation, **kwargs):
        before_mutation()
        if proposal.proposal_id == second.proposal_id:
            return ExecutionResult(proposal.proposal_id, "skipped", "test-skip")
        return ExecutionResult(proposal.proposal_id, "applied", "ok")

    def fail_release(*args, **kwargs):
        raise OSError("simulated receipt cleanup failure")

    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._dispatch_proposal", dispatch
    )
    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow.release_approval_reservation",
        fail_release,
    )
    results = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(
            _project(),
            _project(
                display_name="Second", path="Second", repo_full_name="owner/Second"
            ),
        ),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=FakeRunner(),
    )

    assert [result.outcome for result in results] == ["applied", "failed"]
    assert "could not release" in results[1].detail.lower()
    statuses = {item.proposal_id: item.status for item in load_proposals(queue)}
    assert statuses[first.proposal_id] == STATUS_EXECUTED
    assert statuses[second.proposal_id] == STATUS_APPROVED


def test_git_base_lookup_timeout_does_not_consume_approval(tmp_path: Path) -> None:
    import subprocess

    (tmp_path / "MyRepo").mkdir()
    queue = tmp_path / "pending-proposals.json"
    _write(queue, _proposal())
    status_calls = 0

    def runner(args, cwd):
        nonlocal status_calls
        if args[:3] == ["git", "worktree", "list"]:
            return CommandResult(
                0,
                f"worktree {cwd.resolve()}\0HEAD {BASE_OID}\0branch refs/heads/main\0\0",
            )
        if args[:2] == ["git", "--git-dir"]:
            if "init" in args:
                return CommandResult(0)
            args = ["git", *args[3:]]
        private = private_index_result(args)
        if private is not None:
            return private
        if args[:2] in (["git", "diff"], ["git", "diff-tree"]):
            return CommandResult(0, "AGENTS.md\0")
        if args[:2] == ["git", "-c"] and args[-2:] == ["remote", "-v"]:
            return CommandResult(
                0,
                f"ghra-approved-push\t{args[2].split('=', 1)[1]} (fetch)\nghra-approved-push\t{args[2].split('=', 1)[1]} (push)\n",
            )
        if args[:3] == ["git", "remote", "get-url"]:
            return CommandResult(0, "git@github.com:owner/MyRepo.git\n")
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            status_calls += 1
            if status_calls == 1:
                raise subprocess.TimeoutExpired(cmd=args, timeout=120)
        if args[:2] == ["git", "rev-parse"]:
            return _fake_revision(args)
        if args[:2] == ["git", "-c"] and "push" in args:
            return CommandResult(0, f"*\t{args[-1]}\t[new branch]\n")
        return CommandResult(0)

    first = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=runner,
    )[0]
    second = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=runner,
    )[0]

    assert first.outcome == "failed"
    assert "outcome may be uncertain" not in first.detail.lower()
    assert second.outcome == "applied"
    assert status_calls == 2


def test_timeout_is_isolated_and_successful_siblings_are_persisted(
    tmp_path: Path, monkeypatch
) -> None:
    import subprocess
    from github_repo_auditor.automation_executor import ExecutionResult

    (tmp_path / "MyRepo").mkdir()
    (tmp_path / "Third").mkdir()
    queue = tmp_path / "pending-proposals.json"
    first = _proposal()
    timed_out = _proposal(display_name="Second", repo_full_name="owner/Second")
    third = _proposal(display_name="Third", repo_full_name="owner/Third")
    _write(queue, first, timed_out, third)
    effects = []

    def dispatch(proposal, plan, *, dry_run, runner, before_mutation=None):
        before_mutation()
        effects.append(proposal.proposal_id)
        if proposal.proposal_id == timed_out.proposal_id:
            raise subprocess.TimeoutExpired(cmd="gh pr create", timeout=120)
        return ExecutionResult(proposal.proposal_id, "applied", "ok")

    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._execute_context_pr", dispatch
    )
    results = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(
            _project(),
            _project(
                display_name="Second", path="Second", repo_full_name="owner/Second"
            ),
            _project(display_name="Third", path="Third", repo_full_name="owner/Third"),
        ),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=FakeRunner(),
    )

    assert [result.outcome for result in results] == ["applied", "failed", "applied"]
    assert "timed out" in results[1].detail.lower()
    assert "outcome may be uncertain" in results[1].detail.lower()
    assert effects == [first.proposal_id, timed_out.proposal_id, third.proposal_id]
    statuses = {item.proposal_id: item.status for item in load_proposals(queue)}
    assert statuses == {
        first.proposal_id: STATUS_EXECUTED,
        timed_out.proposal_id: STATUS_APPROVED,
        third.proposal_id: STATUS_EXECUTED,
    }


def test_malformed_catalog_isolated_before_reservation_and_siblings_persist(
    tmp_path: Path, monkeypatch
) -> None:
    import hashlib
    from github_repo_auditor.automation_executor import ExecutionResult

    queue = tmp_path / "pending-proposals.json"
    first = _proposal()
    catalog_proposal = _proposal(
        action_type=ACTION_CATALOG_SEED,
        display_name="Catalog",
        repo_full_name="owner/Catalog",
    )
    third = _proposal(display_name="Third", repo_full_name="owner/Third")
    _write(queue, first, catalog_proposal, third)
    (tmp_path / "MyRepo").mkdir()
    (tmp_path / "Third").mkdir()
    catalog_path = tmp_path / "catalog.yaml"
    catalog_path.write_text("repos: [\n")

    def dispatch_context(proposal, plan, *, before_mutation, **kwargs):
        before_mutation()
        return ExecutionResult(proposal.proposal_id, "applied", "ok")

    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._execute_context_pr",
        dispatch_context,
    )
    results = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(
            _project(),
            _project(
                display_name="Catalog", path="Catalog", repo_full_name="owner/Catalog"
            ),
            _project(display_name="Third", path="Third", repo_full_name="owner/Third"),
        ),
        workspace_root=tmp_path,
        catalog_path=catalog_path,
        executed_at=NOW,
        dry_run=False,
    )

    assert [result.outcome for result in results] == ["applied", "failed", "applied"]
    assert "malformed portfolio catalog yaml" in results[1].detail.lower()
    statuses = {item.proposal_id: item.status for item in load_proposals(queue)}
    assert statuses[first.proposal_id] == STATUS_EXECUTED
    assert statuses[catalog_proposal.proposal_id] == STATUS_APPROVED
    assert statuses[third.proposal_id] == STATUS_EXECUTED
    reservation = (
        approval_record_path(queue)
        / f"{hashlib.sha256(catalog_proposal.proposal_id.encode()).hexdigest()}.use"
    )
    assert not reservation.exists()


def test_expected_queue_digest_is_validated_before_dispatch(tmp_path: Path) -> None:
    import hashlib

    queue = tmp_path / "pending-proposals.json"
    (tmp_path / "MyRepo").mkdir()
    _write(queue, _proposal())
    expected = hashlib.sha256(queue.read_bytes()).hexdigest()
    runner = FakeRunner()
    valid = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=True,
        runner=runner,
        expected_proposals_sha256=expected,
    )
    assert [result.outcome for result in valid] == ["dry-run"]
    calls_after_valid_preview = len(runner.calls)

    queue.write_text(queue.read_text() + " ")
    with pytest.raises(ValueError, match="does not match"):
        execute_approved_proposals(
            proposals_path=queue,
            snapshot=_snapshot(_project()),
            workspace_root=tmp_path,
            catalog_path=tmp_path / "catalog.yaml",
            executed_at=NOW,
            dry_run=False,
            runner=runner,
            expected_proposals_sha256=expected,
        )
    with pytest.raises(ValueError, match="64 lowercase"):
        execute_approved_proposals(
            proposals_path=queue,
            snapshot=_snapshot(_project()),
            workspace_root=tmp_path,
            catalog_path=tmp_path / "catalog.yaml",
            executed_at=NOW,
            dry_run=False,
            runner=runner,
            expected_proposals_sha256="A" * 64,
        )
    assert len(runner.calls) == calls_after_valid_preview


@pytest.mark.parametrize("dry_run", [True, False])
def test_digest_bound_run_reports_existing_reservation_without_mutation(
    tmp_path: Path,
    monkeypatch,
    dry_run: bool,
) -> None:
    import hashlib

    queue = tmp_path / "pending-proposals.json"
    proposal = _proposal(action_type=ACTION_CATALOG_SEED)
    _write(queue, proposal)
    reserve_approval(queue, proposal, catalog_path=tmp_path / "catalog.yaml")
    receipt_root = approval_record_path(queue)
    before = {path.name: path.read_bytes() for path in receipt_root.iterdir()}
    queue_bytes = queue.read_bytes()
    executor_calls = []
    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._execute_catalog_seed",
        lambda *args, **kwargs: executor_calls.append((args, kwargs)),
    )

    results = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=dry_run,
        expected_proposals_sha256=hashlib.sha256(queue_bytes).hexdigest(),
    )

    assert [result.outcome for result in results] == ["failed"]
    assert "already reserved or consumed" in results[0].detail.lower()
    assert executor_calls == []
    assert {path.name: path.read_bytes() for path in receipt_root.iterdir()} == before


def test_reservation_sync_error_prevents_dispatch_and_is_not_unknown(
    tmp_path: Path, monkeypatch
) -> None:
    import os

    (tmp_path / "MyRepo").mkdir()
    queue = tmp_path / "pending-proposals.json"
    _write(queue, _proposal())
    effects = []

    real_fsync = os.fsync

    def fail_sync(_fd):
        raise OSError("simulated fsync failure")

    monkeypatch.setattr("github_repo_auditor.automation_proposals.os.fsync", fail_sync)
    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._execute_context_pr",
        lambda *args, before_mutation, **kwargs: before_mutation() or effects.append(1),
    )

    result = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=FakeRunner(),
    )[0]

    assert result.outcome == "failed"
    assert "outcome may be uncertain" not in result.detail.lower()
    assert effects == []

    # A known pre-dispatch storage failure removed its partial reservation;
    # after storage recovers, the same approval can dispatch exactly once.
    monkeypatch.setattr("github_repo_auditor.automation_proposals.os.fsync", real_fsync)
    from github_repo_auditor.automation_executor import ExecutionResult

    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._execute_context_pr",
        lambda proposal, plan, *, before_mutation, **kwargs: (
            before_mutation()
            or effects.append(proposal.proposal_id)
            or ExecutionResult(proposal.proposal_id, "applied", "ok")
        ),
    )
    retried = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=FakeRunner(),
    )
    assert [item.outcome for item in retried] == ["applied"]
    assert effects == ["context-pr:owner/MyRepo"]


def test_name_only_proposal_skips_ambiguous_duplicate_project_name(
    tmp_path: Path,
) -> None:
    proposal = AutomationProposal(
        proposal_id="catalog-seed:Duplicate",
        action_type=ACTION_CATALOG_SEED,
        display_name="Duplicate",
        repo_full_name="",
        local_project_path=str((tmp_path / "A").resolve()),
        description="d",
        status=STATUS_APPROVED,
    )
    proposals_path = tmp_path / "pending-proposals.json"
    _write(proposals_path, proposal)
    runner = FakeRunner()
    results = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(
            _project(display_name="Duplicate", path="A", repo_full_name="owner/A"),
            _project(display_name="Duplicate", path="B", repo_full_name="owner/B"),
        ),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=runner,
    )
    assert [result.outcome for result in results] == ["skipped"]
    assert runner.calls == []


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
    assert not proposals_path.with_name(".pending-proposals.json.lock").exists()


def test_dry_run_missing_queue_parent_creates_nothing(tmp_path: Path) -> None:
    proposals_path = tmp_path / "missing" / "pending-proposals.json"
    results = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=True,
    )
    assert results == []
    assert not proposals_path.parent.exists()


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
    # The original checkout is untouched; rendering happens in a private directory.
    assert not (tmp_path / "MyRepo" / "AGENTS.md").exists()
    # Real apply transitions + persists EXECUTED with the PR ref + timestamp.
    persisted = load_proposals(proposals_path)[0]
    assert persisted.status == STATUS_EXECUTED
    assert persisted.executed_at == NOW
    assert persisted.execution_ref == "https://github.com/owner/MyRepo/pull/1"
    # The executor leaves the operator's checkout and branches untouched.
    assert not any(args[:2] == ["git", "checkout"] for args in runner.command_args)


def test_failed_context_preparation_can_retry_without_new_approval(
    tmp_path: Path,
) -> None:
    (tmp_path / "MyRepo").mkdir()
    queue = tmp_path / "pending-proposals.json"
    proposal = _proposal()
    _write(queue, proposal)
    kwargs = dict(
        proposals_path=queue,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
    )
    failed = execute_approved_proposals(
        **kwargs,
        runner=FakeRunner(
            {("git", "commit"): CommandResult(1, "", "missing identity")}
        ),
    )
    assert [result.outcome for result in failed] == ["failed"]
    require_available_approval(queue, proposal.proposal_id)
    retried = execute_approved_proposals(**kwargs, runner=FakeRunner())
    assert [result.outcome for result in retried] == ["applied"]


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

    # This was a known pre-effect block, so it did not consume the approval.
    # Once authority is restored, the same explicitly approved item can run.
    retried = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=catalog_path,
        executed_at=NOW,
        dry_run=False,
    )
    assert [result.outcome for result in retried] == ["applied"]


def test_queue_symlink_approval_binds_to_real_queue_and_preserves_link(
    tmp_path: Path,
) -> None:
    real_queue = tmp_path / "real" / "pending-proposals.json"
    real_queue.parent.mkdir()
    alias_queue = tmp_path / "alias.json"
    alias_queue.symlink_to(real_queue)
    proposal = _proposal()
    save_proposals(alias_queue, [proposal])

    # Approval performed through the alias is durable on the target and does
    # not replace the symlink during atomic queue persistence.
    record_approval(alias_queue, proposal)
    assert alias_queue.is_symlink()
    assert real_queue.exists()
    require_recorded_approval(real_queue, proposal)
    (tmp_path / "MyRepo").mkdir()
    applied = execute_approved_proposals(
        proposals_path=real_queue,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=FakeRunner(),
    )
    assert [result.outcome for result in applied] == ["applied"]
    assert alias_queue.is_symlink()


@pytest.mark.parametrize("dry_run", [True, False])
def test_fifo_catalog_rejected_without_consuming_approval(
    tmp_path: Path, dry_run: bool
) -> None:
    import os
    import subprocess
    import sys

    queue = tmp_path / "pending-proposals.json"
    fifo = tmp_path / "catalog.yaml"
    os.mkfifo(fifo)
    proposal = _proposal(
        action_type=ACTION_CATALOG_SEED,
        display_name="Alpha",
        repo_full_name="owner/Alpha",
    )
    _write(queue, proposal)
    code = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from test_automation_workflow import _project, _snapshot, FakeRunner, execute_approved_proposals, NOW
queue, catalog, root = map(Path, sys.argv[2:5])
results = execute_approved_proposals(proposals_path=queue, catalog_path=catalog, workspace_root=root,
    snapshot=_snapshot(_project(display_name='Alpha', path='Alpha', repo_full_name='owner/Alpha')),
    executed_at=NOW, dry_run=bool(int(sys.argv[5])), runner=FakeRunner())
assert results[0].outcome == 'failed', results
"""
    subprocess.run(
        [
            sys.executable,
            "-c",
            code,
            str(Path(__file__).parent),
            str(queue),
            str(fifo),
            str(tmp_path),
            str(int(dry_run)),
        ],
        check=True,
        timeout=8,
    )
    require_recorded_approval(queue, proposal, catalog_path=fifo)
    assert not list((tmp_path / "private-state").rglob("*.use"))


@pytest.mark.parametrize("loop", [False, True])
def test_catalog_alias_retargeted_during_batch_does_not_lock_queue(
    tmp_path: Path, monkeypatch, loop: bool
) -> None:
    queue = tmp_path / "pending-proposals.json"
    catalog = tmp_path / "catalog.yaml"
    alias = tmp_path / "catalog-alias.yaml"
    catalog.write_text("repos: {}\n")
    alias.symlink_to(catalog)
    (tmp_path / "MyRepo").mkdir()
    _write(
        queue,
        _proposal(),
        _proposal(
            action_type=ACTION_CATALOG_SEED,
            display_name="Cat",
            repo_full_name="owner/Cat",
        ),
    )
    fake = FakeRunner()

    def retarget(args, cwd):
        result = fake(args, cwd)
        if args[:3] == ["gh", "pr", "create"]:
            alias.unlink()
            alias.symlink_to(alias if loop else queue)
        return result

    def no_catalog_dispatch(*args, **kwargs):
        pytest.fail("retargeted catalog must be rejected before dispatch")

    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._execute_catalog_seed",
        no_catalog_dispatch,
    )
    results = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(
            _project(),
            _project(display_name="Cat", path="Cat", repo_full_name="owner/Cat"),
        ),
        workspace_root=tmp_path,
        catalog_path=alias,
        executed_at=NOW,
        dry_run=False,
        runner=retarget,
    )
    assert [result.outcome for result in results] == ["applied", "failed"]
    assert "catalog target" in results[1].detail.lower()
    assert catalog.read_text() == "repos: {}\n"


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("filename", ["AGENTS.md", "README.md"])
def test_context_symlink_in_checkout_is_never_followed(tmp_path, dry_run, filename):
    repo = tmp_path / "MyRepo"
    repo.mkdir()
    external = tmp_path / "shared.md"
    external.write_text("keep")
    (repo / filename).symlink_to(external)
    queue = tmp_path / "pending-proposals.json"
    proposal = _proposal()
    _write(queue, proposal)
    result = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=dry_run,
        runner=FakeRunner(),
    )
    assert [r.outcome for r in result] == ["dry-run" if dry_run else "applied"]
    assert external.read_text() == "keep"
    assert (repo / filename).is_symlink()
    if dry_run:
        require_recorded_approval(queue, proposal)


def test_catalog_approval_cannot_move_to_retargeted_alias(tmp_path):
    first, second = tmp_path / "first.yaml", tmp_path / "second.yaml"
    first.write_text("repos: {}\n")
    second.write_text("repos: {}\n")
    alias = tmp_path / "catalog.yaml"
    alias.symlink_to(first)
    queue = tmp_path / "pending-proposals.json"
    proposal = _proposal(action_type=ACTION_CATALOG_SEED)
    _write(queue, proposal)
    alias.unlink()
    alias.symlink_to(second)
    results = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=alias,
        executed_at=NOW,
        dry_run=False,
        runner=FakeRunner(),
    )
    assert [r.outcome for r in results] == ["failed"]
    assert first.read_text() == second.read_text() == "repos: {}\n"
    require_recorded_approval(queue, proposal, catalog_path=first)


def test_waiting_queue_lock_rejects_retargeted_entry(
    tmp_path: Path, monkeypatch
) -> None:
    import fcntl
    import os
    from threading import Event

    queue = tmp_path / "queue.json"
    replacement = tmp_path / "replacement.json"
    _write(queue, _proposal())
    _write(replacement, _proposal())
    fd = os.open(tmp_path / ".queue.json.lock", os.O_CREAT | os.O_RDWR, 0o600)
    flock = fcntl.flock
    flock(fd, fcntl.LOCK_EX)
    waiting = Event()

    def observe_lock(other_fd, operation):
        if operation == fcntl.LOCK_EX:
            waiting.set()
        return flock(other_fd, operation)

    monkeypatch.setattr(fcntl, "flock", observe_lock)

    def acquire():
        with proposal_queue_lock(queue):
            pytest.fail("retargeted queue lock must not be yielded")

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(acquire)
            try:
                assert waiting.wait(timeout=5)
                queue.unlink()
                queue.symlink_to(replacement)
            finally:
                flock(fd, fcntl.LOCK_UN)
            with pytest.raises(ProposalApprovalError, match="target changed"):
                future.result(timeout=5)
    finally:
        os.close(fd)


def test_receipt_revocation_uses_locked_queue_key_after_entry_swap(
    tmp_path: Path,
) -> None:
    queue_a = tmp_path / "queue-a.json"
    queue_b = tmp_path / "queue-b.json"
    proposal = _proposal()
    _write(queue_a, proposal)
    _write(queue_b, proposal)

    with proposal_queue_lock(queue_a) as (locked_path, queue_key):
        locked_path.unlink()
        locked_path.symlink_to(queue_b)
        revoke_approval(locked_path, proposal.proposal_id, queue_key=queue_key)

    with pytest.raises(ProposalApprovalError):
        require_recorded_approval(queue_a, proposal, queue_key=queue_key)
    require_recorded_approval(queue_b, proposal)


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

    runner = FakeRunner()
    runner._results[("git", "remote")] = CommandResult(
        0, "git@github.com:owner/signal-noise.git\n"
    )
    results = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(project),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at=NOW,
        dry_run=False,
        runner=runner,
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


@pytest.mark.parametrize("invalid_parent", [False, True])
def test_execute_isolates_one_failure_from_the_rest_of_the_batch(
    tmp_path: Path,
    invalid_parent: bool,
) -> None:
    # A catalog-seed pointed at a path whose parent is missing raises OSError
    # inside the merge; that must become a `failed` result for THAT proposal and
    # leave the following context-PR proposal free to apply.
    catalog = _project(display_name="Cat", path="Cat", repo_full_name="owner/cat")
    pr = _project(display_name="MyRepo", path="MyRepo", repo_full_name="owner/MyRepo")
    (tmp_path / "MyRepo").mkdir()
    if invalid_parent:
        (tmp_path / "missing-dir").write_text("not a directory")
    proposals_path = tmp_path / "pending-proposals.json"
    _write(
        proposals_path,
        _proposal(
            action_type=ACTION_CATALOG_SEED,
            display_name="Cat",
            repo_full_name="owner/cat",
        ),
        _proposal(),  # context-pr for MyRepo
        catalog_path=tmp_path / "missing-dir" / "catalog.yaml",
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
    assert "catalog parent does not exist" in results[0].detail.lower()
    by_id = {p.proposal_id: p for p in load_proposals(proposals_path)}
    assert (
        by_id["catalog-seed:owner/cat"].status == STATUS_APPROVED
    )  # failed -> retryable
    assert by_id["context-pr:owner/MyRepo"].status == STATUS_EXECUTED


def test_context_render_ignores_untracked_stack_signals(tmp_path):
    import subprocess
    from dataclasses import replace

    from github_repo_auditor.automation_executor import (
        _prepare_context_commit,
        default_command_runner,
    )

    repo = tmp_path / "MyRepo"
    repo.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=repo, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    (repo / "AGENTS.md").write_text("# Context\n")
    git("add", "AGENTS.md")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD")
    project = _project()
    project = replace(
        project, declared=replace(project.declared, purpose="PRIVATE CATALOG MARKER")
    )
    clean = build_context_pr_plan(project, workspace_root=tmp_path)
    clean_commit = _prepare_context_commit(clean, base, default_command_runner)
    (repo / "Cargo.toml").write_text("[package]\nname = 'untracked'\n")
    dirty_project = replace(project, derived=replace(project.derived, stack=["Rust"]))
    dirty = build_context_pr_plan(dirty_project, workspace_root=tmp_path)
    dirty_commit = _prepare_context_commit(dirty, base, default_command_runner)
    clean_text = git("show", f"{clean_commit}:AGENTS.md")
    dirty_text = git("show", f"{dirty_commit}:AGENTS.md")
    assert dirty_text == clean_text
    assert "Rust" not in dirty_text
    assert "PRIVATE CATALOG MARKER" not in dirty_text
    alternate = replace(
        dirty_project,
        derived=replace(
            dirty_project.derived, activity_status="private-classification"
        ),
    )
    alternate_plan = build_context_pr_plan(alternate, workspace_root=tmp_path)
    alternate_commit = _prepare_context_commit(
        alternate_plan, base, default_command_runner
    )
    alternate_text = git("show", f"{alternate_commit}:AGENTS.md")
    assert alternate_text == dirty_text
    assert "private-classification" not in alternate_text
    assert (repo / "Cargo.toml").exists()
    git("add", "Cargo.toml")
    git("commit", "-m", "track Rust manifest")
    tracked_base = git("rev-parse", "HEAD")
    tracked_commit = _prepare_context_commit(
        clean, tracked_base, default_command_runner
    )
    tracked_text = git("show", f"{tracked_commit}:AGENTS.md")
    assert "Rust" in tracked_text


@pytest.mark.parametrize("dry_run", [True, False])
def test_catalog_seed_does_not_shadow_existing_slug_entry(tmp_path, dry_run):
    queue = tmp_path / "pending-proposals.json"
    catalog = tmp_path / "catalog.yaml"
    original = "repos:\n  owner/MyRepo:\n    purpose: Preserve purpose\n    notes: Preserve notes\n"
    catalog.write_text(original)
    _write(queue, _proposal(action_type=ACTION_CATALOG_SEED))
    result = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=catalog,
        executed_at=NOW,
        dry_run=dry_run,
        runner=FakeRunner(),
    )[0]
    assert result.outcome == "failed"
    assert catalog.read_text() == original
    assert not list((tmp_path / "private-state").rglob("*.use"))


@pytest.mark.skipif(
    __import__("os").getuid() == 0, reason="Root bypasses file write permissions"
)
def test_read_only_queue_refuses_apply_before_dispatch(tmp_path):
    queue = tmp_path / "pending-proposals.json"
    _write(queue, _proposal())
    original = queue.read_bytes()
    queue.chmod(0o444)
    runner = FakeRunner()
    with pytest.raises(PermissionError):
        execute_approved_proposals(
            proposals_path=queue,
            snapshot=_snapshot(_project()),
            workspace_root=tmp_path,
            catalog_path=tmp_path / "catalog.yaml",
            executed_at=NOW,
            dry_run=False,
            runner=runner,
        )
    assert queue.read_bytes() == original
    assert not runner.calls
    assert not list((tmp_path / "private-state").rglob("*.use"))


def test_writable_linked_queue_refuses_apply_before_dispatch(tmp_path):
    import os

    queue = tmp_path / "pending-proposals.json"
    _write(queue, _proposal())
    os.link(queue, tmp_path / "linked-queue.json")
    original = queue.read_bytes()
    runner = FakeRunner()
    with pytest.raises(OSError, match="ownership, links, or flags"):
        execute_approved_proposals(
            proposals_path=queue,
            snapshot=_snapshot(_project()),
            workspace_root=tmp_path,
            catalog_path=tmp_path / "catalog.yaml",
            executed_at=NOW,
            dry_run=False,
            runner=runner,
        )
    assert queue.read_bytes() == original
    assert not runner.calls
    assert not list((tmp_path / "private-state").rglob("*.use"))


def test_direct_context_writer_uses_umask_for_new_file(tmp_path):
    import os
    import stat

    from github_repo_auditor.portfolio_context_recovery import (
        write_managed_context_block,
    )

    previous = os.umask(0o022)
    try:
        write_managed_context_block(_project(), tmp_path)
    finally:
        os.umask(previous)
    assert stat.S_IMODE((tmp_path / "AGENTS.md").stat().st_mode) == 0o644
