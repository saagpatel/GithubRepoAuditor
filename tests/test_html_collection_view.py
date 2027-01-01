"""HTML collection claims must follow the saved evidence at the rendering boundary."""

import json
import re
from html.parser import HTMLParser

import pytest

from github_repo_auditor.html_collection_view import html_collection_view
from github_repo_auditor.web_export import _render_html
from datetime import datetime, timezone

from github_repo_auditor.models import AuditReport, RepoAudit, RepoMetadata


def fixture_report():
    now = datetime(2026, 3, 29, tzinfo=timezone.utc)
    audits = []
    for owner in ("alpha", "beta"):
        metadata = RepoMetadata(
            name="service",
            full_name=f"{owner}/service",
            description=None,
            language=None,
            languages={},
            private=False,
            fork=False,
            archived=False,
            created_at=now,
            updated_at=now,
            pushed_at=now,
            default_branch="main",
            stars=0,
            forks=0,
            open_issues=0,
            size_kb=0,
            html_url="",
            clone_url="",
        )
        audits.append(
            RepoAudit(
                metadata=metadata,
                analyzer_results=[],
                overall_score=0.7,
                completeness_tier="functional",
            )
        )
    return AuditReport.from_audits("example", audits, [], 2)


def report_with_collisions():
    report = fixture_report().to_dict()
    template = report["audits"][0]
    report["audits"] = [
        {
            **template,
            "metadata": {"name": name, "full_name": full},
            "overall_score": score,
        }
        for name, full, score in (
            ("service", "alpha/service", 0.9),
            ("service", "beta/service", 0.7),
            ("unique", "gamma/unique", 0.5),
        )
    ]
    report["collections"] = {
        "ambiguous": {"repos": [{"name": "service"}]},
        "qualified": {"repos": [{"name": "service", "full_name": "alpha/service"}]},
        "ops": {"repos": [{"name": "unique"}]},
        "devops": {"repos": [{"name": "service", "full_name": "beta/service"}]},
        "empty": {"repos": []},
        "all": {"repos": [{"name": "unique"}]},
    }
    return report


def payload(html):
    return json.loads(
        re.search(
            r'<script id="dashboard-data" type="application/json">(.*?)</script>',
            html,
            re.S,
        )[1]
    )


