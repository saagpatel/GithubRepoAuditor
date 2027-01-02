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
        raise_for_status=lambda: None, json=lambda: {"score": 8.25, **identity}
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
