"""Collection identity across production, comparison and workbook output."""

import json
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from github_repo_auditor.analyst_views import (
    build_analyst_context,
    summarize_collection_views,
)
from github_repo_auditor.excel_export import export_excel
from github_repo_auditor.diff import diff_reports
from github_repo_auditor.portfolio_intelligence import build_default_collections


def audit(owner):
    return {
        "metadata": {"name": "service", "full_name": owner + "/service"},
        "overall_score": 0.7,
        "completeness_tier": "functional",
        "grade": "B",
        "analyzer_results": [],
    }


def report(audits, members):
    return {
        "username": "example",
        "generated_at": "2026-03-29T00:00:00Z",
        "repos_audited": len(audits),
        "average_score": 0.7,
        "audits": audits,
        "collections": {"ops": {"repos": members}},
    }


def test_generated_collections_preserve_same_name_owners():
    inputs = [
        SimpleNamespace(
            metadata=SimpleNamespace(name="service", full_name=owner + "/service"),
            lenses={"showcase_value": {"score": 0.8}},
            security_posture={"score": 0.5},
            overall_score=0.7,
            interest_score=0.5,
            analyzer_results=[],
            completeness_tier="functional",
            flags=[],
        )
        for owner in ("alpha", "beta")
    ]
    data = report([audit("alpha"), audit("beta")], [])
    data["collections"] = build_default_collections(inputs)
    assert {r["full_name"] for r in data["collections"]["showcase"]["repos"]} == {
        "alpha/service",
        "beta/service",
    }
    context = build_analyst_context(data, collection_name="showcase")
    assert len(context["ranked_audits"]) == 2


def test_diff_adding_second_owner_preserves_first_membership(tmp_path):
    member = {"name": "service", "full_name": "alpha/service"}
    before = report([audit("alpha")], [member])
    after = report([audit("alpha"), audit("beta")], [member])
    previous, current = tmp_path / "previous.json", tmp_path / "current.json"
    previous.write_text(json.dumps(before))
    current.write_text(json.dumps(after))
    assert diff_reports(previous, current).collection_changes == []


def test_workbook_collection_count_and_literal_identifier(tmp_path):
    data = report(
        [audit("alpha")],
        [
            "service",
            "alpha/service",
            {"name": "service", "full_name": "=outside/service"},
        ],
    )
    assert summarize_collection_views(data)[0]["count"] == 1
    source = tmp_path / "report.json"
    source.write_text(json.dumps(data))
    output = export_excel(source, tmp_path / "report.xlsx", truth_dir=tmp_path)
    workbook = load_workbook(output, read_only=True)
    try:
        rows = workbook["By Collection"].iter_rows(values_only=True)
        assert any(row[0] == "ops" and row[1] == 1 for row in rows)
        sheet = workbook["Data_Collections"]
        cells = [row[1] for row in sheet.iter_rows(min_row=2)]
        literal = next(cell for cell in cells if cell.value == "=outside/service")
        assert literal.data_type == "s"
    finally:
        workbook.close()


def test_diff_still_reports_verified_membership_changes(tmp_path):
    before = report([audit("alpha")], [])
    after = report(
        [audit("alpha")], [{"name": "service", "full_name": "alpha/service"}]
    )
    previous, current = tmp_path / "previous.json", tmp_path / "current.json"
    previous.write_text(json.dumps(before))
    current.write_text(json.dumps(after))
    assert diff_reports(previous, current).collection_changes == [
        {"name": "service", "old": [], "new": ["ops"]}
    ]


def test_full_only_audits_resolve_and_reserve_short_aliases():
    first = audit("alpha")
    second = audit("beta")
    second["metadata"] = {"full_name": "beta/service"}
    data = report([first, second], ["service"])
    data["collections"]["qualified"] = {"repos": ["BETA/SERVICE"]}
    context = build_analyst_context(data, collection_name="ops")
    assert context["ranked_audits"] == []
    assert context["collection_summary"][0]["count"] == 0
    selected = build_analyst_context(data, collection_name="qualified")
    assert len(selected["ranked_audits"]) == 1
    assert selected["profile_leaderboard"]["leaders"][0]["name"] == "beta/service"
    assert selected["collection_summary"][1]["repos"] == ["beta/service"]
    assert (
        selected["scenario_preview"]["portfolio_projection"]["selected_repo_count"] == 1
    )


def test_inconsistent_audit_identity_cannot_claim_aliases():
    invalid = audit("alpha")
    invalid["metadata"]["name"] = "other"
    data = report([invalid], ["other", "alpha/service"])
    assert build_analyst_context(data, collection_name="ops")["ranked_audits"] == []
    assert summarize_collection_views(data)[0]["count"] == 0


@pytest.mark.parametrize("reverse", [False, True])
def test_diff_ignores_metadata_enrichment_in_either_direction(tmp_path, reverse):
    partial = audit("alpha")
    partial["metadata"] = {"name": "service"}
    complete = audit("alpha")
    before = report([partial], ["alpha/service"])
    after = report([complete], ["alpha/service"])
    if reverse:
        before, after = after, before
    previous, current = tmp_path / "previous.json", tmp_path / "current.json"
    previous.write_text(json.dumps(before))
    current.write_text(json.dumps(after))
    assert diff_reports(previous, current).collection_changes == []


