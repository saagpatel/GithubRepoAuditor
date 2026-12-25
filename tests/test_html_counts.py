"""Saved counts must remain text-safe in the rendered dashboard."""

from html.parser import HTMLParser

import pytest

from github_repo_auditor.web_export import _render_html


class Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)


@pytest.mark.parametrize("value", ["<mark>unsafe</mark>", -1, True, None, 1.5, 2**64])
def test_saved_counts_do_not_become_markup(tmp_path, monkeypatch, value):
    monkeypatch.chdir(tmp_path)
    report = {
        "audits": [],
        "language_trends": [{"language": "Sample", "current_count": value}],
        "repos_audited": value,
        "tier_distribution": {"shipped": value, "functional": 1},
        "preflight_summary": {"warnings": value, "blocking_errors": 1},
        "operator_summary": {"counts": {"blocked": value, "urgent": value}},
        "campaign_summary": {"action_count": value},
        "writeback_preview": {
            "github_projects": {"project_number": value, "item_count": value},
            "repos": [{"repo": "example", "github_project_field_count": value}],
        },
    }
    html = _render_html(report, trend_data=[])
    parser = Tags()
    parser.feed(html)
    assert "mark" not in parser.tags
    assert "Unknown repos audited" in html
    assert 'Sample</td><td class="num">Unknown</td>' in html
    assert "<strong>Blocked:</strong> Unknown" in html
    assert "#Unknown, Unknown items" in html
    assert "<strong>Errors:</strong> 1 | <strong>Warnings:</strong> Unknown" in html


