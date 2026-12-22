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
