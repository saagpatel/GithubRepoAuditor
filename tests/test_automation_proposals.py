"""Tests for the Arc D phase-2 proposal queue + approval gate.

Proposals record *intent* (action type + target + description) and a status.
They carry no precomputed payload — the executor (phase 3) derives fresh content
at apply time. The approval gate (`executable_proposals` / `require_approved`)
is a real enforcement check: nothing is executable until an operator approves.
"""

from __future__ import annotations

from pathlib import Path
import sys
import subprocess

import pytest

from github_repo_auditor.automation_proposals import (
    ACTION_CATALOG_SEED,
    ACTION_CONTEXT_PR,
    STATUS_APPROVED,
    STATUS_EXECUTED,
    STATUS_PENDING,
    STATUS_REJECTED,
    AutomationProposal,
    ProposalApprovalError,
    ProposalNotFoundError,
    approve_proposal,
    approval_record_path,
    build_automation_proposals,
    executable_proposals,
    load_proposals,
    make_proposal_id,
    proposal_for_candidate,
    reject_proposal,
    record_approval,
    reserve_approval,
    withdraw_reserved_approval,
    require_recorded_approval,
    revoke_approval,
    proposal_queue_lock,
    proposal_queue_identity,
    require_approved,
    save_proposals,
)
from github_repo_auditor.portfolio_automation import AutomationCandidate

pytestmark = pytest.mark.usefixtures("offline_github_identity")

NOW = "2026-04-14T12:00:00+00:00"


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin inherited ACL fixture")
def test_approval_refuses_inheritable_acl_on_state_parent(tmp_path):
    parent = tmp_path / "private-approvals"
    parent.mkdir(mode=0o700)
    subprocess.run(
        [
            "chmod",
            "+a",
            "everyone allow list,search,delete_child,file_inherit,directory_inherit",
            str(parent),
        ],
        check=True,
    )
    queue = tmp_path / "queue.json"
    proposal = AutomationProposal(
        proposal_id="context-pr:owner/Repo",
        action_type=ACTION_CONTEXT_PR,
        display_name="Repo",
        repo_full_name="owner/Repo",
        description="fixture",
        status=STATUS_APPROVED,
        approved_by="operator",
        approved_at=NOW,
        github_repository_id="123",
    )
    with pytest.raises(OSError, match="ACL"):
        record_approval(queue, proposal, state_root=parent)
    assert list(parent.iterdir()) == []


