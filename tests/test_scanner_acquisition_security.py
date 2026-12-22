"""Offline checks for scanner attribution, pagination and configuration evidence."""

from types import SimpleNamespace

import pytest

from github_repo_auditor.github_client import GitHubClient
from github_repo_auditor.security_intelligence import (
    _build_security_recommendations,
    _github_provider_score,
    load_github_security,
)


def response(data, link=None, status=200):
    return SimpleNamespace(
        status_code=status,
        headers={} if link is None else {"Link": link},
        json=lambda: data,
    )


def install(monkeypatch, scanner, rows, *, repo="owner/repo", pages=None):
    client = GitHubClient()

    def fetch(url, params=None):
        if url.endswith("/repos/owner/repo"):
            return {
                "full_name": repo,
                "security_and_analysis": {scanner: {"status": "disabled"}},
            }
        return {}

    monkeypatch.setattr(client, "_fetch_json", fetch)

    def request(url, params):
        if not url.endswith("/" + scanner.replace("_", "-") + "/alerts"):
            return response([])
        page = int(params["page"])
        return pages(page, url) if pages else response(rows)

    monkeypatch.setattr(client, "_scanner_request", request)
    return client


def alert(number=1, severity="warning", **extra):
    return {"number": number, "state": "open", "rule": {"severity": severity}, **extra}


@pytest.mark.parametrize("scanner", ["code_scanning", "secret_scanning"])
@pytest.mark.parametrize("identity", [None, "other", "owner"])
def test_conflicting_repository_requires_independent_alert_identity(
    monkeypatch, scanner, identity
):
    route = scanner.replace("_", "-")
    row = alert()
    if identity:
        row["url"] = f"https://api.github.com/repos/{identity}/repo/{route}/alerts/1"
    client = install(monkeypatch, scanner, [row], repo="other/repo")
    # The other scanner must not establish even an empty measurement after a mismatch.
    result = load_github_security(SimpleNamespace(full_name="owner/repo"), client)
    assert result[scanner + "_alerts"] == (1 if identity == "owner" else None)
    assert result["provider_available"] is (identity == "owner")


@pytest.mark.parametrize("scanner", ["code_scanning", "secret_scanning"])
def test_disabled_configuration_and_alerts_both_count(monkeypatch, scanner):
    metadata = SimpleNamespace(full_name="owner/repo", private=True)
    before = load_github_security(metadata, install(monkeypatch, scanner, []))
    after = load_github_security(metadata, install(monkeypatch, scanner, [alert()]))
    assert _github_provider_score(after) <= _github_provider_score(before)
    setup = (
        "enable-codeql-default-setup"
        if scanner == "code_scanning"
        else "enable-secret-scanning"
    )
    triage = (
        "review-code-scanning-alerts"
        if scanner == "code_scanning"
        else "review-secret-scanning-alerts"
    )
    for posture in (before, after):
        keys = {
            r["key"] for r in _build_security_recommendations({}, posture, {}, metadata)
        }
        assert setup in keys
    assert triage in keys


def test_second_page_critical_is_included(monkeypatch):
    def pages(page, url):
        if page == 1:
            return response(
                [alert(i + 1, "note") for i in range(100)],
                f'<{url}?page=2&per_page=100&state=open>; rel="next"',
            )
        assert page == 2
        return response([alert(101, "critical")])

    metadata = SimpleNamespace(full_name="owner/repo", private=True)
    result = load_github_security(
        metadata, install(monkeypatch, "code_scanning", [], pages=pages)
    )
    assert result["code_scanning_alerts"] == 101
    assert result["code_scanning_alerts_complete"] is True
    assert result["code_scanning_critical_alerts"] == 1
    recs = _build_security_recommendations({}, result, {}, metadata)
    assert (
        next(r for r in recs if r["key"] == "review-code-scanning-alerts")["priority"]
        == "high"
    )


def test_full_page_without_link_is_probed(monkeypatch):
    seen = []

    def pages(page, url):
        seen.append(page)
        return response(
            [alert(i + 1, "note") for i in range(100)]
            if page == 1
            else [alert(101, "critical")]
        )

    client = install(monkeypatch, "code_scanning", [], pages=pages)
    result = client.get_code_scanning_alert_count("owner", "repo")
    assert seen == [1, 2]
    assert result["complete"] is True
    assert result["open_alerts"] == 101
    assert result["critical"] == 1


