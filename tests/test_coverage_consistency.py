"""Fresh and saved portfolio totals use the same attributed evidence."""

from types import SimpleNamespace

import pytest

from github_repo_auditor.portfolio_intelligence import (
    build_portfolio_security_posture,
    saved_provider_coverage,
    saved_scanner_total,
    sbom_status_label,
)


def document(name="owner/example"):
    return {
        "name": name,
        "SPDXID": "SPDXRef-DOCUMENT",
        "spdxVersion": "SPDX-2.3",
        "package_count": 0,
    }


def audit():
    github = {
        "available": True,
        "provider_available": True,
        "code_scanning_status": "enabled",
        "code_scanning_alerts": 0,
        "code_scanning_alerts_complete": True,
        "secret_scanning_status": "enabled",
        "secret_scanning_alerts": 0,
        "secret_scanning_alerts_complete": True,
    }
    return SimpleNamespace(
        metadata=SimpleNamespace(name="example", full_name="owner/example"),
        security_posture={"github": github},
    )


def saved(item):
    return {
        "repos_audited": 1,
        "audits": [
            {
                "metadata": vars(item.metadata),
                "security_posture": item.security_posture,
            }
        ],
        "security_posture": build_portfolio_security_posture([item]),
    }


@pytest.mark.parametrize("endpoint", ["configuration", "sbom"])
def test_wrong_target_blocks_fresh_and_saved_totals(endpoint):
    item = audit()
    github = item.security_posture["github"]
    if endpoint == "configuration":
        github.update(
            security_and_analysis_available=True,
            security_and_analysis={"secret_scanning": {"status": "enabled"}},
            security_and_analysis_target="other/example",
        )
    else:
        github.update(
            sbom_exportable=True,
            sbom_status="enabled",
            sbom_document=document("other/example"),
        )
    report = saved(item)
    aggregate = report["security_posture"]
    assert aggregate["provider_coverage"]["github"]["available_repos"] is None
    assert aggregate["open_alerts"] == {"code_scanning": None, "secret_scanning": None}
    aggregate["provider_coverage"]["github"]["available_repos"] = 1
    aggregate["open_alerts"] = {"code_scanning": 0, "secret_scanning": 0}
    assert saved_provider_coverage(report, "github") is None
    assert saved_scanner_total(report, "code_scanning") is None


@pytest.mark.parametrize("doc", [None, {}, {"name": "owner/example"}, document()])
def test_sbom_flags_require_document_for_current_success(doc):
    github = {
        "available": True,
        "provider_available": True,
        "sbom_exportable": True,
        "sbom_status": "enabled",
        "dependency_graph_enabled": True,
        "dependency_graph_status": "enabled",
        "sbom_document": doc,
    }
    expected = "enabled" if doc == document() else "Unknown"
    assert sbom_status_label(github) == expected
    item = audit()
    item.security_posture["github"] = github
    report = saved(item)
    assert report["security_posture"]["provider_coverage"]["github"][
        "available_repos"
    ] == (1 if expected == "enabled" else None)


@pytest.mark.parametrize("doc", [document(), document("other/example"), {}])
def test_unavailable_provider_cannot_certify_zero_with_sbom_document(doc):
    item = audit()
    item.security_posture["github"] = {
        "available": False,
        "provider_available": False,
        "sbom_document": doc,
        "sbom_exportable": False,
        "sbom_status": "not-configured",
    }
    report = saved(item)
    coverage = report["security_posture"]["provider_coverage"]["github"]
    assert coverage["available_repos"] is None
    coverage["available_repos"] = 0
    assert saved_provider_coverage(report, "github") is None


def test_matching_evidence_produces_same_fresh_and_saved_totals():
    item = audit()
    item.security_posture["github"].update(
        security_and_analysis_available=True,
        security_and_analysis={"secret_scanning": {"status": "enabled"}},
        security_and_analysis_target="OWNER/EXAMPLE",
        sbom_exportable=True,
        sbom_status="enabled",
        sbom_document=document(),
    )
    report = saved(item)
    assert report["security_posture"]["open_alerts"]["code_scanning"] == 0
    assert saved_provider_coverage(report, "github") == 1
    assert saved_scanner_total(report, "code_scanning") == 0
