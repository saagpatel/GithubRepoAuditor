"""Coverage counts require distinct identities and resolved availability."""

import pytest

from github_repo_auditor.portfolio_intelligence import (
    build_portfolio_security_posture,
    historical_scanner_observations,
    saved_provider_coverage,
    saved_scanner_total,
)
from github_repo_auditor.reporter import write_markdown_report
from tests.test_portfolio_alert_completeness import audit
from tests.test_reporter import _make_report


def saved(*items):
    return {
        "repos_audited": len(items),
        "audits": [
            {"metadata": vars(item.metadata), "security_posture": item.security_posture}
            for item in items
        ],
        "security_posture": build_portfolio_security_posture(list(items)),
    }


@pytest.mark.parametrize(
    "identity",
    [
        "owner/example",
        "Owner/EXAMPLE",
        None,
        "example",
        "other/another",
        " owner/example",
    ],
)
def test_no_arithmetic_without_distinct_qualified_identities(identity):
    a, b = audit(1, 0), audit(1, 0, "other")
    b.metadata.full_name = identity
    report = saved(a, b)
    posture = report["security_posture"]
    assert posture["open_alerts"]["code_scanning"] is None
    assert posture["provider_coverage"]["github"]["available_repos"] is None
    posture["provider_coverage"]["github"]["available_repos"] = 2
    posture["open_alerts"]["code_scanning"] = 2
    assert saved_provider_coverage(report, "github") is None
    assert saved_scanner_total(report, "code_scanning") is None
    for item in (a, b):
        del item.security_posture["github"]["code_scanning_alerts_complete"]
    assert historical_scanner_observations(report, "code_scanning") is None


@pytest.mark.parametrize("name", ["github", "scorecard"])
@pytest.mark.parametrize(
    "other, expected",
    [
        ({"available": False, "provider_available": False}, 1),
        ({"available": False, "provider_available": True}, None),
        ({"available": True, "provider_available": False}, None),
        ({}, None),
        (None, None),
    ],
)
def test_coverage_requires_known_unavailability(name, other, expected):
    a, b = audit(1, 0), audit(1, 0, "other")
    a.security_posture["scorecard"] = {"available": True, "score": 0}
    b.security_posture[name] = other
    report = saved(a, b)
    entry = report["security_posture"]["provider_coverage"][name]
    assert entry["available_repos"] == expected
    entry["available_repos"] = 1
    assert saved_provider_coverage(report, name) == expected
    b.security_posture["providers"] = {name: {"available": True}}
    assert saved_provider_coverage(report, name) is None


@pytest.mark.parametrize("aggregate", [{}, None, "missing"])
def test_markdown_details_and_missing_summary(tmp_path, aggregate):
    report = _make_report()
    item = audit(0, 3)
    provider = item.security_posture["github"]
    report.audits[0].security_posture = item.security_posture
    report.security_posture = build_portfolio_security_posture(report.audits)
    if aggregate == "missing":
        del report.security_posture["open_alerts"]
    else:
        report.security_posture["open_alerts"] = aggregate

    def render():
        return write_markdown_report(report, tmp_path).read_text()

    current = render()
    assert "Open alerts: code scanning Unknown, secret scanning Unknown" in current
    assert (
        "GitHub controls: code scanning enabled, secret scanning alerts-open" in current
    )
    provider["security_and_analysis"] = {"secret_scanning": {"status": "disabled"}}
    inconsistent = render()
    assert (
        "GitHub controls: code scanning enabled, secret scanning Unknown"
        in inconsistent
    )
    assert "secret scanning alerts-open" not in inconsistent
    del provider["security_and_analysis"]
    del provider["secret_scanning_alerts_complete"]
    legacy = render()
    assert (
        "GitHub controls: code scanning enabled, secret scanning 3 historical observations (total unverified)"
        in legacy
    )
    assert "secret scanning alerts-open" not in legacy


def test_review_pack_does_not_present_unverified_coverage(tmp_path):
    from tests.test_review_pack import _make_report as make_pack
    from github_repo_auditor.review_pack import export_review_pack

    report = make_pack()
    report["security_posture"] = {
        "provider_coverage": {"github": {"available_repos": 1, "total_repos": 1}}
    }
    content = export_review_pack(report, tmp_path)["review_pack_path"].read_text()
    assert "GitHub coverage: Unknown/Unknown" in content
