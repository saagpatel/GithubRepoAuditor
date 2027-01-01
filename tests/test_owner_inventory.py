"""No network or campaign dependencies."""

from __future__ import annotations
from unittest.mock import Mock
import pytest
from github_repo_auditor import graphql_client
from github_repo_auditor.github_client import GitHubClient


def _page(name, more, cursor):
    node = {
        "name": name,
        "nameWithOwner": f"sample/{name}",
        "languages": {"totalCount": 0, "pageInfo": {"hasNextPage": False}, "edges": []},
        "repositoryTopics": {
            "totalCount": 0,
            "pageInfo": {"hasNextPage": False},
            "nodes": [],
        },
        "isPrivate": True,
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


@pytest.mark.parametrize(
    "problem",
    ["shape", "repeated", "malformed", "missing", "contradiction", "short", None],
)
def test_owner_continuation(monkeypatch, problem):
    from github_repo_auditor.github_client import API_BASE

    client = GitHubClient()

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
    client = GitHubClient()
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


@pytest.mark.parametrize(
    "fault", ["missing", "wrong", "duplicate", "count", "cursor", "errors", None]
)
def test_complete_graphql(monkeypatch, fault):
    pages = [_page("widget", True, "next"), _page("other", False, None)]
    data = pages[1]["data"]["user"]["repositories"]
    if fault == "missing":
        data["nodes"] = []
    if fault == "wrong":
        data["nodes"][0]["nameWithOwner"] = "foreign/other"
    if fault == "duplicate":
        data["nodes"] = pages[0]["data"]["user"]["repositories"]["nodes"]
    if fault == "count":
        data["totalCount"] = 3
    if fault == "cursor":
        pages[0]["data"]["user"]["repositories"]["pageInfo"]["endCursor"] = " "
    if fault == "errors":
        pages[1]["errors"] = [{"message": "partial"}]
    post = Mock(
        side_effect=[Mock(status_code=200, json=Mock(return_value=p)) for p in pages]
    )
    monkeypatch.setattr(graphql_client.requests.Session, "post", post)
    if fault:
        with pytest.raises(
            ValueError,
            match="repository identity" if fault == "wrong" else "Incomplete GraphQL",
        ):
            graphql_client.bulk_fetch_repos("sample", "fixture", require_complete=True)
    else:
        assert (
            len(
                graphql_client.bulk_fetch_repos(
                    "sample", "fixture", require_complete=True
                )
            )
            == 2
        )


@pytest.mark.parametrize("login", [None, "foreign", "sample"])
def test_no_fallback(monkeypatch, login):
    client = GitHubClient()
    monkeypatch.setattr(client, "_fresh_owner", lambda: login)
    monkeypatch.setattr(client, "list_repos", Mock(side_effect=AssertionError))
    fetch = Mock(return_value=[{**_owner_row(), "owner": {"login": "other"}}])
    monkeypatch.setattr(client, "_private_inventory", fetch)
    with pytest.raises(ValueError):
        client.get_repo_metadata("sample", fresh_owner_inventory=True)
    assert fetch.call_count == int(login == "sample")


@pytest.mark.parametrize("fault", ["extra", "malformed", "last", None])
def test_second_boundary(fault, monkeypatch):
    from github_repo_auditor.github_client import API_BASE

    client = GitHubClient()
    url = API_BASE + "/user/repos?per_page=100&type=owner&page="
    rows = [{"full_name": f"sample/r{i}"} for i in range(200)]
    extra = [{"full_name": "sample/extra"}] if fault == "extra" else []
    header = f'<{url}2>; rel="prev"'
    if fault == "malformed":
        header = "invalid"
    if fault == "last":
        header = f'<{url}4>; rel="last"'
    request = Mock(
        side_effect=[
            Mock(
                status_code=200,
                headers={"Link": f'<{url}2>; rel="next", <{url}2>; rel="last"'},
                json=lambda: rows[:100],
            ),
            Mock(
                status_code=200,
                headers={"Link": f'<{url}1>; rel="prev"'},
                json=lambda: rows[100:],
            ),
            Mock(status_code=200, headers={"Link": header}, json=lambda: extra),
        ]
    )
    monkeypatch.setattr(client, "_request", request)
    if fault:
        with pytest.raises(ValueError):
            client._private_inventory()
    else:
        assert client._private_inventory() == rows
    assert request.call_args.args[1]["page"] == "3"


@pytest.mark.parametrize("fault", ["viewer", "status", "oversize"])
def test_strict_page(monkeypatch, fault):
    pages = [_page("widget", True, "next"), _page("other", False, None)]
    if fault == "viewer":
        pages[1]["data"]["viewer"]["login"] = "other"
    if fault == "oversize":
        for p in pages:
            p["data"]["user"]["repositories"]["totalCount"] = 102
        pages[1]["data"]["user"]["repositories"]["nodes"] = [
            _page(f"repo{i}", False, None)["data"]["user"]["repositories"]["nodes"][0]
            for i in range(101)
        ]
    post = Mock(
        side_effect=[
            Mock(
                status_code=206 if i and fault == "status" else 200,
                json=Mock(return_value=p),
            )
            for i, p in enumerate(pages)
        ]
    )
    monkeypatch.setattr(graphql_client.requests.Session, "post", post)
    with pytest.raises(ValueError):
        graphql_client.bulk_fetch_repos("sample", "fixture", require_complete=True)
    query = post.call_args.kwargs["json"]["query"]
    assert "viewer { login }" in query and "totalCount\n      pageInfo" in query
    assert "viewer" not in graphql_client.REPOS_QUERY


def _owner_row():
    node = _page("widget", False, None)["data"]["user"]["repositories"]["nodes"][0]
    return {**graphql_client._map_to_rest_format(node), "owner": {"login": "sample"}}


@pytest.mark.parametrize("flag", ["private", "fork", "archived"])
@pytest.mark.parametrize("value", [None, 0, "false"])
def test_strict_flags(monkeypatch, flag, value):
    row = _owner_row()
    row[flag] = value
    client = GitHubClient()
    monkeypatch.setattr(client, "_fresh_owner", lambda: "sample")
    monkeypatch.setattr(client, "_private_inventory", lambda: [row])
    monkeypatch.setattr(client, "_request", Mock(side_effect=AssertionError))
    with pytest.raises(ValueError, match="inventory row"):
        client.get_repo_metadata("sample", fresh_owner_inventory=True)
    page = _page("widget", False, None)
    data = page["data"]["user"]["repositories"]
    data["totalCount"] = 1
    data["nodes"][0]["is" + flag.title()] = value
    monkeypatch.setattr(
        graphql_client.requests.Session,
        "post",
        Mock(return_value=Mock(status_code=200, json=lambda: page)),
    )
    with pytest.raises(ValueError, match="identity"):
        graphql_client.bulk_fetch_repos("sample", "fixture", require_complete=True)


@pytest.mark.parametrize(
    "kind",
    ["http", "redirect", "padded", "duplicate", "partial", "invalid", "empty", "valid"],
)
def test_strict_languages(monkeypatch, kind):
    import requests

    client = GitHubClient()
    monkeypatch.setattr(client, "_fresh_owner", lambda: "sample")
    monkeypatch.setattr(client, "_private_inventory", lambda: [_owner_row()])
    payload = {
        "empty": {},
        "invalid": {"Python": False},
        "padded": {" Python": 2},
        "duplicate": {"Python": 1, "python": 2},
    }.get(kind, {"Python": 42})
    request = Mock(
        return_value=Mock(
            status_code=206 if kind == "partial" else 200,
            history=[Mock(status_code=301)] if kind == "redirect" else [],
            json=lambda: payload,
        )
    )
    if kind == "http":
        request.side_effect = requests.HTTPError("forbidden")
    monkeypatch.setattr(client, "_request", request)
    if kind in ("valid", "empty"):
        metadata, errors = client.get_repo_metadata(
            "sample", fresh_owner_inventory=True
        )
        assert not errors and len(metadata) == 1 and metadata[0].languages == payload
    else:
        with pytest.raises(ValueError, match="Incomplete private owner metadata"):
            client.get_repo_metadata("sample", fresh_owner_inventory=True)
    request.assert_called_once()
    assert request.call_args.kwargs["allow_redirects"] is False
    if kind == "http":
        monkeypatch.setattr(client, "_fetch_json", Mock(side_effect=requests.HTTPError))
        assert client.get_languages("sample", "widget") == {}


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "short",
        "more",
        "negative",
        "string",
        "bool",
        "blank",
        "duplicate",
        "bad_edge",
        "primary",
        "topic",
        None,
    ],
)
def test_language_inventory(monkeypatch, fault):
    page = _page("widget", False, None)
    repos = page["data"]["user"]["repositories"]
    repos["totalCount"] = 1
    node = repos["nodes"][0]
    languages = node["languages"]
    edges = [{"node": {"name": f"language{i}"}, "size": i} for i in range(11)]
    languages.update(totalCount=11, edges=edges)
    if fault == "missing":
        del node["languages"]
    if fault == "short":
        edges.pop()
    if fault == "more":
        languages["pageInfo"]["hasNextPage"] = True
    if fault in ("negative", "string", "bool"):
        edges[0]["size"] = {"negative": -1, "string": "0", "bool": True}[fault]
    if fault in ("blank", "duplicate"):
        edges[0]["node"]["name"] = " " if fault == "blank" else "language1"
    if fault == "bad_edge":
        edges[0] = None
    node["primaryLanguage"] = {"name": "other" if fault == "primary" else "language1"}
    if fault == "topic":
        node["repositoryTopics"]["pageInfo"]["hasNextPage"] = True
    post = Mock(return_value=Mock(status_code=200, json=lambda: page))
    monkeypatch.setattr(graphql_client.requests.Session, "post", post)
    if fault:
        with pytest.raises(ValueError):
            graphql_client.bulk_fetch_repos("sample", "fixture", require_complete=True)
    else:
        rows = graphql_client.bulk_fetch_repos(
            "sample", "fixture", require_complete=True
        )
        assert rows[0]["_languages"] == {f"language{i}": i for i in range(11)}
    query = post.call_args.kwargs["json"]["query"]
    assert "languages(first: 100," in query
    assert query.count("totalCount pageInfo { hasNextPage }") == 2
    assert "languages(first: 10," in graphql_client.REPOS_QUERY