def test_missing_advertised_page_is_incomplete(monkeypatch):
    def pages(page, url):
        if page == 1:
            return response(
                [alert(1, "note")],
                f'<{url}?page=2>; rel="next", <{url}?page=3>; rel="last"',
            )
        return response([alert(2, "critical")])

    client = install(monkeypatch, "code_scanning", [], pages=pages)
    result = client.get_code_scanning_alert_count("owner", "repo")
    assert result["complete"] is False
    assert result["open_alerts"] is None
    assert result["critical"] == 1


def test_changing_last_page_is_incomplete(monkeypatch):
    def pages(page, url):
        if page == 1:
            return response(
                [alert(1, "note")],
                f'<{url}?page=2>; rel="next", <{url}?page=3>; rel="last"',
            )
        return response([alert(2, "critical")], f'<{url}?page=2>; rel="last"')

    client = install(monkeypatch, "code_scanning", [], pages=pages)
    result = client.get_code_scanning_alert_count("owner", "repo")
    assert result["complete"] is False
    assert result["open_alerts"] is None
    assert result["critical"] == 1


@pytest.mark.parametrize(
    "link",
    [
        '<https://evil.example/repos/owner/repo/code-scanning/alerts?page=2>; rel="next"',
        '<https://api.github.com/repos/other/repo/code-scanning/alerts?page=2>; rel="next"',
        '<https://api.github.com/repos/owner/repo/code-scanning/alerts?page=3>; rel="next"',
        '<https://api.github.com/repositories/123/code-scanning/alerts?page=2>; rel="next"',
        '<https://api.github.com/repos/owner/repo/code-scanning/alerts?page=%C2%B2>; rel="next"',
        '<https://api.github.com/repos/owner/repo/code-scanning/alerts?page=99999999999999999999>; rel="next"',
        '<https://api.github.com/repos/owner/repo/code-scanning/alerts?page=2>; rel="next", <https://api.github.com/repos/owner/repo/code-scanning/alerts?page=1>; rel="last"',
        "malformed",
    ],
)
def test_unsafe_or_malformed_pagination_keeps_only_partial_evidence(monkeypatch, link):
    seen = []

    def pages(page, url):
        seen.append((page, url))
        return response([alert(1, "note")], link)

    metadata = SimpleNamespace(full_name="owner/repo", private=True)
    result = load_github_security(
        metadata, install(monkeypatch, "code_scanning", [], pages=pages)
    )
    assert len(seen) == 1
    assert result["code_scanning_alerts"] is None
    assert result["code_scanning_observed_alerts"] == 1
    assert result["code_scanning_alerts_complete"] is False
    recs = _build_security_recommendations({}, result, {}, metadata)
    assert (
        "note-level"
        not in next(r for r in recs if r["key"] == "review-code-scanning-alerts")["why"]
    )


def test_scanner_transport_disallows_redirects(monkeypatch):
    client = GitHubClient()
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(
            status_code=302, headers={}, raise_for_status=lambda: None
        )

    monkeypatch.setattr(client.session, "get", get)
    result = client.get_code_scanning_alert_count("owner", "repo")
    assert result["available"] is False
    assert calls[0][1]["allow_redirects"] is False
    assert len(calls) == 1


@pytest.mark.parametrize("reverse", [False, True])
def test_duplicate_alert_retains_actionable_high_in_both_orders(monkeypatch, reverse):
    rows = [
        alert(rule={"severity": "error", "id": "CodeReviewID"}),
        alert(rule={"severity": "error", "id": "ActualRule"}),
    ]
    if reverse:
        rows.reverse()
    client = install(monkeypatch, "code_scanning", rows)
    result = client.get_code_scanning_alert_count("owner", "repo")
    assert result["complete"] is False
    assert result["open_alerts"] is None
    assert result["observed_alerts"] == result["actionable_high"] == 1
    assert result["contextual_high"] == 0
