"""CLI integration for the Arc D phase-3b bounded-automation proposal flags.

Drives ``main()`` end-to-end (legacy flat form) for the queue-only triage flags
— list / approve / reject — proving arg parsing, subcommand inference, dispatch,
and the handler all wire together. The execute orchestration itself is covered
by ``test_automation_workflow.py`` (snapshot + runner injected); here we only
exercise the CLI seams that don't require building a real portfolio snapshot.
"""

from __future__ import annotations

import sys
import hashlib
from types import SimpleNamespace
from pathlib import Path

import pytest

from github_repo_auditor.local_identity import local_project_identity

from github_repo_auditor.automation_proposals import (
    _sync_directory,
    ACTION_CONTEXT_PR,
    STATUS_APPROVED,
    STATUS_PENDING,
    STATUS_REJECTED,
    AutomationProposal,
    ProposalApprovalError,
    approve_proposal,
    load_proposals,
    read_approval_receipt,
    record_approval,
    require_recorded_approval,
    reserve_approval,
    save_proposals,
)


def fixture_local_identity(path):
    try:
        return local_project_identity(str(path))
    except (OSError, ValueError):
        return None


pytestmark = pytest.mark.usefixtures("offline_github_identity")

NOW = "2026-04-14T12:00:00+00:00"


@pytest.fixture(autouse=True)
def isolated_approval_state(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private-state"))


def _seed(output_dir: Path, status: str = STATUS_PENDING) -> Path:
    proposals_path = output_dir / "pending-proposals.json"
    save_proposals(
        proposals_path,
        [
            AutomationProposal(
                proposal_id="context-pr:owner/MyRepo",
                action_type=ACTION_CONTEXT_PR,
                display_name="MyRepo",
                repo_full_name="owner/MyRepo",
                description="Open an auto-PR improving the managed context block for MyRepo.",
                status=status,
                created_at=NOW,
                github_repository_id="123",
            )
        ],
    )
    return proposals_path


def _run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *flags: str) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private-state"))

    if "--workspace-root" not in flags:
        flags = (*flags, "--workspace-root", str(tmp_path))
    if (
        "--expected-proposals-sha256" in flags
        and "--expected-output-identity" not in flags
    ):
        identity = local_project_identity(str(tmp_path.resolve()))
        flags = (
            *flags,
            "--expected-output-identity",
            ":".join(str(identity[key]) for key in ("device", "inode", "birth_ns")),
        )
    monkeypatch.setattr(
        sys, "argv", ["audit", "--output-dir", str(tmp_path), "user", *flags]
    )
    _run_v7_fixture_cli()


def test_list_proposals_empty(monkeypatch, tmp_path, capsys) -> None:
    _run(monkeypatch, tmp_path, "--list-proposals")
    assert "No bounded-automation proposals in the queue." in capsys.readouterr().err


def test_list_proposals_populated(monkeypatch, tmp_path, capsys) -> None:
    _seed(tmp_path)
    _run(monkeypatch, tmp_path, "--list-proposals")
    out = capsys.readouterr().err
    assert "context-pr:owner/MyRepo" in out
    assert "pending" in out


def test_approve_proposal_transitions_and_persists(
    monkeypatch, tmp_path, capsys
) -> None:
    proposals_path = _seed(tmp_path)
    _run(monkeypatch, tmp_path, "--approve-proposal", "context-pr:owner/MyRepo")

    assert "Approved proposal" in capsys.readouterr().err
    persisted = load_proposals(proposals_path)[0]
    assert persisted.status == STATUS_APPROVED
    assert persisted.approved_by == "local-operator"


def test_reject_proposal_transitions_and_persists(
    monkeypatch, tmp_path, capsys
) -> None:
    proposals_path = _seed(tmp_path)
    _run(monkeypatch, tmp_path, "--reject-proposal", "context-pr:owner/MyRepo")
    assert "Rejected proposal" in capsys.readouterr().err
    assert load_proposals(proposals_path)[0].status == STATUS_REJECTED


def test_legacy_unbound_catalog_can_be_rejected_but_not_approved(monkeypatch, tmp_path):
    proposal = AutomationProposal(
        proposal_id="catalog-seed:Local",
        action_type="catalog-seed",
        display_name="Local",
        repo_full_name="",
        description="legacy",
        status=STATUS_PENDING,
        created_at=NOW,
        github_repository_id="123",
    )
    queue = tmp_path / "pending-proposals.json"
    save_proposals(queue, [proposal])
    with pytest.raises(SystemExit):
        _run(monkeypatch, tmp_path, "--approve-proposal", proposal.proposal_id)
    assert load_proposals(queue)[0].status == STATUS_PENDING
    assert read_approval_receipt(queue, proposal.proposal_id) is None
    _run(monkeypatch, tmp_path, "--reject-proposal", proposal.proposal_id)
    assert load_proposals(queue)[0].status == STATUS_REJECTED


def test_reject_approved_withdraws_unused_receipt(
    monkeypatch, tmp_path, capsys
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private-state"))
    proposals_path = _seed(tmp_path)
    approved = approve_proposal(
        load_proposals(proposals_path),
        "context-pr:owner/MyRepo",
        approved_by="local-operator",
        approved_at=NOW,
    )
    save_proposals(proposals_path, approved)
    record_approval(proposals_path, approved[0])

    _run(monkeypatch, tmp_path, "--reject-proposal", "context-pr:owner/MyRepo")

    assert "Withdrew approval" in capsys.readouterr().err
    assert load_proposals(proposals_path)[0].status == STATUS_PENDING
    with pytest.raises(ProposalApprovalError):
        require_recorded_approval(proposals_path, approved[0])


def test_reject_approved_refuses_reserved_receipt(
    monkeypatch, tmp_path, capsys
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private-state"))
    proposals_path = _seed(tmp_path)
    approved = approve_proposal(
        load_proposals(proposals_path),
        "context-pr:owner/MyRepo",
        approved_by="local-operator",
        approved_at=NOW,
    )
    save_proposals(proposals_path, approved)
    record_approval(proposals_path, approved[0])
    reserve_approval(proposals_path, approved[0])

    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, "--reject-proposal", "context-pr:owner/MyRepo")

    assert exc.value.code == 2
    assert "reserved or consumed" in capsys.readouterr().err
    assert load_proposals(proposals_path)[0].status == STATUS_APPROVED


def test_failed_initial_approval_save_rolls_back_receipt(
    monkeypatch, tmp_path, capsys
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private-state"))
    proposals_path = _seed(tmp_path)
    original_save = save_proposals

    def fail_save(*args, **kwargs):
        raise OSError("simulated queue save failure")

    monkeypatch.setattr(
        "github_repo_auditor.automation_proposals.save_proposals", fail_save
    )
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, "--approve-proposal", "context-pr:owner/MyRepo")
    assert exc.value.code == 2
    assert "simulated queue save failure" in capsys.readouterr().err
    assert load_proposals(proposals_path)[0].status == STATUS_PENDING
    with pytest.raises(ProposalApprovalError):
        require_recorded_approval(proposals_path, load_proposals(proposals_path)[0])

    monkeypatch.setattr(
        "github_repo_auditor.automation_proposals.save_proposals", original_save
    )
    _run(monkeypatch, tmp_path, "--approve-proposal", "context-pr:owner/MyRepo")
    require_recorded_approval(proposals_path, load_proposals(proposals_path)[0])


def test_failed_reapproval_save_preserves_previous_valid_receipt(
    monkeypatch, tmp_path, capsys
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private-state"))
    proposals_path = _seed(tmp_path)
    _run(monkeypatch, tmp_path, "--approve-proposal", "context-pr:owner/MyRepo")
    previous = load_proposals(proposals_path)[0]
    receipt_before = read_approval_receipt(proposals_path, previous.proposal_id)
    assert receipt_before is not None
    original_save = save_proposals

    def fail_save(*args, **kwargs):
        raise OSError("simulated queue save failure")

    monkeypatch.setattr(
        "github_repo_auditor.automation_proposals.save_proposals", fail_save
    )
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, "--approve-proposal", "context-pr:owner/MyRepo")
    assert exc.value.code == 2
    assert "simulated queue save failure" in capsys.readouterr().err
    assert load_proposals(proposals_path)[0] == previous
    assert read_approval_receipt(proposals_path, previous.proposal_id) == receipt_before
    require_recorded_approval(proposals_path, previous)
    monkeypatch.setattr(
        "github_repo_auditor.automation_proposals.save_proposals", original_save
    )


def test_failed_withdrawal_save_is_nonzero_and_preserves_approval(
    monkeypatch, tmp_path, capsys
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private-state"))
    queue = _seed(tmp_path)
    _run(monkeypatch, tmp_path, "--approve-proposal", "context-pr:owner/MyRepo")
    proposal = load_proposals(queue)[0]
    receipt = read_approval_receipt(queue, proposal.proposal_id)

    def fail_save(*args, **kwargs):
        raise OSError("simulated withdrawal save failure")

    monkeypatch.setattr(
        "github_repo_auditor.automation_proposals.save_proposals", fail_save
    )
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, "--reject-proposal", proposal.proposal_id)
    assert exc.value.code == 2
    assert "simulated withdrawal save failure" in capsys.readouterr().err
    assert load_proposals(queue)[0] == proposal
    assert read_approval_receipt(queue, proposal.proposal_id) == receipt
    require_recorded_approval(queue, proposal)


@pytest.mark.parametrize("failure", ["receipt", "queue"])
def test_withdrawal_sync_failure_never_restores_removed_authority(
    monkeypatch, tmp_path, failure
) -> None:
    queue = _seed(tmp_path, status=STATUS_APPROVED)
    proposal = load_proposals(queue)[0]
    record_approval(queue, proposal)
    sync = _sync_directory

    def fail_sync(path):
        is_queue = path == tmp_path
        if (failure == "queue") == is_queue:
            raise OSError("simulated directory sync failure")
        return sync(path)

    monkeypatch.setattr(
        "github_repo_auditor.automation_proposals._sync_directory", fail_sync
    )
    from github_repo_auditor.automation_proposals import _sync_directory_fd
    import os

    failed_once = False

    def fail_sync_fd(fd):
        nonlocal failed_once
        if (
            failure == "queue"
            and not failed_once
            and os.path.samestat(os.fstat(fd), tmp_path.stat())
            and load_proposals(queue)[0].status == STATUS_PENDING
        ):
            failed_once = True
            raise OSError("simulated directory sync failure")
        return _sync_directory_fd(fd)

    monkeypatch.setattr(
        "github_repo_auditor.automation_proposals._sync_directory_fd", fail_sync_fd
    )
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, "--reject-proposal", proposal.proposal_id)
    assert exc.value.code == 2
    assert read_approval_receipt(queue, proposal.proposal_id) is None
    assert load_proposals(queue)[0].status == (
        STATUS_PENDING if failure == "queue" else STATUS_APPROVED
    )


def test_withdrawal_cleanup_failure_never_restores_receipt(monkeypatch, tmp_path):
    queue = _seed(tmp_path, status=STATUS_APPROVED)
    proposal = load_proposals(queue)[0]
    record_approval(queue, proposal)
    original = queue.read_bytes()
    import os

    rmdir = os.rmdir

    def fail_cleanup(path, **kwargs):
        if Path(path).name.startswith(".replacement-"):
            raise OSError("simulated staging cleanup failure")
        return rmdir(path, **kwargs)

    monkeypatch.setattr(os, "rmdir", fail_cleanup)
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, "--reject-proposal", proposal.proposal_id)
    assert exc.value.code == 2
    assert load_proposals(queue)[0].status == STATUS_PENDING
    assert read_approval_receipt(queue, proposal.proposal_id) is None
    queue.write_bytes(original)
    with pytest.raises(ProposalApprovalError):
        require_recorded_approval(queue, load_proposals(queue)[0])


@pytest.mark.parametrize("operation", ["--approve-proposal", "--reject-proposal"])
def test_triage_dry_run_never_changes_queue_or_receipt(
    monkeypatch, tmp_path, operation
):
    queue = _seed(tmp_path, status=STATUS_APPROVED)
    proposal = load_proposals(queue)[0]
    record_approval(queue, proposal)
    before = queue.read_bytes()
    receipt = read_approval_receipt(queue, proposal.proposal_id)
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, operation, proposal.proposal_id, "--dry-run")
    assert exc.value.code == 2
    assert queue.read_bytes() == before
    assert read_approval_receipt(queue, proposal.proposal_id) == receipt


