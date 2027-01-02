"""Offline inventory validation."""

from __future__ import annotations
from json import dumps
from unittest.mock import Mock
import pytest
from github_repo_auditor.github_client import GitHubClient


def _reply(*, json, **kwargs):
    from unittest.mock import PropertyMock

    response = Mock(json=json, **kwargs)
    type(response).content = PropertyMock(side_effect=lambda: dumps(json()).encode())
    return response


def _owner_row():
    return dict(
        name="widget",
        id=1,
        full_name="sample/widget",
        owner={"login": "sample"},
        description=None,
        language=None,
        private=True,
        visibility="private",
        fork=False,
        archived=False,
        created_at="2025-01-01T00:00:00Z",
        updated_at="2025-01-01T00:00:00Z",
        pushed_at=None,
        default_branch="trunk",
        stargazers_count=0,
        forks_count=0,
        open_issues_count=0,
        size=0,
        html_url="https://github.com/sample/widget",
        clone_url="https://github.com/sample/widget.git",
        topics=[],
    )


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
    first = _reply(
        status_code=200,
        json=lambda: (
            [{"full_name": "sample/widget", "id": 1}]
            + (
                []
                if problem == "short"
                else [{"full_name": f"sample/r{i}", "id": i + 2} for i in range(99)]
            )
        ),
        headers={"Link": header},
    )
    second = _reply(
        status_code=200,
        json=lambda: (
            {} if problem == "shape" else [{"full_name": "sample/other", "id": 101}]
        ),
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


@pytest.mark.parametrize(
    "extra", [[], [{"full_name": "sample/additional", "id": 102}], {}]
)
def test_exact_rest_boundary(extra, monkeypatch):
    client = GitHubClient()
    rows = [{"full_name": f"sample/r{i}", "id": i + 2} for i in range(100)]
    request = Mock(
        side_effect=[
            _reply(status_code=200, headers={}, json=lambda: rows),
            _reply(status_code=200, headers={}, json=lambda: extra),
        ]
    )
    monkeypatch.setattr(client, "_request", request)
    if extra == []:
        assert client._private_inventory() == rows
    else:
        with pytest.raises(ValueError):
            client._private_inventory()
    assert request.call_args.args[1]["page"] == "2"


@pytest.mark.parametrize("login", [None, "foreign", "sample"])
def test_no_fallback(monkeypatch, login):
    client = GitHubClient()
    monkeypatch.setattr(client, "_fresh_owner", lambda: (login, 0, 1))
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
    rows = [{"full_name": f"sample/r{i}", "id": i + 2} for i in range(200)]
    extra = [{"full_name": "sample/extra", "id": 202}] if fault == "extra" else []
    header = f'<{url}2>; rel="prev"'
    if fault == "malformed":
        header = "invalid"
    if fault == "last":
        header = f'<{url}4>; rel="last"'
    request = Mock(
        side_effect=[
            _reply(
                status_code=200,
                headers={"Link": f'<{url}2>; rel="next", <{url}2>; rel="last"'},
                json=lambda: rows[:100],
            ),
            _reply(
                status_code=200,
                headers={"Link": f'<{url}1>; rel="prev"'},
                json=lambda: rows[100:],
            ),
            _reply(status_code=200, headers={"Link": header}, json=lambda: extra),
        ]
    )
    monkeypatch.setattr(client, "_request", request)
    if fault:
        with pytest.raises(ValueError):
            client._private_inventory()
    else:
        assert client._private_inventory() == rows
    assert request.call_args.args[1]["page"] == "3"


@pytest.mark.parametrize("flag", ["private", "fork", "archived"])
@pytest.mark.parametrize("value", [None, 0, "false"])
def test_strict_flags(monkeypatch, flag, value):
    row = _owner_row()
    row[flag] = value
    client = GitHubClient()
    monkeypatch.setattr(client, "_fresh_owner", lambda: ("sample", 0, 1))
    monkeypatch.setattr(client, "_private_inventory", lambda: [row])
    monkeypatch.setattr(client, "_request", Mock(side_effect=AssertionError))
    with pytest.raises(ValueError, match="inventory row"):
        client.get_repo_metadata("sample", fresh_owner_inventory=True)


@pytest.mark.parametrize(
    "kind",
    ["http", "redirect", "padded", "duplicate", "partial", "invalid", "empty", "valid"],
)
def test_strict_languages(monkeypatch, kind):
    import requests

    client = GitHubClient()
    monkeypatch.setattr(client, "_fresh_owner", lambda: ("sample", 0, 1))
    monkeypatch.setattr(client, "_private_inventory", lambda: [_owner_row()])
    payload = {
        "empty": {},
        "invalid": {"Python": False},
        "padded": {" Python": 2},
        "duplicate": {"Python": 1, "python": 2},
    }.get(kind, {"Python": 42})
    request = Mock(
        return_value=_reply(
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
    monkeypatch.setattr(client, "_fresh_owner", lambda: ("sample", 0, 1))
    monkeypatch.setattr(client, "_private_inventory", lambda: [row])
    request = Mock(side_effect=AssertionError)
    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(
        ValueError,
        match="inventory row" if key in ("owner", "full_name") else "audit metadata",
    ):
        client.get_repo_metadata("sample", fresh_owner_inventory=True)
    request.assert_not_called()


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
    if isinstance(payload, dict):
        payload.update(public_repos=0, owned_private_repos=1)
    response = _reply(
        status_code={"partial": 206, "redirect": 302}.get(fault, 200),
        history=[Mock()] if fault == "followed" else [],
        json=lambda: payload,
    )
    request = Mock(
        side_effect=[response, _reply(status_code=200, history=[], json=lambda: {})]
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


@pytest.mark.parametrize("duplicate", [None, 0, 1, 2])
def test_bound_request(monkeypatch, duplicate):
    import requests

    monkeypatch.setattr(
        requests.sessions, "get_netrc_auth", lambda *_: ("ambient", "fixture")
    )
    client = GitHubClient(token="fixture")
    bodies = [
        b'{"login":"sample","public_repos":0,"owned_private_repos":1}',
        dumps([_owner_row()]).encode(),
        b'{"Python":10}',
    ]
    if duplicate is not None:
        bodies[duplicate] = [
            b'{"login":"other","login":"sample","public_repos":0,"owned_private_repos":1}',
            bodies[1].replace(b'"private": true', b'"private":false,"private":true'),
            b'{"Python":1,"Python":10}',
        ][duplicate]
    sent = []

    def send(request, **kwargs):
        sent.append(request.url)
        assert request.headers["Authorization"] == "token fixture"
        assert kwargs["allow_redirects"] is False
        response = requests.Response()
        response.status_code = 200
        response._content = bodies.pop(0)
        return response

    monkeypatch.setattr(client.session, "send", send)
    if duplicate is None:
        rows, errors = client.get_repo_metadata("sample", fresh_owner_inventory=True)
        assert not errors and rows[0].languages == {"Python": 10}
        assert len(sent) == 3
    else:
        with pytest.raises(ValueError):
            client.get_repo_metadata("sample", fresh_owner_inventory=True)
        assert len(sent) == duplicate + 1


@pytest.mark.parametrize(
    "public,private,visible",
    [
        (1, 1, False),
        (0, 2, True),
        (1, 1, True),
        (None, 1, True),
        (0, None, True),
        (0, True, True),
        (-1, 1, True),
    ],
)
def test_partial_visibility(monkeypatch, public, private, visible):
    client = GitHubClient(token="fixture")
    info = {"login": "sample"}
    if public is not None:
        info["public_repos"] = public
    if private is not None:
        info["owned_private_repos"] = private
    request = Mock(return_value=_reply(status_code=200, history=[], json=lambda: info))
    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(
        client,
        "_private_inventory",
        lambda: [
            {
                **_owner_row(),
                "private": visible,
                "visibility": "private" if visible else "public",
            }
        ],
    )
    with pytest.raises(ValueError, match="owner inventory"):
        client.get_repo_metadata("sample", fresh_owner_inventory=True)
    request.assert_called_once()


@pytest.mark.parametrize("fail", [True, False])
def test_private_progress(monkeypatch, capsys, fail):
    client = GitHubClient(token="fixture")
    monkeypatch.setattr(client, "_fresh_owner", lambda: ("sample", 0, 1))
    monkeypatch.setattr(client, "_private_inventory", lambda: [_owner_row()])
    monkeypatch.setattr(
        client,
        "_request",
        Mock(
            return_value=_reply(
                status_code=206 if fail else 200, history=[], json=lambda: {}
            )
        ),
    )
    if fail:
        with pytest.raises(ValueError):
            client.get_repo_metadata("sample", fresh_owner_inventory=True)
    else:
        client.get_repo_metadata("sample", fresh_owner_inventory=True)
        callback = Mock()
        client.get_repo_metadata("sample", callback, fresh_owner_inventory=True)
        callback.assert_called_once_with(1, 1, "widget")
    assert not capsys.readouterr().err


@pytest.mark.parametrize("bad_id", [None, True, "1", 0, -1, 1])
def test_repository_ids_across_pages(monkeypatch, bad_id):
    from github_repo_auditor.github_client import API_BASE

    client = GitHubClient(token="fixture")
    monkeypatch.setattr(client, "_fresh_owner", lambda: ("sample", 0, 101))
    url = API_BASE + "/user/repos?per_page=100&type=owner&page=2"
    rows = []
    for i in range(101):
        name = f"r{i}"
        html = f"https://github.com/sample/{name}"
        rows.append(
            {
                **_owner_row(),
                "id": i + 1,
                "name": name,
                "full_name": f"sample/{name}",
                "html_url": html,
                "clone_url": html + ".git",
            }
        )
    rows[-1]["id"] = bad_id
    request = Mock(
        side_effect=[
            _reply(
                status_code=200,
                headers={"Link": f'<{url}>; rel="next", <{url}>; rel="last"'},
                json=lambda: rows[:100],
            ),
            _reply(status_code=200, headers={}, json=lambda: rows[100:]),
        ]
    )
    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(ValueError, match="inventory identity"):
        client.get_repo_metadata("sample", fresh_owner_inventory=True)
    assert request.call_count == 2


@pytest.mark.parametrize("fault", ["swapped", "missing", "internal", None])
def test_visibility_pair(monkeypatch, fault):
    client = GitHubClient(token="fixture")
    monkeypatch.setattr(client, "_fresh_owner", lambda: ("sample", 1, 1))
    private = _owner_row()
    public = {
        **_owner_row(),
        "private": False,
        "visibility": "public",
        "id": 2,
        "name": "other",
        "full_name": "sample/other",
        "html_url": "https://github.com/sample/other",
        "clone_url": "https://github.com/sample/other.git",
    }
    if fault == "swapped":
        public["private"], private["private"] = True, False
    elif fault == "missing":
        del public["visibility"]
    elif fault:
        private["visibility"] = fault
    monkeypatch.setattr(client, "_private_inventory", lambda: [private, public])
    request = Mock(return_value=_reply(status_code=200, history=[], json=lambda: {}))
    monkeypatch.setattr(client, "_request", request)
    if fault:
        with pytest.raises(ValueError, match="inventory row"):
            client.get_repo_metadata("sample", fresh_owner_inventory=True)
        request.assert_not_called()
    else:
        rows, errors = client.get_repo_metadata("sample", fresh_owner_inventory=True)
        assert not errors and [row.private for row in rows] == [True, False]


@pytest.mark.parametrize("languages", [{"Python": 1}, {"C": 1}, {}])
def test_primary_membership(monkeypatch, languages):
    client = GitHubClient(token="fixture")
    monkeypatch.setattr(client, "_fresh_owner", lambda: ("sample", 0, 1))
    monkeypatch.setattr(
        client, "_private_inventory", lambda: [{**_owner_row(), "language": "Python"}]
    )
    monkeypatch.setattr(
        client,
        "_request",
        lambda *a, **kw: _reply(status_code=200, history=[], json=lambda: languages),
    )
    if "Python" in languages:
        rows, errors = client.get_repo_metadata("sample", fresh_owner_inventory=True)
        assert not errors and rows[0].languages == languages
    else:
        with pytest.raises(ValueError, match="Incomplete private owner metadata"):
            client.get_repo_metadata("sample", fresh_owner_inventory=True)
