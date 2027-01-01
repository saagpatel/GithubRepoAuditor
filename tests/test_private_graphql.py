"""Exercise metadata pagination before either provider can write."""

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


def _page(name, more, cursor):
    node = {
        "name": name,
        "nameWithOwner": f"sample/{name}",
        "isPrivate": True,
        "isFork": False,
        "isArchived": False,
        "createdAt": "2025-01-01T00:00:00Z",
        "updatedAt": "2025-01-01T00:00:00Z",
        "stargazerCount": 0,
        "forkCount": 0,
        "url": f"https://example.invalid/sample/{name}",
    }
    repos = {
        "totalCount": 2,
        "nodes": [node] if name else [],
        "pageInfo": {"hasNextPage": more, "endCursor": cursor},
    }
    return {"data": {"user": {"repositories": repos}}}


@pytest.fixture
def metadata(monkeypatch, tmp_path):
    monkeypatch.setenv("GHRA_IDENTITY_FILE", "fixture")
    monkeypatch.setattr(
        run_audit.GitHubClient, "get_authenticated_user", lambda _: "sample"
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
        writeback_apply=True,
        writeback_target="all",
        notion=False,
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
        Mock(json=lambda: _page("widget", True, "next")),
        Mock(json=lambda: second),
    ]
    github = Mock(side_effect=AssertionError)
    notion = Mock(side_effect=AssertionError)
    monkeypatch.setattr(ops_writeback, "apply_github_writeback", github)
    monkeypatch.setattr(notion_sync, "sync_campaign_actions", notion)
    monkeypatch.setattr(run_audit, "_analyze_repos", Mock(side_effect=AssertionError))
    with pytest.raises(ValueError, match="Incomplete GraphQL"):
        run_audit._run_main_audit_cycle(args, None)
    assert post.call_count == 2
    assert post.call_args.kwargs["json"]["variables"]["cursor"] == "next"
    assert "provider detail" not in caplog.text
    github.assert_not_called()
    notion.assert_not_called()


def test_complete_graphql_freezes_both_pages(metadata):
    args, post = metadata
    post.side_effect = [
        Mock(json=lambda: _page("widget", True, "next")),
        Mock(json=lambda: _page("other", False, None)),
    ]
    repos, errors = run_audit._fetch_repo_metadata(args, run_audit.GitHubClient())
    scope = run_audit._export_scope(args, repos, errors)
    assert scope["expected_repositories"] == {"sample/widget", "sample/other"}


def test_public_graphql_remains_best_effort(metadata, monkeypatch):
    args, post = metadata
    monkeypatch.delenv("GHRA_IDENTITY_FILE")
    monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
    post.side_effect = [
        Mock(json=lambda: _page("widget", True, "next")),
        Mock(json=lambda: {"errors": [{"message": "fixture"}]}),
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
    monkeypatch.setattr(client, "get_authenticated_user", lambda: login)
    page = Mock(return_value=Mock(status_code=200, json=lambda: [], headers={}))
    monkeypatch.setattr(client, "_request", page)
    monkeypatch.setattr(client, "list_repos", Mock(side_effect=AssertionError))
    with pytest.raises(ValueError, match="owner inventory"):
        run_audit._fetch_repo_metadata(args, client)
    if login == "sample":
        page.assert_called_once()
        assert page.call_args.args[0].endswith("/user/repos")
    else:
        page.assert_not_called()


@pytest.mark.parametrize(
    "problem",
    ["shape", "repeated", "malformed", "missing", "contradiction", "short", None],
)
def test_owner_continuation(metadata, monkeypatch, problem):
    from github_repo_auditor.github_client import API_BASE

    client = run_audit.GitHubClient()

    def link(page, rel):
        return (
            f'<{API_BASE}/user/repos?per_page=100&type=owner&page={page}>; rel="{rel}"'
        )

    header = link(2, "next") + ", " + link(2, "last")
    first = Mock(
        status_code=200,
        json=lambda: (
            [{"full_name": "sample/widget"}]
            + (
                []
                if problem == "short"
                else [{"full_name": f"sample/r{i}"} for i in range(99)]
            )
        ),
        headers={"Link": header},
    )
    second = Mock(
        status_code=200,
        json=lambda: {} if problem == "shape" else [{"full_name": "sample/other"}],
        headers={"Link": link(1, "prev")},
    )
    if problem == "repeated":
        second.headers["Link"] = header
    if problem == "malformed":
        second.headers["Link"] = "invalid"
    if problem == "missing":
        first.headers["Link"] = link(2, "last")
    if problem == "contradiction":
        second.headers["Link"] = link(3, "last")
    request = Mock(side_effect=[first, second])
    monkeypatch.setattr(client, "_request", request)
    if problem:
        with pytest.raises(ValueError):
            client._private_inventory()
    else:
        assert len(client._private_inventory()) == 101
    assert request.call_count == (1 if problem in ("missing", "short") else 2)


@pytest.mark.parametrize("extra", [[], [{"full_name": "sample/additional"}], {}])
def test_exact_rest_boundary(extra, monkeypatch):
    client = run_audit.GitHubClient()
    rows = [{"full_name": f"sample/r{i}"} for i in range(100)]
    request = Mock(
        side_effect=[
            Mock(status_code=200, headers={}, json=lambda: rows),
            Mock(status_code=200, headers={}, json=lambda: extra),
        ]
    )
    monkeypatch.setattr(client, "_request", request)
    if extra == []:
        assert client._private_inventory() == rows
    else:
        with pytest.raises(ValueError):
            client._private_inventory()
    assert request.call_args.args[1]["page"] == "2"