def test_digest_execution_cannot_start_serve_subcommand(monkeypatch, capsys) -> None:

    serve_calls = []
    monkeypatch.setattr("github_repo_auditor.cli._run_serve_mode", serve_calls.append)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "audit",
            "serve",
            "--execute-proposals",
            "--expected-proposals-sha256",
            "invalid",
            "--expected-output-identity",
            "1:2:3",
            "--expected-truth-sha256",
            "0" * 64,
        ],
    )
    with pytest.raises(SystemExit) as exc:
        _run_v7_fixture_cli()
    assert exc.value.code == 2
    assert "sole selected operation" in capsys.readouterr().err
    assert serve_calls == []


@pytest.mark.parametrize("action", ["--approve-proposal", "--reject-proposal"])
def test_digest_bound_triage_checks_exact_queue_before_mutation(
    monkeypatch, tmp_path, capsys, action
) -> None:
    queue = _seed(tmp_path)
    original = queue.read_bytes()
    expected = hashlib.sha256(original).hexdigest()
    queue.write_bytes(original + b" ")
    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            action,
            "context-pr:owner/MyRepo",
            "--expected-proposals-sha256",
            expected,
        )
    assert exc.value.code == 78
    stderr = capsys.readouterr().err
    assert "does not match" in stderr
    assert "GHRA_PROPOSAL_DIGEST_REJECTED_V1" in stderr.splitlines()
    assert queue.read_bytes() == original + b" "
    assert not list((tmp_path / "private-state").rglob("*.json"))
    _run(
        monkeypatch,
        tmp_path,
        action,
        "context-pr:owner/MyRepo",
        "--expected-proposals-sha256",
        hashlib.sha256(queue.read_bytes()).hexdigest(),
    )
    assert load_proposals(queue)[0].status == (
        STATUS_APPROVED if action == "--approve-proposal" else STATUS_REJECTED
    )


@pytest.mark.parametrize("action", ["--approve-proposal", "--reject-proposal"])
@pytest.mark.parametrize("kind", ["missing", "malformed", "invalid-digest"])
def test_bound_triage_input_rejection_is_78_without_effects(
    monkeypatch, tmp_path, capsys, action, kind
) -> None:
    queue = tmp_path / "pending-proposals.json"
    if kind == "malformed":
        queue.write_bytes(b"not json")
        digest = hashlib.sha256(queue.read_bytes()).hexdigest()
    elif kind == "invalid-digest":
        _seed(tmp_path)
        digest = "invalid"
    else:
        digest = "0" * 64
    before = queue.read_bytes() if queue.exists() else None
    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            action,
            "context-pr:owner/MyRepo",
            "--expected-proposals-sha256",
            digest,
        )
    assert exc.value.code == 78
    assert "GHRA_PROPOSAL_DIGEST_REJECTED_V1" in capsys.readouterr().err.splitlines()
    assert (queue.read_bytes() if queue.exists() else None) == before
    assert not list((tmp_path / "private-state").rglob("*.json"))


def test_bound_triage_save_failure_is_not_digest_rejection(
    monkeypatch, tmp_path, capsys
) -> None:
    queue = _seed(tmp_path)
    digest = hashlib.sha256(queue.read_bytes()).hexdigest()

    def fail_save(*args, **kwargs):
        raise OSError("simulated failure")

    monkeypatch.setattr(
        "github_repo_auditor.automation_proposals.save_proposals", fail_save
    )
    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            "--approve-proposal",
            "context-pr:owner/MyRepo",
            "--expected-proposals-sha256",
            digest,
        )
    assert exc.value.code == 2
    assert (
        "GHRA_PROPOSAL_DIGEST_REJECTED_V1" not in capsys.readouterr().err.splitlines()
    )
    assert hashlib.sha256(queue.read_bytes()).hexdigest() == digest


def test_bound_triage_deleted_queue_is_not_recreated(monkeypatch, tmp_path) -> None:
    from github_repo_auditor import automation_workflow as workflow

    queue = _seed(tmp_path)
    digest = hashlib.sha256(queue.read_bytes()).hexdigest()
    read = workflow.read_regular_queue_snapshot

    def delete_after_read(path):
        result = read(path)
        if path == queue:
            queue.unlink()
        return result

    monkeypatch.setattr(workflow, "read_regular_queue_snapshot", delete_after_read)
    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            "--approve-proposal",
            "context-pr:owner/MyRepo",
            "--expected-proposals-sha256",
            digest,
        )
    assert exc.value.code == 2
    assert not queue.exists()
    assert not list((tmp_path / "private-state").rglob("*.json"))


def test_bound_execution_rejects_apply_and_dry_run(
    monkeypatch, tmp_path, capsys
) -> None:
    queue = _seed(tmp_path)
    before = queue.read_bytes()

    def no_execute(*args, **kwargs):
        pytest.fail("conflicting flags must not dispatch")

    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow.execute_approved_proposals", no_execute
    )
    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            "--execute-proposals",
            "--apply",
            "--dry-run",
            "--expected-proposals-sha256",
            hashlib.sha256(before).hexdigest(),
        )
    assert exc.value.code == 2
    assert "cannot combine" in capsys.readouterr().err
    assert queue.read_bytes() == before
    assert not list((tmp_path / "private-state").rglob("*.use"))


@pytest.mark.parametrize(
    "mode",
    [
        ["--execute-proposals"],
        ["--approve-proposal", "id"],
        ["--reject-proposal", "id"],
    ],
)
def test_digest_bound_fifo_is_rejected_without_blocking(
    tmp_path: Path, mode: list[str]
) -> None:
    import os
    import subprocess

    os.mkfifo(tmp_path / "pending-proposals.json")
    truth = tmp_path / "portfolio-truth-latest.json"
    truth.write_bytes(b'{"fixture":true}')
    value = local_project_identity(str(tmp_path.resolve()))
    output_identity = ":".join(str(value[k]) for k in ("device", "inode", "birth_ns"))
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "github_repo_auditor.cli",
            "--output-dir",
            str(tmp_path),
            "user",
            *mode,
            "--expected-proposals-sha256",
            "0" * 64,
            "--expected-output-identity",
            output_identity,
            "--expected-truth-sha256",
            hashlib.sha256(truth.read_bytes()).hexdigest(),
        ],
        capture_output=True,
        text=True,
        timeout=8,
    )
    assert result.returncode == 78
    assert "GHRA_PROPOSAL_DIGEST_REJECTED_V1" in result.stderr.splitlines()


@pytest.mark.parametrize(
    "mode",
    [["--plan-campaign", "x"], ["--initiatives"], ["--reject-proposal", "other"]],
)
def test_bound_execution_rejects_conflicting_modes(
    monkeypatch, tmp_path, capsys, mode
) -> None:
    queue = _seed(tmp_path)
    before = queue.read_bytes()
    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            "--execute-proposals",
            "--expected-proposals-sha256",
            hashlib.sha256(before).hexdigest(),
            *mode,
        )
    assert exc.value.code == 2
    assert "sole selected operation" in capsys.readouterr().err
    assert queue.read_bytes() == before


def test_expected_digest_is_checked_before_empty_queue_early_return(
    monkeypatch, tmp_path, capsys
) -> None:
    proposals_path = _seed(tmp_path)
    expected = hashlib.sha256(proposals_path.read_bytes()).hexdigest()
    proposals_path.write_text(proposals_path.read_text() + " ")

    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            "--execute-proposals",
            "--expected-proposals-sha256",
            expected,
        )

    assert exc.value.code == 78
    assert "does not match" in capsys.readouterr().err


@pytest.mark.parametrize("contents", [None, b"not json"])
def test_expected_digest_rejects_missing_or_malformed_queue(
    monkeypatch, tmp_path, capsys, contents
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private-state"))
    queue = tmp_path / "pending-proposals.json"
    if contents is not None:
        queue.write_bytes(contents)
        expected = hashlib.sha256(contents).hexdigest()
    else:
        expected = "0" * 64

    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            "--execute-proposals",
            "--expected-proposals-sha256",
            expected,
        )

    assert exc.value.code == 78
    assert capsys.readouterr().err


def test_malformed_queue_without_digest_exits_nonzero(
    monkeypatch, tmp_path, capsys
) -> None:
    queue = tmp_path / "pending-proposals.json"
    queue.write_text("not json")
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, "--execute-proposals")
    assert exc.value.code == 2
    assert "malformed proposals file" in capsys.readouterr().err.lower()


def test_digest_execution_cannot_be_combined_with_approval(
    monkeypatch, tmp_path, capsys
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private-state"))
    queue = _seed(tmp_path, status=STATUS_APPROVED)
    proposal = load_proposals(queue)[0]
    record_approval(queue, proposal)
    receipt_before = read_approval_receipt(queue, proposal.proposal_id)
    queue.write_text(queue.read_text() + " ")
    queue_before = queue.read_bytes()
    stale_digest = hashlib.sha256(queue_before[:-1]).hexdigest()

    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            "--execute-proposals",
            "--approve-proposal",
            proposal.proposal_id,
            "--expected-proposals-sha256",
            stale_digest,
        )

    assert exc.value.code == 2
    assert "sole selected operation" in capsys.readouterr().err
    assert queue.read_bytes() == queue_before
    assert read_approval_receipt(queue, proposal.proposal_id) == receipt_before


@pytest.mark.parametrize(
    ("apply", "bound"), [(False, True), (True, True), (True, False)]
)
def test_expected_digest_cli_failure_is_nonzero(
    monkeypatch, tmp_path, capsys, apply, bound
) -> None:
    from github_repo_auditor.automation_executor import ExecutionResult
    from github_repo_auditor.portfolio_truth_types import (
        DeclaredFields,
        DerivedFields,
        IdentityFields,
        PortfolioTruthProject,
        PortfolioTruthSnapshot,
    )
    from datetime import datetime, timezone

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private-state"))
    monkeypatch.setenv("COLUMNS", "20")
    proposals_path = _seed(tmp_path, status=STATUS_APPROVED)
    approved = load_proposals(proposals_path)[0]
    # Give the fixture the same proposal fields as the explicit receipt binds.
    record_approval(proposals_path, approved)
    expected = hashlib.sha256(proposals_path.read_bytes()).hexdigest()
    project = PortfolioTruthProject(
        identity=IdentityFields(
            project_key="myrepo",
            display_name="MyRepo",
            path="MyRepo",
            top_level_dir="MyRepo",
            group_key="g",
            group_label="G",
            section_marker="m",
            section_label="M",
            has_git=True,
            repo_full_name="owner/MyRepo",
        ),
        declared=DeclaredFields(purpose="fixture"),
        derived=DerivedFields(
            context_quality="minimum-viable",
            primary_context_file="AGENTS.md",
            activity_status="active",
            archived=False,
            path_confidence="high",
        ),
        repository_state={},
    )
    snapshot = PortfolioTruthSnapshot(
        schema_version="0.5.0",
        generated_at=datetime(2026, 4, 14, tzinfo=timezone.utc),
        workspace_root=str(tmp_path),
        source_summary={},
        precedence_matrix={},
        warnings=[],
        projects=[project],
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_reconcile.build_portfolio_truth_snapshot",
        lambda **kwargs: SimpleNamespace(snapshot=snapshot),
    )
    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._verify_workspace_checkout_group",
        lambda *args: None,
    )
    save_calls = []

    def failed_dispatch(proposal, plan, **kwargs):
        callback = kwargs.get("before_mutation")
        if callback is not None:
            callback()
        return ExecutionResult(
            proposal.proposal_id, "failed" if bound else "applied", "synthetic failure"
        )

    if not bound:

        def fail_save(*args, **kwargs):
            save_calls.append(True)
            raise OSError("simulated queue persistence failure")

        monkeypatch.setattr(
            "github_repo_auditor.automation_workflow.save_proposals", fail_save
        )

    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._execute_context_pr", failed_dispatch
    )
    flags = ["--execute-proposals"]
    if bound:
        flags.extend(["--expected-proposals-sha256", expected])
    if apply:
        flags.insert(1, "--apply")

    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, *flags)

    assert exc.value.code == (80 if apply and not bound else 2)
    stderr = capsys.readouterr().err
    assert "failed" in stderr
    if apply and not bound:
        assert "GHRA_PROPOSAL_OUTCOME_UNCERTAIN_V1" in stderr.splitlines()
        assert load_proposals(proposals_path)[0].status == STATUS_APPROVED
        assert list((tmp_path / "private-state").rglob("*.use"))
        assert save_calls == [True]
        assert "simulatedqueuepersistencefailure" in "".join(stderr.split())
    else:
        assert "GHRA_PROPOSAL_OUTCOME_UNCERTAIN_V1" not in stderr
    if bound:
        mode = "apply" if apply else "dry-run"
        assert (
            f"Execute proposals ({mode}): 1 approved proposal(s) processed."
            in stderr.splitlines()
        )
        if not apply:
            import json

            previews = [
                json.loads(line.removeprefix("GHRA_PREVIEW_V1 "))
                for line in stderr.splitlines()
                if line.startswith("GHRA_PREVIEW_V1 ")
            ]
            assert previews == [
                {
                    "proposal_id": approved.proposal_id,
                    "outcome": "failed",
                    "detail": "synthetic failure",
                }
            ]


