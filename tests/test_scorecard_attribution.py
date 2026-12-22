"""Scorecard responses must carry their own target before they can be trusted."""

from types import SimpleNamespace

import pytest

from github_repo_auditor import security_intelligence as source


@pytest.mark.parametrize(
    "identity,available,reason",
    [
        ({}, False, "scorecard-target-unverified"),
        ({"repo": {"name": "GITHUB.COM/owner/example"}}, True, ""),
        (
            {"repo": {"name": "github.com/other/example"}},
            False,
            "scorecard-target-conflict",
        ),
        ({"repo": None}, False, "scorecard-target-conflict"),
    ],
)
def test_scorecard_response_requires_attributed_target(
    monkeypatch, identity, available, reason
):
    metadata = SimpleNamespace(full_name="owner/example", private=False)
    response = SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {
            "score": 8.25,
            "checks": [{"name": "Code-Review", "score": 9}],
            **identity,
        },
    )
    monkeypatch.setattr(source.requests, "get", lambda *a, **k: response)
    result = source.load_scorecard_security(metadata)
    assert result["available"] is available
    assert result["reason"] == reason
    if not identity:
        assert result["score"] is None and result["observed_score"] == 8.25
        assert result["repo"] is None
    elif available:
        assert result["score"] == 8.25
    else:
        assert result["score"] is None
        assert result["repo"] is None
        assert result["checks"] == {}
        assert "observed_score" not in result


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"score": True},
        {"score": "9"},
        {"score": -1},
        {"score": 11},
        {"score": 0},
        {"score": 10},
    ],
)
def test_scorecard_requires_a_measured_score_on_the_matching_target(monkeypatch, data):
    metadata = SimpleNamespace(full_name="owner/example", private=False)
    payload = {
        "repo": {"name": "github.com/owner/example"},
        "checks": [
            None,
            1,
            {"name": []},
            {"name": "Code-Review", "score": 9, "documentation": None},
        ],
        **data,
    }
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)
    monkeypatch.setattr(source.requests, "get", lambda *a, **k: response)
    result = source.load_scorecard_security(metadata)
    if data.get("score") in (0, 10):
        assert result["available"] is True
        assert result["score"] == data["score"]
        assert result["checks"] == {
            "Code-Review": {"score": 9, "reason": "", "documentation_url": ""}
        }
    else:
        assert result["available"] is False
        assert result["reason"] == "invalid-scorecard-result"
        assert result["score"] is None
        assert result["checks"] == {}
