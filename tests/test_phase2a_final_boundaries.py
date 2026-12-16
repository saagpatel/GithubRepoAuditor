"""Local-only regressions for source configuration and physical queue binding."""

import os
import subprocess

import pytest

from github_repo_auditor.automation_proposals import (
    ACTION_CONTEXT_PR,
    AutomationProposal,
    ProposalApprovalError,
    record_approval,
    require_recorded_approval,
    revoke_approval,
    save_proposals,
)
from github_repo_auditor.git_transport_identity import require_unsuppressed_source_git
from github_repo_auditor.portfolio_context_recovery import (
    _merge_catalog_seeds,
)
from github_repo_auditor.producer_preflight import _origin_repository
from github_repo_auditor.queue_directory import (
    pin_queue_directory,
    parse_output_identity,
)
from github_repo_auditor.local_identity import local_project_identity


def identity(path):
    value = local_project_identity(str(path.resolve()))
    return ":".join(str(value[k]) for k in ("device", "inode", "birth_ns"))


@pytest.mark.parametrize(
    "key,value",
    [
        ("GIT_CONFIG_GLOBAL", os.devnull),
        ("GIT_CONFIG_NOSYSTEM", "1"),
        ("GIT_CONFIG_COUNT", "0"),
        ("GIT_SSH_COMMAND", "false"),
        ("GIT_SSH_VARIANT", "ssh"),
        ("GIT_NO_REPLACE_OBJECTS", "1"),
    ],
)
def test_source_overrides_are_rejected(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match="environment overrides"):
        require_unsuppressed_source_git()


def test_ssh_command_in_effective_source_configuration_refused(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, timeout=15
        )

    git("init")
    git("remote", "add", "origin", "git@github.com:owner/repo.git")
    assert _origin_repository(repo) == "owner/repo"
    (home / ".gitconfig").write_text("[core]\n sshCommand = false\n")
    with pytest.raises(ValueError, match="SSH transport"):
        _origin_repository(repo)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    with pytest.raises(ValueError, match="environment overrides"):
        _origin_repository(repo)


def test_catalog_preserves_unrelated_bytes_and_skips_noop(tmp_path):
    path = tmp_path / "catalog.yaml"
    before = b"# top\r\nrepos:\r\n  Other:\r\n    purpose: unchanged # comment\r\n  Target:\r\n    purpose: '' # keep\r\n# tail\r\n"
    path.write_bytes(before)
    _merge_catalog_seeds(path, {"Target": {"purpose": "new", "criticality": "low"}})
    after = path.read_bytes()
    assert b"  Other:\r\n    purpose: unchanged # comment\r\n" in after
    assert b'purpose: "new" # keep\r\n' in after
    assert after.endswith(b"# tail\r\n")
    assert (
        _merge_catalog_seeds(
            path,
            {"Target": {"purpose": "new"}},
            before_write=lambda: pytest.fail("no-op reserved"),
        )
        is None
    )
    assert path.read_bytes() == after


@pytest.mark.parametrize(
    "content",
    [
        "repos: {Target: {\n  purpose: ''}}\n",
        "repos:\n  Target: &ref\n    purpose: ''\n",
        "repos:\n  Target:\n    purpose: >-\n      \n",
    ],
)
def test_unsupported_catalog_edit_never_calls_reservation(tmp_path, content):
    path = tmp_path / "catalog.yaml"
    path.write_text(content)
    with pytest.raises(ValueError):
        _merge_catalog_seeds(
            path,
            {"Target": {"purpose": "new"}},
            before_write=lambda: pytest.fail("unsafe edit reserved"),
        )
    assert path.read_text() == content


def test_queue_directory_swap_cannot_reuse_or_revoke_approval(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    out = tmp_path / "out"
    out.mkdir()
    queue = out / "pending-proposals.json"
    proposal = AutomationProposal(
        "p",
        ACTION_CONTEXT_PR,
        "Repo",
        "owner/Repo",
        "test",
        status="approved",
        approved_by="operator",
        approved_at="now",
        github_repository_id="123",
    )
    save_proposals(queue, [proposal])
    record_approval(queue, proposal)
    old_identity = identity(out)
    with pin_queue_directory(queue, parse_output_identity(old_identity)):
        out.rename(tmp_path / "old")
        out.mkdir()
        queue.write_text("{}")
        with pytest.raises(ValueError, match="identity changed"):
            save_proposals(queue, [proposal], resolve_path=False)
    with pytest.raises((ValueError, ProposalApprovalError)):
        require_recorded_approval(queue, proposal)
    with pytest.raises((ValueError, ProposalApprovalError)):
        revoke_approval(queue, proposal.proposal_id)
    assert queue.read_text() == "{}"
    assert (tmp_path / "old" / queue.name).exists()
    with pytest.raises(ValueError):
        with pin_queue_directory(queue, parse_output_identity(old_identity)):
            pytest.fail("replacement accepted")


def test_withdraw_retry_syncs_absence_without_recreating_authority(
    tmp_path, monkeypatch
):
    from github_repo_auditor import automation_proposals as ap

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    queue = tmp_path / "pending-proposals.json"
    proposal = AutomationProposal(
        "p",
        ACTION_CONTEXT_PR,
        "Repo",
        "owner/Repo",
        "test",
        status="approved",
        approved_by="operator",
        approved_at="now",
        github_repository_id="123",
    )
    save_proposals(queue, [proposal])
    ap.record_approval(queue, proposal)
    ap.reserve_approval(queue, proposal)
    sync = ap._sync_directory
    calls = []

    def fail_final(path):
        calls.append(path)
        if len(calls) == 2:
            raise OSError("fixture sync failure")
        return sync(path)

    monkeypatch.setattr(ap, "_sync_directory", fail_final)
    with pytest.raises(ap.CommitUncertain):
        ap.withdraw_reserved_approval(queue, proposal.proposal_id)
    root = ap.approval_record_path(queue)
    assert not list(root.glob("*.use")) and not list(root.glob("*.json"))
    ap.withdraw_reserved_approval(queue, proposal.proposal_id)
    assert calls[-1] == root
    assert not list(root.glob("*.use")) and not list(root.glob("*.json"))


def test_replacement_cannot_release_original_reservation(tmp_path, monkeypatch):
    from github_repo_auditor import automation_proposals as ap

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    out = tmp_path / "out"
    out.mkdir()
    queue = out / "pending-proposals.json"
    proposal = AutomationProposal(
        "p",
        ACTION_CONTEXT_PR,
        "Repo",
        "owner/Repo",
        "test",
        status="approved",
        approved_by="operator",
        approved_at="now",
        github_repository_id="123",
    )
    save_proposals(queue, [proposal])
    ap.record_approval(queue, proposal)
    ap.reserve_approval(queue, proposal)
    root = ap.approval_record_path(queue)
    out.rename(tmp_path / "old")
    out.mkdir()
    with pytest.raises(ProposalApprovalError):
        ap.release_approval_reservation(queue, proposal.proposal_id)
    with pytest.raises(ProposalApprovalError):
        ap.withdraw_reserved_approval(queue, proposal.proposal_id)
    assert len(list(root.glob("*.use"))) == 1
    assert len(list(root.glob("*.json"))) == 1
