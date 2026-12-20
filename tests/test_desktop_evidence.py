"""Offline checks for the standalone desktop evidence contract."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from types import SimpleNamespace

import pytest

from github_repo_auditor import desktop_evidence, producer_preflight
from github_repo_auditor.github_security_coverage import (
    GITHUB_SECURITY_RECEIPT_FILENAME,
    _provider_result,
    _with_receipt_id,
    collect_security_coverage,
    validate_security_coverage_receipt,
)


def _synthetic_transition_receipt(
    path,
    *,
    count=12,
    now=None,
    commit="a" * 40,
    max_size=None,
    prior_truth=b"synthetic prior truth",
):
    from datetime import datetime, timezone

    from github_repo_auditor.github_security_coverage import (
        collect_security_coverage,
        write_security_coverage_receipt,
    )
    from github_repo_auditor.portfolio_cohort_plan_contract import (
        build_cohort_plan_payload,
        validate_cohort_plan,
    )

    now = now or datetime.now(timezone.utc)
    repositories = tuple(f"synthetic/Alpha{i}" for i in range(count))
    plan = validate_cohort_plan(
        build_cohort_plan_payload(
            generated_at=now,
            producer_commit=commit,
            producer_repository="saagpatel/GithubRepoAuditor",
            catalog_sha256="c" * 64,
            workspace_root=str(path.parent),
            prior_truth_path=str(path.parent / "portfolio-truth-latest.json"),
            prior_truth_sha256=hashlib.sha256(prior_truth).hexdigest(),
            prior_truth_generated_at=now.isoformat(),
            policy="portfolio-default-attention-v1",
            prospective_repositories=repositories,
            prior_published_repositories=repositories,
        )
    )
    payload = collect_security_coverage(
        {},
        token=None,
        expected_cohort_count=None,
        cohort_plan=plan,
        max_cohort_size=max_size,
        producer_commit=commit,
        now=now,
    )
    write_security_coverage_receipt(
        payload, path, expected_cohort_count=None, max_cohort_size=max_size
    )
    return path


def test_preflight_requires_exact_prior_and_canonical_producer(tmp_path, monkeypatch):
    prior = b"synthetic prior truth"
    receipt = _synthetic_transition_receipt(tmp_path / GITHUB_SECURITY_RECEIPT_FILENAME)
    producer = SimpleNamespace(
        checkout_role="portfolio-command-center",
        repository="saagpatel/GithubRepoAuditor",
        ref="refs/remotes/origin/main",
        commit="a" * 40,
    )
    monkeypatch.setenv("GHRA_PRODUCER_REPO_ROOT", str(tmp_path))
    monkeypatch.setenv("GHRA_PRODUCER_EVIDENCE", str(tmp_path / "synthetic"))
    monkeypatch.setattr(
        producer_preflight, "load_producer_evidence", lambda _: producer
    )
    monkeypatch.setattr(
        producer_preflight, "verify_evidence_still_current", lambda *_: None
    )
    root, observed, binding = desktop_evidence._load_desktop_preflight(
        tmp_path, receipt, prior
    )
    assert root == tmp_path and observed == producer
    assert binding.require_cohort_transition and binding.receipt_state == "fresh"
    with pytest.raises(ValueError, match="prior truth does not match"):
        desktop_evidence._load_desktop_preflight(tmp_path, receipt, b"changed")
    with pytest.raises(ValueError, match="canonical producer"):
        desktop_evidence._load_desktop_preflight(tmp_path / "other", receipt, prior)


@pytest.fixture
def final_evidence(tmp_path, monkeypatch):
    produced = datetime(2026, 1, 1, tzinfo=timezone.utc)
    commit = "a" * 40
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
        now=produced,
        producer_commit=commit,
    )
    payload["repositories"]["synthetic/Alpha"]["providers"]["dependabot"] = (
        _provider_result(
            "dependabot",
            state="observed",
            observed_at=(produced - timedelta(hours=23)).isoformat(),
            http_status=200,
            pagination_complete=True,
            counts={"critical": 0, "high": 0, "medium": 0, "low": 0},
        )
    )
    data = json.dumps(_with_receipt_id(payload)).encode()
    receipt = tmp_path / GITHUB_SECURITY_RECEIPT_FILENAME
    receipt.write_bytes(data)
    handle = os.open(receipt, os.O_RDONLY)
    parent = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    identity = {"synthetic": True}
    monkeypatch.setattr(desktop_evidence, "_descriptor_identity", lambda _: identity)
    clock = [produced + timedelta(minutes=59, seconds=59)]
    monkeypatch.setattr(desktop_evidence, "_desktop_now", lambda: clock[0])
    monkeypatch.setattr(
        producer_preflight, "verify_evidence_still_current", lambda *_: None
    )
    loaded = validate_security_coverage_receipt(
        json.loads(data),
        expected_cohort_count=1,
        expected_producer_commit=commit,
        now=clock[0],
        source_path=str(receipt),
        content_sha256=hashlib.sha256(data).hexdigest(),
    )
    check = desktop_evidence.desktop_final_verifier(
        [
            (
                tmp_path,
                SimpleNamespace(commit=commit),
                loaded.binding(),
                loaded.entries_by_full_name,
            )
        ],
        parent,
        identity,
        handle,
        tmp_path.resolve(),
        data,
        desktop_evidence._receipt_fingerprint(os.fstat(handle)),
    )
    try:
        yield check, clock, receipt
    finally:
        os.close(handle)
        os.close(parent)


def test_final_checks_producer_and_receipt_fingerprint(final_evidence, monkeypatch):
    check, _, receipt = final_evidence
    check()

    def changed(*_):
        raise ValueError("Producer changed")

    monkeypatch.setattr(producer_preflight, "verify_evidence_still_current", changed)
    with pytest.raises(ValueError, match="Producer changed"):
        check()
    monkeypatch.setattr(
        producer_preflight, "verify_evidence_still_current", lambda *_: None
    )
    before = receipt.stat()
    with receipt.open("r+b") as stream:
        stream.write(b"!")
    os.utime(receipt, ns=(before.st_atime_ns, before.st_mtime_ns))
    with pytest.raises(ValueError, match="receipt location changed"):
        check()


def test_observation_expiring_during_final_check_is_rejected(
    final_evidence, monkeypatch
):
    check, clock, _ = final_evidence
    identity = desktop_evidence._descriptor_identity

    def slow_identity(fd):
        clock[0] += timedelta(seconds=2)
        return identity(fd)

    monkeypatch.setattr(desktop_evidence, "_descriptor_identity", slow_identity)
    with pytest.raises(ValueError, match="no longer fresh"):
        check()
