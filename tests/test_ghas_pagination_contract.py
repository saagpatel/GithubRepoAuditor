"""Synthetic checks for complete, repository-bound GHAS pagination."""

from unittest.mock import Mock
from types import SimpleNamespace
import json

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
    session.get.return_value = response([{"number": 1}], header)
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
        response([{"number": 99}], link(ALIAS + "?page=2")),
        response({"id": repository_id, "full_name": "example/project"}),
        response([{"number": 1}], link(ALIAS + "?page=2")),
        response([{"number": 2}]),
    ]
    if repository_id == 123:
        assert alerts._paginate(session, ENDPOINT, FILTERS) == [
            {"number": 1},
            {"number": 2},
        ]
        assert session.get.call_count == 4
        assert session.get.call_args.args == (ALIAS,)
    else:
        with pytest.raises(ValueError, match="Mismatched alert repository"):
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
    with pytest.raises(ValueError, match="Cannot verify"):
        alerts._paginate(session, ENDPOINT, FILTERS)
    assert session.get.call_count == 2


def test_numeric_alias_cannot_change_api_prefix_or_alert_kind():
    for target in (
        "https://api.example.test/repositories/123/dependabot/alerts?page=2",
        BASE + "/repositories/123/secret-scanning/alerts?page=2",
    ):
        session = Mock(spec=requests.Session)
        session.get.side_effect = [
            response([], link(target)),
            response({"id": 123, "full_name": "example/project"}),
        ]
        with pytest.raises(ValueError):
            alerts._paginate(session, ENDPOINT, FILTERS)
        assert session.get.call_count == 1


def test_numbered_pages_cannot_switch_to_a_cursor():
    session = Mock(spec=requests.Session)
    session.get.side_effect = [
        response([{"number": 99}], link(ENDPOINT + "?page=2")),
        response({"id": 123, "full_name": "example/project"}),
        response([{"number": 1}], link(ENDPOINT + "?page=2")),
        response([{"number": 2}], link(ENDPOINT + "?after=next")),
    ]
    with pytest.raises(ValueError, match="inconsistent"):
        alerts._paginate(session, ENDPOINT, FILTERS)
    assert session.get.call_count == 4


def test_repository_id_is_pinned_even_when_name_is_reassigned():
    session = Mock(spec=requests.Session)
    other = BASE + "/repositories/456/dependabot/alerts"
    session.get.side_effect = [
        response([{"number": 99}], link(ALIAS + "?page=2")),
        response({"id": 123, "full_name": "example/project"}),
        response([{"number": 1}], link(other + "?page=2")),
    ]
    with pytest.raises(ValueError, match="Mismatched alert repository"):
        alerts._paginate(session, ENDPOINT, FILTERS)
    assert session.get.call_count == 3


def test_name_continuation_restarts_at_verified_repository_id():
    session = Mock(spec=requests.Session)
    session.get.side_effect = [
        response([{"number": 99}], link(ENDPOINT + "?page=2")),
        response({"id": 123, "full_name": "example/project"}),
        response([{"number": 1}], link(ENDPOINT + "?page=2")),
        response([{"number": 2}], link(ENDPOINT + "?page=3")),
        response([{"number": 3}]),
    ]
    assert alerts._paginate(session, ENDPOINT, FILTERS) == [
        {"number": 1},
        {"number": 2},
        {"number": 3},
    ]
    assert all(call.args == (ALIAS,) for call in session.get.call_args_list[2:])


def test_count_rejects_overlapping_alert_numbers(monkeypatch):
    monkeypatch.setattr(alerts, "GITHUB_API_BASE_URL", BASE)
    session = Mock(spec=requests.Session)
    first = {"number": 1, "security_advisory": {"severity": "high"}}
    session.get.side_effect = [
        response([first], link(ENDPOINT + "?page=2")),
        response({"id": 123, "full_name": "example/project"}),
        response([first], link(ALIAS + "?page=2")),
        response([first]),
    ]
    counts = alerts._fetch_dependabot_counts(session, "example", "project")
    assert counts["available"] is False
    assert session.get.call_count == 4


