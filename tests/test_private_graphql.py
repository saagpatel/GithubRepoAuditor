"""Exercise metadata pagination before either provider can write."""

from json import dumps
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from github_repo_auditor import (
    graphql_client,
    notion_sync,
    ops_writeback,
    private_identity,
)
from github_repo_auditor.app import run_audit


def _reply(*, json, **kwargs):
    from unittest.mock import PropertyMock

    response = Mock(json=json, **kwargs)
    type(response).content = PropertyMock(side_effect=lambda: dumps(json()).encode())
    return response


def _page(name, more, cursor):
    node = {
        "name": name,
        "nameWithOwner": f"sample/{name}",
        "id": f"opaque-{name}",
        "languages": {"totalCount": 0, "pageInfo": {"hasNextPage": False}, "edges": []},
        "repositoryTopics": {
            "totalCount": 0,
            "pageInfo": {"hasNextPage": False},
            "nodes": [],
        },
        "isPrivate": True,
        "visibility": "PRIVATE",
        "issues": {"totalCount": 0},
        "pullRequests": {"totalCount": 0},
        "defaultBranchRef": {"name": "trunk"},
        "diskUsage": 0,
        "description": None,
        "pushedAt": None,
        "primaryLanguage": None,
        "isFork": False,
        "isArchived": False,
        "createdAt": "2025-01-01T00:00:00Z",
        "updatedAt": "2025-01-01T00:00:00Z",
        "stargazerCount": 0,
        "forkCount": 0,
        "url": f"https://github.com/sample/{name}",
    }
    repos = {
        "totalCount": 2,
        "nodes": [node] if name else [],
        "pageInfo": {"hasNextPage": more, "endCursor": cursor},
    }
    return {"data": {"viewer": {"login": "sample"}, "user": {"repositories": repos}}}


@pytest.fixture
def metadata(monkeypatch, tmp_path):
    monkeypatch.setenv("GHRA_IDENTITY_FILE", "fixture")
    monkeypatch.setattr(
        run_audit.GitHubClient,
        "get_authenticated_user",
        Mock(side_effect=AssertionError),
    )
    page = "11111111-1111-4111-8111-111111111111"
    monkeypatch.setattr(
        private_identity,
        "private_identity",
        lambda: {
            "owner": "sample",
            "projects": {"widget": page},
            "required_projects": {"widget": page},
        },
    )
    monkeypatch.setattr(
        run_audit.GitHubClient, "_fresh_owner", lambda _: ("sample", 0, 2)
    )
    post = Mock()
    monkeypatch.setattr(graphql_client.requests.Session, "post", post)
    args = SimpleNamespace(
        username="sample",
        token="fixture",
        graphql=True,
        preflight_mode="off",
        no_cache=True,
        scoring_profile=None,
        output_dir=tmp_path,
        campaign="fixture",
        writeback_apply=False,
        writeback_target="all",
        notion=True,
        skip_forks=False,
        skip_archived=False,
        repos=[],
        incremental=False,
    )
    return args, post


@pytest.mark.parametrize(
    "second",
    [
        {"errors": [{"message": "provider detail"}]},
        _page("other", True, None),
        _page("other", True, "next"),
        _page("other", None, None),
        _page("", False, None),
        _page("widget", False, None),
    ],
)
def test_partial_graphql_blocks_both_providers(metadata, monkeypatch, second, caplog):
    args, post = metadata
    # Page one alone passes the required-project check, despite missing page two.
    assert private_identity.check_audit_coverage(
        [{"metadata": {"name": "widget", "full_name": "sample/widget"}}],
        expected_repositories=frozenset({"sample/widget"}),
        owner_only=True,
    )
    post.side_effect = [
        _reply(status_code=200, json=lambda: _page("widget", True, "next")),
        _reply(status_code=200, json=lambda: second),
    ]
    github = Mock(side_effect=AssertionError)
    notion = Mock(side_effect=AssertionError)
    monkeypatch.setattr(ops_writeback, "apply_github_writeback", github)
    monkeypatch.setattr(notion_sync, "sync_campaign_actions", notion)
    monkeypatch.setattr(run_audit, "_analyze_repos", Mock(side_effect=AssertionError))
    with pytest.raises(ValueError, match="Private audit failed"):
        run_audit._run_main_audit_cycle(args, None)
    assert post.call_count == 2
    assert post.call_args.kwargs["json"]["variables"]["cursor"] == "next"
    assert "provider detail" not in caplog.text
    assert post.call_count == 2
    github.assert_not_called()
    notion.assert_not_called()


def test_complete_graphql_freezes_both_pages(metadata):
    args, post = metadata
    post.side_effect = [
        _reply(status_code=200, json=lambda: _page("widget", True, "next")),
        _reply(status_code=200, json=lambda: _page("other", False, None)),
    ]
    repos, errors = run_audit._fetch_repo_metadata(args, run_audit.GitHubClient())
    scope = run_audit._export_scope(args, repos, errors)
    assert scope["expected_repositories"] == {"sample/widget", "sample/other"}


def test_public_graphql_remains_best_effort(metadata, monkeypatch):
    args, post = metadata
    monkeypatch.delenv("GHRA_IDENTITY_FILE")
    monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
    post.side_effect = [
        _reply(status_code=200, json=lambda: _page("widget", True, "next")),
        _reply(status_code=200, json=lambda: {"errors": [{"message": "fixture"}]}),
    ]
    repos, errors = run_audit._fetch_repo_metadata(args, run_audit.GitHubClient())
    assert not errors
    assert [repo.full_name for repo in repos] == ["sample/widget"]


@pytest.mark.parametrize("login", [None, "elsewhere", "sample"])
def test_private_inventory_never_falls_back_to_cached_or_public(
    metadata, monkeypatch, login
):
    args, _ = metadata
    args.graphql = False
    client = run_audit.GitHubClient()
    monkeypatch.setattr(
        client, "get_authenticated_user", Mock(side_effect=AssertionError)
    )
    monkeypatch.setattr(client, "_fresh_owner", lambda: (login, 0, 1))
    page = Mock(return_value=_reply(status_code=200, json=lambda: [], headers={}))
    monkeypatch.setattr(client, "_request", page)
    monkeypatch.setattr(client, "list_repos", Mock(side_effect=AssertionError))
    with pytest.raises(ValueError, match="owner inventory"):
        run_audit._fetch_repo_metadata(args, client)
    if login == "sample":
        page.assert_called_once()
        assert page.call_args.args[0].endswith("/user/repos")
    else:
        page.assert_not_called()