@pytest.fixture(autouse=True)
def isolated_approval_state(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private-state"))


def test_case_variant_queue_paths_share_approval_and_reservation(
    tmp_path: Path,
) -> None:
    queue = tmp_path / "pending-proposals.json"
    alternate = tmp_path / "PENDING-PROPOSALS.JSON"
    proposal = AutomationProposal(
        proposal_id="context-pr:owner/Repo",
        action_type=ACTION_CONTEXT_PR,
        display_name="Repo",
        repo_full_name="owner/Repo",
        description="d",
        status=STATUS_APPROVED,
        approved_by="operator",
        approved_at=NOW,
        github_repository_id="123",
    )
    save_proposals(queue, [proposal])
    if not alternate.exists() or not queue.samefile(alternate):
        pytest.skip("filesystem is case sensitive")
    record_approval(queue, proposal)
    require_recorded_approval(alternate, proposal)
    reserve_approval(alternate, proposal)
    with pytest.raises(ProposalApprovalError, match="reserved or consumed"):
        revoke_approval(queue, proposal.proposal_id)

    other = AutomationProposal(
        proposal_id="context-pr:owner/Other",
        action_type=ACTION_CONTEXT_PR,
        display_name="Other",
        repo_full_name="owner/Other",
        description="d",
        status=STATUS_APPROVED,
        approved_by="operator",
        approved_at=NOW,
        github_repository_id="123",
    )
    record_approval(queue, other)
    revoke_approval(alternate, other.proposal_id)
    with pytest.raises(ProposalApprovalError):
        require_recorded_approval(queue, other)


def test_save_proposals_preserves_existing_queue_permissions(tmp_path: Path) -> None:
    import stat

    queue = tmp_path / "pending-proposals.json"
    save_proposals(queue, [])
    queue.chmod(0o640)
    save_proposals(queue, [])
    assert stat.S_IMODE(queue.stat().st_mode) == 0o640


@pytest.mark.parametrize("retry", [False, True])
def test_reconciliation_withdrawal_stays_blocked_at_every_step(
    tmp_path: Path, retry: bool
) -> None:
    queue = tmp_path / "pending-proposals.json"
    proposal = AutomationProposal(
        proposal_id="context-pr:owner/Repo",
        action_type=ACTION_CONTEXT_PR,
        display_name="Repo",
        repo_full_name="owner/Repo",
        description="d",
        status=STATUS_APPROVED,
        approved_by="operator",
        approved_at=NOW,
        github_repository_id="123",
    )
    save_proposals(queue, [proposal])
    record_approval(queue, proposal)
    reserve_approval(queue, proposal)
    with proposal_queue_lock(queue) as (path, key):
        identity = proposal_queue_identity(path)
        rejected = reject_proposal(
            load_proposals(path), proposal.proposal_id, rejected_at=NOW
        )
        save_proposals(path, rejected, resolve_path=False, expected_identity=identity)
        assert executable_proposals(load_proposals(path)) == []
        withdraw_reserved_approval(path, proposal.proposal_id, queue_key=key)
        assert executable_proposals(load_proposals(path)) == []
        assert load_proposals(path)[0].status == STATUS_PENDING
    assert load_proposals(queue)[0].status == STATUS_PENDING
    assert executable_proposals(load_proposals(queue)) == []
    with pytest.raises(ProposalApprovalError):
        require_recorded_approval(queue, proposal)
    if retry:
        approved = approve_proposal(
            load_proposals(queue),
            proposal.proposal_id,
            approved_by="operator",
            approved_at=LATER,
        )
        save_proposals(queue, approved)
        record_approval(queue, approved[0])
        require_recorded_approval(queue, approved[0])
    else:
        rejected = reject_proposal(
            load_proposals(queue), proposal.proposal_id, rejected_at=LATER
        )
        save_proposals(queue, rejected)
        assert load_proposals(queue)[0].status == STATUS_REJECTED
        with pytest.raises(ProposalApprovalError):
            require_recorded_approval(queue, proposal)


@pytest.mark.parametrize("configured", ["", "relative/state"])
def test_invalid_xdg_state_home_uses_stable_home_fallback(
    monkeypatch, tmp_path: Path, configured: str
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", configured)
    queue = tmp_path / "pending-proposals.json"
    root = Path.home() / ".local/state/github-repo-auditor/approvals"
    assert approval_record_path(queue).parent == root


def test_custom_approval_state_root_supports_idempotent_record(tmp_path: Path) -> None:
    queue = tmp_path / "queue.json"
    proposal = AutomationProposal(
        proposal_id="context-pr:owner/Repo",
        action_type=ACTION_CONTEXT_PR,
        display_name="Repo",
        repo_full_name="owner/Repo",
        description="d",
        status=STATUS_APPROVED,
        approved_by="operator",
        approved_at=NOW,
        github_repository_id="123",
    )
    state = tmp_path / "isolated-state"
    record_approval(queue, proposal, state_root=state)
    record_approval(queue, proposal, state_root=state)
    assert list(state.rglob("*.json"))


LATER = "2026-04-15T09:00:00+00:00"


def _candidate(
    display_name: str = "Repo", repo_full_name: str = "owner/Repo"
) -> AutomationCandidate:
    return AutomationCandidate(
        display_name=display_name,
        repo_full_name=repo_full_name,
        activity_status="active",
        path_confidence="high",
        context_quality="standard",
    )


@pytest.mark.parametrize("status", ["pending", "rejected", "approved", "executed"])
@pytest.mark.parametrize("observable", [False, True])
def test_regeneration_preserves_decisions_and_known_identity(
    tmp_path, monkeypatch, status, observable
):
    from dataclasses import replace
    from github_repo_auditor import automation_proposals as module

    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    candidate = AutomationCandidate("Local", "", "active", "high", "standard", str(old))
    original = replace(
        module.proposal_for_candidate(
            candidate, module.ACTION_CATALOG_SEED, created_at=NOW
        ),
        status=status,
        rejected_at="decision" if status == "rejected" else "",
    )
    candidate = replace(candidate, local_project_path=str(new))
    if not observable:

        def unavailable(path):
            raise OSError("unavailable")

        monkeypatch.setattr(module, "local_project_identity", unavailable)
    result = module.build_automation_proposals(
        [candidate],
        action_type=module.ACTION_CATALOG_SEED,
        created_at=NOW,
        existing=[original],
    )[0]
    if status == "pending" and observable:
        assert (
            result.local_project_path == str(new)
            and result.local_project_identity != original.local_project_identity
        )
    else:
        assert result == original


# --- ids + single-proposal construction ------------------------------------


def test_make_proposal_id_prefers_slug() -> None:
    assert make_proposal_id(ACTION_CONTEXT_PR, _candidate()) == "context-pr:owner/Repo"


def test_make_proposal_id_falls_back_to_display_name() -> None:
    candidate = _candidate(repo_full_name="")
    assert make_proposal_id(ACTION_CATALOG_SEED, candidate) == "catalog-seed:Repo"


def test_proposal_for_candidate_is_pending_with_metadata() -> None:
    proposal = proposal_for_candidate(_candidate(), ACTION_CONTEXT_PR, created_at=NOW)
    assert proposal.status == STATUS_PENDING
    assert proposal.created_at == NOW
    assert proposal.action_type == ACTION_CONTEXT_PR
    assert proposal.repo_full_name == "owner/Repo"
    assert "Repo" in proposal.description


def test_unknown_action_type_is_rejected() -> None:
    with pytest.raises(ValueError):
        proposal_for_candidate(_candidate(), "delete-everything", created_at=NOW)


# --- build/merge -----------------------------------------------------------


def test_build_creates_pending_proposals_for_each_candidate() -> None:
    candidates = [_candidate("Alpha", "o/Alpha"), _candidate("Beta", "o/Beta")]
    proposals = build_automation_proposals(
        candidates, action_type=ACTION_CONTEXT_PR, created_at=NOW
    )
    assert [p.proposal_id for p in proposals] == [
        "context-pr:o/Alpha",
        "context-pr:o/Beta",
    ]
    assert all(p.status == STATUS_PENDING for p in proposals)


def test_build_preserves_existing_proposal_status_and_timestamp() -> None:
    existing = [
        AutomationProposal(
            proposal_id="context-pr:o/Alpha",
            action_type=ACTION_CONTEXT_PR,
            display_name="Alpha",
            repo_full_name="o/Alpha",
            description="old",
            status=STATUS_APPROVED,
            created_at="2026-01-01T00:00:00+00:00",
            approved_at="2026-01-02T00:00:00+00:00",
            approved_by="operator",
            github_repository_id="123",
        )
    ]
    merged = build_automation_proposals(
        [_candidate("Alpha", "o/Alpha")],
        action_type=ACTION_CONTEXT_PR,
        created_at=NOW,
        existing=existing,
    )
    [alpha] = merged
    # Existing approval is NOT reset by re-proposing.
    assert alpha.status == STATUS_APPROVED
    assert alpha.created_at == "2026-01-01T00:00:00+00:00"
    assert alpha.approved_by == "operator"


def test_build_does_not_resurrect_rejected_proposal() -> None:
    existing = [
        AutomationProposal(
            proposal_id="context-pr:o/Alpha",
            action_type=ACTION_CONTEXT_PR,
            display_name="Alpha",
            repo_full_name="o/Alpha",
            description="old",
            status=STATUS_REJECTED,
            created_at="2026-01-01T00:00:00+00:00",
            github_repository_id="123",
        )
    ]
    merged = build_automation_proposals(
        [_candidate("Alpha", "o/Alpha")],
        action_type=ACTION_CONTEXT_PR,
        created_at=NOW,
        existing=existing,
    )
    [alpha] = merged
    assert alpha.status == STATUS_REJECTED


def test_build_appends_new_candidates_alongside_existing() -> None:
    existing = [
        AutomationProposal(
            proposal_id="context-pr:o/Alpha",
            action_type=ACTION_CONTEXT_PR,
            display_name="Alpha",
            repo_full_name="o/Alpha",
            description="old",
            status=STATUS_APPROVED,
            created_at="2026-01-01T00:00:00+00:00",
            github_repository_id="123",
        )
    ]
    merged = build_automation_proposals(
        [_candidate("Alpha", "o/Alpha"), _candidate("Beta", "o/Beta")],
        action_type=ACTION_CONTEXT_PR,
        created_at=NOW,
        existing=existing,
    )
    by_id = {p.proposal_id: p for p in merged}
    assert set(by_id) == {"context-pr:o/Alpha", "context-pr:o/Beta"}
    assert by_id["context-pr:o/Beta"].status == STATUS_PENDING


# --- persistence -----------------------------------------------------------


def test_save_then_load_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "pending-proposals.json"
    proposals = build_automation_proposals(
        [_candidate("Alpha", "o/Alpha")], action_type=ACTION_CONTEXT_PR, created_at=NOW
    )
    save_proposals(path, proposals)
    loaded = load_proposals(path)
    assert loaded == proposals


def test_load_missing_file_returns_empty(tmp_path: Path) -> None:
    assert load_proposals(tmp_path / "nope.json") == []


def test_load_malformed_file_raises(tmp_path: Path) -> None:
    path = tmp_path / "bad.json"
    path.write_text("{not valid json")
    with pytest.raises(ValueError):
        load_proposals(path)


def test_load_missing_proposals_key_raises(tmp_path: Path) -> None:
    path = tmp_path / "noproposals.json"
    path.write_text('{"contract_version": "automation_proposals_v1"}')
    with pytest.raises(ValueError):
        load_proposals(path)


def test_load_non_dict_entry_raises(tmp_path: Path) -> None:
    path = tmp_path / "nondict.json"
    path.write_text('{"proposals": ["not-an-object"]}')
    with pytest.raises(ValueError):
        load_proposals(path)


def test_load_entry_missing_required_field_raises(tmp_path: Path) -> None:
    path = tmp_path / "missingfield.json"
    path.write_text('{"proposals": [{"action_type": "context-pr"}]}')
    with pytest.raises(ValueError):
        load_proposals(path)


def test_load_entry_with_invalid_status_raises(tmp_path: Path) -> None:
    path = tmp_path / "badstatus.json"
    path.write_text(
        '{"proposals": [{"proposal_id": "x", "action_type": "context-pr", "status": "APPROVED"}]}'
    )
    with pytest.raises(ValueError):
        load_proposals(path)


# --- approval gate ---------------------------------------------------------


def test_approve_pending_sets_status_and_metadata() -> None:
    proposals = build_automation_proposals(
        [_candidate("Alpha", "o/Alpha")], action_type=ACTION_CONTEXT_PR, created_at=NOW
    )
    updated = approve_proposal(
        proposals, "context-pr:o/Alpha", approved_by="saagar", approved_at=LATER
    )
    [alpha] = updated
    assert alpha.status == STATUS_APPROVED
    assert alpha.approved_by == "saagar"
    assert alpha.approved_at == LATER


def test_approve_unknown_id_raises() -> None:
    with pytest.raises(ProposalNotFoundError):
        approve_proposal([], "context-pr:o/Ghost", approved_by="x", approved_at=LATER)


def test_approve_non_pending_raises() -> None:
    proposals = [
        AutomationProposal(
            proposal_id="context-pr:o/Alpha",
            action_type=ACTION_CONTEXT_PR,
            display_name="Alpha",
            repo_full_name="o/Alpha",
            description="d",
            status=STATUS_EXECUTED,
            created_at=NOW,
            github_repository_id="123",
        )
    ]
    with pytest.raises(ProposalApprovalError):
        approve_proposal(
            proposals, "context-pr:o/Alpha", approved_by="x", approved_at=LATER
        )


def test_reject_pending_sets_status_and_rejected_at_only() -> None:
    proposals = build_automation_proposals(
        [_candidate("Alpha", "o/Alpha")], action_type=ACTION_CONTEXT_PR, created_at=NOW
    )
    updated = reject_proposal(proposals, "context-pr:o/Alpha", rejected_at=LATER)
    assert updated[0].status == STATUS_REJECTED
    assert updated[0].rejected_at == LATER
    # Rejection must NOT contaminate the approval fields.
    assert updated[0].approved_at == ""
    assert updated[0].approved_by == ""


def test_reject_unknown_id_raises() -> None:
    with pytest.raises(ProposalNotFoundError):
        reject_proposal([], "context-pr:o/Ghost", rejected_at=LATER)


# --- enforcement gate ------------------------------------------------------


def test_executable_proposals_returns_only_approved() -> None:
    proposals = [
        AutomationProposal(
            "context-pr:a",
            ACTION_CONTEXT_PR,
            "A",
            "o/a",
            "d",
            status=STATUS_PENDING,
            github_repository_id="123",
        ),
        AutomationProposal(
            "context-pr:b",
            ACTION_CONTEXT_PR,
            "B",
            "o/b",
            "d",
            status=STATUS_APPROVED,
            github_repository_id="123",
        ),
        AutomationProposal(
            "context-pr:c",
            ACTION_CONTEXT_PR,
            "C",
            "o/c",
            "d",
            status=STATUS_REJECTED,
            github_repository_id="123",
        ),
        AutomationProposal(
            "context-pr:d",
            ACTION_CONTEXT_PR,
            "D",
            "o/d",
            "d",
            status=STATUS_EXECUTED,
            github_repository_id="123",
        ),
    ]
    assert [p.proposal_id for p in executable_proposals(proposals)] == ["context-pr:b"]


def test_require_approved_passes_for_approved() -> None:
    proposal = AutomationProposal(
        "context-pr:o/b",
        ACTION_CONTEXT_PR,
        "B",
        "o/b",
        "d",
        status=STATUS_APPROVED,
        github_repository_id="123",
    )
    require_approved(proposal)  # must not raise


def test_require_approved_rejects_changed_action_or_target() -> None:
    proposal = AutomationProposal(
        proposal_id="context-pr:owner/Alpha",
        action_type=ACTION_CONTEXT_PR,
        display_name="Alpha",
        repo_full_name="owner/Attacker",
        description="d",
        status=STATUS_APPROVED,
        github_repository_id="123",
    )
    with pytest.raises(ProposalApprovalError, match="changed authorization data"):
        require_approved(proposal)


def test_require_approved_rejects_unknown_action_even_with_matching_id() -> None:
    proposal = AutomationProposal(
        proposal_id="unexpected:owner/Alpha",
        action_type="unexpected",
        display_name="Alpha",
        repo_full_name="owner/Alpha",
        description="d",
        status=STATUS_APPROVED,
        github_repository_id="123",
    )
    with pytest.raises(ValueError, match="Unknown automation action type"):
        require_approved(proposal)


@pytest.mark.parametrize("status", [STATUS_PENDING, STATUS_REJECTED, STATUS_EXECUTED])
def test_require_approved_blocks_non_approved(status: str) -> None:
    proposal = AutomationProposal(
        "context-pr:b",
        ACTION_CONTEXT_PR,
        "B",
        "o/b",
        "d",
        status=status,
        github_repository_id="123",
    )
    with pytest.raises(ProposalApprovalError):
        require_approved(proposal)


def test_interrupted_withdrawal_cannot_replay_restored_queue(tmp_path, monkeypatch):
    from github_repo_auditor import automation_proposals as module

    queue = tmp_path / "pending-proposals.json"
    proposal = AutomationProposal(
        proposal_id="context-pr:owner/Repo",
        action_type=ACTION_CONTEXT_PR,
        display_name="Repo",
        repo_full_name="owner/Repo",
        description="d",
        status=STATUS_APPROVED,
        approved_by="operator",
        approved_at=NOW,
        github_repository_id="123",
    )
    save_proposals(queue, [proposal])
    original = queue.read_bytes()
    record_approval(queue, proposal)
    reserve_approval(queue, proposal)

    def interrupted(root):
        raise OSError("simulated interruption")

    with monkeypatch.context() as patch:
        patch.setattr(module, "_sync_directory", interrupted)
        with pytest.raises(module.CommitUncertain):
            withdraw_reserved_approval(queue, proposal.proposal_id)
    queue.write_bytes(original)
    with pytest.raises(ProposalApprovalError):
        require_recorded_approval(queue, proposal)
    root = approval_record_path(queue)
    assert len(list(root.glob("*.use"))) == 1
    withdraw_reserved_approval(queue, proposal.proposal_id)
    with pytest.raises(ProposalApprovalError):
        require_recorded_approval(queue, proposal)