@pytest.mark.parametrize("number", [None, 0, -1, True, "1"])
def test_unidentified_alerts_are_incomplete(monkeypatch, number):
    monkeypatch.setattr(alerts, "GITHUB_API_BASE_URL", BASE)
    monkeypatch.setattr(details, "GITHUB_API_BASE_URL", BASE)
    row = {} if number is None else {"number": number}
    session = Mock(spec=requests.Session)
    session.get.return_value = response([row])
    assert (
        alerts._fetch_dependabot_counts(session, "example", "project")["available"]
        is False
    )
    complete = {}
    assert details.fetch_dependabot_details(
        [{"metadata": {"name": "project", "full_name": "example/project"}}],
        token="synthetic",
        session=session,
        completeness=complete,
    ) == {"project": []}
    assert complete == {"project": False}


@pytest.mark.parametrize(
    "parameters",
    ["; rel=next", '; type="application/json"; rel="next"', '; rel=next; title="a, b"'],
)
def test_valid_link_parameters(parameters):
    session = Mock(spec=requests.Session)
    session.get.side_effect = [
        response([{"number": 99}], f"<{ENDPOINT}?page=2>{parameters}"),
        response({"id": 123, "full_name": "example/project"}),
        response([{"number": 1}], f"<{ALIAS}?page=2>{parameters}"),
        response([{"number": 2}]),
    ]
    assert len(alerts._paginate(session, ENDPOINT, FILTERS)) == 2


def test_detail_failure_propagates_to_burndown_and_cli(tmp_path, monkeypatch):
    from github_repo_auditor.app.security_modes import run_security_burndown_mode
    from github_repo_auditor.security_burndown import (
        build_security_burndown,
        render_burndown_markdown,
    )

    monkeypatch.setattr(alerts, "GITHUB_API_BASE_URL", BASE)
    monkeypatch.setattr(details, "GITHUB_API_BASE_URL", BASE)
    session = Mock(spec=requests.Session)
    alert = {"number": 1, "security_advisory": {"severity": "high"}}
    session.get.side_effect = [
        response([alert]),
        response([alert], link("https://other.example.test/alerts?page=2")),
    ]
    counts = alerts._fetch_dependabot_counts(session, "example", "project")
    assert counts["available"] and counts["high"] == 1
    complete = {}
    rows = details.fetch_dependabot_details(
        [{"metadata": {"name": "project", "full_name": "example/project"}}],
        token="synthetic",
        session=session,
        completeness=complete,
    )
    data = {"project": {"dependabot": counts}}
    details.attach_dependabot_details(data, rows, complete)
    assert data["project"]["dependabot_details_complete"] is False
    rendered = render_burndown_markdown(build_security_burndown(data))
    assert "incomplete" in rendered and "— clear" not in rendered
    (tmp_path / "ghas-alerts-example-2026-01-01.json").write_text(json.dumps(data))
    with pytest.raises(SystemExit) as error:
        run_security_burndown_mode(
            SimpleNamespace(output_dir=str(tmp_path), username="example")
        )
    assert error.value.code == 1
    output = next(tmp_path.glob("security-burndown-*.json"))
    assert json.loads(output.read_text())["coverage_complete"] is False
    assert "— clear" not in next(tmp_path.glob("security-burndown-*.md")).read_text()
    assert session.get.call_count == 2


def test_successful_ordinary_report_shape_is_unchanged():
    counts = {"available": True, "critical": 0, "high": 1, "medium": 0, "low": 0}
    data = {"project": {"dependabot": counts.copy()}}
    row = {
        "severity": "high",
        "scope": "runtime",
        "package": "pkg",
        "ecosystem": "npm",
        "first_patched_version": "2.0",
    }
    rows = {"project": [{**row, "first_patched_version_status": "available"}]}
    details.attach_dependabot_details(data, rows, {"project": True})
    assert data == {
        "project": {
            "dependabot": counts,
            "dependabot_details": [row],
        }
    }


