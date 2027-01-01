"""Tests for security_burndown module and ghas_alert_details detail capture."""

from __future__ import annotations

import datetime
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

from github_repo_auditor import ghas_alerts
from github_repo_auditor.app.run_audit import _write_ghas_report
from github_repo_auditor.cli import _run_security_burndown_mode
from github_repo_auditor.ghas_alert_details import fetch_alerts_with_details
from github_repo_auditor.security_burndown import (
    BurndownEntry,
    BurndownReport,
    build_security_burndown,
    render_burndown_markdown,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_audit(repo_name: str, owner: str = "octocat") -> dict:
    return {"metadata": {"name": repo_name, "full_name": f"{owner}/{repo_name}"}}


def _make_dep_alert(
    *,
    package: str = "lodash",
    ecosystem: str = "npm",
    scope: str = "runtime",
    severity: str = "critical",
    ghsa_id: str = "GHSA-0000-0000-0001",
    first_patched: str = "4.17.21",
    manifest_path: str = "package.json",
) -> dict:
    """Build a minimal GitHub Dependabot alert API dict (raw API shape)."""
    return {
        "security_advisory": {
            "ghsa_id": ghsa_id,
            "severity": severity,
        },
        "security_vulnerability": {
            "severity": severity,
            "first_patched_version": {"identifier": first_patched},
        },
        "dependency": {
            "package": {"name": package, "ecosystem": ecosystem},
            "scope": scope,
            "manifest_path": manifest_path,
        },
    }


def _gql_alert(alert: dict) -> dict:
    """The GraphQL node for an alert in REST shape; what is missing stays missing."""
    advisory = alert.get("security_advisory") or {}
    vulnerability = alert.get("security_vulnerability")
    dependency = alert.get("dependency") or {}
    package = dependency.get("package") or {}

    def upper(value: str | None) -> str | None:
        return {"medium": "MODERATE"}.get(value, value.upper()) if value else None

    node = {
        "number": alert["number"],
        "state": "OPEN",
        "dependencyScope": upper(dependency.get("scope")),
        "vulnerableManifestPath": dependency.get("manifest_path"),
        "securityAdvisory": {
            "ghsaId": advisory.get("ghsa_id"),
            "severity": upper(advisory.get("severity")),
        },
        "securityVulnerability": None,
    }
    if isinstance(vulnerability, dict):
        node["securityVulnerability"] = {
            "severity": upper(vulnerability.get("severity")),
            "package": {
                "name": package.get("name"),
                "ecosystem": upper(package.get("ecosystem")),
            },
        }
        if "first_patched_version" in vulnerability:
            node["securityVulnerability"]["firstPatchedVersion"] = vulnerability[
                "first_patched_version"
            ]
    return node


def _graphql_response(
    alerts: list, *, first: int = 1, total: int | None = None, cursor: str | None = None
) -> requests.Response:
    """One page of alerts, numbered from ``first``; a cursor says that more follow."""
    nodes = [
        _gql_alert({"number": number, **alert}) if isinstance(alert, dict) else alert
        for number, alert in enumerate(alerts, first)
    ]
    connection = {
        "totalCount": len(nodes) if total is None else total,
        "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
        "nodes": nodes,
    }
    resp = requests.Response()
    resp.status_code = 200
    resp._content = json.dumps(
        {"data": {"repository": {"vulnerabilityAlerts": connection}}}
    ).encode()
    return resp


def _empty_list() -> requests.Response:
    resp = requests.Response()
    resp.status_code = 200
    resp._content = b"[]"
    return resp


def _read_details(
    audits: list[dict], *, token: str | None, session: object = None
) -> tuple[dict[str, list[dict]], set[str]]:
    """Return the detail rows per repo, and the repos that are not complete."""
    data = fetch_alerts_with_details(audits, token=token, session=session)
    return (
        {name: entry["dependabot_details"] for name, entry in data.items()},
        {n for n, entry in data.items() if not entry["dependabot_details_complete"]},
    )


def _mock_session_dep(alerts: list) -> MagicMock:
    """Return a mock session that serves Dependabot alerts through GraphQL."""
    session = MagicMock(spec=requests.Session)
    session.post.return_value = _graphql_response(alerts)
    session.get.return_value = _empty_list()
    return session


# ---------------------------------------------------------------------------
# Part 1 — reading alerts: extraction + defensiveness + error path
# ---------------------------------------------------------------------------


class TestFetchDependabotDetails:
    def test_all_fields_extracted(self) -> None:
        session = _mock_session_dep(
            [
                _make_dep_alert(
                    package="axios",
                    ecosystem="npm",
                    scope="runtime",
                    severity="high",
                    ghsa_id="GHSA-1234-5678-9abc",
                    first_patched="1.6.0",
                    manifest_path="frontend/package.json",
                )
            ]
        )
        result, incomplete = _read_details(
            [_make_audit("my-repo")], token="tok", session=session
        )
        assert "my-repo" in result and not incomplete
        details = result["my-repo"]
        assert len(details) == 1
        d = details[0]
        assert d["package"] == "axios"
        assert d["ecosystem"] == "npm"
        assert d["scope"] == "runtime"
        assert d["severity"] == "high"
        assert d["ghsa_id"] == "GHSA-1234-5678-9abc"
        assert d["first_patched_version"] == "1.6.0"
        assert d["manifest_path"] == "frontend/package.json"

    def test_missing_fields_return_none_not_keyerror(self) -> None:
        """Completely bare alert dict — no KeyError, nothing is known."""
        session = _mock_session_dep([{}])
        result, incomplete = _read_details(
            [_make_audit("bare-repo")], token="tok", session=session
        )
        d = result["bare-repo"][0]
        assert d["package"] is None
        assert d["ecosystem"] is None
        assert d["scope"] is None
        assert d["ghsa_id"] is None
        assert "first_patched_version" not in d
        assert d["severity"] is None

    def test_no_word_on_a_fix_is_kept_apart_from_no_fix(self) -> None:
        """Alert without first_patched_version → the detail has no such key."""
        alert = _make_dep_alert()
        del alert["security_vulnerability"]["first_patched_version"]
        session = _mock_session_dep([alert])
        result, incomplete = _read_details(
            [_make_audit("repo")], token="tok", session=session
        )
        assert "first_patched_version" not in result["repo"][0]

    def test_severity_fallback_to_vulnerability_field(self) -> None:
        """When security_advisory.severity absent, falls back to security_vulnerability.severity."""
        alert = {
            "security_advisory": {},
            "security_vulnerability": {
                "severity": "medium",
                "first_patched_version": None,
            },
            "dependency": {
                "package": {"name": "pkg", "ecosystem": "pip"},
                "scope": "runtime",
            },
        }
        session = _mock_session_dep([alert])
        result, incomplete = _read_details(
            [_make_audit("repo")], token="tok", session=session
        )
        assert result["repo"][0]["severity"] == "medium"

    def test_http_error_expected_status_leaves_the_repo_unread(self) -> None:
        """403/404/410 → repo is incomplete, no exception raised."""
        session = MagicMock(spec=requests.Session)
        session.get.return_value = _empty_list()
        resp = MagicMock(spec=requests.Response)
        resp.status_code = 403
        exc = requests.HTTPError(response=resp)
        session.get.side_effect = exc
        result, incomplete = _read_details(
            [_make_audit("private")], token="tok", session=session
        )
        assert (result["private"], incomplete) == ([], {"private"})

    def test_http_error_unexpected_status_leaves_the_repo_unread(self) -> None:
        """500 → repo is incomplete, no exception raised."""
        session = MagicMock(spec=requests.Session)
        session.get.return_value = _empty_list()
        resp = MagicMock(spec=requests.Response)
        resp.status_code = 500
        exc = requests.HTTPError(response=resp)
        session.get.side_effect = exc
        result, incomplete = _read_details(
            [_make_audit("flaky")], token="tok", session=session
        )
        assert (result["flaky"], incomplete) == ([], {"flaky"})

    def test_generic_exception_leaves_the_repo_unread(self) -> None:
        """Any unexpected exception → repo is incomplete, no exception propagated."""
        session = MagicMock(spec=requests.Session)
        session.get.side_effect = RuntimeError("network exploded")
        result, incomplete = _read_details(
            [_make_audit("broken")], token="tok", session=session
        )
        assert (result["broken"], incomplete) == ([], {"broken"})

    def test_no_token_returns_empty_dict(self) -> None:
        result, incomplete = _read_details([_make_audit("repo")], token=None)
        assert (result, incomplete) == ({}, set())

    def test_multiple_repos_partial_failure_continues(self) -> None:
        """A failure on one repo does not prevent other repos from being fetched."""
        call_count = {"n": 0}

        def _post(url: str, json=None, timeout=None, allow_redirects=True):
            call_count["n"] += 1
            name = ((json or {}).get("variables") or {}).get("name")
            if name == "bad-repo":
                raise RuntimeError("forced failure")
            return _graphql_response([_make_dep_alert(package="pkg")])

        session = MagicMock(spec=requests.Session)
        session.get.return_value = _empty_list()
        session.post.side_effect = _post
        audits = [_make_audit("good-repo"), _make_audit("bad-repo")]
        result, incomplete = _read_details(audits, token="tok", session=session)
        assert result["good-repo"][0]["package"] == "pkg"
        assert (result["bad-repo"], incomplete) == ([], {"bad-repo"})

    def test_module_does_not_log(self) -> None:
        """Detail fields must not reach a log (clear-text logging)."""
        import inspect

        from github_repo_auditor import ghas_alert_details

        source = inspect.getsource(ghas_alert_details)
        assert "logger" not in source and "print(" not in source


# ---------------------------------------------------------------------------
# Part 2 — burndown filtering
# ---------------------------------------------------------------------------


def _flat(
    *,
    package: str = "lodash",
    ecosystem: str = "npm",
    scope: str = "runtime",
    severity: str = "critical",
    ghsa_id: str = "GHSA-0000-0000-0001",
    first_patched_version: str = "4.17.21",
    manifest_path: str = "package.json",
) -> dict:
    """Build a flat detail dict as stored in dependabot_details (post-extraction)."""
    return {
        "package": package,
        "ecosystem": ecosystem,
        "scope": scope,
        "severity": severity,
        "ghsa_id": ghsa_id,
        "first_patched_version": first_patched_version,
        "manifest_path": manifest_path,
    }


def _ghas(repo: str, details: list[dict]) -> dict:
    """Build a minimal ghas_data entry for one repo with flat detail dicts."""
    return {
        repo: {
            "dependabot": {
                "critical": 0,
                "high": 0,
                "medium": 0,
                "low": 0,
                "available": True,
            },
            "dependabot_details": details,
        }
    }


class TestBurndownFiltering:
    def test_development_scope_excluded(self) -> None:
        data = _ghas(
            "repo",
            [
                _flat(scope="development", severity="critical"),
                _flat(scope="runtime", severity="critical", ghsa_id="GHSA-keep"),
            ],
        )
        report = build_security_burndown(data)
        assert report.distinct_advisories == 1
        assert report.entries[0].ghsa_id == "GHSA-keep"

    def test_null_scope_excluded(self) -> None:
        data = _ghas("repo", [_flat(scope=None, severity="high")])
        report = build_security_burndown(data)
        assert report.distinct_advisories == 0

    def test_no_fix_excluded(self) -> None:
        """Alert with first_patched_version=None must be excluded."""
        data = _ghas(
            "repo",
            [_flat(scope="runtime", severity="critical", first_patched_version=None)],
        )
        report = build_security_burndown(data)
        assert report.distinct_advisories == 0

    def test_medium_severity_excluded(self) -> None:
        data = _ghas("repo", [_flat(severity="medium", ghsa_id="GHSA-med")])
        report = build_security_burndown(data)
        assert report.distinct_advisories == 0

    def test_low_severity_excluded(self) -> None:
        data = _ghas("repo", [_flat(severity="low", ghsa_id="GHSA-low")])
        report = build_security_burndown(data)
        assert report.distinct_advisories == 0

    def test_all_filters_pass_runtime_critical_fixable(self) -> None:
        data = _ghas(
            "repo",
            [
                {
                    "package": "axios",
                    "ecosystem": "npm",
                    "scope": "runtime",
                    "severity": "critical",
                    "ghsa_id": "GHSA-crit",
                    "first_patched_version": "1.6.0",
                    "manifest_path": "package.json",
                },
            ],
        )
        report = build_security_burndown(data)
        assert report.distinct_advisories == 1

    def test_repo_without_dependabot_details_skipped(self) -> None:
        """Entries missing the key (old counts-only files) are skipped gracefully."""
        data = {
            "repo": {
                "dependabot": {
                    "critical": 5,
                    "high": 0,
                    "medium": 0,
                    "low": 0,
                    "available": True,
                },
            }
        }
        report = build_security_burndown(data)
        assert report.distinct_advisories == 0


# ---------------------------------------------------------------------------
# Part 2 — grouping / deduplication
# ---------------------------------------------------------------------------


class TestBurndownGrouping:
    def test_same_ghsa_across_three_repos_collapses_to_one_entry(self) -> None:
        ghsa = "GHSA-same-1234-abcd"
        detail = {
            "package": "lodash",
            "ecosystem": "npm",
            "scope": "runtime",
            "severity": "high",
            "ghsa_id": ghsa,
            "first_patched_version": "4.17.21",
            "manifest_path": "package.json",
        }
        data = {
            "repo-a": {"dependabot": {}, "dependabot_details": [detail]},
            "repo-b": {"dependabot": {}, "dependabot_details": [detail]},
            "repo-c": {"dependabot": {}, "dependabot_details": [detail]},
        }
        report = build_security_burndown(data)
        assert report.distinct_advisories == 1
        entry = report.entries[0]
        assert entry.affected_repo_count == 3
        assert set(entry.affected_repos) == {"repo-a", "repo-b", "repo-c"}
        assert entry.ghsa_id == ghsa

    def test_same_fix_in_two_ecosystems_keeps_two_rows(self) -> None:
        data = _ghas("repo", [_flat(ecosystem="npm"), _flat(ecosystem="pip")])
        report = build_security_burndown(data)
        assert [e.ecosystem for e in report.entries] == ["npm", "pip"]
        assert report.distinct_advisories == 1

    def test_affected_repos_sorted(self) -> None:
        detail = {
            "package": "pkg",
            "ecosystem": "pip",
            "scope": "runtime",
            "severity": "high",
            "ghsa_id": "GHSA-sort",
            "first_patched_version": "2.0",
            "manifest_path": "requirements.txt",
        }
        data = {
            "zeta": {"dependabot": {}, "dependabot_details": [detail]},
            "alpha": {"dependabot": {}, "dependabot_details": [detail]},
            "mango": {"dependabot": {}, "dependabot_details": [detail]},
        }
        report = build_security_burndown(data)
        assert list(report.entries[0].affected_repos) == ["alpha", "mango", "zeta"]

    def test_different_ghsa_ids_produce_separate_entries(self) -> None:
        data = {
            "repo": {
                "dependabot": {},
                "dependabot_details": [
                    {
                        "package": "a",
                        "ecosystem": "npm",
                        "scope": "runtime",
                        "severity": "high",
                        "ghsa_id": "GHSA-aaa1",
                        "first_patched_version": "1.0",
                        "manifest_path": "package.json",
                    },
                    {
                        "package": "b",
                        "ecosystem": "npm",
                        "scope": "runtime",
                        "severity": "critical",
                        "ghsa_id": "GHSA-bbb2",
                        "first_patched_version": "2.0",
                        "manifest_path": "package.json",
                    },
                ],
            }
        }
        report = build_security_burndown(data)
        assert report.distinct_advisories == 2

    def test_no_ghsa_groups_by_ecosystem_package_version(self) -> None:
        """When ghsa_id is absent, fallback key is (ecosystem, package, first_patched_version)."""
        detail = {
            "package": "requests",
            "ecosystem": "pip",
            "scope": "runtime",
            "severity": "high",
            "ghsa_id": None,
            "first_patched_version": "2.28.0",
            "manifest_path": "requirements.txt",
        }
        data = {
            "svc-a": {"dependabot": {}, "dependabot_details": [detail]},
            "svc-b": {"dependabot": {}, "dependabot_details": [detail]},
        }
        report = build_security_burndown(data)
        assert report.distinct_advisories == 1
        assert report.entries[0].affected_repo_count == 2

    def test_one_advisory_keeps_a_row_per_package_and_fixed_version(self) -> None:
        base = {
            "ecosystem": "npm",
            "scope": "runtime",
            "severity": "high",
            "ghsa_id": "GHSA-shared",
            "manifest_path": "package.json",
        }
        rows = [
            {**base, "package": "lodash", "first_patched_version": "4.17.21"},
            {**base, "package": "lodash-es", "first_patched_version": "4.17.22"},
            {**base, "package": "lodash", "first_patched_version": "3.10.2"},
        ]
        data = {"repo": {"dependabot": {}, "dependabot_details": rows}}

        report = build_security_burndown(data)

        assert [(e.package, e.first_patched_version) for e in report.entries] == [
            ("lodash", "3.10.2"),
            ("lodash", "4.17.21"),
            ("lodash-es", "4.17.22"),
        ]
        assert report.distinct_advisories == 1
        assert report.repos_touched == 1
        assert report.total_repo_instances == 3
        markdown = render_burndown_markdown(report)
        assert "| GHSA-shared (npm/lodash-es) | HIGH | 4.17.22 |" in markdown
        assert "| GHSA-shared (npm/lodash) | HIGH | 3.10.2 |" in markdown

    def test_padded_fixed_version_is_reported_the_same_in_any_order(self) -> None:
        base = {
            "package": "lodash",
            "ecosystem": "npm",
            "scope": "runtime",
            "severity": "high",
            "ghsa_id": "GHSA-padded",
        }
        rows = [
            {**base, "first_patched_version": "2.0"},
            {**base, "first_patched_version": " 2.0 "},
        ]

        for ordered in (rows, rows[::-1]):
            data = {"repo": {"dependabot": {}, "dependabot_details": ordered}}
            (entry,) = build_security_burndown(data).entries
            assert entry.first_patched_version == "2.0"

    def test_critical_and_high_same_advisory_reports_critical(self) -> None:
        """If the same advisory appears as both critical and high, report critical."""
        base = {
            "package": "vue",
            "ecosystem": "npm",
            "scope": "runtime",
            "ghsa_id": "GHSA-mixed",
            "first_patched_version": "3.0.0",
            "manifest_path": "package.json",
        }
        data = {
            "repo-x": {
                "dependabot": {},
                "dependabot_details": [{**base, "severity": "critical"}],
            },
            "repo-y": {
                "dependabot": {},
                "dependabot_details": [{**base, "severity": "high"}],
            },
        }
        report = build_security_burndown(data)
        assert report.distinct_advisories == 1
        assert report.entries[0].severity == "critical"


# ---------------------------------------------------------------------------
# Part 2 — ranking
# ---------------------------------------------------------------------------


class TestBurndownRanking:
    def _build_data(self, entries: list[dict]) -> dict:
        """Build ghas_data from a flat list of (repo, detail) specs."""
        data: dict = {}
        for spec in entries:
            repo = spec["repo"]
            if repo not in data:
                data[repo] = {"dependabot": {}, "dependabot_details": []}
            data[repo]["dependabot_details"].append(
                {
                    "package": spec["package"],
                    "ecosystem": "npm",
                    "scope": "runtime",
                    "severity": spec["severity"],
                    "ghsa_id": spec["ghsa_id"],
                    "first_patched_version": "1.0",
                    "manifest_path": "package.json",
                }
            )
        return data

    def test_critical_before_high(self) -> None:
        data = self._build_data(
            [
                {
                    "repo": "r1",
                    "package": "a-pkg",
                    "severity": "high",
                    "ghsa_id": "GHSA-high",
                },
                {
                    "repo": "r2",
                    "package": "b-pkg",
                    "severity": "critical",
                    "ghsa_id": "GHSA-crit",
                },
            ]
        )
        report = build_security_burndown(data)
        assert report.entries[0].severity == "critical"
        assert report.entries[1].severity == "high"

    def test_higher_repo_count_ranks_first_within_severity(self) -> None:
        """Among same severity, more-repos entry comes first."""
        data = self._build_data(
            [
                {
                    "repo": "r1",
                    "package": "pkg-a",
                    "severity": "high",
                    "ghsa_id": "GHSA-wide",
                },
                {
                    "repo": "r2",
                    "package": "pkg-a",
                    "severity": "high",
                    "ghsa_id": "GHSA-wide",
                },
                {
                    "repo": "r3",
                    "package": "pkg-a",
                    "severity": "high",
                    "ghsa_id": "GHSA-wide",
                },
                {
                    "repo": "r4",
                    "package": "pkg-b",
                    "severity": "high",
                    "ghsa_id": "GHSA-narrow",
                },
            ]
        )
        report = build_security_burndown(data)
        assert report.entries[0].ghsa_id == "GHSA-wide"
        assert report.entries[0].affected_repo_count == 3
        assert report.entries[1].ghsa_id == "GHSA-narrow"

    def test_package_name_asc_tiebreak(self) -> None:
        """When severity and repo-count tie, sort by package name ascending."""
        data = self._build_data(
            [
                {
                    "repo": "r1",
                    "package": "zebra",
                    "severity": "high",
                    "ghsa_id": "GHSA-z",
                },
                {
                    "repo": "r2",
                    "package": "alpha",
                    "severity": "high",
                    "ghsa_id": "GHSA-a",
                },
            ]
        )
        report = build_security_burndown(data)
        assert report.entries[0].package == "alpha"
        assert report.entries[1].package == "zebra"


# ---------------------------------------------------------------------------
# Part 2 — totals
# ---------------------------------------------------------------------------


class TestBurndownTotals:
    def test_totals_correct(self) -> None:
        """distinct_advisories, total_repo_instances, repos_touched all correct."""
        detail_a = {
            "package": "a",
            "ecosystem": "npm",
            "scope": "runtime",
            "severity": "critical",
            "ghsa_id": "GHSA-aaa",
            "first_patched_version": "1.0",
            "manifest_path": "package.json",
        }
        detail_b = {
            "package": "b",
            "ecosystem": "npm",
            "scope": "runtime",
            "severity": "high",
            "ghsa_id": "GHSA-bbb",
            "first_patched_version": "2.0",
            "manifest_path": "package.json",
        }
        data = {
            "repo-1": {"dependabot": {}, "dependabot_details": [detail_a, detail_b]},
            "repo-2": {"dependabot": {}, "dependabot_details": [detail_a]},
        }
        report = build_security_burndown(data)
        # advisory GHSA-aaa spans repo-1 + repo-2 = 2 instances
        # advisory GHSA-bbb spans repo-1 only = 1 instance
        assert report.distinct_advisories == 2
        assert report.total_repo_instances == 3
        assert report.repos_touched == 2


# ---------------------------------------------------------------------------
# Part 3 — render_burndown_markdown
# ---------------------------------------------------------------------------


class TestRenderBurndownMarkdown:
    def test_empty_report_shows_clear_message(self) -> None:
        report = BurndownReport(
            entries=(), distinct_advisories=0, total_repo_instances=0, repos_touched=0
        )
        md = render_burndown_markdown(report)
        assert "# Security Burndown" in md
        assert "clear" in md.lower()
        assert "|" not in md  # no table

    def test_populated_report_has_table(self) -> None:
        entry = BurndownEntry(
            package="lodash",
            ecosystem="npm",
            severity="critical",
            ghsa_id="GHSA-jf85-cpjp-wc8",
            first_patched_version="4.17.21",
            affected_repos=("repo-a", "repo-b"),
            affected_repo_count=2,
        )
        report = BurndownReport(
            entries=(entry,),
            distinct_advisories=1,
            total_repo_instances=2,
            repos_touched=2,
        )
        md = render_burndown_markdown(report)
        assert "# Security Burndown" in md
        assert "GHSA-jf85-cpjp-wc8" in md
        assert "CRITICAL" in md
        assert "4.17.21" in md
        assert "repo-a" in md
        assert "repo-b" in md

    def test_more_than_four_repos_uses_plus_notation(self) -> None:
        entry = BurndownEntry(
            package="pkg",
            ecosystem="npm",
            severity="high",
            ghsa_id="GHSA-wide",
            first_patched_version="2.0",
            affected_repos=("r1", "r2", "r3", "r4", "r5"),
            affected_repo_count=5,
        )
        report = BurndownReport(
            entries=(entry,),
            distinct_advisories=1,
            total_repo_instances=5,
            repos_touched=5,
        )
        md = render_burndown_markdown(report)
        assert "+1 more" in md

    def test_exactly_four_repos_no_truncation(self) -> None:
        entry = BurndownEntry(
            package="pkg",
            ecosystem="npm",
            severity="high",
            ghsa_id="GHSA-four",
            first_patched_version="1.0",
            affected_repos=("r1", "r2", "r3", "r4"),
            affected_repo_count=4,
        )
        report = BurndownReport(
            entries=(entry,),
            distinct_advisories=1,
            total_repo_instances=4,
            repos_touched=4,
        )
        md = render_burndown_markdown(report)
        assert "more" not in md
        assert "r1, r2, r3, r4" in md

    def test_no_ghsa_id_uses_ecosystem_package_label(self) -> None:
        entry = BurndownEntry(
            package="requests",
            ecosystem="pip",
            severity="high",
            ghsa_id=None,
            first_patched_version="2.28.0",
            affected_repos=("svc",),
            affected_repo_count=1,
        )
        report = BurndownReport(
            entries=(entry,),
            distinct_advisories=1,
            total_repo_instances=1,
            repos_touched=1,
        )
        md = render_burndown_markdown(report)
        assert "pip/requests" in md

    def test_pipes_in_saved_text_do_not_add_columns(self) -> None:
        detail = _flat(
            package="a|b",
            ecosystem="n\\|m",
            ghsa_id="GHSA|x",
            first_patched_version="1||2",
        )
        md = render_burndown_markdown(build_security_burndown(_ghas("r|s", [detail])))
        row = md.splitlines()[-1]
        assert row == (r"| GHSA\|x (n\\\|m/a\|b) | CRITICAL | 1\|\|2 | r\|s |")

    def test_summary_line_counts(self) -> None:
        entry = BurndownEntry(
            package="pkg",
            ecosystem="npm",
            severity="critical",
            ghsa_id="GHSA-x",
            first_patched_version="1.0",
            affected_repos=("a",),
            affected_repo_count=1,
        )
        report = BurndownReport(
            entries=(entry,),
            distinct_advisories=1,
            total_repo_instances=1,
            repos_touched=1,
        )
        md = render_burndown_markdown(report)
        assert "1 fixable runtime" in md
        assert "1 repo" in md


# ---------------------------------------------------------------------------
# Integration: build_security_burndown + render round-trip
# ---------------------------------------------------------------------------


class TestBurndownRoundTrip:
    def test_full_round_trip(self) -> None:
        """Build + render on a mixed dataset produces valid markdown."""
        ghas_data = {
            "IncidentWorkbench": {
                "dependabot": {
                    "critical": 2,
                    "high": 1,
                    "medium": 0,
                    "low": 0,
                    "available": True,
                },
                "dependabot_details": [
                    {
                        "package": "axios",
                        "ecosystem": "npm",
                        "scope": "runtime",
                        "severity": "critical",
                        "ghsa_id": "GHSA-crit-axios",
                        "first_patched_version": "1.6.0",
                        "manifest_path": "package.json",
                    },
                    {
                        "package": "axios",
                        "ecosystem": "npm",
                        "scope": "development",
                        "severity": "critical",
                        "ghsa_id": "GHSA-crit-axios",
                        "first_patched_version": "1.6.0",
                        "manifest_path": "package.json",
                    },
                ],
            },
            "IncidentWorkbench-statuspage": {
                "dependabot": {
                    "critical": 1,
                    "high": 0,
                    "medium": 0,
                    "low": 0,
                    "available": True,
                },
                "dependabot_details": [
                    {
                        "package": "axios",
                        "ecosystem": "npm",
                        "scope": "runtime",
                        "severity": "critical",
                        "ghsa_id": "GHSA-crit-axios",
                        "first_patched_version": "1.6.0",
                        "manifest_path": "package.json",
                    },
                ],
            },
            "my-api": {
                "dependabot": {
                    "critical": 0,
                    "high": 1,
                    "medium": 0,
                    "low": 0,
                    "available": True,
                },
                "dependabot_details": [
                    {
                        "package": "requests",
                        "ecosystem": "pip",
                        "scope": "runtime",
                        "severity": "high",
                        "ghsa_id": None,
                        "first_patched_version": "2.28.0",
                        "manifest_path": "requirements.txt",
                    },
                    {
                        "package": "requests",
                        "ecosystem": "pip",
                        "scope": "runtime",
                        "severity": "medium",
                        "ghsa_id": "GHSA-med-skip",
                        "first_patched_version": "2.28.0",
                        "manifest_path": "requirements.txt",
                    },
                ],
            },
        }
        report = build_security_burndown(ghas_data)

        # axios/GHSA-crit-axios spans IncidentWorkbench (runtime only) + statuspage = 2 repos
        # dev-scope alert is excluded
        assert report.distinct_advisories == 2
        assert report.repos_touched == 3  # all 3 repos touched by at least one entry

        # First entry: critical (axios), 2 repos
        assert report.entries[0].severity == "critical"
        assert report.entries[0].affected_repo_count == 2

        # Second entry: high (requests), 1 repo
        assert report.entries[1].severity == "high"

        md = render_burndown_markdown(report)
        assert "# Security Burndown" in md
        assert "GHSA-crit-axios" in md
        assert "CRITICAL" in md
        assert "HIGH" in md
        # medium was filtered out — pip/requests still appears but as the no-ghsa entry
        assert "pip/requests" in md


class TestRunSecurityBurndownMode:
    """CLI dispatch (_run_security_burndown_mode) — markdown + JSON sidecar."""

    def _write_ghas(self, output_dir, username: str) -> None:
        today = datetime.date.today().isoformat()
        ghas = {
            "RepoA": {
                "dependabot_details": [
                    {
                        "package": "lodash",
                        "ecosystem": "npm",
                        "scope": "runtime",
                        "severity": "critical",
                        "ghsa_id": "GHSA-aaaa-0001",
                        "first_patched_version": "4.17.21",
                    }
                ]
            },
            "RepoB": {
                "dependabot_details": [
                    {
                        "package": "lodash",
                        "ecosystem": "npm",
                        "scope": "runtime",
                        "severity": "critical",
                        "ghsa_id": "GHSA-aaaa-0001",
                        "first_patched_version": "4.17.21",
                    }
                ]
            },
        }
        (output_dir / f"ghas-alerts-{username}-{today}.json").write_text(
            json.dumps(ghas), encoding="utf-8"
        )

    def test_writes_markdown_and_json_sidecar(self, tmp_path, capsys) -> None:
        self._write_ghas(tmp_path, "octocat")
        args = SimpleNamespace(output_dir=str(tmp_path), username="octocat")

        _run_security_burndown_mode(args)

        today = datetime.date.today().isoformat()
        md_path = tmp_path / f"security-burndown-octocat-{today}.md"
        json_path = tmp_path / f"security-burndown-octocat-{today}.json"
        assert md_path.exists(), "markdown artifact should be written"
        assert json_path.exists(), "JSON sidecar should be written"

        payload = json.loads(json_path.read_text(encoding="utf-8"))
        # one advisory (GHSA-aaaa-0001) spanning two repos
        assert payload["distinct_advisories"] == 1
        assert payload["repos_touched"] == 2
        assert payload["total_repo_instances"] == 2
        entry = payload["entries"][0]
        assert entry["package"] == "lodash"
        assert entry["severity"] == "critical"
        assert entry["affected_repo_count"] == 2
        assert sorted(entry["affected_repos"]) == ["RepoA", "RepoB"]

    def test_no_ghas_file_exits_nonzero(self, tmp_path) -> None:
        args = SimpleNamespace(output_dir=str(tmp_path), username="nobody")
        with pytest.raises(SystemExit) as exc:
            _run_security_burndown_mode(args)
        assert exc.value.code == 1

    def test_longer_login_file_is_not_used(self, tmp_path) -> None:
        self._write_ghas(tmp_path, "octocat-work")
        args = SimpleNamespace(output_dir=str(tmp_path), username="octocat")
        with pytest.raises(SystemExit) as exc:
            _run_security_burndown_mode(args)
        assert exc.value.code == 1
        assert not list(tmp_path.glob("security-burndown-*"))

    def test_counts_only_ghas_exits_without_writing(self, tmp_path) -> None:
        """A counts-only ghas file (no dependabot_details) exits 0, writes nothing."""
        today = datetime.date.today().isoformat()
        ghas = {"RepoA": {"dependabot": {"critical": 1, "available": True}}}
        (tmp_path / f"ghas-alerts-octocat-{today}.json").write_text(
            json.dumps(ghas), encoding="utf-8"
        )
        args = SimpleNamespace(output_dir=str(tmp_path), username="octocat")
        with pytest.raises(SystemExit) as exc:
            _run_security_burndown_mode(args)
        assert exc.value.code == 0
        assert not list(tmp_path.glob("security-burndown-*"))


# ---------------------------------------------------------------------------
# Unread repos: a failed read must never look like "no alerts"
# ---------------------------------------------------------------------------


def _counts(**severities: object) -> dict:
    zeros = dict.fromkeys(("critical", "high", "medium", "low"), 0)
    return {**zeros, "available": True, **severities}


class TestUnreadRepos:
    def _saved(self, *statuses: int) -> dict:
        """Read one alert per page, save and load the entry like an audit does."""
        rows = {1: "axios", 2: "lodash"}

        def _post(url: str, json=None, timeout=None, allow_redirects=True):
            page = int(json["variables"]["after"] or 1)
            resp = _graphql_response(
                [_make_dep_alert(package=rows[page])],
                first=page,
                total=len(statuses),
                cursor=str(page + 1) if page < len(statuses) else None,
            )
            resp.status_code = statuses[page - 1]
            return resp

        session = MagicMock(spec=requests.Session)
        session.get.side_effect = lambda *_args, **_kw: _empty_list()
        session.post.side_effect = _post
        data = fetch_alerts_with_details(
            [_make_audit("repo")], token="tok", session=session
        )
        return json.loads(json.dumps(data))

    @pytest.mark.parametrize(
        ("statuses", "found", "complete"),
        [
            ((301,), [], False),
            ((200, 301), ["axios"], False),
            ((200, 500), ["axios"], False),
            ((200, 200), ["axios", "lodash"], True),
        ],
    )
    def test_written_report_keeps_what_was_read_and_names_the_gap(
        self, tmp_path, statuses: tuple[int, ...], found: list[str], complete: bool
    ) -> None:
        saved = self._saved(*statuses)
        assert [d["package"] for d in saved["repo"]["dependabot_details"]] == found
        (tmp_path / "ghas-alerts-octocat-2026-01-01.json").write_text(
            json.dumps(saved), encoding="utf-8"
        )
        _run_security_burndown_mode(
            SimpleNamespace(output_dir=str(tmp_path), username="octocat")
        )
        (written,) = tmp_path.glob("security-burndown-*.md")
        text = written.read_text(encoding="utf-8")
        assert ("Incomplete" not in text) is complete
        for package in ("axios", "lodash"):
            row = f"| GHSA-0000-0000-0001 (npm/{package}) | CRITICAL | 4.17.21 | repo |"
            assert (row in text) is (package in found)
        assert "clear" not in text

    def test_audit_reads_the_alerts_once_and_saves_what_it_read(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reads: list[str | None] = []

        def _post(url: str, json=None, timeout=None, allow_redirects=True):
            reads.append(json["variables"]["after"])
            resp = _graphql_response(
                [_make_dep_alert(package="axios")], total=2, cursor="next"
            )
            resp.status_code = 200 if len(reads) == 1 else 502
            return resp

        session = MagicMock(spec=requests.Session)
        session.get.side_effect = lambda *_args, **_kw: _empty_list()
        session.post.side_effect = _post
        monkeypatch.setattr(ghas_alerts, "_make_session", lambda token, _: session)
        _write_ghas_report(
            SimpleNamespace(
                username="octocat", generated_at=datetime.datetime(2026, 1, 1)
            ),
            [_make_audit("repo")],
            SimpleNamespace(token="tok"),
            tmp_path,
        )
        assert reads == [None, "next"]  # two pages, once each
        (path,) = tmp_path.glob("ghas-alerts-octocat-*.json")
        entry = json.loads(path.read_text(encoding="utf-8"))["repo"]
        assert [row["package"] for row in entry["dependabot_details"]] == ["axios"]
        assert entry["dependabot_details_complete"] is False

    @pytest.mark.parametrize(
        "row",
        [
            {"scope": "development", "severity": "high"},
            {"scope": None, "severity": "critical", "first_patched_version": None},
            {"severity": "high", "first_patched_version": "2"},
            {"scope": "runtime", "severity": "high", "first_patched_version": " "},
            {"severity": "low", "ghsa_id": "\ud800"},
        ],
        ids=["build tool, no word", "no fix, no scope", "no scope", "blank", "odd id"],
    )
    def test_serious_alert_needs_a_known_fix_and_scope(self, row: dict) -> None:
        entry = {
            "dependabot": _counts(),
            "dependabot_details": [row],
            "dependabot_details_complete": True,
        }
        assert build_security_burndown({"r": entry}).unread_repos == ("r",)

    def test_names_that_cannot_be_written_stay_two_repos(self) -> None:
        names = ("a\\ud800", "a\ud800", "a\ud801")
        report = build_security_burndown(dict.fromkeys(reversed(names), {}))
        assert (report.repos_checked, report.unread_repos) == (0, names)
        text = render_burndown_markdown(report)
        assert text.encode("utf-8")
        assert "3 repo(s)" in text
        assert "a\\\\ud800, a\\ud800, a\\ud801." in text

    def test_odd_names_stay_apart_in_the_table_and_the_no_fix_line(self) -> None:
        none = {**_flat(ghsa_id="GHSA-none"), "first_patched_version": None}
        entry = {
            "dependabot": _counts(critical=2),
            "dependabot_details": [_flat(), none],
            "dependabot_details_complete": True,
        }
        report = build_security_burndown(dict.fromkeys(("a\ud800", "a\ud801"), entry))
        assert report.entries[0].affected_repo_count == 2
        assert (report.repos_checked, len(report.unfixed_repos)) == (2, 2)
        assert render_burndown_markdown(report).count("a\\ud800, a\\ud801") == 2

    @pytest.mark.parametrize(
        ("change", "complete"),
        [
            ({}, True),
            ({"scope": "development"}, True),
            ({"first_patched": " "}, False),
            ({"scope": None}, False),
            ({"scope": "other"}, False),
            ({"package": "odd\n"}, False),
            ({"severity": "low", "scope": None}, True),
        ],
    )
    @pytest.mark.parametrize("no_fix", [False, True])
    def test_saved_flag_and_report_give_the_same_answer(
        self, change: dict, complete: bool, no_fix: bool
    ) -> None:
        alert = _make_dep_alert(**{"severity": "high", **change})
        if no_fix:
            alert["security_vulnerability"]["first_patched_version"] = None
            complete = complete or "first_patched" in change
        data = fetch_alerts_with_details(
            [_make_audit("r")], token="tok", session=_mock_session_dep([alert])
        )
        assert data["r"]["dependabot_details_complete"] is complete
        report = build_security_burndown(json.loads(json.dumps(data)))
        assert report.unread_repos == (() if complete else ("r",))

    def test_open_alert_without_a_fix_is_named_and_never_clear(self) -> None:
        row = {
            "scope": "runtime",
            "severity": "critical",
            "first_patched_version": None,
        }
        build_tool = {**row, "scope": "development"}
        entry = {
            "dependabot": _counts(critical=3),
            "dependabot_details": [row, row, build_tool],
            "dependabot_details_complete": True,
        }
        report = build_security_burndown({"b": entry, "a": entry})
        assert (report.unfixed_alerts, report.unfixed_repos) == (4, ("a", "b"))
        assert (report.repos_checked, report.unread_repos) == (2, ())
        text = render_burndown_markdown(report, source="alerts.json")
        assert (
            "**No fix yet:** 4 open critical or high runtime alert(s) in a, b." in text
        )
        assert "Alerts file: alerts.json" in text
        assert "clear" not in text

    @pytest.mark.parametrize("mark", [False, None, 1, 1.0, "true"])
    def test_only_true_marks_a_complete_list(self, mark: object) -> None:
        entry = {
            "dependabot": _counts(),
            "dependabot_details": [],
            "dependabot_details_complete": mark,
        }
        assert build_security_burndown({"r": entry}).unread_repos == ("r",)

    @pytest.mark.parametrize("fix", [None, "2"])
    def test_older_file_is_never_checked_in_full(self, fix: str | None) -> None:
        row = {
            "ghsa_id": "GHSA-1",
            "scope": "runtime",
            "severity": "critical",
            "first_patched_version": fix,
        }
        old = {"dependabot": _counts(critical=1), "dependabot_details": [row]}
        empty = {"dependabot": _counts(), "dependabot_details": []}
        report = build_security_burndown({"a": old, "b": empty})
        assert (report.repos_checked, report.unread_repos) == (0, ("a", "b"))
        assert [e.ghsa_id for e in report.entries] == (["GHSA-1"] if fix else [])
        assert report.unfixed_alerts == 0  # null could mean unknown there

    def test_alert_without_a_fix_counts_in_a_partly_read_repo(self) -> None:
        none = {
            "scope": "runtime",
            "severity": "critical",
            "first_patched_version": None,
        }
        unknown = {"scope": "runtime", "severity": "critical"}
        entry = {
            "dependabot": _counts(),
            "dependabot_details": [none, unknown],
            "dependabot_details_complete": False,
        }
        report = build_security_burndown({"r": entry})
        assert report.unread_repos == ("r",)
        assert (report.unfixed_alerts, report.unfixed_repos) == (1, ("r",))

    @pytest.mark.parametrize("severity", ["low", "medium"])
    def test_minor_alert_without_word_on_a_fix_is_no_gap(self, severity: str) -> None:
        alert = {**_make_dep_alert(severity=severity), "security_vulnerability": {}}
        data = fetch_alerts_with_details(
            [_make_audit("repo")], token="tok", session=_mock_session_dep([alert])
        )
        report = build_security_burndown(data)
        assert (report.repos_checked, report.unread_repos) == (1, ())

    @pytest.mark.parametrize(
        "row",
        [
            {"scope": "development", "severity": "high", "first_patched_version": "2"},
            {
                "scope": "runtime",
                "severity": "critical",
                "first_patched_version": None,
            },
            {"scope": None, "severity": "low", "first_patched_version": "2"},
        ],
        ids=["build tool", "no fix", "low"],
    )
    def test_alerts_outside_the_report_do_not_make_a_gap(self, row: dict) -> None:
        entry = {
            "dependabot": _counts(),
            "dependabot_details": [row],
            "dependabot_details_complete": True,
        }
        assert build_security_burndown({"r": entry}).unread_repos == ()

    def test_every_unread_repo_is_named(self) -> None:
        names = [f"repo-{n}" for n in range(6)]
        md = render_burndown_markdown(build_security_burndown(dict.fromkeys(names)))
        assert all(name in md for name in names)

    @pytest.mark.parametrize(
        "entry",
        [
            {"dependabot": _counts(available=False), "dependabot_details": []},
            {
                "dependabot": _counts(critical=1),
                "dependabot_details": [{"scope": "runtime", "severity": "critical"}],
            },
            {
                "dependabot": _counts(high=1),
                "dependabot_details": [
                    {
                        "scope": "runtime",
                        "severity": "high",
                        "first_patched_version": "",
                    }
                ],
                "dependabot_details_complete": True,
            },
            {
                "dependabot": _counts(high=1),
                "dependabot_details": [
                    {
                        "scope": "runtime",
                        "severity": "high",
                        "first_patched_version": "2",
                        "package": 5,
                    }
                ],
            },
            {
                "dependabot": _counts(high=1),
                "dependabot_details": [
                    {
                        "scope": "runtime",
                        "severity": "high",
                        "first_patched_version": "2",
                        "ghsa_id": ["GHSA"],
                    }
                ],
            },
            {
                "dependabot": _counts(critical=3),
                "dependabot_details": [],
            },
            {
                "dependabot": _counts(critical=1, low=1),
                "dependabot_details": [{"scope": "runtime", "severity": "low"}],
            },
            {
                "dependabot": _counts(critical=1),
                "dependabot_details": [{"scope": "runtime", "severity": "low"}],
            },
            {
                "dependabot": _counts(),
                "dependabot_details": [{"scope": "runtime", "severity": "severe"}],
            },
            {
                "dependabot": _counts(),
                "dependabot_details": [
                    {"scope": None, "severity": "high", "first_patched_version": "2"}
                ],
            },
            {"dependabot": _counts(), "dependabot_details": [None]},
            {"dependabot": _counts(low="1"), "dependabot_details": []},
            {"dependabot": _counts(critical=3)},
            {"dependabot": {"available": True}, "dependabot_details": []},
            {"dependabot": _counts(high=None), "dependabot_details": []},
            {"dependabot": _counts(high=False), "dependabot_details": []},
            {"dependabot": _counts(high=-1), "dependabot_details": []},
            {"dependabot": {}, "dependabot_details": []},
            {"dependabot": None, "dependabot_details": []},
            {
                "dependabot": _counts(),
                "dependabot_details": [],
                "dependabot_details_complete": False,
            },
            None,
        ],
        ids=[
            "counts unavailable",
            "no word on a fix",
            "empty version",
            "odd package",
            "odd advisory",
            "none listed",
            "one missing",
            "other severity listed",
            "odd severity",
            "no scope",
            "null row",
            "odd count",
            "no list",
            "no severity counts",
            "one count missing",
            "false for a count",
            "negative count",
            "no counts",
            "null counts",
            "marked incomplete",
            "null",
        ],
    )
    def test_a_gap_beside_a_clean_repo_is_never_clear(self, entry: object) -> None:
        mark = {"dependabot_details_complete": True}  # so only the gap itself counts
        clean = {"dependabot": _counts(), "dependabot_details": [], **mark}
        gap = {**mark, **entry} if isinstance(entry, dict) else entry
        report = build_security_burndown({"gap": gap, "clean": clean})
        saved = report.to_dict()
        assert (saved["unread_repos"], saved["repos_checked"]) == (["gap"], 1)
        assert "clear" not in render_burndown_markdown(report)

    def test_a_partly_read_repo_still_lists_what_was_found(self) -> None:
        found = {
            "package": "axios",
            "scope": "runtime",
            "severity": "high",
            "first_patched_version": "1.6.0",
        }
        report = build_security_burndown(
            {"r": {"dependabot": {"available": False}, "dependabot_details": [found]}}
        )
        md = render_burndown_markdown(report)
        assert "Incomplete" in md and "axios" in md

    def test_all_repos_read_and_empty_is_clear(self) -> None:
        entry = {
            "dependabot": _counts(),
            "dependabot_details": [],
            "dependabot_details_complete": True,
        }
        report = build_security_burndown({"r": entry})
        assert "clear (1 repo(s) checked)" in render_burndown_markdown(report)

    @pytest.mark.parametrize(
        ("vulnerability", "complete"),
        [
            ({"first_patched_version": None}, True),
            ({"first_patched_version": {"identifier": "2"}}, True),
            ({"first_patched_version": {}}, False),
            ({"first_patched_version": "2"}, False),
            ({}, False),
            (None, False),
        ],
    )
    def test_only_an_explicit_null_means_no_fix(
        self, vulnerability: object, complete: bool
    ) -> None:
        alert = {**_make_dep_alert(), "security_vulnerability": vulnerability}
        details, incomplete = _read_details(
            [_make_audit("repo")], token="tok", session=_mock_session_dep([alert])
        )
        assert len(details["repo"]) == 1
        assert ("repo" not in incomplete) is complete

    def test_file_with_only_unread_repos_still_gets_a_report(self, tmp_path) -> None:
        saved = {"repo": {"dependabot": _counts(), "dependabot_details": None}}
        (tmp_path / "ghas-alerts-octocat-2026-01-01.json").write_text(
            json.dumps(saved), encoding="utf-8"
        )
        _run_security_burndown_mode(
            SimpleNamespace(output_dir=str(tmp_path), username="octocat")
        )
        (written,) = tmp_path.glob("security-burndown-*.md")
        assert "Incomplete" in written.read_text(encoding="utf-8")

    def test_alert_row_of_the_wrong_shape_makes_the_repo_incomplete(self) -> None:
        for odd in (None, "text"):
            session = _mock_session_dep([odd, _make_dep_alert()])
            details, incomplete = _read_details(
                [_make_audit("repo")], token="tok", session=session
            )
            assert (details["repo"], incomplete) == ([], {"repo"})
