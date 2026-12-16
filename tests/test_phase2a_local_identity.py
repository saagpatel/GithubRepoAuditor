from dataclasses import replace
from types import SimpleNamespace

import pytest

from github_repo_auditor.automation_proposals import (
    ACTION_CATALOG_SEED,
    STATUS_APPROVED,
    AutomationProposal,
    ProposalApprovalError,
    record_approval,
    reject_proposal,
    require_approved,
    require_recorded_approval,
    revoke_approval,
)
from github_repo_auditor.automation_workflow import _resolve_project
from github_repo_auditor.local_identity import (
    local_project_identity,
    valid_local_identity,
)


def test_directory_replacement_cannot_reuse_approval_but_can_withdraw(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project = tmp_path / "Local"
    project.mkdir()
    proposal = AutomationProposal(
        proposal_id="catalog-seed:Local",
        action_type=ACTION_CATALOG_SEED,
        display_name="Local",
        repo_full_name="",
        description="fixture",
        status=STATUS_APPROVED,
        local_project_path=str(project),
        local_project_identity=local_project_identity(str(project)),
    )
    queue, catalog = tmp_path / "queue.json", tmp_path / "catalog.yaml"
    record_approval(queue, proposal, catalog_path=catalog)
    project.rename(tmp_path / "original")
    project.mkdir()
    candidate = SimpleNamespace(
        identity=SimpleNamespace(path="Local", repo_full_name="")
    )
    with pytest.raises((ValueError, ProposalApprovalError), match="identity changed"):
        require_approved(proposal)
    with pytest.raises((ValueError, ProposalApprovalError), match="identity changed"):
        _resolve_project(proposal, {}, {"Local": candidate}, tmp_path)
    # Stored receipt remains usable for withdrawal even if the path disappears.
    project.rmdir()
    require_recorded_approval(queue, proposal, catalog_path=catalog)
    withdrawn = reject_proposal([proposal], proposal.proposal_id, rejected_at="now")[0]
    revoke_approval(queue, proposal.proposal_id)
    assert withdrawn.local_project_identity == proposal.local_project_identity
    assert withdrawn.approved_at == ""


@pytest.mark.parametrize(
    "identity",
    [
        None,
        {},
        {"version": 1, "device": "01", "inode": "1"},
        {"version": 1, "device": "0", "inode": "0"},
        {"version": 1, "device": "18446744073709551616", "inode": "1"},
        {"version": True, "device": "0", "inode": "1"},
    ],
)
def test_invalid_or_legacy_local_identity_cannot_be_approved(tmp_path, identity):
    project = tmp_path / "Local"
    project.mkdir()
    proposal = AutomationProposal(
        proposal_id="catalog-seed:Local",
        action_type=ACTION_CATALOG_SEED,
        display_name="Local",
        repo_full_name="",
        description="fixture",
        status=STATUS_APPROVED,
        local_project_path=str(project),
        local_project_identity=identity,
    )
    assert not valid_local_identity(identity)
    with pytest.raises(ProposalApprovalError):
        require_approved(proposal)
    with pytest.raises(ProposalApprovalError):
        record_approval(
            tmp_path / "queue.json", proposal, catalog_path=tmp_path / "catalog.yaml"
        )


def test_identity_is_bound_to_private_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project = tmp_path / "Local"
    project.mkdir()
    identity = local_project_identity(str(project))
    proposal = AutomationProposal(
        proposal_id="catalog-seed:Local",
        action_type=ACTION_CATALOG_SEED,
        display_name="Local",
        repo_full_name="",
        description="fixture",
        status=STATUS_APPROVED,
        local_project_path=str(project),
        local_project_identity=identity,
    )
    queue, catalog = tmp_path / "queue.json", tmp_path / "catalog.yaml"
    record_approval(queue, proposal, catalog_path=catalog)
    changed = replace(
        proposal,
        local_project_identity={**identity, "inode": str(int(identity["inode"]) + 1)},
    )
    with pytest.raises(ProposalApprovalError):
        require_recorded_approval(queue, changed, catalog_path=catalog)


def test_recycled_inode_with_different_birth_cannot_authorize(tmp_path, monkeypatch):
    from github_repo_auditor import local_identity

    project = tmp_path / "Local"
    project.mkdir()
    identity = local_project_identity(str(project))
    proposal = AutomationProposal(
        proposal_id="catalog-seed:Local",
        action_type=ACTION_CATALOG_SEED,
        display_name="Local",
        repo_full_name="",
        description="fixture",
        status=STATUS_APPROVED,
        local_project_path=str(project),
        local_project_identity=identity,
    )
    monkeypatch.setattr(
        local_identity, "_directory_birth_ns", lambda fd: int(identity["birth_ns"]) + 1
    )
    current = local_project_identity(str(project))
    assert (current["device"], current["inode"]) == (
        identity["device"],
        identity["inode"],
    )
    with pytest.raises(ProposalApprovalError, match="identity changed"):
        require_approved(proposal)


def test_v1_identity_is_readable_and_withdrawable_but_cannot_authorize(tmp_path):
    project = tmp_path / "Local"
    project.mkdir()
    identity = local_project_identity(str(project))
    legacy = {key: value for key, value in identity.items() if key != "birth_ns"}
    legacy["version"] = 1
    proposal = AutomationProposal.from_dict(
        {
            "proposal_id": "catalog-seed:Local",
            "action_type": ACTION_CATALOG_SEED,
            "display_name": "Local",
            "repo_full_name": "",
            "description": "fixture",
            "status": STATUS_APPROVED,
            "local_project_path": str(project),
            "local_project_identity": legacy,
        }
    )
    assert proposal.local_project_identity == legacy
    with pytest.raises(ProposalApprovalError):
        require_approved(proposal)
    assert (
        reject_proposal([proposal], proposal.proposal_id, rejected_at="now")[
            0
        ].local_project_identity
        == legacy
    )
