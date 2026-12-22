"""Preflight diagnostics remain visible when saved evidence is incomplete."""

import pytest

from github_repo_auditor.report_enrichment import preflight_diagnostics
from github_repo_auditor.reporter import write_markdown_report
from github_repo_auditor.web_export import _preflight_section
from tests.test_reporter import _make_report


@pytest.mark.parametrize(
    "summary,errors,warnings",
    [
        ({"status": "blocked", "blocking_errors": 0, "warnings": 0}, "0", "0"),
        ({"status": "blocked", "blocking_errors": None, "warnings": 2}, "Unknown", "2"),
        ({"status": "warning", "blocking_errors": True}, "Unknown", "Unknown"),
        (["invalid"], "Unknown", "Unknown"),
    ],
)
def test_saved_preflight_diagnostics_in_both_outputs(
    tmp_path, monkeypatch, summary, errors, warnings
):
    monkeypatch.chdir(tmp_path)
    report = _make_report()
    report.preflight_summary = summary
    html = _preflight_section({"preflight_summary": summary})
    markdown = write_markdown_report(report, tmp_path).read_text()
    assert f"<strong>Errors:</strong> {errors}" in html
    assert f"<strong>Warnings:</strong> {warnings}" in html
    assert f"Errors: {errors} | Warnings: {warnings}" in markdown


def test_recorded_checks_survive_zero_counts(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    summary = {
        "status": "ready",
        "blocking_errors": 0,
        "warnings": 0,
        "checks": [None, {"category": "setup", "summary": "Review required"}],
    }
    report = _make_report()
    report.preflight_summary = summary
    assert "Review required" in _preflight_section({"preflight_summary": summary})
    assert "Review required" in write_markdown_report(report, tmp_path).read_text()


@pytest.mark.parametrize(
    "summary", [None, {}, {"status": "ready", "warnings": 0, "blocking_errors": 0}]
)
def test_clean_or_absent_preflight(summary):
    assert preflight_diagnostics(summary) is None
    assert _preflight_section({"preflight_summary": summary}) == ""
