"""Desktop evidence requirements at staging and final publication."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from github_repo_auditor import desktop_refresh
from github_repo_auditor.app import portfolio_truth
from github_repo_auditor.github_security_coverage import (
    SecurityCoverageError,
    collect_security_coverage,
    load_security_coverage_receipt,
    write_security_coverage_receipt,
)


@pytest.mark.parametrize("producer_present", [False, True])
def test_desktop_cannot_opt_out_of_producer_or_invalid_receipt(
    tmp_path, monkeypatch, producer_present
):
    checkout = Path(portfolio_truth.__file__).resolve().parents[3]
    receipt = tmp_path / desktop_refresh._SECURITY
    receipt.write_text("invalid receipt")
    (tmp_path / desktop_refresh._SECURITY_LOCK).touch()
    producer = SimpleNamespace(
        checkout_role="portfolio-command-center",
        repository="saagpatel/GithubRepoAuditor",
        ref="refs/remotes/origin/main",
        commit="a" * 40,
    )
    monkeypatch.setenv("GHRA_REQUIRE_PRODUCER_EVIDENCE", "0")
    monkeypatch.setenv("GHRA_PRODUCER_REPO_ROOT", str(checkout))
    if producer_present:
        monkeypatch.setenv("GHRA_PRODUCER_EVIDENCE", str(tmp_path / "producer.json"))
    else:
        monkeypatch.delenv("GHRA_PRODUCER_EVIDENCE", raising=False)
    monkeypatch.setattr(portfolio_truth, "load_producer_evidence", lambda _: producer)

    def forbidden(*args, **kwargs):
        pytest.fail(
            "Invalid desktop evidence must stop before status lookup or publication"
        )

    monkeypatch.setattr(portfolio_truth, "load_live_repo_status_by_name", forbidden)
    monkeypatch.setattr(portfolio_truth, "publish_portfolio_truth", forbidden)
    args = SimpleNamespace(
        output_dir=str(tmp_path),
        workspace_root=str(tmp_path),
        registry_output=None,
        portfolio_report_output=None,
        registry=None,
        username="example",
        portfolio_truth_include_security=True,
    )
    token = desktop_refresh._STAGING.set((receipt, receipt, "0" * 64))
    preflight = desktop_refresh._DESKTOP_PREFLIGHT.set(
        (checkout, producer, object()) if producer_present else None
    )
    try:
        with pytest.raises((SystemExit, ValueError), match="requires"):
            portfolio_truth.run_portfolio_truth_mode(args)
    finally:
        desktop_refresh._DESKTOP_PREFLIGHT.reset(preflight)
        desktop_refresh._STAGING.reset(token)


def test_final_evidence_rechecks_real_receipt_freshness(tmp_path, monkeypatch):
    from github_repo_auditor import producer_preflight

    now = datetime.now(timezone.utc)
    old = now - timedelta(hours=25)
    commit = "a" * 40
    receipt = tmp_path / desktop_refresh._SECURITY
    payload = collect_security_coverage(
        {
            "projects": [
                {
                    "identity": {"repo_full_name": "synthetic/Alpha"},
                    "derived": {"attention_state": "active-product"},
                }
            ]
        },
        token=None,
        expected_cohort_count=1,
        now=old,
        producer_commit=commit,
    )
    write_security_coverage_receipt(payload, receipt, expected_cohort_count=1)
    loaded = load_security_coverage_receipt(
        receipt,
        expected_cohort_count=1,
        expected_producer_commit=commit,
        now=old,
    )
    monkeypatch.setattr(
        producer_preflight, "verify_evidence_still_current", lambda *_: None
    )
    records = [
        (
            tmp_path,
            SimpleNamespace(commit=commit),
            loaded.binding(),
            loaded.entries_by_full_name,
        )
    ]
    with pytest.raises(SecurityCoverageError):
        desktop_refresh.verify_desktop_publication_evidence(records)


def test_desktop_rejects_already_expired_receipt_at_initial_load(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    old = now - timedelta(hours=25)
    commit = "a" * 40
    receipt = tmp_path / desktop_refresh._SECURITY
    payload = collect_security_coverage(
        {
            "projects": [
                {
                    "identity": {"repo_full_name": "synthetic/Alpha"},
                    "derived": {"attention_state": "active-product"},
                }
            ]
        },
        token=None,
        expected_cohort_count=1,
        now=old,
        producer_commit=commit,
    )
    write_security_coverage_receipt(payload, receipt, expected_cohort_count=1)
    loaded = load_security_coverage_receipt(
        receipt, expected_cohort_count=1, expected_producer_commit=commit, now=now
    )
    assert loaded.receipt_state == "stale"
    checkout = Path(portfolio_truth.__file__).resolve().parents[3]
    producer = SimpleNamespace(
        checkout_role="portfolio-command-center",
        repository="saagpatel/GithubRepoAuditor",
        ref="refs/remotes/origin/main",
        commit=commit,
    )
    monkeypatch.setenv("GHRA_REQUIRE_PRODUCER_EVIDENCE", "0")
    monkeypatch.setenv("GHRA_PRODUCER_EVIDENCE", str(tmp_path / "producer.json"))
    monkeypatch.setenv("GHRA_PRODUCER_REPO_ROOT", str(checkout))
    monkeypatch.setattr(portfolio_truth, "load_producer_evidence", lambda _: producer)

    def forbidden(*args, **kwargs):
        pytest.fail("An initially stale receipt must stop before publication")

    monkeypatch.setattr(portfolio_truth, "load_live_repo_status_by_name", forbidden)
    monkeypatch.setattr(portfolio_truth, "publish_portfolio_truth", forbidden)
    args = SimpleNamespace(
        output_dir=str(tmp_path),
        workspace_root=str(tmp_path),
        registry_output=None,
        portfolio_report_output=None,
        registry=None,
        username="example",
        portfolio_truth_include_security=True,
        portfolio_truth_security_cohort_count=1,
    )
    token = desktop_refresh._STAGING.set((receipt, receipt, loaded.content_sha256))
    preflight = desktop_refresh._DESKTOP_PREFLIGHT.set(
        (checkout, producer, loaded.binding())
    )
    try:
        with pytest.raises(SystemExit, match="fresh"):
            portfolio_truth.run_portfolio_truth_mode(args)
    finally:
        desktop_refresh._DESKTOP_PREFLIGHT.reset(preflight)
        desktop_refresh._STAGING.reset(token)
    with pytest.raises(ValueError, match="fresh"):
        desktop_refresh.verify_desktop_publication_evidence(
            [(checkout, producer, loaded.binding(), loaded.entries_by_full_name)]
        )
    assert not list(tmp_path.glob("portfolio-truth-*.json"))


def test_final_evidence_rechecks_producer_before_receipt(tmp_path, monkeypatch):
    from github_repo_auditor import producer_preflight

    def changed(*args):
        raise ValueError("Producer HEAD changed")

    monkeypatch.setattr(producer_preflight, "verify_evidence_still_current", changed)
    with pytest.raises(ValueError, match="Producer HEAD changed"):
        desktop_refresh.verify_desktop_publication_evidence(
            [
                (
                    tmp_path,
                    SimpleNamespace(commit="a" * 40),
                    SimpleNamespace(receipt_state="fresh"),
                    {},
                )
            ]
        )
    with pytest.raises(ValueError, match="requires verified"):
        desktop_refresh.verify_desktop_publication_evidence([])
