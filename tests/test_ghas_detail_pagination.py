"""Offline checks for authenticated Dependabot detail pagination."""

from unittest.mock import Mock

import pytest
import requests

from github_repo_auditor import ghas_alert_details as details


def response(page, *, link=None, status=200):
    result = Mock(spec=requests.Response)
    result.status_code = status
    result.links = {"next": {"url": link}} if link else {}
    result.headers = {}
    result.json.return_value = page
    return result


@pytest.fixture
def endpoint(monkeypatch):
    monkeypatch.setattr(
        details, "GITHUB_API_BASE_URL", "https://api.example.test/api/v3"
    )
    return "https://api.example.test/api/v3/repos/example/project/dependabot/alerts"


def fetch(session):
    complete = {}
    result = details.fetch_dependabot_details(
        [{"metadata": {"name": "project", "full_name": "example/project"}}],
        token="synthetic",
        session=session,
        completeness=complete,
    )
    return result, complete


@pytest.mark.parametrize(
    "next_url",
    [
        "https://other.example.test/api/v3/repos/example/project/dependabot/alerts?page=2",
        "https://api.example.test/api/v3/repos/example/other/dependabot/alerts?page=2",
        "http://api.example.test/api/v3/repos/example/project/dependabot/alerts?page=2",
        "https://api.example.test:444/api/v3/repos/example/project/dependabot/alerts?page=2",
        "https://api.example.test:0/api/v3/repos/example/project/dependabot/alerts?page=2",
        "https://user@api.example.test/api/v3/repos/example/project/dependabot/alerts?page=2",
    ],
)
def test_mismatched_next_link_is_incomplete_without_second_request(endpoint, next_url):
    session = Mock(spec=requests.Session)
    session.get.return_value = response([{"number": 1}], link=next_url)
    result, complete = fetch(session)
    assert result == {"project": []}
    assert complete == {"project": False}
    session.get.assert_called_once_with(
        endpoint,
        params={"state": "open", "per_page": "100"},
        timeout=30,
        allow_redirects=False,
    )


def test_same_endpoint_pagination_on_configured_prefix(endpoint):
    session = Mock(spec=requests.Session)
    next_url = endpoint + "?page=2"
    alias = "https://api.example.test/api/v3/repositories/123/dependabot/alerts"
    session.get.side_effect = [
        response([{"number": 99}], link=next_url),
        response({"id": 123, "full_name": "example/project"}),
        response(
            [
                {
                    "number": 1,
                    "security_advisory": {"severity": "low"},
                    "security_vulnerability": {"first_patched_version": None},
                }
            ],
            link=alias + "?page=2",
        ),
        response(
            [
                {
                    "number": 2,
                    "security_advisory": {"severity": "low"},
                    "security_vulnerability": {"first_patched_version": None},
                }
            ]
        ),
    ]
    result, complete = fetch(session)
    assert complete == {"project": True}
    assert len(result["project"]) == 2
    assert session.get.call_args.args == (alias,)
    assert session.get.call_args.kwargs == {
        "params": {"state": "open", "per_page": "100", "page": "2"},
        "timeout": 30,
        "allow_redirects": False,
    }


def test_redirect_is_incomplete(endpoint):
    session = Mock(spec=requests.Session)
    session.get.return_value = response([], status=302)
    result, complete = fetch(session)
    assert result == {"project": []}
    assert complete == {"project": False}
    assert session.get.call_count == 1


def test_header_fallback_also_rejects_mismatch(endpoint):
    session = Mock(spec=requests.Session)
    page = response([])
    page.headers = {"Link": '<https://other.example.test/page>; rel="next"'}
    session.get.return_value = page
    result, complete = fetch(session)
    assert result == {"project": []}
    assert complete == {"project": False}
    assert session.get.call_count == 1


@pytest.mark.parametrize("data", [{}, [None]])
def test_incomplete_page_never_reports_success(endpoint, data):
    session = Mock(spec=requests.Session)
    session.get.return_value = response(data)
    assert fetch(session) == ({"project": []}, {"project": False})


def test_ordinary_detail_preserves_existing_schema(endpoint):
    session = Mock(spec=requests.Session)
    session.get.return_value = response([{"number": 1}])
    result = details.fetch_dependabot_details(
        [{"metadata": {"name": "project", "full_name": "example/project"}}],
        token="synthetic",
        session=session,
    )
    assert result["project"][0]["first_patched_version"] is None
    assert "first_patched_version_status" not in result["project"][0]