def test_legacy_short_only_changes_remain_visible(tmp_path):
    legacy = audit("alpha")
    legacy["metadata"] = {"name": "service"}
    before = report([legacy], [])
    after = report([legacy], ["service"])
    previous, current = tmp_path / "previous.json", tmp_path / "current.json"
    previous.write_text(json.dumps(before))
    current.write_text(json.dumps(after))
    assert diff_reports(previous, current).collection_changes == [
        {"name": "service", "old": [], "new": ["ops"]}
    ]


def test_inconsistent_audit_blocks_unsafe_short_fallback():
    invalid = audit("beta")
    invalid["metadata"]["name"] = "other"
    data = report([audit("alpha"), invalid], ["service", "alpha/service"])
    context = build_analyst_context(data, collection_name="ops")
    assert [entry["audit"] for entry in context["ranked_audits"]] == [data["audits"][0]]


@pytest.mark.parametrize("qualified", [True, False])
def test_diff_never_folds_explicit_owners_into_one_score(tmp_path, qualified):
    first, second = audit("alpha"), audit("beta")
    if qualified:
        for item in (first, second):
            item["metadata"]["name"] = item["metadata"]["full_name"]
    else:
        del second["metadata"]["name"]
    source = report([first, second], ["alpha/service"])
    previous, current = tmp_path / "previous.json", tmp_path / "current.json"
    previous.write_text(json.dumps(source))
    first["overall_score"] = 0.8
    source["audits"].reverse()
    current.write_text(json.dumps(source))
    diff = diff_reports(previous, current)
    assert {r["name"]: r["delta"] for r in diff.score_changes} == {
        "alpha/service": 0.1,
        "beta/service": 0.0,
    }
    assert diff.collection_changes == []


def test_ambiguous_legacy_reference_never_implies_removal(tmp_path):
    first, second = audit("alpha"), audit("beta")
    del second["metadata"]["name"]
    previous, current = tmp_path / "previous.json", tmp_path / "current.json"
    previous.write_text(json.dumps(report([first], ["service"])))
    current.write_text(json.dumps(report([first, second], ["service"])))
    assert diff_reports(previous, current).collection_changes == []
    assert diff_reports(current, previous).collection_changes == []


def compare_reports(tmp_path, before, after, **kwargs):
    previous, current = tmp_path / "previous.json", tmp_path / "current.json"
    previous.write_text(json.dumps(before))
    current.write_text(json.dumps(after))
    return diff_reports(previous, current, **kwargs)


@pytest.mark.parametrize("reverse", [False, True])
def test_owner_replacement_is_not_a_score_change(tmp_path, reverse):
    alpha, beta = audit("alpha"), audit("beta")
    alpha["metadata"] = {"full_name": "alpha/service"}
    beta["metadata"] = {"full_name": "beta/service"}
    alpha["overall_score"], beta["overall_score"] = 0.2, 0.9
    before, after = report([alpha], []), report([beta], [])
    if reverse:
        before, after = after, before
    result = compare_reports(tmp_path, before, after)
    assert result.score_changes == []
    assert result.new_repos == [("alpha" if reverse else "beta") + "/service"]
    assert result.removed_repos == [("beta" if reverse else "alpha") + "/service"]


@pytest.mark.parametrize("reverse", [False, True])
def test_qualified_spelling_change_is_not_a_replacement(tmp_path, reverse):
    before = report([audit("alpha")], ["alpha/service"])
    after = report([audit("ALPHA")], ["ALPHA/SERVICE"])
    after["audits"][0]["metadata"]["name"] = "ALPHA/SERVICE"
    if reverse:
        before, after = after, before
    result = compare_reports(tmp_path, before, after)
    assert result.new_repos == result.removed_repos == []
    assert len(result.score_changes) == 1
    assert result.collection_changes == []


@pytest.mark.parametrize("reverse", [False, True])
def test_qualified_transfer_and_filtered_leaders(tmp_path, reverse):
    audits = [audit("alpha"), audit("beta")]
    before = report(audits, ["alpha/service"])
    after = report(audits, ["beta/service"])
    if reverse:
        before, after = after, before
    result = compare_reports(tmp_path, before, after, collection_name="ops")
    old, new = ("beta", "alpha") if reverse else ("alpha", "beta")
    assert {
        entry["name"]: (entry["old"], entry["new"])
        for entry in result.collection_changes
    } == {
        old + "/service": (["ops"], []),
        new + "/service": ([], ["ops"]),
    }
    board = result.profile_leaderboards["default"]
    assert board["entered"] == [new + "/service"]
    assert board["exited"] == [old + "/service"]


def test_ambiguous_reference_withholds_only_affected_collection(tmp_path):
    audits = [audit("alpha"), audit("beta")]
    before = report(audits, ["service"])
    before["collections"]["known"] = {"repos": ["alpha/service"]}
    after = report(audits, ["beta/service"])
    after["collections"]["known"] = {"repos": []}
    result = compare_reports(tmp_path, before, after)
    assert result.collection_changes == [
        {"name": "alpha/service", "old": ["known"], "new": []}
    ]