@pytest.mark.parametrize("patch", ["missing", "malformed", "null"])
def test_fixability_evidence_reaches_burndown_cli(tmp_path, monkeypatch, patch):
    from github_repo_auditor.app.security_modes import run_security_burndown_mode
    from github_repo_auditor.security_burndown import (
        build_security_burndown,
        render_burndown_markdown,
    )

    monkeypatch.setattr(details, "GITHUB_API_BASE_URL", BASE)
    alert = {
        "number": 1,
        "security_advisory": {"severity": "high"},
        "security_vulnerability": {},
        "dependency": {
            "scope": "runtime",
            "package": {"name": "pkg", "ecosystem": "npm"},
        },
    }
    if patch == "malformed":
        alert["security_vulnerability"]["first_patched_version"] = {"identifier": ""}
    elif patch == "null":
        alert["security_vulnerability"]["first_patched_version"] = None
    session = Mock(spec=requests.Session)
    session.get.return_value = response([alert])
    complete = {}
    rows = details.fetch_dependabot_details(
        [{"metadata": {"name": "project", "full_name": "example/project"}}],
        token="synthetic",
        session=session,
        completeness=complete,
    )
    data = {
        "project": {
            "dependabot": {
                "critical": 0,
                "high": 1,
                "medium": 0,
                "low": 0,
                "available": True,
            }
        }
    }
    details.attach_dependabot_details(data, rows, complete)
    markdown = render_burndown_markdown(build_security_burndown(data))
    (tmp_path / "ghas-alerts-example-2026-01-01.json").write_text(json.dumps(data))
    args = SimpleNamespace(output_dir=str(tmp_path), username="example")
    if patch == "null":
        assert complete == {"project": True}
        assert "— clear" in markdown
        run_security_burndown_mode(args)
    else:
        assert complete == {"project": False}
        assert "incomplete" in markdown and "— clear" not in markdown
        with pytest.raises(SystemExit) as error:
            run_security_burndown_mode(args)
        assert error.value.code == 1


def test_partial_http_response_cannot_authorize_clear(monkeypatch):
    monkeypatch.setattr(alerts, "GITHUB_API_BASE_URL", BASE)
    monkeypatch.setattr(details, "GITHUB_API_BASE_URL", BASE)
    session = Mock(spec=requests.Session)
    session.get.return_value = response([], status=206)
    assert (
        alerts._fetch_dependabot_counts(session, "example", "project")["available"]
        is False
    )
    complete = {}
    assert details.fetch_dependabot_details(
        [{"metadata": {"name": "project", "full_name": "example/project"}}],
        token="synthetic",
        session=session,
        completeness=complete,
    ) == {"project": []}
    assert complete == {"project": False}


def test_unknown_severity_cannot_authorize_clear(tmp_path, monkeypatch):
    from github_repo_auditor.app.security_modes import run_security_burndown_mode

    monkeypatch.setattr(details, "GITHUB_API_BASE_URL", BASE)
    monkeypatch.setattr(alerts, "GITHUB_API_BASE_URL", BASE)
    session = Mock(spec=requests.Session)
    session.get.return_value = response(
        [
            {
                "number": 1,
                "security_vulnerability": {
                    "first_patched_version": {"identifier": "2.0"}
                },
                "dependency": {
                    "scope": "runtime",
                    "package": {"name": "pkg", "ecosystem": "npm"},
                },
            }
        ]
    )
    assert (
        alerts._fetch_dependabot_counts(session, "example", "project")["available"]
        is False
    )
    complete = {}
    rows = details.fetch_dependabot_details(
        [{"metadata": {"name": "project", "full_name": "example/project"}}],
        token="synthetic",
        session=session,
        completeness=complete,
    )
    data = {
        "project": {
            "dependabot": {
                "available": True,
                "critical": 0,
                "high": 1,
                "medium": 0,
                "low": 0,
            }
        }
    }
    details.attach_dependabot_details(data, rows, complete)
    assert data["project"]["dependabot_details_complete"] is False
    (tmp_path / "ghas-alerts-example-2026-01-01.json").write_text(json.dumps(data))
    with pytest.raises(SystemExit) as error:
        run_security_burndown_mode(
            SimpleNamespace(output_dir=str(tmp_path), username="example")
        )
    assert error.value.code == 1
    assert "— clear" not in next(tmp_path.glob("security-burndown-*.md")).read_text()