def test_approve_unknown_proposal_warns_and_leaves_queue(
    monkeypatch, tmp_path, capsys
) -> None:
    proposals_path = _seed(tmp_path)
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, "--approve-proposal", "context-pr:owner/Ghost")
    assert exc.value.code == 2

    # Unknown id is surfaced, not a crash; the queue is untouched.
    capsys.readouterr()
    assert load_proposals(proposals_path)[0].status == STATUS_PENDING


@pytest.mark.parametrize("approved_receipt", [False, True])
def test_execute_discovery_never_runs_checkout_helpers(
    monkeypatch, tmp_path, approved_receipt
):
    import subprocess
    from github_repo_auditor.portfolio_truth_reconcile import (
        build_portfolio_truth_snapshot,
    )

    monkeypatch.setenv("GITHUB_TOKEN", "fixture-only")
    workspace = tmp_path / "workspace"
    repo = workspace / "MyRepo"
    repo.mkdir(parents=True)

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True
        )

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("remote", "add", "origin", "https://github.com/owner/MyRepo.git")
    (repo / ".gitattributes").write_text("tracked.txt filter=spy\n")
    (repo / "tracked.txt").write_text("original")
    git("add", ".gitattributes", "tracked.txt")
    git("commit", "-m", "base")
    other = workspace / "OtherRepo"
    other.mkdir()
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=other, check=True, capture_output=True
    )
    (other / "README.md").write_text("Unrelated local repository\n")
    subprocess.run(
        ["git", "add", "README.md"], cwd=other, check=True, capture_output=True
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "base",
        ],
        cwd=other,
        check=True,
        capture_output=True,
    )
    external_readme = tmp_path / "external-readme"
    external_readme.write_text("private fixture")
    (other / "README.md").unlink()
    (other / "README.md").symlink_to(external_readme)
    original_open = Path.open

    def guarded_open(path, *args, **kwargs):
        if path.resolve() == external_readme:
            pytest.fail("Bounded discovery opened a linked external README")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    sentinel = tmp_path / "helper-ran"
    helper = tmp_path / "filter.sh"
    helper.write_text(f"touch '{sentinel}'\ncat\n")
    git("config", "filter.spy.clean", f"sh '{helper}'")
    import os
    import time

    (repo / "AGENTS.md").write_text(
        "## Canonical paths\n- `/outside-workspace/private`\n"
    )
    (repo / "tracked.txt").write_text("changed!")
    stamp = time.time() + 30
    os.utime(repo / "tracked.txt", (stamp, stamp))
    git("status", "--porcelain")
    assert sentinel.exists()
    sentinel.unlink()

    queue = _seed(tmp_path, status=STATUS_APPROVED)
    proposal = load_proposals(queue)[0]
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private-state"))
    if approved_receipt:
        record_approval(queue, proposal)

    def discover(**kwargs):
        if not approved_receipt:
            pytest.fail("Discovery must not run before receipt verification")
        assert kwargs["include_notion"] is False
        result = build_portfolio_truth_snapshot(**kwargs)
        found = next(
            p for p in result.snapshot.projects if p.identity.display_name == "MyRepo"
        )
        from github_repo_auditor.write_authority import decide
        from github_repo_auditor.portfolio_checkout_authority import (
            validate_checkout_authority_envelope,
        )

        assert found.repository_state["reason_code"] == "topology_only"
        authority = found.repository_state["checkout_authority"]
        assert authority["observation_scope"] == "git-topology-only"
        assert authority["checkouts"][0]["dirty"] is None
        assert authority["declared_checkout_paths"] == []
        project = {
            "identity": {"path": "MyRepo", "repo_full_name": "owner/MyRepo"},
            "repository_state": {"checkout_authority": authority},
        }
        validate_checkout_authority_envelope(
            authority,
            identity_path="MyRepo",
            repo_full_name="owner/MyRepo",
            allow_topology_only=True,
        )
        assert not decide(project, workspace_root=workspace).allowed
        assert decide(
            project, workspace_root=workspace, allow_topology_only=True
        ).allowed
        assert not decide(found, workspace_root=workspace).allowed
        assert decide(found, workspace_root=workspace, allow_topology_only=True).allowed
        return result

    def forbidden(*args, **kwargs):
        pytest.fail("Unbounded materialization must not run during proposal discovery")

    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_reconcile.observe_repository_state",
        forbidden,
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_reconcile.load_safe_notion_project_context",
        forbidden,
    )

    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_reconcile.build_portfolio_truth_snapshot",
        discover,
    )
    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow.execute_approved_proposals",
        lambda **kwargs: [],
    )
    if approved_receipt:
        _run(
            monkeypatch,
            tmp_path,
            "--execute-proposals",
            "--workspace-root",
            str(workspace),
        )
    else:
        with pytest.raises(SystemExit) as exc:
            _run(
                monkeypatch,
                tmp_path,
                "--execute-proposals",
                "--workspace-root",
                str(workspace),
            )
        assert exc.value.code == 2
    assert not sentinel.exists()


def test_bounded_discovery_refuses_missing_tracked_context_blob(tmp_path, monkeypatch):
    import subprocess

    from github_repo_auditor.portfolio_truth_sources import (
        bounded_proposal_discovery,
        discover_workspace_projects,
    )

    workspace = tmp_path / "workspace"
    repo = workspace / "MyRepo"
    repo.mkdir(parents=True)

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=repo, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("remote", "add", "origin", "https://github.com/owner/MyRepo.git")
    (repo / "AGENTS.md").write_text("## Canonical paths\n")
    git("add", "AGENTS.md")
    git("commit", "-m", "base")
    blob = git("rev-parse", "HEAD:AGENTS.md")
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    sentinel = tmp_path / "remote-ran"
    helper = tmp_path / "ssh.sh"
    helper.write_text(f"touch '{sentinel}'\nexit 1\n")
    git("config", "core.sshCommand", f"sh '{helper}'")
    git("config", "remote.origin.promisor", "true")
    git("config", "extensions.partialClone", "origin")
    with bounded_proposal_discovery():
        found = discover_workspace_projects(workspace, catalog_data={})
    authority = found[0]["checkout_authority"]
    assert authority["selection"]["state"] == "unknown"
    assert authority["checkouts"][0]["state"] == "unknown"
    assert not sentinel.exists()


@pytest.mark.parametrize("apply", [False, True])
def test_execute_processes_valid_sibling_but_reports_unbound_approval(
    monkeypatch, tmp_path, apply
):
    from dataclasses import replace

    from github_repo_auditor.automation_executor import ExecutionResult
    from github_repo_auditor.portfolio_truth_types import (
        DeclaredFields,
        DerivedFields,
        IdentityFields,
        PortfolioTruthProject,
    )

    queue = _seed(tmp_path, status=STATUS_APPROVED)
    valid = load_proposals(queue)[0]
    unbound = replace(
        valid,
        proposal_id="context-pr:owner/Other",
        repo_full_name="owner/Other",
        display_name="Other",
    )
    save_proposals(queue, [unbound, valid])
    record_approval(queue, valid)
    project = PortfolioTruthProject(
        identity=IdentityFields(
            project_key="myrepo",
            display_name="MyRepo",
            path="MyRepo",
            top_level_dir="MyRepo",
            group_key="g",
            group_label="G",
            section_marker="m",
            section_label="M",
            has_git=True,
            repo_full_name="owner/MyRepo",
        ),
        declared=DeclaredFields(purpose="fixture"),
        derived=DerivedFields(
            context_quality="minimum-viable",
            primary_context_file="AGENTS.md",
            activity_status="active",
            archived=False,
            path_confidence="high",
        ),
        repository_state={},
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_reconcile.build_portfolio_truth_snapshot",
        lambda **kwargs: SimpleNamespace(snapshot=SimpleNamespace(projects=[project])),
    )
    effects = []

    def dispatch(proposal, *args, **kwargs):
        if not kwargs["dry_run"]:
            kwargs["before_mutation"]()
            effects.append(proposal.proposal_id)
        return ExecutionResult(
            proposal.proposal_id, "applied" if apply else "dry-run", "fixture"
        )

    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._dispatch_proposal", dispatch
    )
    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._verify_workspace_checkout_group",
        lambda *args: None,
    )
    digest = hashlib.sha256(queue.read_bytes()).hexdigest()
    flags = [
        "--execute-proposals",
        "--expected-proposals-sha256",
        digest,
        "--workspace-root",
        str(tmp_path),
    ]
    if apply:
        flags.append("--apply")
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, *flags)
    assert exc.value.code == (79 if apply else 2)
    assert effects == []
    statuses = {p.proposal_id: p.status for p in load_proposals(queue)}
    assert statuses[unbound.proposal_id] == STATUS_APPROVED
    assert statuses[valid.proposal_id] == STATUS_APPROVED


@pytest.mark.parametrize(
    "change",
    [
        {"action_type": "unknown"},
        {"display_name": "Other", "repo_full_name": "owner/Other"},
    ],
)
def test_approve_invalid_row_preserves_existing_receipt(monkeypatch, tmp_path, change):
    from dataclasses import replace

    queue = _seed(tmp_path, status=STATUS_APPROVED)
    original = load_proposals(queue)[0]
    record_approval(queue, original)
    receipt = read_approval_receipt(queue, original.proposal_id)
    save_proposals(queue, [replace(original, **change)])
    before = queue.read_bytes()
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, "--approve-proposal", original.proposal_id)
    assert exc.value.code == 2
    assert queue.read_bytes() == before
    assert read_approval_receipt(queue, original.proposal_id) == receipt


@pytest.mark.parametrize("local_git", [False, True])
def test_catalog_seed_local_project_uses_only_selected_catalog(
    monkeypatch, tmp_path, local_git, capsys
):
    from github_repo_auditor.automation_proposals import ACTION_CATALOG_SEED

    monkeypatch.chdir(tmp_path)
    default = tmp_path / "config" / "portfolio-catalog.yaml"
    default.parent.mkdir()
    default.write_text("repos:\n  Local:\n    owner: forbidden-default-owner\n")
    workspace = tmp_path / "workspace"
    project = workspace / "Local"
    project.mkdir(parents=True)
    (project / "README.md").write_text("Local project\n")
    if local_git:
        import subprocess

        subprocess.run(
            ["git", "init", "-b", "main"], cwd=project, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "add", "README.md"], cwd=project, check=True, capture_output=True
        )
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-m",
                "base",
            ],
            cwd=project,
            check=True,
            capture_output=True,
        )
    catalog = tmp_path / "custom.yaml"
    queue = tmp_path / "pending-proposals.json"
    proposal = AutomationProposal(
        proposal_id="catalog-seed:Local",
        action_type=ACTION_CATALOG_SEED,
        display_name="Local",
        repo_full_name="",
        local_project_path=str(project.resolve()),
        description="fixture",
        status=STATUS_APPROVED,
        approved_by="local-operator",
        approved_at=NOW,
        github_repository_id="123",
        local_project_identity=fixture_local_identity(str(project.resolve())),
    )
    save_proposals(queue, [proposal])
    record_approval(queue, proposal, catalog_path=catalog)
    digest = hashlib.sha256(queue.read_bytes()).hexdigest()
    _run(
        monkeypatch,
        tmp_path,
        "--execute-proposals",
        "--catalog",
        str(catalog),
        "--workspace-root",
        str(workspace),
        "--expected-proposals-sha256",
        digest,
    )
    plan = next(
        line.removeprefix("GHRA_PLAN_V1 ")
        for line in capsys.readouterr().err.splitlines()
        if line.startswith("GHRA_PLAN_V1 ")
    )
    _run(
        monkeypatch,
        tmp_path,
        "--execute-proposals",
        "--apply",
        "--catalog",
        str(catalog),
        "--workspace-root",
        str(workspace),
        "--expected-proposals-sha256",
        digest,
        "--expected-plan-sha256",
        plan,
    )
    assert load_proposals(queue)[0].status == "executed"
    assert catalog.exists()
    assert "forbidden-default-owner" not in catalog.read_text()
    assert "forbidden-default-owner" in default.read_text()
    if not local_git:
        assert "review_cadence" not in catalog.read_text()