@pytest.mark.parametrize(
    "invalid",
    ["bad\x01/service", "bad\ufffe/service", "bad /service", "bad/service\x00"],
)
def test_malformed_collection_members_do_not_break_workbook(tmp_path, invalid):
    data = report(
        [audit("alpha")],
        [
            "alpha/service",
            {"name": "service", "full_name": invalid},
            invalid,
        ],
    )
    source = tmp_path / "report.json"
    source.write_text(json.dumps(data))
    output = export_excel(source, tmp_path / "report.xlsx", truth_dir=tmp_path)
    workbook = load_workbook(output, read_only=True)
    try:
        rows = list(workbook["Data_Collections"].iter_rows(min_row=2, values_only=True))
        assert len(rows) == 1
        assert rows[0][1] == "service"
    finally:
        workbook.close()


def test_duplicate_qualified_rows_never_match_silently(tmp_path):
    before = report([audit("alpha"), audit("ALPHA")], ["alpha/service"])
    after = report([audit("alpha")], ["alpha/service"])
    result = compare_reports(tmp_path, before, after)
    assert result.score_changes == []
    assert result.collection_changes == []
    assert result.new_repos == result.removed_repos == []


@pytest.mark.parametrize("reverse", [False, True])
def test_filtered_board_withholds_unknown_membership(tmp_path, reverse):
    partial = audit("alpha")
    partial["metadata"] = {"name": "service"}
    before = report([partial], ["alpha/service"])
    after = report([audit("alpha")], ["alpha/service"])
    if reverse:
        before, after = after, before
    result = compare_reports(tmp_path, before, after, collection_name="ops")
    board = result.profile_leaderboards["default"]
    assert board["entered"] == board["exited"] == []


@pytest.mark.parametrize("reverse", [False, True])
def test_filtered_board_withholds_duplicate_qualified_identity(tmp_path, reverse):
    before = report([audit("alpha"), audit("ALPHA")], ["alpha/service"])
    after = report([audit("alpha")], ["alpha/service"])
    if reverse:
        before, after = after, before
    result = compare_reports(tmp_path, before, after, collection_name="ops")
    board = result.profile_leaderboards["default"]
    assert board["entered"] == board["exited"] == []


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("partial", [True, False])
def test_unresolved_legacy_owner_does_not_imply_a_transfer(tmp_path, reverse, partial):
    before = report([audit("alpha")], ["alpha/service"])
    other = audit("gamma")
    if partial:
        other["metadata"] = {"name": "service"}
    after = report([other, audit("beta")], ["beta/service"])
    if reverse:
        before, after = after, before
    diff = compare_reports(tmp_path, before, after)
    board = diff.profile_leaderboards["default"]
    prior = [] if partial else ["alpha/service"]
    additions = ["beta/service"] if partial else ["beta/service", "gamma/service"]
    assert diff.new_repos == board["entered"] == (prior if reverse else additions)
    assert diff.removed_repos == board["exited"] == (additions if reverse else prior)
    assert diff.score_changes == []


@pytest.mark.parametrize("reverse", [False, True])
def test_filter_link_targets_the_selected_owner(reverse):
    from github_repo_auditor.web_export import _render_html

    audits = [audit("alpha"), audit("beta")]
    if reverse:
        audits.reverse()
    for row in audits:
        row["metadata"]["description"] = row["metadata"]["full_name"] + " details"
    data = report(audits, ["beta/service"])
    html = _render_html(data, trend_data=[], collection="ops")
    table = html.split('id="repo-table"', 1)[1].split("</table>", 1)[0]
    assert 'data-name="beta/service"' in table
    assert 'data-name="alpha/service"' not in table
    assert 'href="#repo-beta-service">beta/service</a>' in table
    target = 'id="repo-beta-service"'
    assert html.count(target) == 1
    card = html.split(target, 1)[1].split('class="panel"', 1)[0]
    assert "beta/service details" in card
    assert "alpha/service details" not in card


@pytest.mark.parametrize("spelling", ["short", "full", "only"])
def test_repository_change_reaches_exact_briefing(tmp_path, spelling):
    from github_repo_auditor.report_enrichment import build_repo_briefing
    from github_repo_auditor.web_export import _render_html

    old, new = audit("alpha"), audit("alpha")
    if spelling == "full":
        new["metadata"]["name"] = "alpha/service"
    if spelling == "only":
        del new["metadata"]["name"]
    new["overall_score"] = 0.4
    current = report([new], ["alpha/service"])
    diff = compare_reports(tmp_path, report([old], []), current).to_dict()
    assert diff["repo_changes"][0]["repo_full_name"] == "alpha/service"
    card = build_repo_briefing(new, current, diff)
    expected = "Score regressed 0.300"
    assert expected in card["what_changed"]["recent_change_summary"]
    assert expected in _render_html(current, trend_data=[], diff_data=diff)
    different = audit("other")
    unrelated = build_repo_briefing(different, report([different], []), diff)
    assert expected not in unrelated["what_changed"]["recent_change_summary"]
