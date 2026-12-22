"""Producer checks for GitHub security configuration and SBOM evidence."""

from types import SimpleNamespace

import pytest

from github_repo_auditor.github_client import GitHubClient
from github_repo_auditor.github_endpoint_evidence import (
    measured_configuration,
    same_repository,
    valid_sbom_document,
)
from github_repo_auditor.security_intelligence import load_github_security


def document(packages, name="owner/repo"):
    return {
        "name": name,
        "SPDXID": "SPDXRef-DOCUMENT",
        "spdxVersion": "SPDX-2.3",
        "packages": packages,
    }


@pytest.mark.parametrize("bad", [None, [], "enabled", 1, {"status": []}])
def test_malformed_secret_configuration_does_not_crash_or_measure(monkeypatch, bad):
    client = GitHubClient()
    monkeypatch.setattr(
        client,
        "_fetch_json",
        lambda url, params=None: (
            {
                "full_name": "owner/repo",
                "security_and_analysis": {"secret_scanning": bad},
            }
            if url.endswith("/repos/owner/repo")
            else {}
        ),
    )
    monkeypatch.setattr(
        client, "get_secret_scanning_alert_count", lambda *a: {"available": False}
    )
    monkeypatch.setattr(
        client, "get_code_scanning_alert_count", lambda *a: {"available": False}
    )
    result = load_github_security(SimpleNamespace(full_name="owner/repo"), client)
    assert result["security_and_analysis"] == {}
    assert result["security_and_analysis_available"] is False
    assert result["secret_scanning_status"] == "unavailable"


@pytest.mark.parametrize(
    "key", ["code_security", "secret_protection", "secret_scanning_push_protection"]
)
def test_documented_configuration_is_measured(monkeypatch, key):
    client = GitHubClient()
    monkeypatch.setattr(
        client,
        "_fetch_json",
        lambda url, params=None: (
            {
                "full_name": "OWNER/REPO",
                "security_and_analysis": {key: {"status": "enabled"}},
            }
            if url.endswith("/repos/owner/repo")
            else {}
        ),
    )
    monkeypatch.setattr(
        client, "get_secret_scanning_alert_count", lambda *a: {"available": False}
    )
    monkeypatch.setattr(
        client, "get_code_scanning_alert_count", lambda *a: {"available": False}
    )
    result = load_github_security(SimpleNamespace(full_name="owner/repo"), client)
    assert result["security_and_analysis_available"] is True
    assert result["security_and_analysis_target"] == "owner/repo"
    assert result["security_and_analysis"][key]["status"] == "enabled"


def test_unsupported_configuration_is_not_affirmative(monkeypatch):
    analysis = {
        "invented_control": {"status": "enabled"},
        "secret_scanning": {"status": "invalid"},
    }
    assert not measured_configuration(analysis)
    client = GitHubClient()
    monkeypatch.setattr(
        client,
        "_fetch_json",
        lambda url, params=None: (
            {"full_name": "owner/repo", "security_and_analysis": analysis}
            if url.endswith("/repos/owner/repo")
            else {}
        ),
    )
    monkeypatch.setattr(
        client, "get_secret_scanning_alert_count", lambda *a: {"available": False}
    )
    monkeypatch.setattr(
        client, "get_code_scanning_alert_count", lambda *a: {"available": False}
    )
    result = load_github_security(SimpleNamespace(full_name="owner/repo"), client)
    assert result["security_and_analysis_available"] is False
    assert result["security_and_analysis"] == {}


def test_repository_identity_rejects_unicode_casefold_confusables():
    assert same_repository("OWNER/REPO", "owner/repo")
    assert not same_repository("owner/K", "owner/k")
    assert not same_repository("owner/k", "owner/K")
    assert not valid_sbom_document(document([], "owner/K"), "owner/k")


@pytest.mark.parametrize(
    ("packages", "valid"),
    [
        ([], True),
        ([{"name": "example"}], True),
        ([{}], False),
        ([{"name": ""}], False),
        ([{"name": "  "}], False),
        ([{"name": 1}], False),
        ([None], False),
    ],
)
def test_sbom_requires_named_packages(monkeypatch, packages, valid):
    client = GitHubClient()
    monkeypatch.setattr(client, "_fetch_json", lambda *a: {"sbom": document(packages)})
    result = client.get_sbom_exportability("owner", "repo")
    assert result["available"] is valid
    assert valid_sbom_document(document(packages), "owner/repo") is valid
    if valid:
        assert result["package_count"] == len(packages)