def test_context_checkout_name_mismatch_refuses_before_remote(monkeypatch, tmp_path):
    import subprocess

    workspace = tmp_path / "workspace"
    repo = workspace / "MyRepo"
    repo.mkdir(parents=True)

    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("remote", "add", "origin", "https://github.com/owner/MyRepo.git")
    (repo / "AGENTS.md").write_text("tracked context\n")
    git("add", "AGENTS.md")
    git("commit", "-m", "base")
    (repo / "CLAUDE.md").write_text("checkout only\n")
    queue = _seed(tmp_path, status=STATUS_APPROVED)
    proposal = load_proposals(queue)[0]
    record_approval(queue, proposal)

    def forbidden(*args, **kwargs):
        pytest.fail("Remote validation must not run for a mismatched context file")

    monkeypatch.setattr(
        "github_repo_auditor.automation_executor._push_destination_matches", forbidden
    )
    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            "--execute-proposals",
            "--apply",
            "--workspace-root",
            str(workspace),
        )
    assert exc.value.code == 2
    from github_repo_auditor.automation_proposals import require_available_approval

    require_available_approval(queue, proposal.proposal_id)
    assert load_proposals(queue)[0].status == STATUS_APPROVED


def test_catalog_seed_rejects_change_after_discovery(monkeypatch, tmp_path):
    from github_repo_auditor.automation_proposals import ACTION_CATALOG_SEED
    from github_repo_auditor.portfolio_truth_reconcile import (
        build_portfolio_truth_snapshot,
    )

    workspace = tmp_path / "workspace"
    project = workspace / "Local"
    project.mkdir(parents=True)
    (project / "README.md").write_text("Local project\n")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(
        "groups:\n  group:\n    path_prefixes: [Local]\n    owner: old-owner\n"
    )
    queue = tmp_path / "pending-proposals.json"
    proposal = AutomationProposal(
        proposal_id="catalog-seed:Local",
        action_type=ACTION_CATALOG_SEED,
        display_name="Local",
        repo_full_name="",
        local_project_path=str(project.resolve()),
        description="fixture",
        status=STATUS_APPROVED,
        approved_by="local-operator",
        approved_at=NOW,
        github_repository_id="123",
        local_project_identity=fixture_local_identity(str(project.resolve())),
    )
    save_proposals(queue, [proposal])
    record_approval(queue, proposal, catalog_path=catalog)

    def change_after_discovery(**kwargs):
        result = build_portfolio_truth_snapshot(**kwargs)
        catalog.write_text(
            "groups:\n  group:\n    path_prefixes: [Local]\n    owner: new-owner\n"
        )
        return result

    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_reconcile.build_portfolio_truth_snapshot",
        change_after_discovery,
    )
    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            "--execute-proposals",
            "--apply",
            "--catalog",
            str(catalog),
            "--workspace-root",
            str(workspace),
        )
    assert exc.value.code == 2
    assert "old-owner" not in catalog.read_text()
    assert "new-owner" in catalog.read_text()
    from github_repo_auditor.automation_proposals import require_available_approval

    require_available_approval(queue, proposal.proposal_id)


def test_direct_catalog_apply_rejects_changed_inherited_owner(tmp_path):
    from github_repo_auditor.automation_proposals import (
        ACTION_CATALOG_SEED,
        require_available_approval,
    )
    from github_repo_auditor.automation_workflow import execute_approved_proposals
    from github_repo_auditor.portfolio_truth_reconcile import (
        build_portfolio_truth_snapshot,
    )

    workspace = tmp_path / "workspace"
    project = workspace / "Local"
    project.mkdir(parents=True)
    (project / "README.md").write_text("Local project\n")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(
        "groups:\n  group:\n    path_prefixes: [Local]\n    owner: old-owner\n"
    )
    snapshot = build_portfolio_truth_snapshot(
        workspace_root=workspace, catalog_path=catalog, include_notion=False
    ).snapshot
    catalog.write_text(
        "groups:\n  group:\n    path_prefixes: [Local]\n    owner: new-owner\n"
    )
    queue = tmp_path / "pending-proposals.json"
    proposal = AutomationProposal(
        proposal_id="catalog-seed:Local",
        action_type=ACTION_CATALOG_SEED,
        display_name="Local",
        repo_full_name="",
        local_project_path=str(project.resolve()),
        description="fixture",
        status=STATUS_APPROVED,
        approved_by="local-operator",
        approved_at=NOW,
        github_repository_id="123",
        local_project_identity=fixture_local_identity(str(project.resolve())),
    )
    save_proposals(queue, [proposal])
    record_approval(queue, proposal, catalog_path=catalog)
    results = execute_approved_proposals(
        proposals_path=queue,
        catalog_path=catalog,
        workspace_root=workspace,
        snapshot=snapshot,
        executed_at=NOW,
        dry_run=False,
    )
    assert results[0].outcome == "failed"
    assert "new-owner" in catalog.read_text() and "old-owner" not in catalog.read_text()
    require_available_approval(queue, proposal.proposal_id)


def test_catalog_seed_refuses_local_git_with_linked_worktree(monkeypatch, tmp_path):
    import subprocess

    from github_repo_auditor.automation_proposals import (
        ACTION_CATALOG_SEED,
        require_available_approval,
    )

    workspace = tmp_path / "workspace"
    project = workspace / "Local"
    project.mkdir(parents=True)

    def git(*args):
        subprocess.run(["git", *args], cwd=project, check=True, capture_output=True)

    git("init", "-b", "main")
    (project / "README.md").write_text("Local project\n")
    git("add", "README.md")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-m",
        "base",
    )
    git("worktree", "add", "-b", "other", str(tmp_path / "linked"))
    catalog = tmp_path / "catalog.yaml"
    queue = tmp_path / "pending-proposals.json"
    proposal = AutomationProposal(
        proposal_id="catalog-seed:Local",
        action_type=ACTION_CATALOG_SEED,
        display_name="Local",
        repo_full_name="",
        local_project_path=str(project.resolve()),
        description="fixture",
        status=STATUS_APPROVED,
        approved_by="local-operator",
        approved_at=NOW,
        github_repository_id="123",
        local_project_identity=fixture_local_identity(str(project.resolve())),
    )
    save_proposals(queue, [proposal])
    record_approval(queue, proposal, catalog_path=catalog)
    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            "--execute-proposals",
            "--apply",
            "--catalog",
            str(catalog),
            "--workspace-root",
            str(workspace),
        )
    assert exc.value.code == 2
    assert not catalog.exists()
    require_available_approval(queue, proposal.proposal_id)


@pytest.mark.parametrize("bound", [False, True])
def test_multi_target_apply_refused_before_discovery(
    monkeypatch, tmp_path, capsys, bound
):
    from github_repo_auditor.automation_proposals import MultipleProposalTargetsRefused
    from github_repo_auditor.automation_workflow import execute_approved_proposals

    queue = _seed(tmp_path, status=STATUS_APPROVED)
    first = load_proposals(queue)[0]
    from dataclasses import replace

    second = replace(
        first,
        proposal_id="context-pr:owner/Other",
        repo_full_name="owner/Other",
        display_name="Other",
    )
    save_proposals(queue, [first, second])
    record_approval(queue, first)
    record_approval(queue, second)
    original = queue.read_bytes()
    digest = hashlib.sha256(original).hexdigest()

    def forbidden(*args, **kwargs):
        pytest.fail("No discovery or dispatch is permitted for multi-target apply")

    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_reconcile.build_portfolio_truth_snapshot",
        forbidden,
    )
    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._dispatch_proposal", forbidden
    )
    flags = ["--execute-proposals", "--apply", "--workspace-root", str(tmp_path)]
    if bound:
        flags += ["--expected-proposals-sha256", digest]
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, *flags)
    assert exc.value.code == 79
    assert "GHRA_MULTI_TARGET_APPLY_REFUSED_V1" in capsys.readouterr().err
    assert queue.read_bytes() == original
    with pytest.raises(MultipleProposalTargetsRefused):
        value = local_project_identity(str(tmp_path.resolve()))
        execute_approved_proposals(
            proposals_path=queue,
            catalog_path=tmp_path / "catalog.yaml",
            workspace_root=tmp_path,
            snapshot=None,
            executed_at=NOW,
            dry_run=False,
            expected_proposals_sha256=digest if bound else None,
            expected_truth_sha256=hashlib.sha256(
                (tmp_path / "portfolio-truth-latest.json").read_bytes()
            ).hexdigest()
            if bound
            else None,
            expected_output_identity=":".join(
                str(value[k]) for k in ("device", "inode", "birth_ns")
            )
            if bound
            else None,
            expected_plan_sha256="0" * 64 if bound else None,
        )
    assert queue.read_bytes() == original
    from github_repo_auditor.automation_proposals import require_available_approval

    for proposal in (first, second):
        require_available_approval(queue, proposal.proposal_id)


def test_name_only_catalog_approval_refuses_remote_replacement(monkeypatch, tmp_path):
    import subprocess

    from github_repo_auditor.automation_proposals import (
        ACTION_CATALOG_SEED,
        require_available_approval,
    )

    workspace = tmp_path / "workspace"
    project = workspace / "Local"
    project.mkdir(parents=True)

    def git(*args):
        subprocess.run(["git", *args], cwd=project, check=True, capture_output=True)

    git("init", "-b", "main")
    (project / "README.md").write_text("Replacement\n")
    git("add", "README.md")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-m",
        "base",
    )
    git("remote", "add", "origin", "https://github.com/owner/Local.git")
    catalog = tmp_path / "catalog.yaml"
    queue = tmp_path / "pending-proposals.json"
    proposal = AutomationProposal(
        proposal_id="catalog-seed:Local",
        action_type=ACTION_CATALOG_SEED,
        display_name="Local",
        repo_full_name="",
        local_project_path=str(project.resolve()),
        description="fixture",
        status=STATUS_APPROVED,
        approved_by="local-operator",
        approved_at=NOW,
        github_repository_id="123",
        local_project_identity=fixture_local_identity(str(project.resolve())),
    )
    save_proposals(queue, [proposal])
    record_approval(queue, proposal, catalog_path=catalog)
    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            "--execute-proposals",
            "--apply",
            "--catalog",
            str(catalog),
            "--workspace-root",
            str(workspace),
        )
    assert exc.value.code == 2
    assert not catalog.exists()
    require_available_approval(queue, proposal.proposal_id)


@pytest.mark.parametrize("remote_lookup_failed", [False, True])
def test_name_only_catalog_approval_binds_workspace_and_remote_observation(
    monkeypatch, tmp_path, remote_lookup_failed
):
    import subprocess

    from github_repo_auditor.automation_proposals import (
        ACTION_CATALOG_SEED,
        require_available_approval,
    )

    original = tmp_path / "original" / "Local"
    replacement = tmp_path / "replacement" / "Local"
    for project in (original, replacement):
        project.mkdir(parents=True)
        (project / "README.md").write_text("Local project\n")
    if remote_lookup_failed:
        subprocess.run(
            ["git", "init", "-b", "main"], cwd=original, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "add", "README.md"], cwd=original, check=True, capture_output=True
        )
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-m",
                "base",
            ],
            cwd=original,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "remote", "add", "origin", "https://github.com/owner/Local.git"],
            cwd=original,
            check=True,
            capture_output=True,
        )
        monkeypatch.setattr(
            "github_repo_auditor.portfolio_truth_sources._git_remote_observation",
            lambda path: ([], False, False),
        )
    catalog = tmp_path / "catalog.yaml"
    queue = tmp_path / "pending-proposals.json"
    proposal = AutomationProposal(
        proposal_id="catalog-seed:Local",
        action_type=ACTION_CATALOG_SEED,
        display_name="Local",
        repo_full_name="",
        local_project_path=str(original.resolve()),
        description="fixture",
        status=STATUS_APPROVED,
        approved_by="local-operator",
        approved_at=NOW,
        github_repository_id="123",
        local_project_identity=fixture_local_identity(str(original.resolve())),
    )
    save_proposals(queue, [proposal])
    record_approval(queue, proposal, catalog_path=catalog)
    workspace = original.parent if remote_lookup_failed else replacement.parent
    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            "--execute-proposals",
            "--apply",
            "--catalog",
            str(catalog),
            "--workspace-root",
            str(workspace),
        )
    assert exc.value.code == 2
    assert not catalog.exists()
    require_available_approval(queue, proposal.proposal_id)


@pytest.mark.parametrize("next_action", ["--approve-proposal", "--reject-proposal"])
def test_interrupted_receipt_write_can_be_retried(monkeypatch, tmp_path, next_action):
    import json

    queue = _seed(tmp_path)
    proposal_id = load_proposals(queue)[0].proposal_id

    def interrupted(payload, stream):
        stream.write("{")
        raise OSError("simulated interrupted write")

    with monkeypatch.context() as patch:
        patch.setattr(json, "dump", interrupted)
        with pytest.raises(SystemExit) as exc:
            _run(monkeypatch, tmp_path, "--approve-proposal", proposal_id)
        assert exc.value.code == 2
    assert read_approval_receipt(queue, proposal_id) is None
    assert load_proposals(queue)[0].status == STATUS_PENDING
    _run(monkeypatch, tmp_path, next_action, proposal_id)
    assert load_proposals(queue)[0].status == (
        STATUS_APPROVED if next_action == "--approve-proposal" else STATUS_REJECTED
    )