@pytest.mark.parametrize(
    "key,value",
    [
        ("owner", {"login": "other"}),
        ("full_name", "other/widget"),
        ("topics", "cli"),
        ("topics", ["a", 1]),
        ("created_at", None),
        ("updated_at", "2020-01-01"),
        ("updated_at", "2020-01-01T20:00:00+12:60"),
        ("created_at", "2020-01-01T20:00:00+00:99"),
        ("pushed_at", "bad"),
        ("stargazers_count", "12"),
        ("forks_count", -1),
        ("open_issues_count", True),
        ("size", None),
        ("default_branch", " "),
        ("description", 1),
        ("language", 7),
        ("clone_url", "https://github.com/foreign/repo.git"),
    ],
)
def test_rest_schema(monkeypatch, key, value):
    client = GitHubClient()
    row = {**_owner_row(), key: value}
    monkeypatch.setattr(client, "_fresh_owner", lambda: "sample")
    monkeypatch.setattr(client, "_private_inventory", lambda: [row])
    request = Mock(side_effect=AssertionError)
    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(
        ValueError,
        match="inventory row" if key in ("owner", "full_name") else "audit metadata",
    ):
        client.get_repo_metadata("sample", fresh_owner_inventory=True)
    request.assert_not_called()


@pytest.mark.parametrize(
    "key,value",
    [
        ("issues", {}),
        ("issues", {"totalCount": -1}),
        ("diskUsage", None),
        ("defaultBranchRef", None),
        ("defaultBranchRef", {"name": ""}),
        ("createdAt", None),
        ("updatedAt", "2025-01-01T00:00:00"),
        ("pushedAt", "2025-02-30T00:00:00Z"),
        ("stargazerCount", "12"),
        ("forkCount", True),
        ("description", False),
        ("primaryLanguage", {}),
        ("url", "https://github.com/other/widget"),
    ],
)
def test_graphql_schema(monkeypatch, key, value):
    page = _page("widget", False, None)
    repos = page["data"]["user"]["repositories"]
    repos["totalCount"] = 1
    node = repos["nodes"][0]
    post = Mock(return_value=Mock(status_code=200, json=lambda: page))
    monkeypatch.setattr(graphql_client.requests.Session, "post", post)
    node[key] = value
    with pytest.raises(ValueError):
        graphql_client.bulk_fetch_repos("sample", "fixture", require_complete=True)
    del node[key]
    with pytest.raises(ValueError):
        graphql_client.bulk_fetch_repos("sample", "fixture", require_complete=True)


