"""Scanner page integrity and triage from synthetic GitHub responses."""

from types import SimpleNamespace

import pytest

from github_repo_auditor.github_client import GitHubClient
from github_repo_auditor.security_intelligence import (
    _build_security_recommendations,
    _github_provider_score,
    load_github_security,
)

pytestmark = pytest.mark.usefixtures("synthetic_scanner_pages")


def scanner_posture(monkeypatch, code, secret):
    client = GitHubClient()

    def fetch(url, params=None):
        if url.endswith("/code-scanning/alerts"):
            return code
        if url.endswith("/secret-scanning/alerts"):
            return secret
        return {}

    monkeypatch.setattr(client, "_fetch_json", fetch)
    metadata = SimpleNamespace(full_name="example/repo", private=True)
    github = load_github_security(metadata, client)
    recommendations = _build_security_recommendations({}, github, {}, metadata)
    return github, {item["key"]: item for item in recommendations}


@pytest.mark.parametrize("scanner", ["code", "secret"])
def test_missing_state_does_not_certify_open(monkeypatch, scanner):
    row = {"number": 1, "rule": {"severity": "high"}}
    github, _ = scanner_posture(
        monkeypatch,
        [row] if scanner == "code" else [],
        [row] if scanner == "secret" else [],
    )
    key = scanner + "_scanning"
    assert github[key + "_alerts"] is None
    assert github[key + "_observed_alerts"] is None
    assert github[key + "_alerts_complete"] is False


@pytest.mark.parametrize(
    ("first", "second", "priority", "bucket"),
    [
        ({"severity": "note"}, {"severity": "error"}, "high", "actionable_high"),
        (
            {"severity": "error", "id": "CodeReviewID"},
            {"severity": "error", "id": "ActualRule"},
            "high",
            "actionable_high",
        ),
        (
            {"severity": "note"},
            {"severity": "error", "id": "MaintainedID"},
            "medium",
            "contextual_high",
        ),
        (
            {"severity": "error"},
            {"security_severity_level": "critical"},
            "high",
            "critical",
        ),
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_duplicate_preserves_most_urgent_observation(
    monkeypatch, first, second, priority, bucket, reverse
):
    rows = [{"number": 7, "state": "open", "rule": rule} for rule in (first, second)]
    if reverse:
        rows.reverse()
    github, recommendations = scanner_posture(monkeypatch, rows, [])
    assert github["code_scanning_alerts"] is None
    assert github["code_scanning_observed_alerts"] == 1
    assert github["code_scanning_alerts_complete"] is False
    assert github[f"code_scanning_{bucket}_alerts"] == 1
    assert recommendations["review-code-scanning-alerts"]["priority"] == priority


def test_partial_and_complete_counts_keep_distinct_meanings(monkeypatch):
    code = {"number": 1, "state": "open", "rule": {"severity": "error"}}
    secret = {"number": 1, "state": "open"}
    complete, _ = scanner_posture(monkeypatch, [code], [secret])
    partial, recommendations = scanner_posture(monkeypatch, [code, {}], [secret, {}])
    for scanner in ("code_scanning", "secret_scanning"):
        assert complete[scanner + "_alerts"] == 1
        assert complete[scanner + "_alerts_complete"] is True
        assert partial[scanner + "_alerts"] is None
        assert partial[scanner + "_observed_alerts"] == 1
        assert partial[scanner + "_alerts_complete"] is False
    assert recommendations["review-secret-scanning-alerts"]["priority"] == "high"
    assert recommendations["review-code-scanning-alerts"]["priority"] == "high"
    assert _github_provider_score(partial) == _github_provider_score(complete)


def test_bulk_duplicate_observations_are_order_independent(monkeypatch):
    rows = [
        {"number": number, "state": "open", "rule": {"severity": severity}}
        for number in range(1, 41)
        for severity in ("note", "error")
    ]
    outcomes = []
    for page in (rows, list(reversed(rows))):
        github, recommendations = scanner_posture(monkeypatch, page, [])
        outcomes.append(
            (
                github["code_scanning_observed_alerts"],
                github["code_scanning_high_alerts"],
                github["code_scanning_note_alerts"],
                recommendations["review-code-scanning-alerts"]["priority"],
            )
        )
        assert github["code_scanning_alerts"] is None
    assert outcomes == [(40, 40, 0, "high")] * 2