@pytest.mark.parametrize("direct", [False, True])
def test_catalog_seed_rechecks_remote_before_reservation(monkeypatch, tmp_path, direct):
    import subprocess

    from github_repo_auditor.automation_proposals import (
        ACTION_CATALOG_SEED,
        require_available_approval,
    )
    from github_repo_auditor.portfolio_truth_reconcile import (
        build_portfolio_truth_snapshot,
    )
    from github_repo_auditor.portfolio_truth_sources import bounded_proposal_discovery
    from github_repo_auditor.automation_workflow import execute_approved_proposals

    workspace = tmp_path / "workspace"
    project = workspace / "Local"
    project.mkdir(parents=True)

    def git(*args):
        subprocess.run(["git", *args], cwd=project, check=True, capture_output=True)

    git("init", "-b", "main")
    (project / "README.md").write_text("Local project\n")
    git("add", "README.md")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-m",
        "base",
    )
    catalog = tmp_path / "catalog.yaml"
    queue = tmp_path / "pending-proposals.json"
    proposal = AutomationProposal(
        proposal_id="catalog-seed:Local",
        action_type=ACTION_CATALOG_SEED,
        display_name="Local",
        repo_full_name="",
        local_project_path=str(project.resolve()),
        description="fixture",
        status=STATUS_APPROVED,
        approved_by="local-operator",
        approved_at=NOW,
        github_repository_id="123",
        local_project_identity=fixture_local_identity(str(project.resolve())),
    )
    save_proposals(queue, [proposal])
    record_approval(queue, proposal, catalog_path=catalog)

    if direct:
        with bounded_proposal_discovery():
            snapshot = build_portfolio_truth_snapshot(
                workspace_root=workspace, catalog_path=catalog, include_notion=False
            ).snapshot
        git("remote", "add", "origin", "https://github.com/owner/Local.git")
        results = execute_approved_proposals(
            proposals_path=queue,
            catalog_path=catalog,
            workspace_root=workspace,
            snapshot=snapshot,
            executed_at=NOW,
            dry_run=False,
        )
        assert results[0].outcome == "failed"
        assert not catalog.exists()
        assert load_proposals(queue)[0].status == STATUS_APPROVED
        require_available_approval(queue, proposal.proposal_id)
        return

    def add_remote(**kwargs):
        result = build_portfolio_truth_snapshot(**kwargs)
        git("remote", "add", "origin", "https://github.com/owner/Local.git")
        return result

    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_reconcile.build_portfolio_truth_snapshot",
        add_remote,
    )
    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            "--execute-proposals",
            "--apply",
            "--catalog",
            str(catalog),
            "--workspace-root",
            str(workspace),
        )
    assert exc.value.code == 2
    assert not catalog.exists()
    assert load_proposals(queue)[0].status == STATUS_APPROVED
    require_available_approval(queue, proposal.proposal_id)


@pytest.mark.parametrize(
    "local_only,changed_remote", [(False, False), (True, False), (False, True)]
)
def test_catalog_seed_accepts_normal_observed_checkout_snapshot(
    tmp_path, local_only, changed_remote
):
    import subprocess

    from github_repo_auditor.automation_proposals import ACTION_CATALOG_SEED
    from github_repo_auditor.automation_workflow import execute_approved_proposals
    from github_repo_auditor.portfolio_truth_reconcile import (
        build_portfolio_truth_snapshot,
    )

    workspace = tmp_path / "workspace"
    repo = workspace / "Local"
    repo.mkdir(parents=True)

    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    git("init", "-b", "main")
    if not local_only:
        git("remote", "add", "origin", "https://github.com/owner/Local.git")
    (repo / "README.md").write_text("Local project\n")
    git("add", "README.md")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-m",
        "base",
    )
    catalog = tmp_path / "catalog.yaml"
    queue = tmp_path / "pending-proposals.json"
    snapshot = build_portfolio_truth_snapshot(
        workspace_root=workspace, catalog_path=catalog, include_notion=False
    ).snapshot
    proposal = AutomationProposal(
        proposal_id="catalog-seed:Local" if local_only else "catalog-seed:owner/Local",
        action_type=ACTION_CATALOG_SEED,
        display_name="Local",
        repo_full_name="" if local_only else "owner/Local",
        local_project_path=str(repo.resolve()) if local_only else "",
        description="fixture",
        status=STATUS_APPROVED,
        approved_by="local-operator",
        approved_at=NOW,
        github_repository_id="123",
        local_project_identity=fixture_local_identity(
            str(repo.resolve()) if local_only else ""
        ),
    )
    save_proposals(queue, [proposal])
    record_approval(queue, proposal, catalog_path=catalog)
    if changed_remote:
        git("remote", "set-url", "origin", "https://github.com/extra/owner/Local.git")
    options = dict(
        proposals_path=queue,
        catalog_path=catalog,
        workspace_root=workspace,
        snapshot=snapshot,
        executed_at=NOW,
    )
    if changed_remote:
        from github_repo_auditor.automation_proposals import require_available_approval

        assert (
            execute_approved_proposals(**options, dry_run=False)[0].outcome == "failed"
        )
        assert not catalog.exists()
        require_available_approval(queue, proposal.proposal_id)
        return
    assert execute_approved_proposals(**options, dry_run=True)[0].outcome == "dry-run"
    assert execute_approved_proposals(**options, dry_run=False)[0].outcome == "applied"
    assert catalog.exists()


def test_catalog_seed_refuses_retargeted_workspace_alias(monkeypatch, tmp_path):
    from github_repo_auditor import automation_workflow
    from github_repo_auditor.automation_proposals import (
        ACTION_CATALOG_SEED,
        require_available_approval,
    )
    from github_repo_auditor.portfolio_truth_sources import bounded_proposal_discovery
    from github_repo_auditor.portfolio_truth_reconcile import (
        build_portfolio_truth_snapshot,
    )

    first, second = tmp_path / "first", tmp_path / "second"
    for root in (first, second):
        (root / "Local").mkdir(parents=True)
        (root / "Local" / "README.md").write_text("Local project\n")
    alias = tmp_path / "workspace"
    alias.symlink_to(first, target_is_directory=True)
    catalog, queue = tmp_path / "catalog.yaml", tmp_path / "pending-proposals.json"
    with bounded_proposal_discovery():
        snapshot = build_portfolio_truth_snapshot(
            workspace_root=alias, catalog_path=catalog, include_notion=False
        ).snapshot
    proposal = AutomationProposal(
        proposal_id="catalog-seed:Local",
        action_type=ACTION_CATALOG_SEED,
        display_name="Local",
        repo_full_name="",
        local_project_path=str(first / "Local"),
        description="fixture",
        status=STATUS_APPROVED,
        approved_by="local-operator",
        approved_at=NOW,
        github_repository_id="123",
        local_project_identity=fixture_local_identity(str(first / "Local")),
    )
    save_proposals(queue, [proposal])
    record_approval(queue, proposal, catalog_path=catalog)
    resolve = automation_workflow._resolve_project
    by_slug, by_name = automation_workflow._index_projects(snapshot)
    assert resolve(proposal, by_slug, by_name, alias) is not None

    def retarget(*args):
        result = resolve(*args)
        alias.unlink()
        alias.symlink_to(second, target_is_directory=True)
        return result

    monkeypatch.setattr(automation_workflow, "_resolve_project", retarget)
    results = automation_workflow.execute_approved_proposals(
        proposals_path=queue,
        catalog_path=catalog,
        workspace_root=alias,
        snapshot=snapshot,
        executed_at=NOW,
        dry_run=False,
    )
    assert results[0].outcome == "failed"
    assert not catalog.exists()
    assert load_proposals(queue)[0].status == STATUS_APPROVED
    require_available_approval(queue, proposal.proposal_id)


@pytest.mark.parametrize("same_origin", [True, False])
@pytest.mark.parametrize("masked", [True, False])
@pytest.mark.parametrize("hidden_url", [True, False])
def test_new_independent_clone_blocks_both_actions_before_reservation(
    monkeypatch, tmp_path, same_origin, masked, hidden_url
):
    import subprocess
    from github_repo_auditor import automation_workflow
    from github_repo_auditor.automation_proposals import (
        ACTION_CATALOG_SEED,
        require_available_approval,
    )
    from github_repo_auditor.portfolio_truth_sources import bounded_proposal_discovery
    from github_repo_auditor.portfolio_truth_reconcile import (
        build_portfolio_truth_snapshot,
    )

    workspace = tmp_path / "workspace"
    repo = workspace / "Local"
    repo.mkdir(parents=True)

    def git(*args):
        subprocess.run(["git", *args], cwd=workspace, check=True, capture_output=True)

    git("-C", str(repo), "init", "-b", "main")
    git("-C", str(repo), "config", "user.name", "Fixture")
    git("-C", str(repo), "config", "user.email", "fixture@example.invalid")
    git(
        "-C", str(repo), "remote", "add", "origin", "https://github.com/owner/Local.git"
    )
    (repo / "AGENTS.md").write_text("context\n")
    git("-C", str(repo), "add", "AGENTS.md")
    git("-C", str(repo), "commit", "-m", "base")
    catalog = tmp_path / "catalog.yaml"
    with bounded_proposal_discovery():
        snapshot = build_portfolio_truth_snapshot(
            workspace_root=workspace, catalog_path=catalog, include_notion=False
        ).snapshot
    (workspace / "Group").mkdir()
    git("clone", "--no-hardlinks", str(repo), "Group/Local")
    git(
        "-C",
        "Group/Local",
        "remote",
        "set-url",
        "origin",
        f"https://github.com/{'owner' if same_origin or masked else 'other'}/Local.git",
    )
    if masked:
        git(
            "-C",
            "Group/Local",
            "remote",
            "add",
            "canonical",
            "https://github.com/other/Canonical.git",
        )
    if hidden_url:
        git(
            "-C",
            "Group/Local",
            "remote",
            "set-url",
            "origin",
            "https://github.com/other/Unrelated.git",
        )
        git(
            "-C",
            "Group/Local",
            "config",
            "--add",
            "remote.origin.url",
            "https://github.com/owner/Local.git",
        )
        git(
            "-C",
            "Group/Local",
            "config",
            "remote.origin.pushurl",
            "https://github.com/other/Unrelated.git",
        )
    proposals = [
        AutomationProposal(
            proposal_id=f"{action}:owner/Local",
            action_type=action,
            display_name="Local",
            repo_full_name="owner/Local",
            description="fixture",
            status=STATUS_APPROVED,
            approved_by="local-operator",
            approved_at=NOW,
            github_repository_id="123",
        )
        for action in (
            (ACTION_CONTEXT_PR, ACTION_CATALOG_SEED)
            if same_origin or masked or hidden_url
            else (ACTION_CATALOG_SEED,)
        )
    ]
    attempts, effects = [], []

    def dispatch(proposal, project, **kwargs):
        attempts.append(proposal.proposal_id)
        kwargs["before_mutation"]()
        effects.append(proposal.proposal_id)
        pytest.fail("changed checkout group must not dispatch")

    monkeypatch.setattr(automation_workflow, "_dispatch_proposal", dispatch)
    for index, proposal in enumerate(proposals):
        single_queue = tmp_path / f"queue-{index}.json"
        save_proposals(single_queue, [proposal])
        record_approval(single_queue, proposal, catalog_path=catalog)
        results = automation_workflow.execute_approved_proposals(
            proposals_path=single_queue,
            catalog_path=catalog,
            workspace_root=workspace,
            snapshot=snapshot,
            executed_at=NOW,
            dry_run=False,
        )
        assert [r.outcome for r in results] == ["failed"]
        require_available_approval(single_queue, proposal.proposal_id)
    assert not effects and not catalog.exists()


