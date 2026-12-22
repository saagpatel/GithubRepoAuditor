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
