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
