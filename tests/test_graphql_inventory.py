"""Offline inventory validation."""

from __future__ import annotations
from json import dumps
from unittest.mock import Mock
import pytest
from github_repo_auditor import graphql_client


@pytest.fixture(autouse=True)
def account(monkeypatch):
    lookup = Mock(return_value=("sample", 0, 1))
    monkeypatch.setattr(
        "github_repo_auditor.github_client.GitHubClient._fresh_owner", lookup
    )
    return lookup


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


@pytest.mark.parametrize(
    "fault", ["missing", "wrong", "duplicate", "count", "cursor", "errors", None]
)
def test_complete_graphql(monkeypatch, fault, account):
    account.return_value = ("sample", 0, 2)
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
        side_effect=[_reply(status_code=200, json=Mock(return_value=p)) for p in pages]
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
            _reply(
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


@pytest.mark.parametrize("flag", ["private", "fork", "archived"])
@pytest.mark.parametrize("value", [None, 0, "false"])
def test_strict_flags(monkeypatch, flag, value):
    page = _page("widget", False, None)
    data = page["data"]["user"]["repositories"]
    data["totalCount"] = 1
    data["nodes"][0]["is" + flag.title()] = value
    monkeypatch.setattr(
        graphql_client.requests.Session,
        "post",
        Mock(return_value=_reply(status_code=200, json=lambda: page)),
    )
    with pytest.raises(ValueError, match="identity"):
        graphql_client.bulk_fetch_repos("sample", "fixture", require_complete=True)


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
    post = Mock(return_value=_reply(status_code=200, json=lambda: page))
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
    post = Mock(return_value=_reply(status_code=200, json=lambda: page))
    monkeypatch.setattr(graphql_client.requests.Session, "post", post)
    node[key] = value
    with pytest.raises(ValueError):
        graphql_client.bulk_fetch_repos("sample", "fixture", require_complete=True)
    del node[key]
    with pytest.raises(ValueError):
        graphql_client.bulk_fetch_repos("sample", "fixture", require_complete=True)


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
    post = Mock(return_value=_reply(status_code=200, json=lambda: page))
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


@pytest.mark.parametrize("duplicate", [True, False])
def test_bound_graphql(monkeypatch, duplicate):
    import requests

    monkeypatch.setattr(
        requests.sessions, "get_netrc_auth", lambda *_: ("ambient", "fixture")
    )
    page = _page("widget", False, None)
    page["data"]["user"]["repositories"]["totalCount"] = 1

    def send(self, request, **kwargs):
        assert request.headers["Authorization"] == "bearer fixture"
        assert kwargs["allow_redirects"] is False
        response = requests.Response()
        response.status_code = 200
        payload = dumps(page)
        if duplicate:
            payload = payload.replace(
                '"isPrivate": true', '"isPrivate":false,"isPrivate":true'
            )
        response._content = payload.encode()
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    if duplicate:
        with pytest.raises(ValueError, match="duplicate"):
            graphql_client.bulk_fetch_repos("sample", "fixture", require_complete=True)
    else:
        assert (
            len(
                graphql_client.bulk_fetch_repos(
                    "sample", "fixture", require_complete=True
                )
            )
            == 1
        )


@pytest.mark.parametrize(
    "fault", ["root", "user", "page", "missing_cursor", "object", "blank"]
)
def test_terminal_page_shape(monkeypatch, fault):
    page = _page("widget", False, None)
    repos = page["data"]["user"]["repositories"]
    repos["totalCount"] = 1
    if fault == "root":
        page = None
    elif fault == "user":
        page["data"]["user"] = None
    elif fault == "page":
        repos["pageInfo"] = None
    elif fault == "missing_cursor":
        del repos["pageInfo"]["endCursor"]
    else:
        repos["pageInfo"]["endCursor"] = {} if fault == "object" else " "
    post = Mock(return_value=_reply(status_code=200, json=lambda: page))
    monkeypatch.setattr(graphql_client.requests.Session, "post", post)
    with pytest.raises(ValueError, match="Incomplete GraphQL response structure"):
        graphql_client.bulk_fetch_repos("sample", "fixture", require_complete=True)


@pytest.mark.parametrize(
    "counts", [("other", 0, 1), ("sample", 0, 2), ("sample", 1, 0)]
)
def test_owner_coverage(account, monkeypatch, counts):
    account.return_value = counts
    page = _page("widget", False, None)
    page["data"]["user"]["repositories"]["totalCount"] = 1
    post = Mock(return_value=_reply(status_code=200, json=lambda: page))
    monkeypatch.setattr(graphql_client.requests.Session, "post", post)
    with pytest.raises(ValueError, match="owner"):
        graphql_client.bulk_fetch_repos("sample", "fixture", require_complete=True)
    account.assert_called_once()
    assert post.call_count == int(counts[0] == "sample")


@pytest.mark.parametrize("bad_id", [None, " ", 1, "opaque-widget"])
def test_repository_ids_across_pages(monkeypatch, account, bad_id):
    account.return_value = ("sample", 0, 2)
    pages = [_page("widget", True, "cursor"), _page("other", False, None)]
    pages[-1]["data"]["user"]["repositories"]["nodes"][0]["id"] = bad_id
    post = Mock(
        side_effect=[_reply(status_code=200, json=Mock(return_value=p)) for p in pages]
    )
    monkeypatch.setattr(graphql_client.requests.Session, "post", post)
    with pytest.raises(ValueError, match="identity"):
        graphql_client.bulk_fetch_repos("sample", "fixture", require_complete=True)
    assert "id nameWithOwner" in post.call_args.kwargs["json"]["query"]


@pytest.mark.parametrize("swapped", [True, False])
def test_visibility_pair(monkeypatch, account, swapped):
    account.return_value = ("sample", 1, 1)
    pages = [_page("widget", True, "cursor"), _page("other", False, None)]
    first, second = [p["data"]["user"]["repositories"]["nodes"][0] for p in pages]
    second["visibility"] = "PUBLIC"
    first["isPrivate"] = not swapped
    second["isPrivate"] = swapped
    post = Mock(
        side_effect=[_reply(status_code=200, json=Mock(return_value=p)) for p in pages]
    )
    monkeypatch.setattr(graphql_client.requests.Session, "post", post)
    if swapped:
        with pytest.raises(ValueError, match="identity"):
            graphql_client.bulk_fetch_repos("sample", "fixture", require_complete=True)
    else:
        rows = graphql_client.bulk_fetch_repos(
            "sample", "fixture", require_complete=True
        )
        assert [r["private"] for r in rows] == [True, False]
    assert "nameWithOwner visibility" in post.call_args.kwargs["json"]["query"]