def test_missing_rest_fields():
    from github_repo_auditor.inventory_metadata import validate_audit_row

    row = _owner_row()
    for key in (
        "created_at",
        "updated_at",
        "pushed_at",
        "topics",
        "description",
        "language",
        "default_branch",
        "stargazers_count",
        "forks_count",
        "open_issues_count",
        "size",
        "html_url",
        "clone_url",
    ):
        with pytest.raises(ValueError):
            validate_audit_row({k: v for k, v in row.items() if k != key})


@pytest.mark.parametrize(
    "fault",
    [
        "missing_token",
        "partial",
        "redirect",
        "followed",
        "list",
        "missing",
        "bad",
        "foreign",
        None,
    ],
)
def test_fresh_auth(monkeypatch, fault):
    from github_repo_auditor.github_client import API_BASE

    client = GitHubClient(token=None if fault == "missing_token" else "fixture")
    client._authenticated_user_loaded = True
    client._authenticated_user = "foreign" if fault is None else "sample"
    payload = {
        "list": [],
        "missing": {},
        "bad": {"login": 1},
        "foreign": {"login": "other"},
    }.get(fault, {"login": "sample"})
    response = Mock(
        status_code={"partial": 206, "redirect": 302}.get(fault, 200),
        history=[Mock()] if fault == "followed" else [],
        json=lambda: payload,
    )
    request = Mock(
        side_effect=[response, Mock(status_code=200, history=[], json=lambda: {})]
    )
    fetch = Mock(return_value=[_owner_row()])
    monkeypatch.setattr(client, "_private_inventory", fetch)
    monkeypatch.setattr(client, "_request", request)
    if fault:
        with pytest.raises(ValueError, match="owner inventory"):
            client.get_repo_metadata("sample", fresh_owner_inventory=True)
        fetch.assert_not_called()
    else:
        metadata, errors = client.get_repo_metadata(
            "sample", fresh_owner_inventory=True
        )
        assert len(metadata) == 1 and not errors
    if fault == "missing_token":
        request.assert_not_called()
    else:
        first = request.call_args_list[0]
        assert first.args == (f"{API_BASE}/user",)
        assert first.kwargs == {"allow_redirects": False}