@pytest.mark.parametrize("explicit_catalog", [False, True])
def test_propose_refreshes_moved_local_project_after_withdrawal(
    monkeypatch, tmp_path, explicit_catalog
):
    from github_repo_auditor.portfolio_automation import AutomationCandidate
    from github_repo_auditor.automation_proposals import ACTION_CATALOG_SEED

    old = tmp_path / "old" / "Local"
    new = tmp_path / "new" / "Local"
    old.mkdir(parents=True)
    new.mkdir(parents=True)
    queue = tmp_path / "pending-proposals.json"
    monkeypatch.chdir(tmp_path)
    catalog = tmp_path / (
        "catalog.yaml" if explicit_catalog else "config/portfolio-catalog.yaml"
    )
    catalog_flags = ["--catalog", str(catalog)] if explicit_catalog else []
    proposal = AutomationProposal(
        proposal_id="catalog-seed:Local",
        action_type=ACTION_CATALOG_SEED,
        display_name="Local",
        repo_full_name="",
        local_project_path=str(old.resolve()),
        description="fixture",
        status=STATUS_APPROVED,
        approved_by="local-operator",
        approved_at=NOW,
        github_repository_id="123",
        local_project_identity=fixture_local_identity(str(old.resolve())),
    )
    save_proposals(queue, [proposal])
    record_approval(queue, proposal, catalog_path=catalog)
    monkeypatch.setattr(
        "github_repo_auditor.weekly_command_center.load_latest_portfolio_truth",
        lambda path: (path, {"projects": []}),
    )
    monkeypatch.setattr(
        "github_repo_auditor.app.automation_proposals.refresh_latest_report_state",
        lambda *a: (None, None, SimpleNamespace(operator_summary={})),
    )
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_automation.select_automation_candidates",
        lambda *a, **k: [
            AutomationCandidate(
                "Local", "", "active", "high", "full", str(new.resolve())
            )
        ],
    )
    _run(monkeypatch, tmp_path, "--propose-automation")
    assert load_proposals(queue)[0].local_project_path == str(old.resolve())
    old.rename(tmp_path / "archived")
    old.symlink_to(new, target_is_directory=True)
    _run(
        monkeypatch, tmp_path, "--reject-proposal", proposal.proposal_id, *catalog_flags
    )
    _run(monkeypatch, tmp_path, "--propose-automation")
    refreshed = next(
        p for p in load_proposals(queue) if p.proposal_id == proposal.proposal_id
    )
    assert refreshed.status == STATUS_PENDING
    assert refreshed.local_project_path == str(new.resolve())
    _run(
        monkeypatch,
        tmp_path,
        "--approve-proposal",
        proposal.proposal_id,
        *catalog_flags,
    )
    require_recorded_approval(queue, load_proposals(queue)[0], catalog_path=catalog)


@pytest.mark.parametrize(
    "catalog_text",
    [
        "repos:\n  Local:\n    aliases: [Other]\n",
        "repos:\n  Other:\n    aliases: [Local]\n",
        "repos:\n  Local: &entry {}\n  Other: *entry\n",
    ],
)
def test_catalog_aliases_require_manual_handling_before_reservation(
    tmp_path, catalog_text
):
    from types import SimpleNamespace
    from github_repo_auditor.automation_proposals import ProposalApprovalError
    from github_repo_auditor.automation_workflow import _require_simple_catalog_target

    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(catalog_text)
    project = SimpleNamespace(
        identity=SimpleNamespace(path="Local", repo_full_name="", display_name="Local")
    )
    with pytest.raises(ProposalApprovalError, match="manual"):
        _require_simple_catalog_target(catalog, project, "Local")
    assert catalog.read_text() == catalog_text


@pytest.mark.parametrize(
    "catalog_text",
    [
        "repos:\n  Local:\n    aliases: [Other]\n",
        "repos:\n  Other:\n    aliases: [Local]\n",
        "repos:\n  Local: &entry {}\n  Other: *entry\n",
    ],
)
def test_alias_preview_reports_manual_handling_without_mutation(
    monkeypatch, tmp_path, capsys, catalog_text
):
    from github_repo_auditor.automation_proposals import (
        ACTION_CATALOG_SEED,
        require_available_approval,
    )

    workspace = tmp_path / "workspace"
    project = workspace / "Local"
    project.mkdir(parents=True)
    (project / "README.md").write_text("Local project\n")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(catalog_text)
    queue = tmp_path / "pending-proposals.json"
    proposal = AutomationProposal(
        proposal_id="catalog-seed:Local",
        action_type=ACTION_CATALOG_SEED,
        display_name="Local",
        repo_full_name="",
        local_project_path=str(project.resolve()),
        description="fixture",
        status=STATUS_APPROVED,
        approved_by="local-operator",
        approved_at=NOW,
        github_repository_id="123",
        local_project_identity=fixture_local_identity(str(project.resolve())),
    )
    save_proposals(queue, [proposal])
    record_approval(queue, proposal, catalog_path=catalog)
    original = queue.read_bytes()
    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            "--execute-proposals",
            "--catalog",
            str(catalog),
            "--workspace-root",
            str(workspace),
            "--expected-proposals-sha256",
            hashlib.sha256(original).hexdigest(),
        )
    assert exc.value.code == 2
    output = capsys.readouterr().err
    assert "GHRA_PREVIEW_V1 " in output
    assert "Manual handling required" in output
    assert catalog.read_text() == catalog_text
    assert queue.read_bytes() == original
    require_available_approval(queue, proposal.proposal_id)


@pytest.mark.parametrize("add", [False, True])
def test_legacy_apply_binds_preflight_queue_before_discovery(
    monkeypatch, tmp_path, add
):
    from dataclasses import replace
    from types import SimpleNamespace

    queue = _seed(tmp_path, status=STATUS_APPROVED)
    first = load_proposals(queue)[0]
    second = replace(
        first,
        proposal_id="context-pr:owner/Other",
        repo_full_name="owner/Other",
        display_name="Other",
    )
    record_approval(queue, first)
    record_approval(queue, second)

    def change_queue(**kwargs):
        save_proposals(queue, [first, second] if add else [second])
        return SimpleNamespace(snapshot=None, catalog_data={})

    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_reconcile.build_portfolio_truth_snapshot",
        change_queue,
    )
    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow._dispatch_proposal",
        lambda *a, **kw: pytest.fail("No effects after queue change"),
    )
    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            "--execute-proposals",
            "--apply",
            "--workspace-root",
            str(tmp_path),
        )
    assert exc.value.code == 78
    from github_repo_auditor.automation_proposals import require_available_approval

    for proposal in (first, second):
        require_available_approval(queue, proposal.proposal_id)


def test_legacy_apply_pins_queue_alias_once(monkeypatch, tmp_path):
    from dataclasses import replace
    from github_repo_auditor.automation_executor import ExecutionResult
    from github_repo_auditor.automation_proposals import STATUS_EXECUTED

    alias = _seed(tmp_path, status=STATUS_APPROVED)
    proposal = load_proposals(alias)[0]
    target = tmp_path / "real-queue.json"
    alias.rename(target)
    alias.symlink_to(target)
    record_approval(target, proposal)
    original = target.read_bytes()
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_reconcile.build_portfolio_truth_snapshot",
        lambda **kw: SimpleNamespace(snapshot=None, catalog_data={}),
    )

    def execute(**kw):
        assert kw["proposals_path"] == target
        assert (
            kw["standalone_queue_snapshot_sha256"]
            == hashlib.sha256(original).hexdigest()
        )
        save_proposals(target, [replace(proposal, status=STATUS_EXECUTED)])
        return [ExecutionResult(proposal.proposal_id, "applied", "fixture")]

    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow.execute_approved_proposals", execute
    )
    _run(
        monkeypatch,
        tmp_path,
        "--execute-proposals",
        "--apply",
        "--workspace-root",
        str(tmp_path),
    )
    assert alias.is_symlink() and alias.resolve() == target
    assert (
        target.read_bytes() != original
        and load_proposals(target)[0].status == STATUS_EXECUTED
    )


def test_reapproval_cannot_change_known_repository_id(monkeypatch, tmp_path):
    queue = _seed(tmp_path, status=STATUS_PENDING)
    original = queue.read_bytes()
    monkeypatch.setattr(
        "github_repo_auditor.github_identity.github_repository_id", lambda *args: "456"
    )
    with pytest.raises(SystemExit) as error:
        _run(monkeypatch, tmp_path, "--approve-proposal", "context-pr:owner/MyRepo")
    assert error.value.code == 2 and queue.read_bytes() == original


def test_missing_catalog_project_does_not_abort_sibling_preview(
    monkeypatch, tmp_path, capsys
):
    from dataclasses import replace
    from github_repo_auditor.automation_proposals import ACTION_CATALOG_SEED

    workspace = tmp_path / "workspace"
    project = workspace / "Local"
    project.mkdir(parents=True)
    (project / "README.md").write_text("Local project\n")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("repos: {}\n")
    queue = tmp_path / "pending-proposals.json"
    valid = AutomationProposal(
        proposal_id="catalog-seed:Local",
        action_type=ACTION_CATALOG_SEED,
        display_name="Local",
        repo_full_name="",
        local_project_path=str(project.resolve()),
        description="fixture",
        status=STATUS_APPROVED,
        approved_by="local-operator",
        approved_at=NOW,
        github_repository_id="123",
        local_project_identity=fixture_local_identity(str(project.resolve())),
    )
    missing = replace(
        valid,
        proposal_id="catalog-seed:Missing",
        display_name="Missing",
        local_project_path=str((workspace / "Missing").resolve()),
        local_project_identity=None,
    )
    (workspace / "Missing").mkdir()
    missing = replace(
        missing,
        local_project_identity=fixture_local_identity(missing.local_project_path),
    )
    save_proposals(queue, [missing, valid])
    for proposal in (missing, valid):
        record_approval(queue, proposal, catalog_path=catalog)
    (workspace / "Missing").rmdir()
    original = queue.read_bytes()
    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            "--execute-proposals",
            "--catalog",
            str(catalog),
            "--workspace-root",
            str(workspace),
            "--expected-proposals-sha256",
            hashlib.sha256(original).hexdigest(),
        )
    assert exc.value.code == 2
    output = capsys.readouterr().err
    assert '"proposal_id": "catalog-seed:Missing", "outcome": "skipped"' in output
    assert '"proposal_id": "catalog-seed:Local", "outcome": "dry-run"' in output
    assert queue.read_bytes() == original


def test_withdraw_unused_approval_then_freshly_approve_and_apply_next(
    monkeypatch, tmp_path
):
    from github_repo_auditor.automation_proposals import (
        ACTION_CATALOG_SEED,
        STATUS_PENDING,
        require_recorded_approval,
    )

    workspace = tmp_path / "workspace"
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("repos: {}\n")
    queue = tmp_path / "pending-proposals.json"
    proposals = []
    for name in ("Alpha", "Beta"):
        project = workspace / name
        project.mkdir(parents=True)
        (project / "README.md").write_text("Local project\n")
        proposals.append(
            AutomationProposal(
                proposal_id=f"catalog-seed:{name}",
                action_type=ACTION_CATALOG_SEED,
                display_name=name,
                repo_full_name="",
                local_project_path=str(project.resolve()),
                description="fixture",
                status=STATUS_APPROVED,
                approved_by="local-operator",
                approved_at=NOW,
                github_repository_id="123",
                local_project_identity=fixture_local_identity(str(project.resolve())),
            )
        )
    save_proposals(queue, proposals)
    for proposal in proposals:
        record_approval(queue, proposal, catalog_path=catalog)
    options = ["--catalog", str(catalog), "--workspace-root", str(workspace)]
    _run(monkeypatch, tmp_path, "--reject-proposal", proposals[1].proposal_id, *options)
    assert load_proposals(queue)[1].status == STATUS_PENDING
    with pytest.raises(ProposalApprovalError):
        require_recorded_approval(queue, proposals[1], catalog_path=catalog)
    _run(monkeypatch, tmp_path, "--execute-proposals", "--apply", *options)
    _run(
        monkeypatch, tmp_path, "--approve-proposal", proposals[1].proposal_id, *options
    )
    _run(monkeypatch, tmp_path, "--execute-proposals", "--apply", *options)
    assert [p.status for p in load_proposals(queue)] == ["executed", "executed"]
    assert "Alpha" in catalog.read_text() and "Beta" in catalog.read_text()


def test_digest_preview_redacts_untrusted_fields(monkeypatch, tmp_path, capsys):
    import json
    from types import SimpleNamespace
    from github_repo_auditor.automation_executor import ExecutionResult

    queue = _seed(tmp_path, status=STATUS_APPROVED)
    proposal = load_proposals(queue)[0]
    record_approval(queue, proposal)
    token = "ghp_" + "A" * 36
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_reconcile.build_portfolio_truth_snapshot",
        lambda **kwargs: SimpleNamespace(snapshot=None, catalog_data={}),
    )
    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow.execute_approved_proposals",
        lambda **kwargs: [
            ExecutionResult(
                "id:" + token, "dry-run", "token=" + token, plan_sha256="a" * 64
            )
        ],
    )
    _run(
        monkeypatch,
        tmp_path,
        "--execute-proposals",
        "--workspace-root",
        str(tmp_path),
        "--expected-proposals-sha256",
        hashlib.sha256(queue.read_bytes()).hexdigest(),
    )
    output = capsys.readouterr().err
    assert token not in output
    line = next(
        line for line in output.splitlines() if line.startswith("GHRA_PREVIEW_V1 ")
    )
    result = json.loads(line.removeprefix("GHRA_PREVIEW_V1 "))
    assert "<redacted>" in result["proposal_id"] and "<redacted>" in result["detail"]


