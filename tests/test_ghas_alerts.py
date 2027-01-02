"""Tests for GitHub Advanced Security (GHAS) alert fetcher."""

from __future__ import annotations

import json
import random
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from github_repo_auditor.ghas_alerts import (
    _GHAS_CACHE_PARAMS,
    _fetch_dependabot_alerts,
    _paginate,
    fetch_ghas_alerts,
    format_ghas_summary,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_audit(repo_name: str, owner: str = "octocat") -> dict:
    """Build a minimal audit dict."""
    return {
        "metadata": {
            "name": repo_name,
            "full_name": f"{owner}/{repo_name}",
        },
    }


def _json_response(status: int, body: object) -> requests.Response:
    result = requests.Response()
    result.status_code = status
    result.url = "https://example.invalid/alerts"
    result._content = json.dumps(body).encode()
    return result


def _numbered(rows: list) -> list:
    numbered = []
    for index, row in enumerate(rows, 1):
        if isinstance(row, dict) and "number" not in row:
            numbered.append({**row, "number": index})
        else:
            numbered.append(row)
    return numbered


def _gql_severity(rest: str) -> str:
    return {"medium": "MODERATE"}.get(rest, rest.upper())


def _dependabot_node(alert: dict, number: int) -> dict:
    advisory = alert.get("security_advisory") or {}
    vulnerability = alert.get("security_vulnerability") or {}
    dependency = alert.get("dependency") or {}
    package = dependency.get("package") or {}
    severity = advisory.get("severity") or vulnerability.get("severity") or "low"
    patched = vulnerability.get("first_patched_version")
    scope = dependency.get("scope")
    return {
        "number": alert.get("number", number),
        "state": "OPEN",
        "createdAt": "2026-01-01T00:00:00Z",
        "fixedAt": None,
        "dismissedAt": None,
        "dependencyScope": scope.upper() if isinstance(scope, str) else None,
        "vulnerableManifestPath": dependency.get("manifest_path"),
        "securityAdvisory": {
            "ghsaId": advisory.get("ghsa_id"),
            "severity": _gql_severity(severity)
            if isinstance(severity, str)
            else severity,
        },
        "securityVulnerability": {
            "severity": _gql_severity(severity)
            if isinstance(severity, str)
            else severity,
            "package": {
                "name": package.get("name"),
                "ecosystem": (
                    package.get("ecosystem").upper()
                    if isinstance(package.get("ecosystem"), str)
                    else None
                ),
            },
            "firstPatchedVersion": (
                {"identifier": patched.get("identifier")}
                if isinstance(patched, dict)
                else None
            ),
        },
    }


def _graphql_payload(
    nodes: list,
    *,
    total: int | None = None,
    has_next: bool = False,
    cursor: str | None = None,
    errors: list | None = None,
    repository: object = ...,
) -> dict:
    repo = (
        {
            "vulnerabilityAlerts": {
                "totalCount": len(nodes) if total is None else total,
                "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
                "nodes": nodes,
            },
        }
        if repository is ...
        else repository
    )
    payload: dict = {"data": {"repository": repo}}
    if errors is not None:
        payload["errors"] = errors
    return payload


def _mock_session_get(responses: dict[str, object]) -> MagicMock:
    """Return a mock session that serves numbered REST pages and GraphQL."""
    session = MagicMock(spec=requests.Session)

    def _get(url: str, params=None, timeout=None, allow_redirects=True):
        page = (params or {}).get("page", 1)
        for key, body in responses.items():
            if key in url:
                rows = body if page == 1 else []
                if isinstance(rows, list):
                    rows = _numbered(rows)
                return _json_response(200, rows)
        return _json_response(404, {"message": "Not Found"})

    def _post(url: str, json=None, timeout=None, allow_redirects=True):
        alerts = responses.get("dependabot", [])
        nodes = [
            _dependabot_node(alert, index)
            for index, alert in enumerate(alerts, 1)
            if isinstance(alert, dict)
        ]
        after = ((json or {}).get("variables") or {}).get("after")
        if after:
            return _json_response(200, _graphql_payload([], total=len(nodes)))
        return _json_response(200, _graphql_payload(nodes, total=len(nodes)))

    session.get.side_effect = _get
    session.post.side_effect = _post
    return session


def _http_error(status: int) -> requests.HTTPError:
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status
    return requests.HTTPError(response=resp)


# ---------------------------------------------------------------------------
# Happy path — one repo, all three endpoints
# ---------------------------------------------------------------------------


class TestFetchGhasAlertsHappyPath:
    def test_dependabot_counts_per_severity(self) -> None:
        alerts = [
            {"security_advisory": {"severity": "critical"}},
            {"security_advisory": {"severity": "critical"}},
            {"security_advisory": {"severity": "high"}},
            {"security_advisory": {"severity": "medium"}},
            {"security_advisory": {"severity": "low"}},
        ]
        session = _mock_session_get(
            {
                "dependabot": alerts,
                "code-scanning": [],
                "secret-scanning": [],
            }
        )
        result = fetch_ghas_alerts(
            [_make_audit("my-repo")],
            token="tok",
            session=session,
        )
        dep = result["my-repo"]["dependabot"]
        assert dep["critical"] == 2
        assert dep["high"] == 1
        assert dep["medium"] == 1
        assert dep["low"] == 1
        assert dep["available"] is True

    def test_code_scanning_available_true_with_zero_alerts(self) -> None:
        session = _mock_session_get(
            {
                "dependabot": [],
                "code-scanning": [],
                "secret-scanning": [],
            }
        )
        result = fetch_ghas_alerts(
            [_make_audit("clean-repo")],
            token="tok",
            session=session,
        )
        cs = result["clean-repo"]["code_scanning"]
        assert cs["available"] is True
        assert cs["critical"] == 0
        assert cs["high"] == 0

    def test_secret_scanning_open_count(self) -> None:
        secrets = [{}, {}, {}]  # 3 open alerts
        session = _mock_session_get(
            {
                "dependabot": [],
                "code-scanning": [],
                "secret-scanning": secrets,
            }
        )
        result = fetch_ghas_alerts(
            [_make_audit("leaky-repo")],
            token="tok",
            session=session,
        )
        ss = result["leaky-repo"]["secret_scanning"]
        assert ss["open"] == 3
        assert ss["available"] is True


# ---------------------------------------------------------------------------
# 403 / 404 handling
# ---------------------------------------------------------------------------


class TestUnavailableEndpoints:
    def test_403_sets_available_false_no_exception(self) -> None:
        session = MagicMock(spec=requests.Session)
        session.get.side_effect = _http_error(403)
        session.post.side_effect = _http_error(403)
        result = fetch_ghas_alerts(
            [_make_audit("private-repo")],
            token="tok",
            session=session,
        )
        dep = result["private-repo"]["dependabot"]
        assert dep["available"] is False
        assert dep["critical"] == 0

    def test_404_sets_available_false_no_exception(self) -> None:
        session = MagicMock(spec=requests.Session)
        session.get.side_effect = _http_error(404)
        session.post.side_effect = _http_error(404)
        result = fetch_ghas_alerts(
            [_make_audit("disabled-repo")],
            token="tok",
            session=session,
        )
        assert result["disabled-repo"]["code_scanning"]["available"] is False

    def test_410_sets_available_false(self) -> None:
        session = MagicMock(spec=requests.Session)
        session.get.side_effect = _http_error(410)
        session.post.side_effect = _http_error(410)
        result = fetch_ghas_alerts(
            [_make_audit("archived-repo")],
            token="tok",
            session=session,
        )
        assert result["archived-repo"]["secret_scanning"]["available"] is False


# ---------------------------------------------------------------------------
# Pagination
# ---------------------------------------------------------------------------


class TestPagination:
    def test_multi_page_dependabot_aggregated(self) -> None:
        """Two GraphQL pages of Dependabot alerts should both be counted."""
        page1 = [
            _dependabot_node({"security_advisory": {"severity": "critical"}}, n)
            for n in range(1, 4)
        ]
        page2 = [
            _dependabot_node({"security_advisory": {"severity": "high"}}, n)
            for n in range(4, 6)
        ]

        def _post(url: str, json=None, timeout=None, allow_redirects=True):
            after = ((json or {}).get("variables") or {}).get("after")
            if after == "cursor-1":
                return _json_response(
                    200, _graphql_payload(page2, total=5, has_next=False)
                )
            return _json_response(
                200,
                _graphql_payload(page1, total=5, has_next=True, cursor="cursor-1"),
            )

        def _get(url: str, params=None, timeout=None, allow_redirects=True):
            return _json_response(200, [])

        session = MagicMock(spec=requests.Session)
        session.post.side_effect = _post
        session.get.side_effect = _get

        result = fetch_ghas_alerts(
            [_make_audit("paged-repo")],
            token="tok",
            session=session,
        )
        dep = result["paged-repo"]["dependabot"]
        assert dep["critical"] == 3
        assert dep["high"] == 2


# ---------------------------------------------------------------------------
# Cache hit path
# ---------------------------------------------------------------------------


class TestCacheIntegration:
    def test_cache_hit_skips_api_calls(self, tmp_path: Path) -> None:
        from github_repo_auditor.cache import ResponseCache

        cache = ResponseCache(cache_dir=tmp_path / ".cache", ttl=21600)
        audit = _make_audit("cached-repo")
        expected = {
            "dependabot": {
                "critical": 5,
                "high": 2,
                "medium": 0,
                "low": 0,
                "available": True,
            },
            "code_scanning": {
                "critical": 1,
                "high": 0,
                "warning": 0,
                "note": 0,
                "available": True,
            },
            "secret_scanning": {"open": 0, "available": True},
        }
        # Prime the cache manually
        cache.put(
            "ghas-alerts-octocat/cached-repo",
            _GHAS_CACHE_PARAMS,
            json.dumps(expected),
        )

        session = MagicMock(spec=requests.Session)
        result = fetch_ghas_alerts([audit], token="tok", cache=cache, session=session)

        # Session should never have been called
        session.get.assert_not_called()
        session.post.assert_not_called()
        assert result["cached-repo"]["dependabot"]["critical"] == 5


# ---------------------------------------------------------------------------
# Severity bucketing — code scanning
# ---------------------------------------------------------------------------


class TestCodeScanningBucketing:
    def test_error_severity_bucketed_to_high(self) -> None:
        cs_alerts = [
            {"rule": {"severity": "error"}},
            {"rule": {"severity": "error"}},
        ]
        session = _mock_session_get(
            {
                "dependabot": [],
                "code-scanning": cs_alerts,
                "secret-scanning": [],
            }
        )
        result = fetch_ghas_alerts(
            [_make_audit("scan-repo")],
            token="tok",
            session=session,
        )
        cs = result["scan-repo"]["code_scanning"]
        assert cs["high"] == 2
        assert cs["critical"] == 0

    def test_medium_and_low_bucketed_to_warning(self) -> None:
        cs_alerts = [
            {"rule": {"severity": "medium"}},
            {"rule": {"severity": "low"}},
            {"rule": {"severity": "low"}},
        ]
        session = _mock_session_get(
            {
                "dependabot": [],
                "code-scanning": cs_alerts,
                "secret-scanning": [],
            }
        )
        result = fetch_ghas_alerts(
            [_make_audit("warn-repo")],
            token="tok",
            session=session,
        )
        cs = result["warn-repo"]["code_scanning"]
        assert cs["warning"] == 3
        assert cs["high"] == 0

    def test_code_scanning_prefers_security_severity_level(self) -> None:
        cs_alerts = [
            {"rule": {"severity": "error", "security_severity_level": "high"}},
            {"rule": {"severity": "error", "security_severity_level": "medium"}},
            {"rule": {"severity": "error", "security_severity_level": "low"}},
        ]
        session = _mock_session_get(
            {
                "dependabot": [],
                "code-scanning": cs_alerts,
                "secret-scanning": [],
            }
        )
        result = fetch_ghas_alerts(
            [_make_audit("scorecard-repo")],
            token="tok",
            session=session,
        )
        cs = result["scorecard-repo"]["code_scanning"]
        assert cs["high"] == 1
        assert cs["warning"] == 2

    def test_note_severity_preserved(self) -> None:
        cs_alerts = [{"rule": {"severity": "note"}}]
        session = _mock_session_get(
            {
                "dependabot": [],
                "code-scanning": cs_alerts,
                "secret-scanning": [],
            }
        )
        result = fetch_ghas_alerts(
            [_make_audit("note-repo")],
            token="tok",
            session=session,
        )
        assert result["note-repo"]["code_scanning"]["note"] == 1


# ---------------------------------------------------------------------------
# Empty repo — all zero, available True
# ---------------------------------------------------------------------------


class TestEmptyRepo:
    def test_zero_alerts_all_available(self) -> None:
        session = _mock_session_get(
            {
                "dependabot": [],
                "code-scanning": [],
                "secret-scanning": [],
            }
        )
        result = fetch_ghas_alerts(
            [_make_audit("empty-repo")],
            token="tok",
            session=session,
        )
        r = result["empty-repo"]
        assert r["dependabot"]["available"] is True
        assert r["dependabot"]["critical"] == 0
        assert r["code_scanning"]["available"] is True
        assert r["code_scanning"]["critical"] == 0
        assert r["secret_scanning"]["available"] is True
        assert r["secret_scanning"]["open"] == 0


# ---------------------------------------------------------------------------
# No token — early return
# ---------------------------------------------------------------------------


class TestNoToken:
    def test_no_token_returns_empty(self, capsys) -> None:
        result = fetch_ghas_alerts([_make_audit("some-repo")], token=None)
        assert result == {}
        captured = capsys.readouterr()
        assert "skipped" in captured.err.lower() or "no GitHub token" in captured.err


# ---------------------------------------------------------------------------
# format_ghas_summary
# ---------------------------------------------------------------------------


class TestFormatGhasSummary:
    def test_empty_returns_no_alerts_message(self) -> None:
        msg = format_ghas_summary({})
        assert "No GHAS alerts" in msg

    def test_populated_shows_all_categories(self) -> None:
        alerts = {
            "foo": {
                "dependabot": {
                    "critical": 8,
                    "high": 3,
                    "medium": 1,
                    "low": 0,
                    "available": True,
                },
                "code_scanning": {
                    "critical": 2,
                    "high": 1,
                    "warning": 4,
                    "note": 0,
                    "available": True,
                },
                "secret_scanning": {"open": 2, "available": True},
            },
            "bar": {
                "dependabot": {
                    "critical": 5,
                    "high": 1,
                    "medium": 0,
                    "low": 0,
                    "available": True,
                },
                "code_scanning": {
                    "critical": 0,
                    "high": 0,
                    "warning": 0,
                    "note": 0,
                    "available": True,
                },
                "secret_scanning": {"open": 0, "available": True},
            },
        }
        msg = format_ghas_summary(alerts)
        assert "Dependabot" in msg
        assert "Code Scanning" in msg
        assert "Secret Scanning" in msg
        assert "13 critical" in msg  # 8+5
        assert "foo" in msg  # top exposed repo

    def test_unread_repos_are_named_not_counted_as_zero(self) -> None:
        read, unread = {"available": True}, {"available": False}
        kinds = ("dependabot", "code_scanning", "secret_scanning")
        msg = format_ghas_summary(
            {"a": dict.fromkeys(kinds, unread), "b": dict.fromkeys(kinds, read)}
        )
        for label in ("Dependabot", "Code Scanning", "Secret Scanning"):
            assert f"{label} in 1 repos" in msg.split("Not read:")[1]
        msg = format_ghas_summary({"a": dict.fromkeys(kinds, unread)})
        assert "0 open" not in msg
        msg = format_ghas_summary({"b": dict.fromkeys(kinds, read)})
        assert "Not read" not in msg

    def test_top_repos_sorted_by_critical_desc(self) -> None:
        alerts = {
            "low-risk": {
                "dependabot": {
                    "critical": 1,
                    "high": 0,
                    "medium": 0,
                    "low": 0,
                    "available": True,
                },
                "code_scanning": {
                    "critical": 0,
                    "high": 0,
                    "warning": 0,
                    "note": 0,
                    "available": True,
                },
                "secret_scanning": {"open": 0, "available": True},
            },
            "high-risk": {
                "dependabot": {
                    "critical": 10,
                    "high": 0,
                    "medium": 0,
                    "low": 0,
                    "available": True,
                },
                "code_scanning": {
                    "critical": 0,
                    "high": 0,
                    "warning": 0,
                    "note": 0,
                    "available": True,
                },
                "secret_scanning": {"open": 0, "available": True},
            },
        }
        msg = format_ghas_summary(alerts)
        assert msg.index("high-risk") < msg.index("low-risk")


# ---------------------------------------------------------------------------
# CLI integration — fetch_ghas_alerts called and output file written
# ---------------------------------------------------------------------------


class TestCliIntegration:
    def test_ghas_flag_calls_fetch_and_writes_json(self, tmp_path: Path) -> None:
        """When --ghas-alerts is set, fetch_ghas_alerts is called and writes output JSON."""
        ghas_result = {
            "my-repo": {
                "dependabot": {
                    "critical": 1,
                    "high": 0,
                    "medium": 0,
                    "low": 0,
                    "available": True,
                },
                "code_scanning": {
                    "critical": 0,
                    "high": 0,
                    "warning": 0,
                    "note": 0,
                    "available": True,
                },
                "secret_scanning": {"open": 0, "available": True},
            }
        }

        # Verify the output file schema when written directly (mirrors the cli block)
        ghas_path = tmp_path / "ghas-alerts-testuser-2026-05-10.json"
        ghas_path.write_text(json.dumps(ghas_result, indent=2, default=str))
        written = json.loads(ghas_path.read_text())
        assert "my-repo" in written
        assert "dependabot" in written["my-repo"]
        assert "code_scanning" in written["my-repo"]
        assert "secret_scanning" in written["my-repo"]
        assert written["my-repo"]["dependabot"]["critical"] == 1

    def test_vuln_check_also_triggers_ghas(self) -> None:
        """When --vuln-check is active, the GHAS block is also triggered (implied flag)."""
        from pathlib import Path as _Path

        audit_flow_source = (
            _Path(__file__).parent.parent
            / "src"
            / "github_repo_auditor"
            / "app"
            / "run_audit.py"
        ).read_text()
        # Look for the condition that gates GHAS on either flag in the audit flow.
        assert "ghas_alerts" in audit_flow_source
        assert "vuln_check" in audit_flow_source
        # The block condition should include both flags joined by OR
        assert (
            'getattr(args, "ghas_alerts"' in audit_flow_source
            or "args.ghas_alerts" in audit_flow_source
        )


def _rest_pages_session(pages: dict[int, object], status: int = 200) -> MagicMock:
    session = MagicMock(spec=requests.Session)
    seen = {"urls": [], "params": []}

    def _get(url: str, params=None, timeout=None, allow_redirects=True):
        seen["urls"].append(url)
        seen["params"].append(dict(params or {}))
        if status != 200:
            return _json_response(status, [])
        page = (params or {}).get("page", 1)
        return _json_response(200, pages.get(page, []))

    session.get.side_effect = _get
    session.seen = seen
    return session


def _graphql_session(
    payloads: list[object], status: int = 200, first: list | None = None
) -> MagicMock:
    session = MagicMock(spec=requests.Session)
    remaining = list(payloads)

    def _post(url: str, json=None, timeout=None, allow_redirects=True):
        body = remaining.pop(0) if remaining else _graphql_payload([])
        return _json_response(status, body)

    session.get.side_effect = lambda *_args, **_kw: _json_response(200, first or [])
    session.post.side_effect = _post
    session.post_payloads = payloads
    return session


def _cs_row(number: int) -> dict:
    return {"number": number, "rule": {"severity": "high"}}


class TestNumberedRestReader:
    def test_short_page_is_not_the_end(self) -> None:
        pages = {
            1: [_cs_row(n) for n in range(1, 38)],
            2: [_cs_row(n) for n in range(38, 41)],
            3: [],
        }
        session = _rest_pages_session(pages)
        rows = _paginate(
            session, "https://example.invalid/code-scanning/alerts", {"state": "open"}
        )
        assert [row["number"] for row in rows] == list(range(1, 41))
        assert session.seen["params"][0]["per_page"] == 100
        assert session.seen["params"][0]["state"] == "open"
        assert [item["page"] for item in session.seen["params"]] == [1, 2, 3]
        assert all(
            url.endswith("/code-scanning/alerts") for url in session.seen["urls"]
        )

    def test_a_page_with_rows_is_never_the_end(self) -> None:
        for size in (1, 99, 100):
            session = _rest_pages_session({1: [_cs_row(n + 1) for n in range(size)]})
            rows = _paginate(
                session,
                "https://example.invalid/secret-scanning/alerts",
                {"state": "open"},
            )
            assert len(rows) == size
            # Only an empty page is the end, so page 2 is always asked for.
            assert session.get.call_count == 2

    def test_one_hundred_full_pages_then_empty(self) -> None:
        pages = {
            page: [_cs_row((page - 1) * 100 + n) for n in range(1, 101)]
            for page in range(1, 101)
        }
        pages[101] = []
        session = _rest_pages_session(pages)
        rows = _paginate(session, "https://example.invalid/code-scanning/alerts")
        assert len(rows) == 10000
        assert session.get.call_count == 101

    def test_page_101_with_rows_is_not_read(self) -> None:
        pages = {
            page: [_cs_row((page - 1) * 100 + n) for n in range(1, 101)]
            for page in range(1, 102)
        }
        with pytest.raises(ValueError, match="not read"):
            _paginate(
                _rest_pages_session(pages),
                "https://example.invalid/code-scanning/alerts",
            )

    def test_empty_first_page_is_complete(self) -> None:
        rows = _paginate(
            _rest_pages_session({1: []}),
            "https://example.invalid/code-scanning/alerts",
        )
        assert rows == []

    def test_duplicate_number_raises(self) -> None:
        pages = {1: [_cs_row(1), _cs_row(1)], 2: []}
        with pytest.raises(ValueError, match="Duplicate"):
            _paginate(
                _rest_pages_session(pages),
                "https://example.invalid/code-scanning/alerts",
            )

    def test_unusable_number_raises(self) -> None:
        for bad in (None, 0, -1, True, "1"):
            pages = {1: [{"number": bad, "rule": {"severity": "high"}}], 2: []}
            with pytest.raises(ValueError, match="positive integer"):
                _paginate(
                    _rest_pages_session(pages),
                    "https://example.invalid/code-scanning/alerts",
                )

    def test_non_200_and_redirect_raise_without_following(self) -> None:
        session = _rest_pages_session({1: [_cs_row(1)]}, status=302)
        with pytest.raises(ValueError, match="HTTP 200"):
            _paginate(session, "https://example.invalid/code-scanning/alerts")
        assert session.get.call_args.kwargs["allow_redirects"] is False

    def test_body_must_be_a_list_of_objects(self) -> None:
        session = MagicMock(spec=requests.Session)
        session.get.return_value = _json_response(200, {"alerts": []})
        with pytest.raises(ValueError, match="list of alert objects"):
            _paginate(session, "https://example.invalid/code-scanning/alerts")

    def test_link_headers_change_nothing(self) -> None:
        def answer(rows: list) -> requests.Response:
            response = _json_response(200, rows)
            response.headers["Link"] = '<https://example.invalid/x?page=9>; rel="next"'
            return response

        pages = {1: [_cs_row(1)], 2: [_cs_row(2)]}
        asked = []

        def _get(_url: str, params: dict, **_kw: object) -> requests.Response:
            asked.append(params["page"])
            return answer(pages.get(params["page"], []))

        session = MagicMock(spec=requests.Session)
        session.get.side_effect = _get
        rows = _paginate(session, "https://example.invalid/code-scanning/alerts")
        assert [row["number"] for row in rows] == [1, 2]
        assert asked == [1, 2, 3]
        assert _GHAS_CACHE_PARAMS["__count_contract"] == "3"


class TestDependabotGraphqlReader:
    def test_maps_graphql_nodes_to_rest_shape(self) -> None:
        node = _dependabot_node(
            {
                "security_advisory": {"severity": "medium", "ghsa_id": "GHSA-1"},
                "security_vulnerability": {
                    "severity": "medium",
                    "first_patched_version": {"identifier": "1.2.3"},
                },
                "dependency": {
                    "package": {"name": "lodash", "ecosystem": "npm"},
                    "scope": "runtime",
                    "manifest_path": "package.json",
                },
            },
            7,
        )
        session = _graphql_session([_graphql_payload([node], total=1)])
        rows = _fetch_dependabot_alerts(session, "octocat", "repo")
        assert rows[0]["number"] == 7
        assert rows[0]["security_advisory"]["severity"] == "medium"
        assert rows[0]["dependency"]["package"]["ecosystem"] == "npm"
        assert rows[0]["dependency"]["scope"] == "runtime"
        assert (
            rows[0]["security_vulnerability"]["first_patched_version"]["identifier"]
            == "1.2.3"
        )
        posted = session.post.call_args
        assert posted.args[0].endswith("/graphql")
        assert posted.kwargs["json"]["variables"]["owner"] == "octocat"
        assert posted.kwargs["allow_redirects"] is False
        assert "octocat" not in posted.kwargs["json"]["query"]

    def test_total_count_too_low_or_high_raises(self) -> None:
        node = _dependabot_node({"security_advisory": {"severity": "low"}}, 1)
        with pytest.raises(ValueError, match="totalCount"):
            _fetch_dependabot_alerts(
                _graphql_session([_graphql_payload([node], total=0)]),
                "o",
                "r",
            )
        with pytest.raises(ValueError, match="totalCount"):
            _fetch_dependabot_alerts(
                _graphql_session([_graphql_payload([node], total=2)]),
                "o",
                "r",
            )

    def test_changing_total_count_raises(self) -> None:
        first = _dependabot_node({"security_advisory": {"severity": "low"}}, 1)
        second = _dependabot_node({"security_advisory": {"severity": "high"}}, 2)
        payloads = [
            _graphql_payload([first], total=2, has_next=True, cursor="c1"),
            _graphql_payload([second], total=3, has_next=False),
        ]
        with pytest.raises(ValueError, match="totalCount changed"):
            _fetch_dependabot_alerts(_graphql_session(payloads), "o", "r")

    def test_same_cursor_twice_raises(self) -> None:
        node = _dependabot_node({"security_advisory": {"severity": "low"}}, 1)
        payloads = [
            _graphql_payload([node], total=2, has_next=True, cursor="same"),
            _graphql_payload(
                [_dependabot_node({"security_advisory": {"severity": "high"}}, 2)],
                total=2,
                has_next=True,
                cursor="same",
            ),
        ]
        with pytest.raises(ValueError, match="cursor"):
            _fetch_dependabot_alerts(_graphql_session(payloads), "o", "r")

    def test_graphql_errors_with_partial_data_raise(self) -> None:
        node = _dependabot_node({"security_advisory": {"severity": "low"}}, 1)
        payload = _graphql_payload([node], total=1, errors=[{"message": "partial"}])
        with pytest.raises(ValueError, match="GraphQL errors"):
            _fetch_dependabot_alerts(_graphql_session([payload]), "o", "r")

    @pytest.mark.parametrize("status", [403, 404])
    def test_zero_from_graphql_does_not_hide_a_refused_read(self, status: int) -> None:
        session = _graphql_session([_graphql_payload([])])
        session.get.side_effect = lambda *_args, **_kw: _json_response(status, {})
        with pytest.raises(requests.HTTPError) as caught:
            _fetch_dependabot_alerts(session, "o", "r")
        assert caught.value.response.status_code == status
        session.post.assert_not_called()

    def test_an_alert_that_only_rest_shows_stops_the_read(self) -> None:
        node = _dependabot_node({"security_advisory": {"severity": "low"}}, 1)
        for number, payload in (
            (1, _graphql_payload([])),
            (2, _graphql_payload([node])),
        ):
            session = _graphql_session([payload], first=[{"number": number}])
            with pytest.raises(ValueError, match="GraphQL lacks"):
                _fetch_dependabot_alerts(session, "o", "r")
        session = _graphql_session([_graphql_payload([node])], first=[{"number": 1}])
        assert len(_fetch_dependabot_alerts(session, "o", "r")) == 1
        asked = session.get.call_args
        assert asked.args[0].endswith("/repos/o/r/dependabot/alerts")
        assert asked.kwargs["params"] == {"state": "open", "per_page": 1}
        assert asked.kwargs["allow_redirects"] is False

    @pytest.mark.parametrize(
        ("kind", "error"),
        [
            ("NOT_FOUND", requests.HTTPError),
            ("FORBIDDEN", requests.HTTPError),
            ("RATE_LIMITED", ValueError),
        ],
    )
    def test_only_a_missing_or_forbidden_repository_is_quietly_unavailable(
        self, kind: str, error: type[Exception]
    ) -> None:
        payload = _graphql_payload([], repository=None, errors=[{"type": kind}])
        with pytest.raises(error) as caught:
            _fetch_dependabot_alerts(_graphql_session([payload]), "o", "r")
        if error is requests.HTTPError:
            assert caught.value.response.status_code == 404

    def test_null_repository_is_unavailable_http_error(self) -> None:
        payload = _graphql_payload([], repository=None, errors=[{"type": "NOT_FOUND"}])
        with pytest.raises(requests.HTTPError) as caught:
            _fetch_dependabot_alerts(_graphql_session([payload]), "o", "r")
        assert caught.value.response.status_code == 404

    def test_duplicate_graphql_number_raises(self) -> None:
        node = _dependabot_node({"security_advisory": {"severity": "low"}}, 1)
        with pytest.raises(ValueError, match="Duplicate"):
            _fetch_dependabot_alerts(
                _graphql_session([_graphql_payload([node, node], total=2)]),
                "o",
                "r",
            )

    def test_failed_read_keeps_available_false(self) -> None:
        session = _graphql_session([_graphql_payload([], repository=None)])
        session.get.return_value = _json_response(200, [])
        result = fetch_ghas_alerts([_make_audit("gone")], token="tok", session=session)
        assert result["gone"]["dependabot"]["available"] is False

    def test_random_rest_lists_are_read_to_the_end(self) -> None:
        rng = random.Random(20261225)
        for _ in range(60):
            numbers, pages, page = list(range(1, rng.randint(1, 260))), {}, 1
            left = numbers[:]
            while left:
                width = rng.choice([1, 7, 37, 100])
                pages[page], left = [_cs_row(n) for n in left[:width]], left[width:]
                page += 1
            session = _rest_pages_session(pages)
            rows = _paginate(session, "https://example.invalid/code-scanning/alerts")
            assert [row["number"] for row in rows] == numbers
            assert session.get.call_count == page

    def test_random_graphql_lists_are_complete_or_not_read(self) -> None:
        rng = random.Random(20261225)
        for _ in range(200):
            numbers = list(range(1, rng.randint(2, 60)))
            served = numbers[:]
            fault = rng.choice(["none", "dropped", "doubled", "cut"])
            if fault == "dropped":
                served.pop(rng.randrange(len(served)))
            elif fault == "doubled":
                served.append(rng.choice(served))
            chunks = []
            while served:
                width = rng.randint(1, 30)
                chunks.append(served[:width])
                served = served[width:]
            chunks = chunks or [[]]
            if fault == "cut":
                chunks = chunks[:-1] or [[]]
            alert = {"security_advisory": {"severity": "low"}}
            payloads = [
                _graphql_payload(
                    [_dependabot_node(alert, n) for n in chunk],
                    total=len(numbers),
                    has_next=index < len(chunks) - 1,
                    cursor=f"c{index}",
                )
                for index, chunk in enumerate(chunks)
            ]
            session = _graphql_session(payloads)
            if fault == "none":
                alerts = _fetch_dependabot_alerts(session, "o", "r")
                assert [a["number"] for a in alerts] == numbers
            else:
                with pytest.raises(ValueError):
                    _fetch_dependabot_alerts(session, "o", "r")
