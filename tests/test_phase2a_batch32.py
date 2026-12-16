"""Regression tests for reviewed plans and uncertain bound refreshes."""

import hashlib
import sys
from pathlib import Path

import pytest

from github_repo_auditor import automation_executor as executor
from github_repo_auditor import automation_workflow as workflow
from github_repo_auditor import refresh_directory as refresh
from github_repo_auditor.local_identity import local_project_identity
from github_repo_auditor.queue_directory import pin_queue_directory


def identity(path):
    value = local_project_identity(str(path.resolve()))
    return ":".join(value[key] for key in ("device", "inode", "birth_ns"))


def test_truth_binding_uses_exact_strict_bytes(tmp_path):
    queue = tmp_path / "pending-proposals.json"
    truth = tmp_path / "portfolio-truth-latest.json"
    truth.write_bytes(b'{"project":1}')
    digest = hashlib.sha256(truth.read_bytes()).hexdigest()
    with pin_queue_directory(queue):
        workflow.verify_expected_truth(queue, digest)
        truth.write_bytes(b'{"project":1} ')
        with pytest.raises(workflow.ProposalDigestRejected, match="changed"):
            workflow.verify_expected_truth(queue, digest)
        truth.write_bytes(b'{"project":1,"project":2}')
        with pytest.raises(workflow.ProposalDigestRejected, match="duplicate"):
            workflow.verify_expected_truth(
                queue, hashlib.sha256(truth.read_bytes()).hexdigest()
            )


def test_bound_refresh_reports_post_replace_sync_failure(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        refresh, "publication_sync", lambda *a: (_ for _ in ()).throw(OSError("sync"))
    )
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(refresh.RefreshOutputUncertain):
            refresh.write_refresh_text(Path("receipt.json"), "new")
    assert (tmp_path / "receipt.json").read_text() == "new"


def test_bound_refresh_uncertain_has_distinct_exit(tmp_path, monkeypatch, capsys):
    from github_repo_auditor import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "audit",
            "security-burndown",
            "user",
            "--output-dir",
            ".",
            "--expected-refresh-output-identity",
            identity(tmp_path),
            "--expected-ghas-sha256",
            "a" * 64,
        ],
    )

    def uncertain(*args):
        raise refresh.RefreshOutputUncertain("sync")

    monkeypatch.setattr(cli, "_main", uncertain)
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 79
    assert "reconcile" in capsys.readouterr().err


def test_catalog_plan_mismatch_refuses_before_reservation(tmp_path):
    from github_repo_auditor.automation_proposals import (
        ACTION_CATALOG_SEED,
        STATUS_APPROVED,
        AutomationProposal,
    )

    proposal = AutomationProposal(
        proposal_id="catalog-seed:owner/Repo",
        action_type=ACTION_CATALOG_SEED,
        display_name="Repo",
        repo_full_name="owner/Repo",
        description="fixture",
        status=STATUS_APPROVED,
        created_at="2026-01-01T00:00:00Z",
        github_repository_id="123",
    )
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("repos:\n  Repo:\n    purpose: existing\n")
    seeds = {"Repo": {"category": "service"}}
    preview = executor._execute_catalog_seed(
        proposal, catalog_path=catalog, seeds=seeds, resolve_plan=True
    )
    assert preview.outcome == "dry-run" and preview.plan_sha256
    original = catalog.read_bytes()

    def no_reservation():
        pytest.fail("Mismatched plan must not reserve")

    with pytest.raises(executor.ResolvedPlanMismatch):
        executor._execute_catalog_seed(
            proposal,
            catalog_path=catalog,
            seeds={"Repo": {"category": "library"}},
            dry_run=False,
            resolve_plan=True,
            expected_plan_sha256=preview.plan_sha256,
            before_mutation=no_reservation,
        )
    assert catalog.read_bytes() == original