@pytest.mark.parametrize("high", [0, 1])
def test_legacy_saved_report_must_match_counts(tmp_path, high):
    from github_repo_auditor.app.security_modes import run_security_burndown_mode

    data = {
        "project": {
            "dependabot": {
                "available": True,
                "critical": 0,
                "high": high,
                "medium": 0,
                "low": 0,
            },
            "dependabot_details": [],
        }
    }
    (tmp_path / "ghas-alerts-example-2026-01-01.json").write_text(json.dumps(data))
    args = SimpleNamespace(output_dir=str(tmp_path), username="example")
    if high:
        with pytest.raises(SystemExit) as error:
            run_security_burndown_mode(args)
        assert error.value.code == 1
    else:
        run_security_burndown_mode(args)
    markdown = next(tmp_path.glob("security-burndown-*.md")).read_text()
    assert ("— clear" in markdown) is (high == 0)


@pytest.mark.parametrize("severity", ["low", "medium"])
@pytest.mark.parametrize(
    "patch_value, expected_status, complete",
    [
        ({"identifier": "2.0"}, "available", True),
        (None, "unavailable", True),
        ({"identifier": ""}, "unknown", False),
        ("2.0", "unknown", False),
    ],
)
def test_lower_severity_patch_evidence_matches_desktop_contract(
    monkeypatch, severity, patch_value, expected_status, complete
):
    monkeypatch.setattr(details, "GITHUB_API_BASE_URL", BASE)
    session = Mock(spec=requests.Session)
    session.get.return_value = response(
        [
            {
                "number": 1,
                "security_advisory": {"severity": severity},
                "security_vulnerability": {"first_patched_version": patch_value},
            }
        ]
    )
    coverage = {}
    rows = details.fetch_dependabot_details(
        [{"metadata": {"name": "project", "full_name": "example/project"}}],
        token="synthetic",
        session=session,
        completeness=coverage,
    )
    assert rows["project"][0]["first_patched_version_status"] == expected_status
    assert coverage == {"project": complete}
    counts = {"critical": 0, "high": 0, "medium": 0, "low": 0, "available": True}
    counts[severity] = 1
    report = {"project": {"dependabot": counts}}
    details.attach_dependabot_details(report, rows, coverage, include_evidence=True)
    assert report["project"]["dependabot_details_complete"] is complete


@pytest.mark.parametrize("severity", ["low", "medium"])
@pytest.mark.parametrize(
    "status, patch", [("available", None), ("unavailable", "2.0"), ("unknown", None)]
)
def test_contradictory_stored_lower_severity_pairs_are_incomplete(
    severity, status, patch
):
    from github_repo_auditor.ghas_contract import dependabot_coverage_complete

    counts = {"critical": 0, "high": 0, "medium": 0, "low": 0, "available": True}
    counts[severity] = 1
    entry = {
        "dependabot": counts,
        "dependabot_details_complete": True,
        "dependabot_details": [
            {
                "severity": severity,
                "first_patched_version_status": status,
                "first_patched_version": patch,
            }
        ],
    }
    assert not dependabot_coverage_complete(entry)