def test_unbound_preview_failure_exits_nonzero(monkeypatch, tmp_path):
    from github_repo_auditor.automation_executor import ExecutionResult

    queue = _seed(tmp_path, status=STATUS_APPROVED)
    proposal = load_proposals(queue)[0]
    record_approval(queue, proposal)
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_reconcile.build_portfolio_truth_snapshot",
        lambda **kwargs: SimpleNamespace(snapshot=None, catalog_data={}),
    )
    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow.execute_approved_proposals",
        lambda **kwargs: [
            ExecutionResult(proposal.proposal_id, "failed", "origin changed")
        ],
    )
    with pytest.raises(SystemExit) as error:
        _run(
            monkeypatch,
            tmp_path,
            "--execute-proposals",
            "--workspace-root",
            str(tmp_path),
        )
    assert error.value.code == 2


@pytest.mark.parametrize(
    "action",
    [
        ["--approve-proposal", "context-pr:owner/MyRepo"],
        ["--reject-proposal", "context-pr:owner/MyRepo"],
        ["--execute-proposals"],
        ["--execute-proposals", "--apply"],
    ],
)
def test_bound_actions_refuse_queue_alias_without_effects(
    monkeypatch, tmp_path, capsys, action
):
    queue = _seed(tmp_path)
    original = queue.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    real = tmp_path / "real-queue"
    queue.rename(real)
    queue.symlink_to(real)
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, *action, "--expected-proposals-sha256", digest)
    assert exc.value.code == 78
    assert "GHRA_PROPOSAL_DIGEST_REJECTED_V1" in capsys.readouterr().err.splitlines()
    assert queue.is_symlink() and real.read_bytes() == original
    assert not list((tmp_path / "private-state").rglob("*.json"))
    assert not list(tmp_path.glob(".*.lock"))


@pytest.mark.parametrize("bound", [False, True])
def test_preview_reports_unavailable_without_discovery(
    monkeypatch, tmp_path, capsys, bound
):
    import json

    queue = _seed(tmp_path, status=STATUS_APPROVED)
    before = queue.read_bytes()

    def no_discovery(*args, **kwargs):
        pytest.fail("Unavailable approval must not discover or dispatch")

    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_reconcile.build_portfolio_truth_snapshot",
        no_discovery,
    )
    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            "--execute-proposals",
            *(
                ("--expected-proposals-sha256", hashlib.sha256(before).hexdigest())
                if bound
                else ()
            ),
        )
    assert exc.value.code == 2
    lines = capsys.readouterr().err.splitlines()
    records = [
        json.loads(line.removeprefix("GHRA_PREVIEW_V1 "))
        for line in lines
        if line.startswith("GHRA_PREVIEW_V1 ")
    ]
    assert records == [
        {
            "proposal_id": "context-pr:owner/MyRepo",
            "outcome": "failed",
            "detail": "approval-unavailable",
        }
    ]
    assert queue.read_bytes() == before


@pytest.mark.parametrize("action", ["approve", "reject", "execute"])
@pytest.mark.parametrize(
    "corruption",
    ["duplicate", "nested_duplicate", "numeric_id", "null_id", "oversize", "deep"],
)
def test_bound_queue_rejects_ambiguous_json_without_effects(
    monkeypatch, tmp_path, action, corruption
):
    import json

    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-fixture")
    queue = _seed(tmp_path, status=STATUS_APPROVED)
    proposal = load_proposals(queue)[0]
    record_approval(queue, proposal)
    original = json.loads(queue.read_bytes())
    entry = original["proposals"][0]
    if corruption == "duplicate":
        payload = json.dumps(original).replace(
            '"github_repository_id": "123"',
            '"github_repository_id": "456", "github_repository_id": "123"',
        )
    elif corruption == "nested_duplicate":
        payload = json.dumps(original)[:-1] + ', "extra": {"a": 1, "a": 2}}'
    elif corruption in {"numeric_id", "null_id"}:
        entry["github_repository_id"] = 123 if corruption == "numeric_id" else None
        payload = json.dumps(original)
    elif corruption == "oversize":
        payload = json.dumps(original) + " " * (16 * 1024 * 1024)
    else:
        payload = "[" * 2000 + "]" * 2000
    queue.write_text(payload)
    before = queue.read_bytes()
    state = tmp_path / "private-state" / "github-repo-auditor" / "approvals"
    receipts = {p: p.read_bytes() for p in state.rglob("*") if p.is_file()}

    def forbidden(*args, **kwargs):
        pytest.fail("Malformed queues must be rejected before remote lookup")

    monkeypatch.setattr(
        "github_repo_auditor.github_identity.github_repository_id", forbidden
    )
    flags = {
        "approve": ("--approve-proposal", proposal.proposal_id),
        "reject": ("--reject-proposal", proposal.proposal_id),
        "execute": ("--execute-proposals", "--apply"),
    }[action]
    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            *flags,
            "--expected-proposals-sha256",
            hashlib.sha256(before).hexdigest(),
        )
    assert exc.value.code == 78
    assert queue.read_bytes() == before
    assert {p: p.read_bytes() for p in state.rglob("*") if p.is_file()} == receipts


@pytest.mark.parametrize(
    "sibling",
    [
        "unknown",
        "no_remote",
        "unrelated",
        "same",
        "masked_target",
        "masked_unrelated",
        "unknown_mixed",
        "target_conflict",
    ],
)
def test_bounded_checkout_group_preserves_sibling_observations(
    monkeypatch, tmp_path, sibling
):
    import subprocess
    from github_repo_auditor import portfolio_truth_sources as sources
    from github_repo_auditor.automation_workflow import _verify_workspace_checkout_group
    from github_repo_auditor.portfolio_truth_reconcile import (
        build_portfolio_truth_snapshot,
    )

    workspace = tmp_path / "workspace"
    primary = workspace / "Local"
    other = workspace / "Sibling"
    primary.mkdir(parents=True)

    def git(path, *args):
        subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)

    git(primary, "init", "-b", "main")
    git(primary, "config", "user.name", "Fixture")
    git(primary, "config", "user.email", "fixture@example.invalid")
    git(primary, "remote", "add", "origin", "https://github.com/owner/Local.git")
    (primary / "AGENTS.md").write_text("context\n")
    git(primary, "add", "AGENTS.md")
    git(primary, "commit", "-m", "base")
    with sources.bounded_proposal_discovery():
        snapshot = build_portfolio_truth_snapshot(
            workspace_root=workspace,
            catalog_path=tmp_path / "catalog.yaml",
            include_notion=False,
        ).snapshot
    project = next(
        p for p in snapshot.projects if p.identity.repo_full_name == "owner/Local"
    )
    subprocess.run(
        ["git", "clone", "--no-hardlinks", str(primary), str(other)],
        check=True,
        capture_output=True,
    )
    if sibling == "no_remote":
        git(other, "remote", "remove", "origin")
    elif sibling == "unrelated":
        git(
            other, "remote", "set-url", "origin", "https://github.com/other/Sibling.git"
        )
    elif sibling in {"masked_target", "masked_unrelated"}:
        git(
            other,
            "remote",
            "set-url",
            "origin",
            "https://github.com/owner/Local.git"
            if sibling == "masked_target"
            else "https://github.com/other/Sibling.git",
        )
        git(
            other,
            "remote",
            "add",
            "canonical",
            "https://github.com/other/Canonical.git",
        )
    elif sibling == "unknown_mixed":
        git(
            other, "remote", "set-url", "origin", "https://github.com/other/Sibling.git"
        )
        git(other, "remote", "add", "extra", "https://other.example/owner/Local.git")
    elif sibling == "target_conflict":
        git(
            other, "remote", "set-url", "origin", "https://github.com/other/Sibling.git"
        )
        git(
            primary,
            "remote",
            "add",
            "upstream",
            "https://github.com/other/Upstream.git",
        )
    else:
        git(other, "remote", "set-url", "origin", "https://github.com/owner/Local.git")
    original = sources._git_remote_observation

    def observe(path):
        if sibling == "unknown" and path == other:
            return [], False, False
        return original(path)

    monkeypatch.setattr(sources, "_git_remote_observation", observe)
    observations = []
    with sources.bounded_proposal_discovery():
        sources.discover_workspace_projects(
            workspace, catalog_data={}, checkout_observations=observations
        )
    assert {o["path"] for o in observations} == {"Local", "Sibling"}
    if sibling in {
        "unknown",
        "same",
        "masked_target",
        "unknown_mixed",
        "target_conflict",
    }:
        with pytest.raises(ProposalApprovalError, match="checkout group changed"):
            _verify_workspace_checkout_group(project, workspace)
    else:
        _verify_workspace_checkout_group(project, workspace)


def test_bounded_checkout_group_refuses_traversal_failure(monkeypatch, tmp_path):
    from github_repo_auditor.automation_workflow import _verify_workspace_checkout_group
    from github_repo_auditor import portfolio_truth_sources as sources

    def failure(*args, **kwargs):
        raise PermissionError("fixture traversal denied")

    project = SimpleNamespace(
        identity=SimpleNamespace(repo_full_name="owner/Local", path="Local")
    )
    monkeypatch.setattr(sources, "discover_workspace_projects", failure)
    with pytest.raises(ProposalApprovalError, match="checkout group changed"):
        _verify_workspace_checkout_group(project, tmp_path)


def test_bounded_discovery_refuses_linked_git_metadata(tmp_path):
    from github_repo_auditor import portfolio_truth_sources as sources

    (tmp_path / ".git").symlink_to(tmp_path / "missing")
    with (
        sources.bounded_proposal_discovery(),
        pytest.raises(ValueError, match="Linked Git"),
    ):
        sources._gather_git_facts(tmp_path)


def test_bound_context_approval_emits_exact_committed_identity(
    monkeypatch, tmp_path, capsys
):
    import json

    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-fixture")
    queue = _seed(tmp_path)
    data = json.loads(queue.read_bytes())
    data["proposals"][0]["github_repository_id"] = ""
    queue.write_text(json.dumps(data))
    source = hashlib.sha256(queue.read_bytes()).hexdigest()
    monkeypatch.setattr(
        "github_repo_auditor.github_identity.github_repository_id", lambda *args: "456"
    )
    _run(
        monkeypatch,
        tmp_path,
        "--approve-proposal",
        "context-pr:owner/MyRepo",
        "--expected-proposals-sha256",
        source,
    )
    lines = capsys.readouterr().err.splitlines()
    markers = [line for line in lines if line.startswith("GHRA_APPROVAL_V1 ")]
    assert len(markers) == 1
    assert json.loads(markers[0].removeprefix("GHRA_APPROVAL_V1 ")) == {
        "proposal_id": "context-pr:owner/MyRepo",
        "repo_full_name": "owner/MyRepo",
        "github_repository_id": "456",
        "source_sha256": source,
    }
    approved = load_proposals(queue)[0]
    assert approved.status == STATUS_APPROVED and approved.github_repository_id == "456"
    require_recorded_approval(queue, approved)


def test_bound_context_approval_does_not_emit_marker_when_save_fails(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-fixture")
    queue = _seed(tmp_path)
    original = queue.read_bytes()

    def fail_save(*args, **kwargs):
        raise OSError("fixture save failure")

    monkeypatch.setattr(
        "github_repo_auditor.automation_proposals.save_proposals", fail_save
    )
    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            "--approve-proposal",
            "context-pr:owner/MyRepo",
            "--expected-proposals-sha256",
            hashlib.sha256(original).hexdigest(),
        )
    assert exc.value.code == 2
    assert "GHRA_APPROVAL_V1 " not in capsys.readouterr().err
    assert queue.read_bytes() == original


def test_bound_approval_output_failure_preserves_committed_state(monkeypatch, tmp_path):
    import builtins

    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-fixture")
    queue = _seed(tmp_path)
    original = queue.read_bytes()
    real_print = builtins.print

    def broken_print(*args, **kwargs):
        if args and str(args[0]).startswith("GHRA_APPROVAL_V1 "):
            raise BrokenPipeError("fixture closed pipe")
        return real_print(*args, **kwargs)

    monkeypatch.setattr(builtins, "print", broken_print)
    with pytest.raises(BrokenPipeError):
        _run(
            monkeypatch,
            tmp_path,
            "--approve-proposal",
            "context-pr:owner/MyRepo",
            "--expected-proposals-sha256",
            hashlib.sha256(original).hexdigest(),
        )
    approved = load_proposals(queue)[0]
    assert approved.status == STATUS_APPROVED
    require_recorded_approval(queue, approved)