@pytest.mark.parametrize(("count", "status"), [(0, "enabled"), (2, "alerts-open")])
def test_secret_scan_observation_precedes_configuration(count, status):
    client = SimpleNamespace(
        get_repo_security_and_analysis=lambda *args: {
            "available": True,
            "data": {
                "full_name": "owner/repo",
                "security_and_analysis": {"secret_scanning": {"status": "enabled"}},
            },
        },
        get_secret_scanning_alert_count=lambda *args: {
            "available": True,
            "open_alerts": count,
        },
        get_code_scanning_alert_count=lambda *args: {"available": False},
        get_sbom_exportability=lambda *args: {"available": False, "http_status": 404},
    )
    result = load_github_security(SimpleNamespace(full_name="owner/repo"), client)
    assert result["secret_scanning_status"] == status
    assert result["secret_scanning_alerts"] == count
    assert result["dependency_graph_enabled"] is None
    assert result["dependency_graph_status"] == "unavailable"
    assert result["sbom_exportable"] is None
    assert result["sbom_status"] == "unavailable"


def test_unavailable_configuration_is_not_used_as_evidence():
    client = SimpleNamespace(
        get_repo_security_and_analysis=lambda *args: {
            "available": False,
            "data": {
                "full_name": "owner/repo",
                "security_and_analysis": {"secret_scanning": {"status": "enabled"}},
            },
        },
        get_secret_scanning_alert_count=lambda *args: {"available": False},
        get_code_scanning_alert_count=lambda *args: {"available": False},
        get_sbom_exportability=lambda *args: {"available": False, "http_status": 404},
    )
    result = load_github_security(SimpleNamespace(full_name="owner/repo"), client)
    assert result["security_and_analysis"] == {}
    assert result["security_and_analysis_available"] is False
    assert result["secret_scanning_status"] == "unavailable"
    assert result["provider_available"] is False


@pytest.mark.parametrize(
    "key",
    [
        "secret_scanning_ai_detection",
        "secret_scanning_non_provider_patterns",
        "secret_scanning_delegated_alert_dismissal",
        "secret_scanning_delegated_bypass",
    ],
)
def test_documented_setting_is_independent_evidence(key):
    client = SimpleNamespace(
        get_repo_security_and_analysis=lambda *args: {
            "available": True,
            "data": {
                "full_name": "owner/repo",
                "security_and_analysis": {key: {"status": "disabled"}},
            },
        },
        get_secret_scanning_alert_count=lambda *args: {"available": False},
        get_code_scanning_alert_count=lambda *args: {"available": False},
        get_sbom_exportability=lambda *args: {"available": False, "http_status": 404},
    )
    result = load_github_security(SimpleNamespace(full_name="owner/repo"), client)
    assert result["provider_available"] is True
    assert result["security_and_analysis"] == {key: {"status": "disabled"}}


def test_mixed_documented_configuration_retained(monkeypatch):
    settings = {
        key: {"status": "enabled" if index % 2 else "disabled"}
        for index, key in enumerate(
            [
                "advanced_security",
                "code_security",
                "secret_protection",
                "code_scanning",
                "secret_scanning",
                "secret_scanning_push_protection",
                "secret_scanning_ai_detection",
                "secret_scanning_non_provider_patterns",
                "secret_scanning_delegated_alert_dismissal",
                "secret_scanning_delegated_bypass",
                "dependabot_security_updates",
                "dependabot_alerts",
                "private_vulnerability_reporting",
            ]
        )
    }
    client = SimpleNamespace(
        get_repo_security_and_analysis=lambda *args: {
            "available": True,
            "data": {"full_name": "owner/repo", "security_and_analysis": settings},
        },
        get_secret_scanning_alert_count=lambda *args: {"available": False},
        get_code_scanning_alert_count=lambda *args: {"available": False},
        get_sbom_exportability=lambda *args: {"available": False},
    )
    result = load_github_security(SimpleNamespace(full_name="owner/repo"), client)
    assert result["security_and_analysis"] == settings