class Rows(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.links = []
        self.ids = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "tr" and "data-collections" in attrs:
            self.rows.append(attrs)
        if tag == "a" and attrs.get("href", "").startswith("#"):
            self.links.append(attrs["href"][1:])
        if "id" in attrs:
            self.ids.append(attrs["id"])


def test_ambiguous_selection_is_unknown_and_keeps_independent_selections():
    report = report_with_collisions()
    html = _render_html(report, collection="ambiguous")
    data = payload(html)
    assert data["collection_membership_available"] is False
    assert data["audits"] == []
    assert data["profile_leaders"] == []
    assert "Collection membership unavailable" in html
    assert "Scenario preview unavailable" in html
    context, unavailable, _ = html_collection_view(report, "default", "ops")
    assert unavailable == {"ambiguous"}
    assert [row["name"] for row in context["ranked_audits"]] == ["unique"]
    assert (
        context["scenario_preview"]["portfolio_projection"]["selected_repo_count"] == 1
    )
    assert context["profile_leaderboard"]["leaders"][0]["name"] == "unique"
    empty, _, _ = html_collection_view(report, "default", "empty")
    assert not empty["selection_unavailable"]
    assert empty["scenario_preview"]["portfolio_projection"]["selected_repo_count"] == 0


def test_all_view_preserves_rows_but_never_links_ambiguous_owners():
    html = _render_html(report_with_collisions(), score_history={"service": [0.1, 0.9]})
    data = payload(html)
    assert {row["name"] for row in data["audits"]} == {
        "alpha/service",
        "beta/service",
        "unique",
    }
    rows = {row["name"]: row["collections"] for row in data["audits"]}
    assert rows["alpha/service"] == ["qualified"]
    assert rows["beta/service"] == ["devops"]
    assert rows["unique"] == ["ops", "all"]
    assert {row["name"] for row in data["profile_leaders"]} >= {
        "alpha/service",
        "beta/service",
    }
    parsed = Rows()
    parsed.feed(html)
    assert len(parsed.rows) == 3
    assert "repo-service" not in parsed.links
    assert "repo-service" not in parsed.ids
    assert parsed.links.count("repo-unique") >= 1
    assert parsed.ids.count("repo-unique") == 1


@pytest.mark.parametrize(
    "declaration",
    [
        {"name": "service", "full_name": "gamma/unique"},
        {"name": "unique", "full_name": ""},
        {"name": "unique", "full_name": 123},
        {"name": None, "full_name": "gamma/unique"},
        {"name": "gamma/unique", "full_name": "alpha/service"},
        {"name": "missing"},
        {},
        None,
    ],
)
def test_invalid_or_unresolved_declaration_is_not_a_zero_or_partial_selection(
    declaration,
):
    report = report_with_collisions()
    report["collections"]["broken"] = {"repos": [{"name": "unique"}, declaration]}
    context, unavailable, _ = html_collection_view(report, "default", "broken")
    assert "broken" in unavailable
    assert context["selection_unavailable"]
    assert not context["ranked_audits"]
    assert (
        next(
            item for item in context["collection_summary"] if item["name"] == "broken"
        )["count"]
        is None
    )


def test_full_name_only_audit_blocks_short_name_and_mismatched_identity():
    report = report_with_collisions()
    report["audits"][1]["metadata"] = {"full_name": "beta/service"}
    report["audits"][2]["metadata"] = {"name": "unique", "full_name": "gamma/other"}
    report["collections"]["bad"] = {"repos": [{"name": "unique"}]}
    _, unavailable, _ = html_collection_view(report, "default", None)
    assert {"ambiguous", "bad", "ops", "all"} <= unavailable
    assert "qualified" not in unavailable


@pytest.mark.parametrize("owner", ["alpha", "beta"])
def test_real_generated_report_does_not_guess_the_producer_owner(owner):
    audits = fixture_report().audits
    for audit in audits:
        audit.lenses = {
            "showcase_value": {
                "score": 0.1
                if audit.metadata.full_name.startswith(owner + "/")
                else 0.9
            }
        }
    report = AuditReport.from_audits("example", audits, [], 2).to_dict()
    assert len(report["collections"]["archive-soon"]["repos"]) == 1
    data = payload(_render_html(report, collection="archive-soon"))
    assert not data["collection_membership_available"]
    assert data["audits"] == []


def test_unknown_collection_and_missing_repos_are_unavailable():
    report = report_with_collisions()
    report["collections"]["missing-list"] = {}
    for name in ("absent", "missing-list"):
        context, unavailable, _ = html_collection_view(report, "default", name)
        assert name in unavailable
        assert context["selection_unavailable"]


def test_mixed_unavailable_collection_retains_only_proven_positive_badges():
    report = report_with_collisions()
    report["collections"]["mixed"] = {
        "repos": [{"name": "unique"}, {"name": "service"}]
    }
    data = payload(_render_html(report))
    by_name = {row["name"]: row["collections"] for row in data["audits"]}
    assert "mixed" in by_name["unique"]
    assert "mixed" not in by_name["alpha/service"]
    assert "mixed" not in by_name["beta/service"]
    assert payload(_render_html(report, collection="mixed"))["audits"] == []


def test_cross_owner_diff_and_short_history_are_not_attributed(tmp_path):
    from github_repo_auditor.diff import diff_reports

    prior = fixture_report().to_dict()
    current = fixture_report().to_dict()
    prior["audits"] = [prior["audits"][1]]
    current["audits"] = [current["audits"][0]]
    prior["audits"][0]["overall_score"] = 0.2
    current["audits"][0]["overall_score"] = 0.9
    before, after = tmp_path / "prior.json", tmp_path / "current.json"
    before.write_text(json.dumps(prior))
    after.write_text(json.dumps(current))
    diff = diff_reports(before, after).to_dict()
    assert diff["repo_changes"][0]["delta"] == 0.7
    html = _render_html(current, diff_data=diff, score_history={"service": [0.2]})
    assert "Improved 0.700 versus the last run" not in html
    assert "Owner-bound history unavailable" in html
    assert "No significant changes" not in html
    assert "Unattributed report comparisons" in html
    assert "do not establish owner continuity" in html


def test_owner_bound_history_is_preserved():
    report = fixture_report().to_dict()
    report["audits"] = [report["audits"][0]]
    diff = {
        "repo_changes": [
            {
                "name": "service",
                "full_name": "alpha/service",
                "delta": 0.4,
                "old_tier": "wip",
                "new_tier": "functional",
            }
        ]
    }
    html = _render_html(
        report, diff_data=diff, score_history={"alpha/service": [0.3, 0.7]}
    )
    assert "Improved 0.400 versus the last run" in html
    assert "repo-service" in html


def test_unavailable_initial_view_keeps_unavailable_reset_state():
    html = _render_html(report_with_collisions(), collection="ambiguous")
    assert (
        '<option value="all" data-unavailable="true">All rows in this view</option>'
        in html
    )
    assert (
        "const unavailable = selector.selectedOptions[0].dataset.unavailable === 'true'"
        in html
    )


def test_legacy_score_history_is_visible_only_as_unattributed_bucket(tmp_path):
    from github_repo_auditor.history import load_repo_score_history

    for index, score in enumerate((0.2, 0.9)):
        report = fixture_report().to_dict()
        report["audits"] = [report["audits"][index]]
        report["audits"][0]["overall_score"] = score
        path = tmp_path / f"audit-report-{index}.json"
        path.write_text(json.dumps(report))
        # Set distinct timestamps for deterministic chronological ordering.
        import os

        os.utime(path, (100 + index, 100 + index))
    history = load_repo_score_history(tmp_path)
    assert history == {"service": [0.2, 0.9]}
    html = _render_html(report, score_history=history)
    assert "Unattributed score history" in html
    assert "0.200, 0.900" in html
    assert "multiple entries from one run" in html


@pytest.mark.parametrize(
    "old_score,new_score,promotions,demotions",
    [
        (0.2, 0.9, 1, 0),
        (0.9, 0.2, 0, 1),
    ],
)
def test_legacy_tier_changes_keep_portfolio_counts_without_owner_attribution(
    tmp_path, old_score, new_score, promotions, demotions
):
    from github_repo_auditor.diff import diff_reports

    prior = fixture_report().to_dict()
    current = fixture_report().to_dict()
    prior["audits"] = [prior["audits"][1]]
    current["audits"] = [current["audits"][0]]
    prior["audits"][0].update(
        overall_score=old_score, completeness_tier="wip" if promotions else "shipped"
    )
    current["audits"][0].update(
        overall_score=new_score, completeness_tier="shipped" if promotions else "wip"
    )
    before, after = tmp_path / "prior.json", tmp_path / "current.json"
    before.write_text(json.dumps(prior))
    after.write_text(json.dumps(current))
    diff = diff_reports(before, after).to_dict()
    assert len(diff["tier_changes"]) == 1
    html = _render_html(current, diff_data=diff)
    weekly = html.split("<h2>Weekly Review Pack</h2>", 1)[1].split("<h2>", 1)[0]
    run = html.split("<h2>Run Changes</h2>", 1)[1].split("<h2>", 1)[0]
    assert f"{promotions} promotions, and {demotions} demotions" in weekly
    assert f"{promotions} promotions, and {demotions} demotions" in run
    assert (
        f"<strong>Promotions:</strong> {promotions} | <strong>Demotions:</strong> {demotions}"
        in run
    )
    assert "Owner-bound history unavailable" in run


def _shared_service_report():
    report = fixture_report().to_dict()
    assert {a["metadata"]["full_name"] for a in report["audits"]} == {
        "alpha/service",
        "beta/service",
    }
    return report


def _change(**fields):
    return {"delta": 0.4, "old_tier": "wip", "new_tier": "functional", **fields}


def test_shared_short_name_keeps_qualified_history_and_comparison_for_that_owner():
    from github_repo_auditor.web_export import (
        _html_diff,
        _html_history,
        _html_history_names,
    )

    report = _shared_service_report()
    names = _html_history_names(report, {"service"})
    assert names == {"alpha/service": "alpha/service", "beta/service": "beta/service"}
    history = {"alpha/service": [0.3, 0.7], "gamma/other": [0.1]}
    assert _html_history(history, names) == {"alpha/service": [0.3, 0.7]}
    diff = {"repo_changes": [_change(name="service", full_name="alpha/service")]}
    result = _html_diff(diff, names)
    assert [row["name"] for row in result["repo_changes"]] == ["alpha/service"]
    assert "html_history_unavailable" not in result
    html = _render_html(report, diff_data=diff)
    run = html.split("<h2>Run Changes</h2>", 1)[1].split("<h2>", 1)[0]
    assert "alpha/service" in run
    assert "beta/service" not in run


def test_disagreeing_qualified_fields_are_not_attributed_to_either_owner():
    from github_repo_auditor.web_export import _html_diff, _html_history_names

    names = _html_history_names(_shared_service_report(), set())
    diff = {
        "repo_changes": [
            _change(
                name="service",
                full_name="alpha/service",
                repo_full_name="beta/service",
            )
        ]
    }
    result = _html_diff(diff, names)
    assert result["repo_changes"] == []
    assert result["html_unattributed_changes"] == [{"name": "service", "delta": 0.4}]
    assert result["html_history_unavailable"] is True


def test_qualified_tier_change_without_repo_change_is_verified_movement():
    report = fixture_report().to_dict()
    report["audits"] = [report["audits"][0]]
    diff = {
        "tier_changes": [
            {
                "name": "service",
                "full_name": "alpha/service",
                "old_tier": "wip",
                "new_tier": "functional",
                "old_score": 0.3,
                "new_score": 0.7,
            }
        ]
    }
    html = _render_html(report, diff_data=diff)
    cards = html.split("<h2>Repo Drilldowns</h2>", 1)[1].split("<h2>", 1)[0]
    assert "Owner-bound history unavailable" not in cards


def test_empty_comparison_preserves_recorded_aggregates():
    report = fixture_report().to_dict()
    report["run_change_counts"] = {"tier_promotions": 3, "tier_demotions": 0}
    for diff in (None, {}):
        html = _render_html(report, diff_data=diff)
        run = html.split("<h2>Run Changes</h2>", 1)[1].split("<h2>", 1)[0]
        assert "<strong>Promotions:</strong> 3 | <strong>Demotions:</strong> 0" in run


def test_partial_comparison_keeps_recorded_counts_in_both_sections():
    report = fixture_report().to_dict()
    report["audits"] = [report["audits"][0]]
    report["run_change_counts"] = {"tier_promotions": 3, "tier_demotions": 0}
    diff = {"repo_changes": [_change(name="service", full_name="alpha/service")]}
    html = _render_html(report, diff_data=diff)
    weekly = html.split("<h2>Weekly Review Pack</h2>", 1)[1].split("<h2>", 1)[0]
    run = html.split("<h2>Run Changes</h2>", 1)[1].split("<h2>", 1)[0]
    assert "3 promotions" in weekly
    assert "<strong>Promotions:</strong> 3 | <strong>Demotions:</strong> 0" in run
    with_empty_section = {**diff, "tier_changes": []}
    assert "3 promotions" in _render_html(report, diff_data=with_empty_section)


def test_shared_short_name_shows_only_the_matching_owners_sparkline():
    report = _shared_service_report()
    html = _render_html(report, score_history={"alpha/service": [0.3, 0.7]})
    cells = {
        name: cell
        for name, cell in re.findall(
            r'data-name="([^"]+)".*?<td class="sparkline">(.*?)</td>', html, re.S
        )
    }
    assert cells["alpha/service"].strip()
    assert not cells["beta/service"].strip()


@pytest.mark.parametrize(
    ("fields", "attributed"),
    [
        ({"name": "service", "repo": "alpha/service"}, True),
        ({"name": "alpha/service", "repo": "service"}, True),
        ({"name": "alpha/service", "repo": "beta/service"}, False),
        (
            {"name": "service", "repo": "alpha/service", "full_name": "beta/service"},
            False,
        ),
    ],
)
def test_qualified_identity_does_not_depend_on_field_order(fields, attributed):
    from github_repo_auditor.web_export import _html_diff, _html_history_names

    names = _html_history_names(_shared_service_report(), set())
    result = _html_diff({"repo_changes": [_change(**fields)]}, names)
    assert bool(result["repo_changes"]) is attributed


def test_qualified_history_without_a_comparison_is_not_called_unavailable():
    report = fixture_report().to_dict()
    report["audits"] = [report["audits"][0]]
    report["score_history"] = {"alpha/service": [0.4, 0.7]}
    html = _render_html(report, diff_data=None)
    assert "Owner-bound history unavailable" not in html
