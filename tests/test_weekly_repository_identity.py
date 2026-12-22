"""Weekly briefings retain the selected repository identity."""

from github_repo_auditor.report_enrichment import build_weekly_review_pack
from github_repo_auditor.web_export import _weekly_review_pack_section, _repo_fragments


def report():
    return {
        "audits": [
            {
                "metadata": {"name": "service", "full_name": owner + "/service"},
                "overall_score": score,
                "grade": "B",
                "completeness_tier": "functional",
                "analyzer_results": [],
            }
            for owner, score in (("alpha", 0.8), ("beta", 0.6))
        ],
        "operator_queue": [
            {"repo": "service", "summary": "Ambiguous"},
            {"repo": "beta/service", "summary": "Beta only"},
            {"repo": "alpha/service", "summary": "Alpha only"},
        ],
    }


def test_weekly_cards_keep_owner_identity():
    data = report()
    cards = build_weekly_review_pack(data)["repo_briefings"]
    assert [card["repo"] for card in cards] == ["beta/service", "alpha/service"]
    assert cards[0]["what_changed_line"] == "Current run Beta only"
    assert cards[1]["what_changed_line"] == "Current run Alpha only"
    fragments, _ = _repo_fragments(data["audits"])
    html = _weekly_review_pack_section(data, {}, fragments=fragments)
    assert f'href="#{fragments[0]}">alpha/service' in html
    assert f'href="#{fragments[1]}">beta/service' in html


def test_unqualified_duplicate_without_owner_is_not_selected():
    data = report()
    for audit in data["audits"]:
        audit["metadata"].pop("full_name")
    assert not build_weekly_review_pack(data)["repo_briefings"]


def test_unique_short_name_remains_supported():
    data = report()
    data["audits"].pop()
    cards = build_weekly_review_pack(data)["repo_briefings"]
    assert [card["repo"] for card in cards] == ["service"]


def test_weekly_queue_and_change_inputs_use_the_selected_owner():
    data = report()
    data["operator_queue"][1]["repo"] = "Beta/Service"
    cards = build_weekly_review_pack(data)["repo_briefings"]
    assert cards[0]["what_changed_line"] == "Current run Beta only"
    assert data["operator_queue"][1]["repo"] == "Beta/Service"
    data["audits"].pop(0)
    data["operator_queue"].pop(0)
    card = build_weekly_review_pack(data)["repo_briefings"][0]
    assert card["repo"] == "service"
    assert card["what_changed_line"] == "Current run Beta only"