@pytest.mark.parametrize(
    "pulls", [None, {}, {"totalCount": False}, {"totalCount": -1}, {"totalCount": 3}]
)
def test_issue_count_parity(monkeypatch, pulls):
    page = _page("widget", False, None)
    repos = page["data"]["user"]["repositories"]
    repos["totalCount"] = 1
    node = repos["nodes"][0]
    node["issues"] = {"totalCount": 2}
    if pulls is None:
        del node["pullRequests"]
    else:
        node["pullRequests"] = pulls
    post = Mock(return_value=Mock(status_code=200, json=lambda: page))
    monkeypatch.setattr(graphql_client.requests.Session, "post", post)
    if pulls == {"totalCount": 3}:
        assert (
            graphql_client.bulk_fetch_repos("sample", "fixture", require_complete=True)[
                0
            ]["open_issues_count"]
            == 5
        )
        assert "pullRequests(states: OPEN)" in post.call_args.kwargs["json"]["query"]
        assert (
            graphql_client.bulk_fetch_repos("sample", "fixture")[0]["open_issues_count"]
            == 2
        )
        assert "pullRequests" not in post.call_args.kwargs["json"]["query"]
    else:
        with pytest.raises(ValueError):
            graphql_client.bulk_fetch_repos("sample", "fixture", require_complete=True)