def test_bound_approval_over_limit_preserves_queue_and_receipt(
    monkeypatch, tmp_path, capsys
):
    import json
    from dataclasses import replace
    from github_repo_auditor import automation_proposals as proposals

    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-fixture")
    queue = _seed(tmp_path, status=STATUS_APPROVED)
    approved = load_proposals(queue)[0]
    record_approval(queue, approved)
    receipt = read_approval_receipt(queue, approved.proposal_id)
    assert receipt is not None
    pending = replace(approved, status=STATUS_PENDING)
    compact = json.dumps(
        {
            "contract_version": proposals.CONTRACT_VERSION,
            "proposals": [pending.to_dict()],
        },
        separators=(",", ":"),
    ).encode()
    queue.write_bytes(compact)
    monkeypatch.setattr(proposals, "MAX_PROPOSAL_QUEUE_BYTES", len(compact) + 1)
    with pytest.raises(SystemExit) as exc:
        _run(
            monkeypatch,
            tmp_path,
            "--approve-proposal",
            pending.proposal_id,
            "--expected-proposals-sha256",
            hashlib.sha256(compact).hexdigest(),
        )
    assert exc.value.code == 2
    assert "GHRA_APPROVAL_V1 " not in capsys.readouterr().err
    assert queue.read_bytes() == compact
    assert read_approval_receipt(queue, approved.proposal_id) == receipt


def test_queue_writer_refuses_oversize_without_replacement(monkeypatch, tmp_path):
    from github_repo_auditor import automation_proposals as proposals

    queue = _seed(tmp_path)
    original = queue.read_bytes()
    entries = load_proposals(queue)
    monkeypatch.setattr(proposals, "MAX_PROPOSAL_QUEUE_BYTES", len(original) - 1)
    with pytest.raises(ValueError, match="size limit"):
        save_proposals(queue, entries)
    assert queue.read_bytes() == original


def test_first_approval_parent_sync_failure_never_reports_success(
    monkeypatch, tmp_path, capsys
):
    import os
    from github_repo_auditor import automation_proposals as proposals

    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-fixture")
    queue = _seed(tmp_path)
    original = queue.read_bytes()
    state = tmp_path / "private-state"
    parent_identity = tmp_path.stat()
    sync = proposals._sync_directory_fd
    observed = []
    fail = True

    def sync_with_failure(fd):
        nonlocal fail
        info = os.fstat(fd)
        if os.path.samestat(info, parent_identity) and state.exists():
            observed.append(True)
            if fail:
                fail = False
                raise OSError("fixture parent sync failed")
        sync(fd)

    monkeypatch.setattr(proposals, "_sync_directory_fd", sync_with_failure)
    flags = (
        "--approve-proposal",
        "context-pr:owner/MyRepo",
        "--expected-proposals-sha256",
        hashlib.sha256(original).hexdigest(),
    )
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, *flags)
    assert exc.value.code == 2
    assert "GHRA_APPROVAL_V1 " not in capsys.readouterr().err
    assert queue.read_bytes() == original
    assert state.exists()
    observed.clear()
    _run(monkeypatch, tmp_path, *flags)
    assert (
        observed
    )  # A previous failed mkdir sync is retried even for existing entries.
    assert "GHRA_APPROVAL_V1 " in capsys.readouterr().err
    require_recorded_approval(queue, load_proposals(queue)[0])


@pytest.mark.parametrize("target_override", [False, True])
def test_remote_helper_override_blocks_catalog_before_reservation(
    monkeypatch, tmp_path, target_override
):
    import os
    import subprocess
    from github_repo_auditor import automation_workflow
    from github_repo_auditor.automation_proposals import (
        ACTION_CATALOG_SEED,
        require_available_approval,
    )
    from github_repo_auditor.portfolio_truth_reconcile import (
        build_portfolio_truth_snapshot,
    )
    from github_repo_auditor.portfolio_truth_sources import bounded_proposal_discovery

    workspace = tmp_path / "workspace"
    helper = tmp_path / "git-remote-fixture-never-run"
    sentinel = tmp_path / "helper-ran"
    helper.write_text(f"#!/bin/sh\ntouch '{sentinel}'\nexit 1\n")
    helper.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    repo = workspace / "Local"
    repo.mkdir(parents=True)

    def git(path, *args):
        subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)

    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    git(repo, "remote", "add", "origin", "https://github.com/owner/Local.git")
    (repo / "AGENTS.md").write_text("context")
    git(repo, "add", "AGENTS.md")
    git(repo, "commit", "-m", "base")
    catalog = tmp_path / "catalog.yaml"
    with bounded_proposal_discovery():
        snapshot = build_portfolio_truth_snapshot(
            workspace_root=workspace, catalog_path=catalog, include_notion=False
        ).snapshot
    if target_override:
        git(repo, "config", "remote.origin.vcs", "fixture-never-run")
    else:
        sibling = workspace / "Sibling"
        subprocess.run(
            ["git", "clone", "--no-hardlinks", str(repo), str(sibling)],
            check=True,
            capture_output=True,
        )
        git(
            sibling,
            "remote",
            "set-url",
            "origin",
            "https://github.com/other/Sibling.git",
        )
        git(sibling, "config", "remote.origin.vcs", "fixture-never-run")
    proposal = AutomationProposal(
        proposal_id="catalog-seed:owner/Local",
        action_type=ACTION_CATALOG_SEED,
        display_name="Local",
        repo_full_name="owner/Local",
        description="fixture",
        status=STATUS_APPROVED,
        approved_by="local-operator",
        approved_at=NOW,
    )
    queue = tmp_path / "pending-proposals.json"
    save_proposals(queue, [proposal])
    record_approval(queue, proposal, catalog_path=catalog)

    def forbidden(*args, **kwargs):
        pytest.fail("An unresolved checkout must never dispatch")

    monkeypatch.setattr(automation_workflow, "_dispatch_proposal", forbidden)
    results = automation_workflow.execute_approved_proposals(
        proposals_path=queue,
        catalog_path=catalog,
        workspace_root=workspace,
        snapshot=snapshot,
        executed_at=NOW,
        dry_run=False,
    )
    assert [r.outcome for r in results] == ["failed"]
    require_available_approval(queue, proposal.proposal_id)
    assert not catalog.exists()
    assert not sentinel.exists()


def test_digest_preview_refuses_conflicting_checkout_and_keeps_sibling(
    monkeypatch, tmp_path, capsys
):
    import json
    import subprocess
    from github_repo_auditor.automation_proposals import (
        ACTION_CATALOG_SEED,
        require_available_approval,
    )

    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-fixture")
    workspace = tmp_path / "workspace"
    repo = workspace / "Remote"
    local = workspace / "Local"
    repo.mkdir(parents=True)
    local.mkdir()
    (local / "README.md").write_text("local")

    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("remote", "add", "origin", "https://github.com/owner/Remote.git")
    git("remote", "add", "upstream", "https://github.com/other/Remote.git")
    (repo / "AGENTS.md").write_text("context")
    git("add", "AGENTS.md")
    git("commit", "-m", "base")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("repos: {}\n")
    queue = tmp_path / "pending-proposals.json"
    entries = [
        AutomationProposal(
            proposal_id="catalog-seed:owner/Remote",
            action_type=ACTION_CATALOG_SEED,
            display_name="Remote",
            repo_full_name="owner/Remote",
            description="fixture",
            status=STATUS_APPROVED,
            approved_by="local-operator",
            approved_at=NOW,
        ),
        AutomationProposal(
            proposal_id="catalog-seed:Local",
            action_type=ACTION_CATALOG_SEED,
            display_name="Local",
            repo_full_name="",
            description="fixture",
            status=STATUS_APPROVED,
            approved_by="local-operator",
            approved_at=NOW,
            local_project_path=str(local),
            local_project_identity=fixture_local_identity(str(local)),
        ),
    ]
    save_proposals(queue, entries)
    for entry in entries:
        record_approval(queue, entry, catalog_path=catalog)
    original = queue.read_bytes()
    flags = (
        "--execute-proposals",
        "--catalog",
        str(catalog),
        "--workspace-root",
        str(workspace),
        "--expected-proposals-sha256",
        hashlib.sha256(original).hexdigest(),
    )
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, *flags)
    assert exc.value.code == 2
    lines = capsys.readouterr().err.splitlines()
    results = [
        json.loads(line.removeprefix("GHRA_PREVIEW_V1 "))
        for line in lines
        if line.startswith("GHRA_PREVIEW_V1 ")
    ]
    assert [(r["proposal_id"], r["outcome"]) for r in results] == [
        ("catalog-seed:owner/Remote", "failed"),
        ("catalog-seed:Local", "dry-run"),
    ]
    assert queue.read_bytes() == original and catalog.read_text() == "repos: {}\n"
    for entry in entries:
        require_available_approval(queue, entry.proposal_id)


@pytest.mark.parametrize("level", [0, 1, 2])
def test_directory_sync_failure_is_retried_for_existing_entries(
    monkeypatch, tmp_path, level
):
    import os
    from github_repo_auditor import automation_proposals as proposals

    parts = ("first", "second", "third")
    target = tmp_path.joinpath(*parts)
    parent = tmp_path.joinpath(*parts[:level])
    child = parent / parts[level]
    sync = proposals._sync_directory_fd
    failed = False
    retried = False

    def injected(fd):
        nonlocal failed, retried
        if (
            parent.exists()
            and child.exists()
            and os.path.samestat(os.fstat(fd), parent.stat())
        ):
            if not failed:
                failed = True
                raise OSError("fixture directory sync failed")
            retried = True
        sync(fd)

    monkeypatch.setattr(proposals, "_sync_directory_fd", injected)
    with pytest.raises(OSError, match="directory sync failed"):
        proposals.ensure_durable_directory(target)
    assert child.is_dir()
    proposals.ensure_durable_directory(target)
    assert retried and target.is_dir()


def test_existing_receipt_retry_syncs_directory_after_uncertain_publish(
    monkeypatch, tmp_path
):
    from github_repo_auditor import automation_proposals as proposals

    queue = _seed(tmp_path, status=STATUS_APPROVED)
    approved = load_proposals(queue)[0]
    sync = proposals._sync_directory
    attempts = []

    def fail_root(path):
        attempts.append(path)
        raise OSError("fixture receipt directory sync failed")

    monkeypatch.setattr(proposals, "_sync_directory", fail_root)
    for _ in range(2):
        with pytest.raises(proposals.CommitUncertain, match="durability is uncertain"):
            record_approval(queue, approved)
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert read_approval_receipt(queue, approved.proposal_id) is not None

    def successful_sync(path):
        attempts.append(path)
        sync(path)

    monkeypatch.setattr(proposals, "_sync_directory", successful_sync)
    record_approval(queue, approved)
    assert len(attempts) == 3 and attempts[-1] == attempts[0]
    require_recorded_approval(queue, approved)


@pytest.mark.parametrize("operation", ["revoke", "release"])
def test_absent_receipt_or_reservation_retry_syncs_directory(
    monkeypatch, tmp_path, operation
):
    from github_repo_auditor import automation_proposals as proposals

    queue = _seed(tmp_path, status=STATUS_APPROVED)
    approved = load_proposals(queue)[0]
    record_approval(queue, approved)
    if operation == "release":
        proposals.reserve_approval(queue, approved)
    sync = proposals._sync_directory
    attempts = []

    def fail_root(path):
        attempts.append(path)
        raise OSError("fixture directory sync failed")

    def perform():
        if operation == "revoke":
            proposals.revoke_approval(queue, approved.proposal_id)
        else:
            proposals.release_approval_reservation(queue, approved.proposal_id)

    monkeypatch.setattr(proposals, "_sync_directory", fail_root)
    for _ in range(2):
        with pytest.raises(proposals.CommitUncertain, match="durability is uncertain"):
            perform()
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    monkeypatch.setattr(proposals, "_sync_directory", sync)
    perform()


def _run_v7_fixture_cli():
    # Existing queue-focused tests provide a synthetic displayed truth and, for
    # apply, a placeholder plan binding. Dedicated v7 tests exercise real plans.
    from github_repo_auditor.cli import main

    argv = list(sys.argv)
    if (
        "--expected-proposals-sha256" in argv
        and "--expected-output-identity" in argv
        and "--output-dir" in argv
    ):
        output = Path(argv[argv.index("--output-dir") + 1])
        truth = output / "portfolio-truth-latest.json"
        if not truth.exists():
            truth.write_bytes(b'{"fixture":true}')
        if "--expected-truth-sha256" not in argv:
            argv += [
                "--expected-truth-sha256",
                hashlib.sha256(truth.read_bytes()).hexdigest(),
            ]
        if "--apply" in argv and "--expected-plan-sha256" not in argv:
            argv += ["--expected-plan-sha256", "0" * 64]
    sys.argv = argv
    main()
