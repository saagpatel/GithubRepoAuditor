"""Regression tests for complete GHAS counts and availability-aware ranking."""

import json
import logging
from unittest.mock import MagicMock

import pytest
import requests

from github_repo_auditor.cache import ResponseCache
from github_repo_auditor.ghas_alerts import (
    _fetch_code_scanning_counts,
    _fetch_dependabot_counts,
    _fetch_secret_scanning_counts,
    fetch_ghas_alerts,
    format_ghas_summary,
)


def response(status, body):
    result = requests.Response()
    result.status_code = status
    result.url = "https://example.invalid/alerts"
    result._content = json.dumps(body).encode()
    return result


def session_for(*responses):
    session = MagicMock(spec=requests.Session)
    session.get.side_effect = responses
    return session


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("fetch", "valid", "empty"),
    [
        (
            _fetch_dependabot_counts,
            {"security_advisory": {"severity": "critical"}},
            {"critical": 0, "high": 0, "medium": 0, "low": 0, "available": False},
        ),
        (
            _fetch_code_scanning_counts,
            {"rule": {"severity": "critical"}},
            {"critical": 0, "high": 0, "warning": 0, "note": 0, "available": False},
        ),
    ],
)
def test_unknown_severity_discards_all_counts(reverse, fetch, valid, empty):
    rows = [valid, {}]
    if reverse:
        rows.reverse()
    assert fetch(session_for(response(200, rows)), "owner", "repo") == empty


def test_code_scanning_none_is_recognized_without_a_bucket():
    rows = [{"rule": {"severity": "none"}}, {"rule": {"severity": "high"}}]
    counts = _fetch_code_scanning_counts(
        session_for(response(200, rows)), "owner", "repo"
    )
    assert counts == {
        "critical": 0,
        "high": 1,
        "warning": 0,
        "note": 0,
        "available": True,
    }


@pytest.mark.parametrize(
    "fetch",
    [
        _fetch_dependabot_counts,
        _fetch_code_scanning_counts,
        _fetch_secret_scanning_counts,
    ],
)
@pytest.mark.parametrize("status", [403, 404, 410])
def test_expected_unavailable_http_is_quiet(fetch, status, caplog):
    with caplog.at_level(logging.DEBUG):
        counts = fetch(session_for(response(status, {})), "owner", "repo")
    assert counts["available"] is False
    assert not [
        record for record in caplog.records if record.levelno >= logging.WARNING
    ]


@pytest.mark.parametrize(
    "status,body", [(206, []), (302, []), (200, {}), (200, [None])]
)
@pytest.mark.parametrize(
    "fetch",
    [
        _fetch_dependabot_counts,
        _fetch_code_scanning_counts,
        _fetch_secret_scanning_counts,
    ],
)
def test_partial_or_malformed_response_is_unavailable(fetch, status, body):
    assert (
        fetch(session_for(response(status, body)), "owner", "repo")["available"]
        is False
    )


def test_ranking_ignores_unavailable_cached_counts():
    alerts = {
        "unavailable": {
            "dependabot": {"critical": 100, "available": False},
            "code_scanning": {"critical": 20, "available": False},
        },
        "mixed": {
            "dependabot": {"critical": 100, "available": False},
            "code_scanning": {"critical": 2, "available": True},
        },
    }
    summary = format_ghas_summary(alerts)
    assert "Top exposed repos: mixed (2 critical)" in summary
    assert "unavailable (" not in summary
    assert "100 critical" not in summary


@pytest.mark.parametrize("contract", [{}, {"__count_contract": "2"}])
def test_old_cache_namespace_is_not_reused(contract):
    cache = ResponseCache()
    cache.put(
        "ghas-alerts-owner/repo",
        {"__source": "ghas-alerts", **contract},
        json.dumps({"dependabot": {"critical": 99, "available": True}}),
    )
    session = session_for(*(response(200, []) for _ in range(3)))
    result = fetch_ghas_alerts(
        [{"metadata": {"name": "repo", "full_name": "owner/repo"}}],
        token="synthetic",
        cache=cache,
        session=session,
    )
    assert session.get.call_count == 3
    assert result["repo"]["dependabot"]["critical"] == 0
