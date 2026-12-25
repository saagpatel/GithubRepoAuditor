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


def test_linked_panels_keep_only_resolved_change_and_history():
    from github_repo_auditor.web_export import _repo_drilldown_section

    data = report()
    data["score_history"] = {
        "ALPHA/service": [0.7],
        "Beta/Service": [0.35],
        "service": [0.01],
    }
    diff = {
        "score_changes": [
            {"name": "Beta/Service", "delta": 0.25},
            {"name": "service", "delta": 0.99},
        ]
    }
    cards = build_weekly_review_pack(data, diff)["repo_briefings"]
    beta = next(card for card in cards if card["repo"] == "beta/service")
    html = _repo_drilldown_section(data, diff)
    alpha_panel = html.split('id="repo-alpha-service"', 1)[1].split(
        'id="repo-beta-service"', 1
    )[0]
    beta_panel = html.split('id="repo-beta-service"', 1)[1]
    assert beta["what_changed"]["recent_change_summary"] in beta_panel
    assert "0.250" in beta_panel
    assert "0.250" not in alpha_panel
    assert "0.990" not in html


def test_static_ids_do_not_collide_with_repository_links():
    from collections import Counter
    from html.parser import HTMLParser
    from github_repo_auditor.web_export import _render_html

    class IDs(HTMLParser):
        def __init__(self):
            super().__init__()
            self.ids = Counter()
            self.links = []

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if "id" in attrs:
                self.ids[attrs["id"]] += 1
            if tag == "a" and attrs.get("href", "").startswith("#repo-"):
                self.links.append(attrs["href"][1:])

    data = report()
    data["audits"] = [
        dict(data["audits"][0], metadata={"name": name, "full_name": "owner/" + name})
        for name in ("table", "other")
    ]
    parser = IDs()
    parser.feed(_render_html(data, trend_data=[]))
    assert parser.links
    assert all(parser.ids[link] == 1 for link in parser.links)
    assert parser.ids["repo-table"] == 1


def test_history_resolution_keeps_only_unambiguous_aliases():
    from github_repo_auditor.report_enrichment import briefing_evidence

    data = report()
    data["score_history"] = {
        "ALPHA/service": [0.7],
        "Beta/Service": [0.35],
        "service": [0.01],
    }
    identities, _, resolved, _ = briefing_evidence(data)
    assert identities == ["alpha/service", "beta/service"]
    assert resolved["score_history"] == {
        "alpha/service": [0.7],
        "beta/service": [0.35],
    }
    assert "service" in data["score_history"]
