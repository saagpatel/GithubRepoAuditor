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
