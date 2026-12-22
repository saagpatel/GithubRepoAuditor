"""Saved GitHub evidence must not be presented as another repository's evidence."""

import pytest

from github_repo_auditor.portfolio_intelligence import (
    build_portfolio_security_posture,
    historical_scanner_observations,
    saved_provider_coverage,
    saved_scanner_total,
)
from github_repo_auditor.reporter import write_markdown_report
from github_repo_auditor.web_export import _security_overview_section
from tests.test_reporter import _make_report


def report_with_target(target):
    report = _make_report()
    github = {
        "provider_available": True,
        "security_and_analysis_available": True,
        "security_and_analysis": {"code_scanning": {"status": "enabled"}},
        "code_scanning_status": "alerts-open",
        "code_scanning_alerts": 3,
        "secret_scanning_status": "unavailable",
    }
    if target != "absent":
        github["security_and_analysis_target"] = target
    report.audits[0].security_posture = {"github": github}
    report.security_posture = build_portfolio_security_posture(report.audits)
    return report


@pytest.mark.parametrize("target", ["other/repo", "", False, "user/other"])
def test_explicit_conflicting_target_never_displays_as_own(tmp_path, target):
    report = report_with_target(target)
    data = report.to_dict()
    assert historical_scanner_observations(data, "code_scanning") is None
    assert saved_provider_coverage(data, "github") is None
    assert saved_scanner_total(data, "code_scanning") is None
    markdown = write_markdown_report(report, tmp_path).read_text()
    html = _security_overview_section(data)
    assert "3 historical observations" not in markdown + html
    assert "GitHub controls: Unknown" in markdown


@pytest.mark.parametrize("target", ["absent", None])
def test_untargeted_legacy_count_is_history_without_configuration_claim(
    tmp_path, target
):
    report = report_with_target(target)
    data = report.to_dict()
    assert historical_scanner_observations(data, "code_scanning") == 3
    assert saved_scanner_total(data, "code_scanning") is None
    markdown = write_markdown_report(report, tmp_path).read_text()
    assert "3 historical observations (total unverified)" in markdown
    assert "configured enabled" not in markdown
    assert "3 historical observations (total unverified)" in _security_overview_section(
        data
    )


def test_missing_target_configuration_alone_cannot_certify_coverage(tmp_path):
    report = report_with_target("absent")
    github = report.audits[0].security_posture["github"]
    github["code_scanning_alerts"] = None
    github["code_scanning_status"] = "enabled"
    report.security_posture = build_portfolio_security_posture(report.audits)
    data = report.to_dict()
    assert saved_provider_coverage(data, "github") is None
    assert saved_scanner_total(data, "code_scanning") is None
    assert (
        "code scanning enabled"
        not in write_markdown_report(report, tmp_path).read_text()
    )