def stub_endpoint_fetch(monkeypatch, client, fetch):
    monkeypatch.setattr(client, "_fetch_json", fetch)

    def request(url, params=None):
        return SimpleNamespace(
            status_code=200, headers={}, json=lambda: fetch(url, params)
        )

    monkeypatch.setattr(client, "_scanner_request", request)


@pytest.mark.parametrize("scanner", ["secret_scanning", "code_scanning"])
@pytest.mark.parametrize("count", [0, 2])
def test_disabled_configuration_and_actual_alert_response(monkeypatch, scanner, count):
    client = GitHubClient()

    def fetch(url, params=None):
        if url.endswith("/repos/owner/repo"):
            return {
                "full_name": "owner/repo",
                "security_and_analysis": {scanner: {"status": "disabled"}},
            }
        if url.endswith("/" + scanner.replace("_", "-") + "/alerts"):
            return [
                {"number": n + 1, "state": "open", "rule": {"severity": "warning"}}
                for n in range(count)
            ]
        return {}

    stub_endpoint_fetch(monkeypatch, client, fetch)
    result = load_github_security(SimpleNamespace(full_name="owner/repo"), client)
    assert result[scanner + "_status"] == ("alerts-open" if count else "disabled")
    assert result[scanner + "_alerts"] == count


@pytest.mark.parametrize(
    "response", [{}, None, [None], [{}], [{"number": 1, "state": "closed"}]]
)
@pytest.mark.parametrize("scanner", ["secret_scanning", "code_scanning"])
def test_malformed_scanner_response_is_not_empty_evidence(
    monkeypatch, scanner, response
):
    client = GitHubClient()

    def fetch(url, params=None):
        return (
            response
            if url.endswith("/" + scanner.replace("_", "-") + "/alerts")
            else {}
        )

    stub_endpoint_fetch(monkeypatch, client, fetch)
    result = load_github_security(SimpleNamespace(full_name="owner/repo"), client)
    assert result[scanner + "_status"] == "unavailable"
    assert result[scanner + "_alerts"] is None
    assert result["provider_available"] is False


@pytest.mark.parametrize("scanner", ["secret_scanning", "code_scanning"])
def test_valid_empty_scanner_response_establishes_enabled(monkeypatch, scanner):
    client = GitHubClient()
    stub_endpoint_fetch(
        monkeypatch,
        client,
        lambda url, params=None: (
            [] if url.endswith("/" + scanner.replace("_", "-") + "/alerts") else {}
        ),
    )
    result = load_github_security(SimpleNamespace(full_name="owner/repo"), client)
    assert result[scanner + "_status"] == "enabled"
    assert result[scanner + "_alerts"] == 0
    assert result["provider_available"] is True


@pytest.mark.parametrize("error", ["timeout", "connection", "json"])
def test_sbom_transport_failure_preserves_configuration(monkeypatch, error):
    import requests

    client = GitHubClient()

    def fetch(url, params=None):
        if url.endswith("/repos/owner/repo"):
            return {
                "full_name": "owner/repo",
                "security_and_analysis": {"secret_scanning": {"status": "disabled"}},
            }
        if url.endswith("/dependency-graph/sbom"):
            if error == "timeout":
                raise requests.Timeout("timeout")
            if error == "connection":
                raise requests.ConnectionError("connection")
            raise requests.exceptions.JSONDecodeError("bad JSON", "", 0)
        return {}

    stub_endpoint_fetch(monkeypatch, client, fetch)
    result = load_github_security(SimpleNamespace(full_name="owner/repo"), client)
    assert result["security_and_analysis_available"] is True
    assert result["secret_scanning_status"] == "disabled"
    assert result["sbom_exportable"] is None
    assert result["sbom_status"] == "unavailable"


@pytest.mark.parametrize("scanner", ["secret_scanning", "code_scanning"])
def test_partial_positive_remains_observed_with_disabled_configuration(
    monkeypatch, scanner
):
    client = GitHubClient()

    def fetch(url, params=None):
        if url.endswith("/repos/owner/repo"):
            return {
                "full_name": "owner/repo",
                "security_and_analysis": {scanner: {"status": "disabled"}},
            }
        if url.endswith("/" + scanner.replace("_", "-") + "/alerts"):
            return [{"number": 1, "state": "open", "rule": {"severity": "warning"}}, {}]
        return {}

    stub_endpoint_fetch(monkeypatch, client, fetch)
    result = load_github_security(SimpleNamespace(full_name="owner/repo"), client)
    assert result[scanner + "_status"] == "alerts-open"
    assert result[scanner + "_alerts"] is None
    assert result[scanner + "_observed_alerts"] == 1
    assert result[scanner + "_alerts_complete"] is False


