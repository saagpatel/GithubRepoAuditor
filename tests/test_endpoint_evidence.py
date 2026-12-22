"""GitHub endpoint evidence survives reporting only when measured and attributed."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from github_repo_auditor.github_client import GitHubClient
from github_repo_auditor.portfolio_intelligence import (
    build_portfolio_security_posture,
    saved_provider_coverage,
)
from github_repo_auditor.security_intelligence import load_github_security


def document(name="owner/repo"):
    return {
        "name": name,
        "SPDXID": "SPDXRef-DOCUMENT",
        "spdxVersion": "SPDX-2.3",
        "packages": [],
    }


def client(monkeypatch, metadata, sbom):
    gh = GitHubClient.__new__(GitHubClient)

    def fetch(url):
        return {"sbom": sbom} if url.endswith("/dependency-graph/sbom") else metadata

    monkeypatch.setattr(gh, "_fetch_json", fetch)
    monkeypatch.setattr(
        gh, "get_code_scanning_alert_count", lambda *a: {"available": False}
    )
    monkeypatch.setattr(
        gh, "get_secret_scanning_alert_count", lambda *a: {"available": False}
    )
    return gh


def report(posture):
    return {
        "audits": [
            {
                "metadata": {"name": "repo", "full_name": "owner/repo"},
                "security_posture": posture,
            }
        ],
        "security_posture": {
            "provider_coverage": {"github": {"available_repos": 1, "total_repos": 1}}
        },
    }


def produced(monkeypatch, metadata, sbom):
    return load_github_security(
        SimpleNamespace(full_name="owner/repo"), client(monkeypatch, metadata, sbom)
    )


def wrapped(github):
    return {
        "github": github,
        "providers": {"github": {"available": github["provider_available"]}},
    }


@pytest.mark.parametrize("sbom", [None, {}, {"packages": []}, document("other/repo")])
def test_missing_configuration_and_invalid_sbom_do_not_certify(monkeypatch, sbom):
    github = produced(monkeypatch, {"full_name": "owner/repo"}, sbom)
    assert github["security_and_analysis_available"] is False
    assert github["sbom_exportable"] is None
    assert saved_provider_coverage(report(wrapped(github)), "github") is None


def test_visible_disabled_configuration_is_a_measured_read(monkeypatch):
    github = produced(
        monkeypatch,
        {
            "full_name": "owner/repo",
            "security_and_analysis": {"secret_scanning": {"status": "disabled"}},
        },
        None,
    )
    assert github["security_and_analysis_available"] is True
    assert saved_provider_coverage(report(wrapped(github)), "github") == 1
    other = report(wrapped(github))
    other["audits"][0]["metadata"] = {"name": "repo", "full_name": "other/repo"}
    assert saved_provider_coverage(other, "github") is None


def test_empty_spdx_packages_are_valid_and_bound_to_target(monkeypatch):
    github = produced(monkeypatch, {"full_name": "owner/repo"}, document())
    assert github["sbom_exportable"] is True
    assert github["sbom_document"]["package_count"] == 0
    assert saved_provider_coverage(report(wrapped(github)), "github") == 1
    stale = deepcopy(github)
    stale.pop("sbom_document")
    assert saved_provider_coverage(report(wrapped(stale)), "github") is None
    other = report(wrapped(github))
    other["audits"][0]["metadata"] = {"name": "repo", "full_name": "other/repo"}
    assert saved_provider_coverage(other, "github") is None


def test_portfolio_producer_uses_validated_endpoint(monkeypatch):
    github = produced(monkeypatch, {"full_name": "owner/repo"}, document())
    audit = SimpleNamespace(
        metadata=SimpleNamespace(name="repo", full_name="owner/repo"),
        security_posture=wrapped(github),
    )
    result = build_portfolio_security_posture([audit])
    assert result["provider_coverage"]["github"]["available_repos"] == 1
