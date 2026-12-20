"""Synthetic checks for complete, repository-bound GHAS pagination."""

from unittest.mock import Mock

import pytest
import requests

from github_repo_auditor import ghas_alert_details as details
from github_repo_auditor import ghas_alerts as alerts

BASE = "https://api.example.test/api/v3"
ENDPOINT = BASE + "/repos/example/project/dependabot/alerts"
ALIAS = BASE + "/repositories/123/dependabot/alerts"
FILTERS = {"state": "open", "per_page": "100"}


def response(data, header="", status=200):
    result = Mock(spec=requests.Response)
    result.status_code = status
    result.headers = {"Link": header} if header else {}
    result.links = {}
    result.json.return_value = data
    return result


def link(url):
    return f'<{url}>; rel="next"'


@pytest.mark.parametrize(
    "header",
    [
        link(ENDPOINT + "?state=fixed&page=2"),
        link(ENDPOINT + "?per_page=1&page=2"),
        link(ENDPOINT + "?page=2&state=open&state=fixed"),
        link(ENDPOINT + "?per_page=100&state=open"),
        link(ENDPOINT + "?page=1"),
        link(ENDPOINT + "?page=3"),
        link(ENDPOINT + "?before=previous"),
        '<>; rel="next"',
        '<https://api.example.test/>; rel="next",',
    ],
)
def test_invalid_or_repeated_continuation_is_incomplete(monkeypatch, header):
    monkeypatch.setattr(details, "GITHUB_API_BASE_URL", BASE)
    session = Mock(spec=requests.Session)
    session.get.return_value = response([{}], header)
    complete = {}
    result = details.fetch_dependabot_details(
        [{"metadata": {"name": "project", "full_name": "example/project"}}],
        token="synthetic",
        session=session,
        completeness=complete,
    )
    assert result == {"project": []} and complete == {"project": False}
    session.get.assert_called_once_with(
        ENDPOINT, params=FILTERS, timeout=30, allow_redirects=False
    )


@pytest.mark.parametrize("repository_id", [123, 456])
def test_numeric_alias_requires_separately_verified_repository(repository_id):
    session = Mock(spec=requests.Session)
    session.get.side_effect = [
        response([{"n": 1}], link(ALIAS + "?page=2")),
        response({"id": repository_id, "full_name": "example/project"}),
        response([{"n": 2}]),
    ]
    if repository_id == 123:
        assert alerts._paginate(session, ENDPOINT, FILTERS) == [{"n": 1}, {"n": 2}]
        assert session.get.call_count == 3
        session.get.assert_called_with(
            ALIAS, params={**FILTERS, "page": "2"}, timeout=30, allow_redirects=False
        )
    else:
        with pytest.raises(ValueError):
            alerts._paginate(session, ENDPOINT, FILTERS)
        assert session.get.call_count == 2
    assert session.get.call_args_list[1].args == (BASE + "/repos/example/project",)
    assert session.get.call_args_list[1].kwargs["allow_redirects"] is False


def test_redirected_repository_metadata_cannot_authorize_alias():
    session = Mock(spec=requests.Session)
    session.get.side_effect = [
        response([], link(ALIAS + "?page=2")),
        response({"id": 123, "full_name": "example/project"}, status=302),
    ]
    with pytest.raises(ValueError):
        alerts._paginate(session, ENDPOINT, FILTERS)
    assert session.get.call_count == 2


def test_numeric_alias_cannot_change_api_prefix_or_alert_kind():
    for target in (
        "https://api.example.test/repositories/123/dependabot/alerts?page=2",
        BASE + "/repositories/123/secret-scanning/alerts?page=2",
    ):
        session = Mock(spec=requests.Session)
        session.get.return_value = response([], link(target))
        with pytest.raises(ValueError):
            alerts._paginate(session, ENDPOINT, FILTERS)
        assert session.get.call_count == 1


def test_numbered_pages_cannot_switch_to_a_cursor():
    session = Mock(spec=requests.Session)
    session.get.side_effect = [
        response([{}], link(ENDPOINT + "?page=2")),
        response([{}], link(ENDPOINT + "?after=next")),
    ]
    with pytest.raises(ValueError, match="inconsistent"):
        alerts._paginate(session, ENDPOINT, FILTERS)
    assert session.get.call_count == 2
