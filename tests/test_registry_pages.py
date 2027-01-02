"""Isolated Notion page ownership and collection checks."""

from unittest.mock import Mock
import pytest
from github_repo_auditor import (
    project_registry as reg,
    portfolio_truth_publish as publish,
)
from github_repo_auditor.private_identity import IdentityError
from tests.test_identity_reader import PAGE, OTHER


@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_scoring_rows(monkeypatch, reverse):
    from github_repo_auditor import notion_client

    ids = [PAGE, OTHER]
    if reverse:
        ids.reverse()

    def query(*args, body):
        i = int("start_cursor" in body)
        response = Mock(status_code=200)
        response.json.return_value = {
            "results": [
                {
                    "id": ids[i],
                    "properties": {
                        "Project Name": {"title": [{"plain_text": "Widget"}]}
                    },
                }
            ],
            "has_more": not i,
            "next_cursor": "next" if not i else None,
        }
        return response

    monkeypatch.setattr(notion_client, "get_notion_token", lambda: "fixture")
    monkeypatch.setattr(notion_client, "query_notion_collection", query)
    monkeypatch.setattr(
        publish,
        "load_source_paths",
        lambda *args: dict(
            scoring_data_source_id="example",
            bridge_db=None,
            notion_snapshot=None,
            memory_dir=None,
        ),
    )
    with pytest.raises(IdentityError, match="Conflicting scoring"):
        publish._build_project_registry_json(Mock(), include_notion=True)


@pytest.mark.parametrize("failure", ["http", "exception", "no_cursor", "repeat"])
def test_incomplete_scoring_collection(monkeypatch, failure):
    from github_repo_auditor import notion_client

    def query(*args, body):
        if "start_cursor" in body and (failure != "repeat" or spy.call_count > 2):
            if failure == "exception":
                raise OSError("fixture")
            return Mock(status_code=503)
        response = Mock(status_code=200)
        response.json.return_value = {
            "results": [
                {
                    "id": PAGE,
                    "properties": {
                        "Project Name": {"title": [{"plain_text": "Widget"}]}
                    },
                }
            ],
            "has_more": True,
            "next_cursor": None if failure == "no_cursor" else "next",
        }
        return response

    spy = Mock(side_effect=query)
    monkeypatch.setattr(notion_client, "query_notion_collection", spy)
    assert reg.fetch_scoring_pageids("fixture", "fixture") == {}
    assert spy.call_count == (1 if failure == "no_cursor" else 2)


@pytest.mark.parametrize(
    "second",
    [
        {},
        {"has_more": False},
        {"results": []},
        {"results": [], "has_more": 0},
        {"results": {}, "has_more": False},
        {"results": [{}], "has_more": False},
        {"results": [], "has_more": "false"},
    ],
)
def test_invalid_second_response(monkeypatch, second):
    from github_repo_auditor import notion_client

    payload = {
        "results": [
            {
                "id": PAGE,
                "properties": {"Project Name": {"title": [{"plain_text": "First"}]}},
            }
        ],
        "has_more": True,
        "next_cursor": "next",
    }
    response = Mock(status_code=200)
    response.json.side_effect = [payload, second]
    monkeypatch.setattr(
        notion_client, "query_notion_collection", lambda *args, **kw: response
    )
    assert reg.fetch_scoring_pageids("fixture", "fixture") == {}
    assert response.json.call_count == 2


@pytest.mark.parametrize("reverse", [False, True])
def test_page_sources(monkeypatch, reverse):
    monkeypatch.setattr(
        reg,
        "_registry_policy",
        lambda *args: ({"Previous": "First"}, [], {}, "v2", {}, {}, {}),
    )
    truth = {
        "projects": [
            {
                "identity": {
                    "project_key": key,
                    "display_name": key,
                    "repo_full_name": "team/" + key,
                }
            }
            for key in ("First", "Second")
        ]
    }
    page = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    rows = [("First", page), ("Previous", None)]
    monkeypatch.setattr(
        reg, "_read_notion_projects", lambda *a, **kw: rows[::-1] if reverse else rows
    )
    padded = " " + page.upper().replace("-", "") + " "
    with pytest.raises(IdentityError):
        reg.build_project_registry(truth, scoring_pageids={"Second": padded})
    for scoring in (padded, OTHER):
        data = reg.build_project_registry(truth, scoring_pageids={"First": scoring})
        first = next(x for x in data["entries"] if x["canonical_key"] == "First")
        # "Previous" is another title of First, not a project of its own.
        assert data["unmatched"]["notion_local"] == []
        assert (
            first["notion_local_title"] == "First"
            and first["notion_local_page_id"] == page
        )
        assert first["notion_scoring_page_id"] == (
            page if scoring == padded else scoring
        )
    rows[1] = ("Second", padded)
    with pytest.raises(IdentityError):
        reg.build_project_registry(truth)


@pytest.mark.parametrize("reverse", [False, True])
def test_collection_completeness_precedes_conflicts(monkeypatch, reverse):
    from github_repo_auditor import notion_client

    def row(page):
        return {
            "id": page,
            "properties": {"Project Name": {"title": [{"plain_text": "First"}]}},
        }

    def collect(last):
        response = Mock(status_code=200)
        response.json.side_effect = [
            {"results": [row(PAGE)], "has_more": True, "next_cursor": "cursor"},
            last,
        ]
        monkeypatch.setattr(
            notion_client, "query_notion_collection", lambda *args, **kw: response
        )
        result = reg.fetch_scoring_pageids("fixture", "fixture")
        assert response.json.call_count == 2
        return result

    rows = [row(OTHER), {}]
    assert (
        collect({"results": rows[::-1] if reverse else rows, "has_more": False}) == {}
    )
    assert (
        collect(
            {
                "results": [row(OTHER)],
                "has_more": False,
                "request_status": {"type": "incomplete"},
            }
        )
        == {}
    )
    assert (
        collect({"results": [row(PAGE)], "has_more": False, "next_cursor": "cursor"})
        == {}
    )
    assert collect(
        {
            "results": [row(PAGE)],
            "has_more": False,
            "request_status": {"type": "complete"},
        }
    ) == {"First": PAGE}