@pytest.mark.parametrize("scanner", ["secret_scanning", "code_scanning"])
def test_missing_alert_state_cannot_override_disabled_configuration(
    monkeypatch, scanner
):
    client = GitHubClient()

    def fetch(url, params=None):
        if url.endswith("/repos/owner/repo"):
            return {
                "full_name": "owner/repo",
                "security_and_analysis": {scanner: {"status": "disabled"}},
            }
        if url.endswith("/" + scanner.replace("_", "-") + "/alerts"):
            return [{"number": 1, "rule": {"severity": "note"}}]
        return {}

    stub_endpoint_fetch(monkeypatch, client, fetch)
    result = load_github_security(SimpleNamespace(full_name="owner/repo"), client)
    assert result[scanner + "_status"] == "disabled"
    assert result[scanner + "_alerts"] is None


@pytest.mark.parametrize("severity", [None, "unexpected"])
def test_unclassified_code_alert_is_never_described_as_note(severity, monkeypatch):
    from github_repo_auditor.security_intelligence import (
        _build_security_recommendations,
    )

    client = GitHubClient()

    def fetch(url, params=None):
        if url.endswith("/code-scanning/alerts"):
            return [{"number": 1, "state": "open", "rule": {"severity": severity}}]
        return {}

    stub_endpoint_fetch(monkeypatch, client, fetch)
    metadata = SimpleNamespace(full_name="owner/repo", private=True)
    result = load_github_security(metadata, client)
    assert result["code_scanning_alerts"] == 1
    assert result["code_scanning_unclassified_alerts"] == 1
    assert result["code_scanning_note_alerts"] == 0
    recs = _build_security_recommendations({}, result, {}, metadata)
    rec = next(r for r in recs if r["key"] == "review-code-scanning-alerts")
    assert "unclassified" in rec["why"]
    assert "note-level" not in rec["why"]


def test_disabled_code_scanning_is_scored_and_recommended(monkeypatch):
    from github_repo_auditor.security_intelligence import (
        _build_security_recommendations,
        _github_provider_score,
    )

    client = GitHubClient()

    def fetch(url, params=None):
        if url.endswith("/repos/owner/repo"):
            return {
                "full_name": "owner/repo",
                "security_and_analysis": {"code_scanning": {"status": "disabled"}},
            }
        return [] if url.endswith("/code-scanning/alerts") else {}

    stub_endpoint_fetch(monkeypatch, client, fetch)
    metadata = SimpleNamespace(full_name="owner/repo", private=True)
    disabled = load_github_security(metadata, client)
    unavailable = {
        **disabled,
        "code_scanning_status": "unavailable",
        "security_and_analysis": {},
    }
    assert disabled["code_scanning_status"] == "disabled"
    assert _github_provider_score(disabled) < _github_provider_score(unavailable)
    keys = {
        r["key"] for r in _build_security_recommendations({}, disabled, {}, metadata)
    }
    assert "enable-codeql-default-setup" in keys
    keys = {
        r["key"] for r in _build_security_recommendations({}, unavailable, {}, metadata)
    }
    assert "enable-codeql-default-setup" not in keys


@pytest.mark.parametrize("status", ["enabled", "disabled"])
def test_validity_checks_alone_are_measured(status):
    client = SimpleNamespace(
        get_repo_security_and_analysis=lambda *args: {
            "available": True,
            "data": {
                "full_name": "owner/repo",
                "security_and_analysis": {
                    "secret_scanning_validity_checks": {"status": status}
                },
            },
        },
        get_secret_scanning_alert_count=lambda *args: {"available": False},
        get_code_scanning_alert_count=lambda *args: {"available": False},
        get_sbom_exportability=lambda *args: {"available": False},
    )
    result = load_github_security(SimpleNamespace(full_name="owner/repo"), client)
    assert result["provider_available"] is True
    assert (
        result["security_and_analysis"]["secret_scanning_validity_checks"]["status"]
        == status
    )
