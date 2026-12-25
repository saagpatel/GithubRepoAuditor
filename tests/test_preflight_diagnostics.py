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
    "summary", [{}, {"status": "ready", "warnings": 0, "blocking_errors": 0}]
)
def test_clean_or_absent_preflight(summary):
    assert preflight_diagnostics(summary) is None
    assert _preflight_section({"preflight_summary": summary}) == ""


def test_explicit_null_and_unreadable_rows_remain_visible(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert "Preflight summary is unreadable" in _preflight_section(
        {"preflight_summary": None}
    )
    assert _preflight_section({}) == ""
    summary = {
        "status": "ready",
        "blocking_errors": 0,
        "warnings": 0,
        "checks": [None, {"status": "ok", "severity": "error"}],
    }
    report = _make_report()
    report.preflight_summary = summary
    html = _preflight_section({"preflight_summary": summary})
    markdown = write_markdown_report(report, tmp_path).read_text()
    for output in (html, markdown):
        assert "Preflight check 1 is unreadable or inconsistent" in output
        assert "Preflight check 2 is unreadable or inconsistent" in output
    report.preflight_summary = None
    assert (
        "Preflight summary is unreadable"
        in write_markdown_report(report, tmp_path).read_text()
    )


@pytest.mark.parametrize("malformed", [False, True])
def test_summary_notice_and_surviving_details_are_visible(
    tmp_path, monkeypatch, malformed
):
    monkeypatch.chdir(tmp_path)
    checks = [None] * 9 if malformed else []
    checks.extend(
        {
            "status": "warning",
            "summary": f"Warning detail {i}",
            "details": f"Evidence detail {i}",
            "recommended_fix": "Review settings",
        }
        for i in range(7)
    )
    summary = {
        "status": "warning",
        "blocking_errors": 0,
        "warnings": 0,
        "checks": checks,
    }
    report = _make_report()
    report.preflight_summary = summary
    for output in (
        _preflight_section({"preflight_summary": summary}),
        write_markdown_report(report, tmp_path).read_text(),
    ):
        assert "checks or summary are unreadable or inconsistent" in output
        assert "Warning detail 0" in output
        assert "Warning detail 1" in output
        assert "Evidence detail 0" in output
        assert "Review settings" in output


def test_empty_rows_do_not_hide_usable_diagnostics(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    summary = {
        "status": "warning",
        "blocking_errors": 0,
        "warnings": 1,
        "checks": [{}] * 6
        + [{"status": "warning", "summary": 42, "details": "Useful warning evidence"}],
    }
    report = _make_report()
    report.preflight_summary = summary
    for output in (
        _preflight_section({"preflight_summary": summary}),
        write_markdown_report(report, tmp_path).read_text(),
    ):
        assert "Useful warning evidence" in output
        assert "unreadable or inconsistent" in output
        assert "Issue detected" not in output


def test_markdown_diagnostic_fields_are_literal(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    hostile = "Text\n\n# Heading\n![image](https://example.invalid/a.png)\n[link](https://example.invalid)"
    report = _make_report()
    report.preflight_summary = {
        "status": "warning",
        "blocking_errors": 0,
        "warnings": 1,
        "checks": [
            {
                "status": "warning",
                "summary": hostile,
                "category": hostile,
                "details": hostile,
                "recommended_fix": hostile,
            }
        ],
    }
    markdown = write_markdown_report(report, tmp_path).read_text()
    section = markdown.split("### Preflight Diagnostics", 1)[1].split("\n### ", 1)[0]
    assert "\n# Heading" not in section
    assert "![image](" not in section
    assert "[link](" not in section
    assert r"\# Heading" in section
    assert r"\!\[image\]\(" in section
    assert "example" in section and "Text" in section


def test_categories_do_not_displace_actionable_text(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    summary = {
        "status": "warning",
        "blocking_errors": 0,
        "warnings": 7,
        "checks": [{"status": "warning", "category": "notion"}] * 3
        + [{"status": "warning", "category": "unknown-category"}] * 3
        + [
            {
                "status": "warning",
                "summary": "   ",
                "details": "Useful warning",
                "recommended_fix": "Fix the warning",
            }
        ],
    }
    report = _make_report()
    report.preflight_summary = summary
    for output in (
        _preflight_section({"preflight_summary": summary}),
        write_markdown_report(report, tmp_path).read_text(),
    ):
        assert "Useful warning" in output
        assert "Fix the warning" in output
        assert "Issue detected" not in output
        assert "unreadable or inconsistent" in output


@pytest.mark.parametrize(
    "check,heading,detail,fix",
    [
        (
            {"summary": "  ", "details": " Details ", "recommended_fix": " Fix "},
            "Details",
            "",
            "Fix",
        ),
        (
            {
                "summary": "\n",
                "details": "  ",
                "key": " key ",
                "recommended_fix": " Fix ",
            },
            "key",
            "",
            "Fix",
        ),
        (
            {
                "summary": "  ",
                "details": "\n",
                "key": " ",
                "recommended_fix": " Fix only ",
            },
            "Fix only",
            "",
            "Fix only",
        ),
        (
            {
                "summary": " Summary ",
                "details": " Details ",
                "recommended_fix": " Fix ",
            },
            "Summary",
            "Details",
            "Fix",
        ),
    ],
)
def test_nonblank_fields_are_selected_consistently(
    tmp_path, monkeypatch, check, heading, detail, fix
):
    from github_repo_auditor.preflight_evidence import diagnostic_fields

    monkeypatch.chdir(tmp_path)
    assert diagnostic_fields(check) == (heading, detail, fix)
    summary = {
        "status": "warning",
        "blocking_errors": 0,
        "warnings": 1,
        "checks": [{**check, "status": "warning", "category": "  "}],
    }
    report = _make_report()
    report.preflight_summary = summary
    for output in (
        _preflight_section({"preflight_summary": summary}),
        write_markdown_report(report, tmp_path).read_text(),
    ):
        assert heading in output and fix in output
        if detail:
            assert detail in output
        assert "Issue detected" not in output


def test_markdown_sentence_ends_stay_readable_without_exposing_markup():
    from github_repo_auditor.reporter import _markdown_literal

    assert (
        _markdown_literal("Check settings. Try again.") == "Check settings. Try again."
    )
    assert _markdown_literal("1. Item") == r"1\. Item"
    assert _markdown_literal("www.example.invalid") == r"www\.example\.invalid"