def test_valid_counts_remain_visible(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    html = _render_html(
        {
            "audits": [],
            "language_trends": [{"language": "Sample", "current_count": 0}],
            "repos_audited": 3,
            "campaign_summary": {"action_count": 2},
            "writeback_preview": {
                "github_projects": {"project_number": 7, "item_count": 4}
            },
        },
        trend_data=[],
    )
    assert "3 repos audited" in html
    assert 'Sample</td><td class="num">0</td>' in html
    assert "#7, 4 items" in html


@pytest.mark.parametrize("invalid", [-1, False, 0.0, "<script>bad</script>"])
def test_invalid_counts_remain_unknown_in_rendered_summaries(invalid):
    from github_repo_auditor.web_export import _render_html

    data = {
        "audits": [],
        "operator_summary": {"counts": {"blocked": invalid}},
        "preflight_summary": {
            "warnings": invalid,
            "blocking_errors": 0,
            "checks": [{"category": "setup", "summary": "Check retained"}],
        },
        "language_trends": [],
    }
    html = _render_html(data, trend_data=[])
    assert "Unknown blocked" in html
    assert "Preflight Diagnostics" in html
    assert "Check retained" in html
    assert "<strong>Warnings:</strong> Unknown" in html
    assert "<script>bad</script>" not in html


def test_preflight_missing_counts_keep_diagnostics():
    from github_repo_auditor.web_export import _preflight_section

    summary = {"status": "blocked", "checks": [{"summary": "Manual check retained"}]}
    html = _preflight_section({"preflight_summary": summary})
    assert "Manual check retained" in html
    assert (
        "<strong>Errors:</strong> Unknown | <strong>Warnings:</strong> Unknown" in html
    )
    assert (
        _preflight_section({"preflight_summary": {"warnings": 0, "blocking_errors": 0}})
        == ""
    )


@pytest.mark.parametrize("counts", [None, [], ["blocked"], "bad", 0, True, {}])
def test_malformed_count_container_preserves_dashboard(counts, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    html = _render_html(
        {
            "audits": [],
            "language_trends": [],
            "operator_summary": {"counts": counts},
            "run_change_summary": "Saved run",
            "run_change_counts": counts,
        },
        trend_data=[],
    )
    for label in (
        "Blocked",
        "Urgent",
        "Ready",
        "Deferred",
        "Improving",
        "Regressing",
        "Promotions",
        "Demotions",
    ):
        assert f"<strong>{label}:</strong> Unknown" in html
    assert "Unknown blocked" in html


@pytest.mark.parametrize("counts", [None, ["invalid"]])
def test_invalid_containers_do_not_hide_diagnostics(counts, tmp_path, monkeypatch):
    from github_repo_auditor.reporter import write_markdown_report
    from tests.test_reporter import _make_report

    monkeypatch.chdir(tmp_path)
    data = {
        "audits": [],
        "operator_summary": counts,
        "tier_distribution": counts,
        "language_trends": [],
    }
    html = _render_html(data, trend_data=[])
    assert "<strong>Blocked:</strong> Unknown" in html
    assert "<h2>Tier Distribution</h2><p>Unknown</p>" in html
    report = _make_report()
    report.operator_summary = {"counts": counts}
    report.run_change_counts = counts
    report.preflight_summary = {
        "status": "blocked",
        "checks": [{"summary": "Diagnostic remains visible"}],
    }
    content = write_markdown_report(report, tmp_path).read_text()
    assert "Blocked: Unknown" in content
    assert "Unknown improvements" in content
    assert "Errors: Unknown | Warnings: Unknown" in content
    assert "Diagnostic remains visible" in content


@pytest.mark.parametrize(
    "diff,label",
    [(None, "Unknown"), ({"score_improvements": [{"name": "example"}]}, "1")],
)
def test_empty_counts_use_same_comparison_in_both_reports(
    tmp_path, monkeypatch, diff, label
):
    from github_repo_auditor.reporter import write_markdown_report
    from tests.test_reporter import _make_report

    monkeypatch.chdir(tmp_path)
    report = _make_report()
    report.preflight_summary = "invalid"
    report.run_change_counts = {}
    report.run_change_summary = "Saved comparison"
    html = _render_html(report.to_dict(), trend_data=[], diff_data=diff)
    markdown = write_markdown_report(report, tmp_path, diff_data=diff).read_text()
    assert f"<strong>Improving:</strong> {label}" in html
    assert f"{label} improvements" in markdown
    for output in (markdown, html):
        assert "Preflight summary is unreadable" in output


def test_incomplete_comparison_never_invents_a_clean_summary(tmp_path, monkeypatch):
    from github_repo_auditor.reporter import write_markdown_report
    from tests.test_reporter import _make_report

    monkeypatch.chdir(tmp_path)
    report = _make_report()
    report.run_change_counts = {}
    report.run_change_summary = ""
    diff = {"average_score_delta": 0.1}
    html = _render_html(report.to_dict(), trend_data=[], diff_data=diff)
    markdown = write_markdown_report(report, tmp_path, diff_data=diff).read_text()
    for output in (html, markdown):
        assert "incomplete change counts" in output
        assert "0 meaningful improvements" not in output
        assert "0 promotions" not in output


@pytest.mark.parametrize(
    "comparison",
    [None, {"score_improvements": [], "score_regressions": [], "tier_changes": []}],
)
def test_real_producer_baseline_state_in_both_renderers(
    tmp_path, monkeypatch, comparison
):
    from github_repo_auditor.report_enrichment import (
        build_run_change_counts,
        build_run_change_summary,
    )
    from github_repo_auditor.reporter import write_markdown_report
    from tests.test_reporter import _make_report

    monkeypatch.chdir(tmp_path)
    report = _make_report()
    report.run_change_counts = build_run_change_counts(comparison)
    report.run_change_summary = build_run_change_summary(comparison)
    html = _render_html(report.to_dict(), trend_data=[])
    markdown = write_markdown_report(report, tmp_path).read_text()
    expected = "Unknown" if comparison is None else "0"
    assert f"<strong>Improving:</strong> {expected}" in html
    assert f"{expected} improvements" in markdown


def test_supplied_diff_overrides_saved_first_run_in_all_panels(tmp_path, monkeypatch):
    from github_repo_auditor.report_enrichment import (
        build_run_change_counts,
        build_run_change_summary,
        build_weekly_review_pack,
    )
    from github_repo_auditor.reporter import write_markdown_report
    from tests.test_reporter import _make_report

    monkeypatch.chdir(tmp_path)
    report = _make_report()
    report.operator_summary = {"headline": "Review"}
    report.run_change_counts = build_run_change_counts(None)
    report.run_change_summary = build_run_change_summary(None)
    diff = {
        "score_improvements": [{"name": "example"}],
        "score_regressions": [],
        "tier_changes": [],
        "average_score_delta": 0.1,
    }
    pack = build_weekly_review_pack(report.to_dict(), diff)
    assert "1 meaningful improvements" in pack["run_change_summary"]
    html = _render_html(report.to_dict(), trend_data=[], diff_data=diff)
    markdown = write_markdown_report(report, tmp_path, diff_data=diff).read_text()
    assert html.count("1 meaningful improvements") >= 2
    assert "1 improvements" in markdown
    for output in (html, markdown, pack["run_change_summary"]):
        assert "No prior baseline" not in output
        assert "No significant changes" not in output


def test_malformed_outer_summary_keeps_diagnostics(tmp_path, monkeypatch):
    from github_repo_auditor.reporter import write_markdown_report
    from tests.test_reporter import _make_report

    monkeypatch.chdir(tmp_path)
    report = _make_report()
    report.operator_summary = ["invalid"]
    report.preflight_summary = {
        "status": "blocked",
        "checks": [{"summary": "Diagnostic remains visible"}],
    }
    html = _render_html(report.to_dict(), trend_data=[])
    markdown = write_markdown_report(report, tmp_path).read_text()
    assert (
        "Diagnostic remains visible" in html
        and "Diagnostic remains visible" in markdown
    )
    assert (
        "<strong>Blocked:</strong> Unknown" in html and "Blocked: Unknown" in markdown
    )
    assert report.operator_summary == ["invalid"]


@pytest.mark.parametrize("present,expected", [(False, "Unknown"), (True, "0")])
def test_missing_audited_count_is_distinct_from_zero(present, expected):
    data = {"audits": [], "language_trends": []}
    if present:
        data["repos_audited"] = 0
    assert f"{expected} repos audited" in _render_html(data, trend_data=[])


@pytest.mark.parametrize(
    "delta,expected", [(None, "Unknown"), (0.0, "+0.000"), (0.125, "+0.125")]
)
def test_comparison_delta_is_measured_or_unknown(
    tmp_path, monkeypatch, delta, expected
):
    from github_repo_auditor.reporter import write_markdown_report
    from tests.test_reporter import _make_report

    monkeypatch.chdir(tmp_path)
    report = _make_report()
    comparison = {"score_improvements": [], "score_regressions": [], "tier_changes": []}
    if delta is not None:
        comparison["average_score_delta"] = delta
    html = _render_html(report.to_dict(), trend_data=[], diff_data=comparison)
    markdown = write_markdown_report(report, tmp_path, diff_data=comparison).read_text()
    assert f"Average score delta:</strong> {expected}" in html
    assert f"Average score delta:* {expected}" in markdown
    for output in (html, markdown):
        assert "No prior baseline" not in output


def test_embedded_comparison_is_used_by_all_panels():
    from github_repo_auditor.report_enrichment import build_weekly_review_pack

    data = {
        "audits": [],
        "language_trends": [],
        "operator_summary": {"headline": "Review"},
        "run_change_summary": "Saved comparison",
        "run_change_counts": {"score_improvements": 3},
        "diff_data": {
            "score_improvements": [{}],
            "score_regressions": [],
            "tier_changes": [],
        },
    }
    assert (
        "1 meaningful improvements"
        in build_weekly_review_pack(data)["run_change_summary"]
    )
    html = _render_html(data, trend_data=[])
    assert html.count("1 meaningful improvements") >= 3
    assert "Saved comparison" not in html


def test_counts_only_summary_and_headline_are_honest():
    from github_repo_auditor.report_enrichment import displayed_change_summary

    assert "incomplete change counts" in displayed_change_summary(
        {"run_change_counts": {"score_improvements": 3}}, None
    )
    for count, label in [(None, "Unknown"), (0, "0")]:
        data = {"audits": [], "language_trends": []}
        if count is not None:
            data["repos_audited"] = count
        html = _render_html(data, trend_data=[])
        assert f"{label} repos audited" in html
        assert f"across {label} audited repos" in html


def test_empty_lens_comparison_is_measured():
    from github_repo_auditor.web_export import _compare_section

    assert "No lens changes." in _compare_section({"lens_deltas": {}})
    assert "No lens comparisons were recorded." in _compare_section(
        {"repo_changes": []}
    )


def test_embedded_comparison_rejects_invalid_details_and_preserves_source(
    tmp_path, monkeypatch
):
    from github_repo_auditor.report_enrichment import effective_comparison
    from github_repo_auditor.reporter import write_markdown_report
    from tests.test_reporter import _make_report
    from copy import deepcopy

    monkeypatch.chdir(tmp_path)
    report = _make_report()
    report.saved_comparison = {
        "repo_changes": [None],
        "lens_deltas": {"bad": []},
        "tier_changes": [False],
        "score_improvements": "invalid",
        "untrusted": "ignore",
    }
    data = {**report.to_dict(), "diff_data": deepcopy(report.saved_comparison)}
    comparison = effective_comparison(data, None)
    assert not {
        "repo_changes",
        "lens_deltas",
        "tier_changes",
        "score_improvements",
        "untrusted",
    }.intersection(comparison or {})
    html = _render_html(data, trend_data=[])
    markdown = write_markdown_report(report, tmp_path).read_text()
    for output in (html, markdown):
        assert "incomplete change counts" not in output
    assert report.saved_comparison == data["diff_data"]
    assert "diff_data" not in report.to_dict()


@pytest.mark.parametrize(
    "distribution", [None, [], {"shipped": None}, {"shipped": True}]
)
def test_saved_tier_distribution_is_safe_in_both_outputs(
    tmp_path, monkeypatch, distribution
):
    import json

    from github_repo_auditor.report_state import report_from_dict
    from github_repo_auditor.reporter import write_markdown_report
    from tests.test_reporter import _make_report

    monkeypatch.chdir(tmp_path)
    data = _make_report().to_dict()
    data["tier_distribution"] = distribution
    path = tmp_path / "saved.json"
    path.write_text(json.dumps(data))
    saved = json.loads(path.read_text())
    html = _render_html(saved, trend_data=[])
    markdown = write_markdown_report(report_from_dict(saved), tmp_path).read_text()
    assert "<h2>Tier Distribution</h2>" in html
    assert "| Shipped | Unknown | Unknown |" in markdown


def test_saved_tier_percentages_require_valid_operands(tmp_path, monkeypatch):
    import json

    from github_repo_auditor.report_state import report_from_dict
    from github_repo_auditor.reporter import write_markdown_report
    from tests.test_reporter import _make_report

    monkeypatch.chdir(tmp_path)
    data = _make_report().to_dict()
    data["repos_audited"] = 4
    data["tier_distribution"] = {"shipped": 2, "functional": 5, "wip": 0}
    path = tmp_path / "saved.json"
    path.write_text(json.dumps(data))
    saved = json.loads(path.read_text())
    markdown = write_markdown_report(report_from_dict(saved), tmp_path).read_text()
    assert "| Shipped | 2 | 50% |" in markdown
    assert "| Functional | 5 | Unknown |" in markdown
    assert "| Wip | 0 | 0% |" in markdown


@pytest.mark.parametrize(
    "lens,expected",
    [
        ({}, "No lens changes."),
        (None, "No lens comparisons were recorded."),
        ([], "No lens comparisons were recorded."),
        ({"quality": None}, "Unknown"),
        ({"quality": 0.25}, "+0.250"),
    ],
)
def test_saved_lens_comparison_in_both_outputs(tmp_path, monkeypatch, lens, expected):
    import json

    from github_repo_auditor.report_state import report_from_dict
    from github_repo_auditor.reporter import write_markdown_report
    from tests.test_reporter import _make_report

    monkeypatch.chdir(tmp_path)
    path = tmp_path / "saved.json"
    path.write_text(json.dumps(_make_report().to_dict()))
    saved = json.loads(path.read_text())
    diff = {"lens_deltas": lens}
    html = _render_html(saved, trend_data=[], diff_data=diff)
    markdown = write_markdown_report(
        report_from_dict(saved), tmp_path, diff_data=diff
    ).read_text()
    if lens == {"quality": None}:
        assert "No lens comparisons were recorded." in html
        assert "No lens comparisons were recorded." in markdown
    else:
        assert expected in html
        assert expected in markdown
