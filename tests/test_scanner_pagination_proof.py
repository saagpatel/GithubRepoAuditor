"""Fresh response headers establish scanner page completeness."""

from types import SimpleNamespace

import pytest

from github_repo_auditor.github_client import GitHubClient
from github_repo_auditor.security_intelligence import load_github_security


@pytest.mark.parametrize("scanner", ["code", "secret"])
@pytest.mark.parametrize(
    ("headers", "status", "expected", "observed"),
    [
        ({}, 200, 1, 1),
        ({"lInK": '<https://api.github.com/example?page=2>; rel="next"'}, 200, None, 1),
        ({"Link": "malformed"}, 200, None, 1),
        ({"Link": None}, 200, None, 1),
        ({"Link": "", "link": ""}, 200, None, 1),
        ({b"Link": b"malformed"}, 200, None, 1),
        (None, 200, None, 1),
        ({}, 202, None, None),
    ],
)
def test_only_fresh_terminal_response_certifies_count(
    monkeypatch, scanner, headers, status, expected, observed
):
    client = GitHubClient()
    row = {"number": 1, "state": "open", "rule": {"severity": "error"}}
    response = SimpleNamespace(
        status_code=status,
        headers=headers,
        json=lambda: [row],
        raise_for_status=lambda: None,
    )
    monkeypatch.setattr(client.session, "get", lambda *args, **kwargs: response)
    result = getattr(client, f"get_{scanner}_scanning_alert_count")("owner", "repo")
    assert result["open_alerts"] == expected
    assert result.get("observed_alerts") == observed


@pytest.mark.parametrize("scanner", ["code", "secret"])
def test_nonterminal_empty_page_does_not_establish_enabled(monkeypatch, scanner):
    client = GitHubClient()
    response = SimpleNamespace(
        status_code=200,
        headers={"Link": '<https://example.test>; rel="next"'},
        json=list,
        raise_for_status=lambda: None,
    )
    monkeypatch.setattr(client.session, "get", lambda *args, **kwargs: response)
    result = getattr(client, f"get_{scanner}_scanning_alert_count")("owner", "repo")
    assert result["available"] is False
    assert result["open_alerts"] is None


def test_cached_json_cannot_certify_scanner_completeness(monkeypatch):
    class Cache:
        def get(self, *args):
            return [{"number": 42, "state": "open"}]

        def put(self, *args):
            raise AssertionError("unexpected cache write")

    client = GitHubClient(cache=Cache())
    calls = []

    def request(url, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(
            status_code=200,
            headers={"Link": '<https://example.test>; rel="next"'},
            json=lambda: [{"number": 1, "state": "open"}],
            raise_for_status=lambda: None,
        )

    monkeypatch.setattr(client.session, "get", request)
    result = client.get_secret_scanning_alert_count("owner", "repo")
    assert result["observed_alerts"] == 1
    assert result["open_alerts"] is None
    assert len(calls) == 1
    assert calls[0][1]["allow_redirects"] is False
    # The ordinary leaf cache retains its existing behavior.
    assert client._fetch_json("https://example.test/leaf")[0]["number"] == 42


def test_partial_response_propagates_as_observation_not_exact(monkeypatch):
    client = GitHubClient()

    def request(url, params):
        if url.endswith("/alerts"):
            return SimpleNamespace(
                status_code=200,
                headers={"Link": '<https://example.test>; rel="next"'},
                json=lambda: [
                    {"number": 1, "state": "open", "rule": {"severity": "error"}}
                ],
            )
        return SimpleNamespace(status_code=200, headers={}, json=dict)

    monkeypatch.setattr(client, "_scanner_request", request)
    monkeypatch.setattr(client, "_fetch_json", lambda *args, **kwargs: {})
    metadata = SimpleNamespace(full_name="owner/repo", private=True)
    posture = load_github_security(metadata, client)
    for scanner in ("code_scanning", "secret_scanning"):
        assert posture[f"{scanner}_alerts"] is None
        assert posture[f"{scanner}_observed_alerts"] == 1
        assert posture[f"{scanner}_alerts_complete"] is False
