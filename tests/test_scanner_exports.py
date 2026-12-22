"""Read back scanner evidence through synthetic workbook and warehouse exports."""

import json
from collections import defaultdict
import sqlite3
from datetime import datetime, timezone

import pytest
from openpyxl import Workbook, load_workbook

from github_repo_auditor.excel_hidden_data_rows import build_core_hidden_rows
from github_repo_auditor.excel_hidden_sheet_writer import write_hidden_data_tables
from github_repo_auditor.models import AuditReport, RepoAudit, RepoMetadata
from github_repo_auditor.scanner_exports import scanner_export
from github_repo_auditor.warehouse import write_warehouse_snapshot


def posture(code, secret):
    github = {"provider_available": True, "available": True}
    for name, (count, observed, complete) in zip(
        ("code_scanning", "secret_scanning"), (code, secret), strict=True
    ):
        github.update(
            {
                name + "_status": "alerts-open" if observed else "enabled",
                name + "_alerts": count,
                name + "_observed_alerts": observed,
                name + "_alerts_complete": complete,
            }
        )
    return {"github": github, "providers": {"github": {"available": True}}}


def report_for(security):
    now = datetime(2026, 3, 1, tzinfo=timezone.utc)
    meta = RepoMetadata(
        name="example",
        full_name="owner/example",
        description="example",
        language="Python",
        languages={"Python": 1},
        private=False,
        fork=False,
        archived=False,
        created_at=now,
        updated_at=now,
        pushed_at=now,
        default_branch="main",
        stars=0,
        forks=0,
        open_issues=0,
        size_kb=0,
        html_url="https://github.com/owner/example",
        clone_url="",
        topics=[],
    )
    audit = RepoAudit(meta, [], 0.5, "functional", security_posture=security)
    return AuditReport("owner", now, 1, 1, {}, 0.5, {}, [audit], [])


def test_warehouse_replaces_stale_exact_rows_and_preserves_partial(tmp_path):
    complete = posture((2, 2, True), (0, 0, True))
    report = report_for(complete)
    path = write_warehouse_snapshot(report, tmp_path)
    with sqlite3.connect(path) as conn:
        assert dict(
            conn.execute("SELECT alert_type, open_count FROM security_alerts")
        ) == {"code_scanning": 2, "secret_scanning": 0}
    report.audits[0].security_posture = posture((None, 100, False), (0, 0, True))
    write_warehouse_snapshot(report, tmp_path)
    with sqlite3.connect(path) as conn:
        assert dict(
            conn.execute("SELECT alert_type, open_count FROM security_alerts")
        ) == {"secret_scanning": 0}
        details = json.loads(
            conn.execute(
                "SELECT details_json FROM security_controls WHERE control_name='code_scanning'"
            ).fetchone()[0]
        )
        assert details == {
            "open_alerts": None,
            "observed_alerts": 100,
            "complete": False,
        }


@pytest.mark.parametrize(
    "count,partial", [(99, False), (100, False), (101, False), (101, True)]
)
def test_fresh_paginated_evidence_round_trips_with_disabled_configuration(
    monkeypatch, tmp_path, count, partial
):
    from types import SimpleNamespace

    from github_repo_auditor.github_client import GitHubClient
    from github_repo_auditor.portfolio_intelligence import (
        build_portfolio_security_posture,
        saved_scanner_total,
        scanner_status_label,
    )
    from github_repo_auditor.reporter import write_markdown_report
    from github_repo_auditor.security_intelligence import load_github_security
    from github_repo_auditor.web_export import _security_overview_section

    client = GitHubClient()
    calls = []

    def fetch(url, params=None):
        if url.endswith("/repos/owner/example"):
            return {
                "full_name": "owner/example",
                "security_and_analysis": {
                    "code_scanning": {"status": "disabled"},
                    "secret_scanning": {"status": "disabled"},
                },
            }
        return {}

    def get(url, **kwargs):
        assert kwargs["allow_redirects"] is False
        page = int(kwargs["params"]["page"])
        calls.append((url, page))
        if partial and page == 3:
            return SimpleNamespace(
                status_code=503, headers={}, raise_for_status=lambda: None
            )
        start = (page - 1) * 100 + 1
        rows = [
            {"number": n, "state": "open", "rule": {"severity": "note"}}
            for n in range(start, min(start + 100, count + 1))
        ]
        headers = {}
        if partial and page == 2:
            headers["Link"] = f'<{url}?page=3>; rel="next"'
        return SimpleNamespace(
            status_code=200,
            headers=headers,
            json=lambda: rows,
            raise_for_status=lambda: None,
        )

    monkeypatch.setattr(client, "_fetch_json", fetch)
    monkeypatch.setattr(client.session, "get", get)
    metadata = SimpleNamespace(full_name="owner/example", private=True)
    github = load_github_security(metadata, client)
    report = report_for({"github": github})
    report.security_posture = build_portfolio_security_posture(report.audits)
    data = json.loads(json.dumps(report.to_dict()))
    saved = data["audits"][0]["security_posture"]
    assert calls
    for scanner in ("code_scanning", "secret_scanning"):
        expected = None if partial else count
        status, exact, observed, complete = scanner_export(
            saved, scanner, full_name="owner/example"
        )
        assert (exact, observed, complete) == (expected, count, not partial)
        assert "configured disabled" in status
        assert "configured disabled" in scanner_status_label(
            saved["github"], scanner, full_name="owner/example"
        )
        assert saved_scanner_total(data, scanner) == expected
    html = _security_overview_section(data)
    assert (
        ('<div class="lens-score">Unknown</div>' in html)
        if partial
        else (f'<div class="lens-score">{2 * count}</div>' in html)
    )
    markdown = write_markdown_report(report, tmp_path / "markdown").read_text()
    if not partial:
        assert (
            f"Open alerts: code scanning {count}, secret scanning {count}" in markdown
        )
    else:
        assert "Open alerts: code scanning Unknown, secret scanning Unknown" in markdown
    assert "configured disabled" in markdown

    path = write_warehouse_snapshot(report, tmp_path)
    with sqlite3.connect(path) as conn:
        rows = dict(conn.execute("SELECT alert_type, open_count FROM security_alerts"))
        assert rows == (
            {} if partial else {"code_scanning": count, "secret_scanning": count}
        )

    # A copied record cannot claim evidence for a different repository.
    saved["github"]["code_scanning_proof"]["target"] = "other/example"
    assert scanner_export(saved, "code_scanning", full_name="owner/example")[1:] == (
        None,
        None,
        False,
    )


@pytest.mark.parametrize("scanner", ["code_scanning", "secret_scanning"])
@pytest.mark.parametrize("count", [100, 101])
def test_unversioned_counts_do_not_gain_paginated_proof(scanner, count):
    provider = {
        "provider_available": True,
        scanner + "_status": "alerts-open",
        scanner + "_alerts": count,
        scanner + "_observed_alerts": count,
        scanner + "_alerts_complete": True,
    }
    assert scanner_export({"github": provider}, scanner)[1:] == (None, None, False)
    provider[scanner + "_proof"] = {"version": "unknown", "target": "owner/example"}
    assert scanner_export({"github": provider}, scanner)[1:] == (None, None, False)


@pytest.mark.parametrize(
    "change",
    [
        {"code_scanning_observed_alerts": True},
        {"code_scanning_alerts_complete": 1},
        {"code_scanning_alerts": 2001, "code_scanning_observed_alerts": 2001},
        {"code_scanning_unclassified_alerts": 1},
        {"code_scanning_status": "enabled"},
        {"security_and_analysis_target": "other/example"},
        {
            "code_scanning_proof": {
                "version": "github-open-alerts-v1",
                "target": "other/example",
            }
        },
    ],
)
def test_versioned_evidence_rejects_inconsistent_records(change):
    provider = {
        "provider_available": True,
        "security_and_analysis_available": True,
        "security_and_analysis_target": "owner/example",
        "security_and_analysis": {"code_scanning": {"status": "disabled"}},
        "code_scanning_proof": {
            "version": "github-open-alerts-v1",
            "target": "owner/example",
        },
        "code_scanning_status": "alerts-open",
        "code_scanning_alerts": 100,
        "code_scanning_observed_alerts": 100,
        "code_scanning_alerts_complete": True,
        "code_scanning_note_alerts": 100,
        "code_scanning_unclassified_alerts": 0,
        **change,
    }
    assert scanner_export(
        {"github": provider}, "code_scanning", full_name="owner/example"
    )[1:] == (None, None, False)


@pytest.mark.parametrize("bad", [None, [], "bad", {"provider_available": False}])
def test_invalid_provider_is_unknown(bad):
    assert scanner_export({"github": bad}, "code_scanning") == (
        "unavailable",
        None,
        None,
        False,
    )


def test_legacy_partial_and_contradictory_observation():
    legacy = {
        "github": {
            "provider_available": True,
            "code_scanning_status": "alerts-open",
            "code_scanning_alerts": 100,
            "code_scanning_alerts_complete": False,
        }
    }
    assert scanner_export(legacy, "code_scanning") == (
        "alerts-open (partial)",
        None,
        100,
        False,
    )
    inconsistent = posture((2, 3, True), (0, 0, True))
    assert scanner_export(inconsistent, "code_scanning") == (
        "unavailable",
        None,
        None,
        False,
    )


@pytest.mark.parametrize("scanner", ["code_scanning", "secret_scanning"])
@pytest.mark.parametrize("status", ["not-configured", "unavailable", "disabled"])
def test_contradictory_status_cannot_promote_observations(tmp_path, scanner, status):
    security = {
        "github": {
            "provider_available": True,
            scanner + "_status": status,
            scanner + "_alerts": 5,
        }
    }
    assert scanner_export(security, scanner)[1:] == (None, None, False)
    security["github"]["security_and_analysis"] = {scanner: {"status": "disabled"}}
    security["github"][scanner + "_status"] = "alerts-open"
    assert scanner_export(security, scanner)[1:] == (None, None, False)
    report = report_for(security)
    path = write_warehouse_snapshot(report, tmp_path)
    with sqlite3.connect(path) as conn:
        assert not list(conn.execute("SELECT * FROM security_alerts"))
    rows = build_core_hidden_rows(
        report.to_dict(), None, None, trend_history_window=3, tier_order=[]
    )
    book = Workbook()
    write_hidden_data_tables(book, defaultdict(list, rows), trend_history_window=3)
    output = tmp_path / "contradiction.xlsx"
    book.save(output)
    saved = load_workbook(output, read_only=True)
    try:
        alerts = {r[1]: r for r in list(saved["Data_SecurityAlerts"].values)[1:]}
        assert alerts[scanner][2] is None
        assert alerts[scanner][4:] == (None, False)
    finally:
        saved.close()


@pytest.mark.parametrize("scanner", ["code_scanning", "secret_scanning"])
def test_legacy_and_explicit_partial_remain_observations(scanner):
    provider = {
        "provider_available": True,
        scanner + "_status": "alerts-open",
        scanner + "_alerts": 100,
    }
    assert scanner_export({"github": provider}, scanner) == (
        "historical observations",
        None,
        100,
        False,
    )
    provider.update(
        {
            scanner + "_alerts": None,
            scanner + "_observed_alerts": 100,
            scanner + "_alerts_complete": False,
        }
    )
    assert scanner_export({"github": provider}, scanner) == (
        "alerts-open (partial)",
        None,
        100,
        False,
    )


@pytest.mark.parametrize("scanner", ["code_scanning", "secret_scanning"])
@pytest.mark.parametrize("status", ["alerts-open", "enabled"])
def test_historical_status_round_trip(tmp_path, scanner, status):
    provider = {
        "provider_available": True,
        scanner + "_status": status,
        scanner + "_alerts": 5,
    }
    security = {"github": provider}
    expected = (
        "historical observations"
        if status == "alerts-open" or scanner == "secret_scanning"
        else "unavailable"
    )
    assert scanner_export(security, scanner)[0] == expected
    report = report_for(security)
    path = write_warehouse_snapshot(report, tmp_path)
    with sqlite3.connect(path) as conn:
        details = json.loads(
            conn.execute(
                "SELECT details_json FROM security_controls WHERE control_name=?",
                (scanner,),
            ).fetchone()[0]
        )
        assert details["observed_alerts"] == (
            5 if expected == "historical observations" else None
        )
    rows = build_core_hidden_rows(
        report.to_dict(), None, None, trend_history_window=3, tier_order=[]
    )
    book = Workbook()
    write_hidden_data_tables(book, defaultdict(list, rows), trend_history_window=3)
    output = tmp_path / "historical.xlsx"
    book.save(output)
    saved = load_workbook(output, read_only=True)
    try:
        alerts = {r[1]: r for r in list(saved["Data_SecurityAlerts"].values)[1:]}
        assert alerts[scanner][2:4] == (None, expected)
    finally:
        saved.close()
    assert provider[scanner + "_alerts"] == 5


@pytest.mark.parametrize("scanner", ["code_scanning", "secret_scanning"])
@pytest.mark.parametrize("complete", [None, "false", 0, 1, [], True])
def test_invalid_or_unsubstantiated_completeness_is_unavailable(scanner, complete):
    provider = {
        "provider_available": True,
        scanner + "_status": "alerts-open",
        scanner + "_alerts": 100,
        scanner + "_alerts_complete": complete,
    }
    assert scanner_export({"github": provider}, scanner) == (
        "unavailable",
        None,
        None,
        False,
    )


def test_workbook_keeps_partial_observation_without_exact_count(tmp_path):
    report = report_for(posture((None, 100, False), (0, 0, True)))
    rows = build_core_hidden_rows(
        report.to_dict(), None, None, trend_history_window=3, tier_order=[]
    )
    book = Workbook()
    write_hidden_data_tables(book, defaultdict(list, rows), trend_history_window=3)
    path = tmp_path / "test.xlsx"
    book.save(path)
    saved = load_workbook(path)
    try:
        alerts = list(saved["Data_SecurityAlerts"].values)
        assert alerts[0] == (
            "Repo",
            "Alert Type",
            "Open Count",
            "Status",
            "Observed Count",
            "Complete",
        )
        assert alerts[1] == (
            "example",
            "code_scanning",
            None,
            "alerts-open (partial)",
            100,
            False,
        )
        assert alerts[2] == ("example", "secret_scanning", 0, "enabled", 0, True)
        controls = list(saved["Data_SecurityControls"].values)
        assert controls[-2][2:] == ("alerts-open (partial)", "github", None, 100, False)
    finally:
        saved.close()


@pytest.mark.parametrize("complete", [True, False])
def test_same_observation_only_populates_verified_totals(tmp_path, complete):
    exact = 1 if complete else None
    one = (exact, 1, complete)
    report = report_for(posture(one, one))
    path = write_warehouse_snapshot(report, tmp_path)
    scanners = {"code_scanning", "secret_scanning"}
    with sqlite3.connect(path) as conn:
        exact_rows = dict(
            conn.execute("SELECT alert_type, open_count FROM security_alerts")
        )
        details = dict(
            conn.execute("SELECT control_name, details_json FROM security_controls")
        )
    assert exact_rows == (dict.fromkeys(scanners, 1) if complete else {})
    rows = build_core_hidden_rows(
        report.to_dict(), None, None, trend_history_window=3, tier_order=[]
    )
    book = Workbook()
    write_hidden_data_tables(book, defaultdict(list, rows), trend_history_window=3)
    output = tmp_path / "comparison.xlsx"
    book.save(output)
    saved = load_workbook(output, read_only=True)
    try:
        alerts = {r[1]: r for r in list(saved["Data_SecurityAlerts"].values)[1:]}
        controls = {r[1]: r for r in list(saved["Data_SecurityControls"].values)[1:]}
        for scanner in scanners:
            assert json.loads(details[scanner]) == {
                "open_alerts": exact,
                "observed_alerts": 1,
                "complete": complete,
            }
            assert alerts[scanner][2] == exact
            assert alerts[scanner][4:] == (1, complete)
            assert controls[scanner][4:] == ("1" if complete else None, 1, complete)
    finally:
        saved.close()


@pytest.mark.parametrize("status", ["enabled", "disabled"])
@pytest.mark.parametrize("conflicting_sbom", [False, True])
@pytest.mark.parametrize("documented", [False, True])
def test_verified_configuration_and_sbom_aliases_round_trip(
    tmp_path, status, conflicting_sbom, documented
):
    security = {
        "github": {
            "available": True,
            "provider_available": True,
            "security_and_analysis_available": True,
            "security_and_analysis_target": "owner/example",
            "security_and_analysis": {"secret_scanning": {"status": status}},
            "secret_scanning_status": status,
            "secret_scanning_alerts": 0 if status == "enabled" else None,
            "sbom_status": "enabled",
            "sbom_exportable": not conflicting_sbom,
            "dependency_graph_status": "enabled",
            "dependency_graph_enabled": True,
        }
    }
    if documented:
        security["github"]["sbom_document"] = {
            "name": "owner/example",
            "SPDXID": "SPDXRef-DOCUMENT",
            "spdxVersion": "SPDX-2.3",
            "package_count": 0,
        }
    report = report_for(security)
    expected_sbom = "Unknown" if conflicting_sbom or not documented else "enabled"
    expected_flag = None if conflicting_sbom or not documented else True
    path = write_warehouse_snapshot(report, tmp_path)
    with sqlite3.connect(path) as conn:
        controls = {
            name: (label, json.loads(details))
            for name, label, details in conn.execute(
                "SELECT control_name, status, details_json FROM security_controls"
            )
        }
        assert controls["secret_scanning"] == (
            status,
            {"open_alerts": None, "observed_alerts": None, "complete": False},
        )
        assert controls["dependency_graph"] == (
            expected_sbom,
            {"enabled": expected_flag},
        )
        assert controls["sbom_export"] == (expected_sbom, {"exportable": expected_flag})
        assert not conn.execute(
            "SELECT 1 FROM security_alerts WHERE alert_type='secret_scanning'"
        ).fetchall()
    rows = build_core_hidden_rows(
        report.to_dict(), None, None, trend_history_window=3, tier_order=[]
    )
    book = Workbook()
    write_hidden_data_tables(book, defaultdict(list, rows), trend_history_window=3)
    output = tmp_path / "configuration.xlsx"
    book.save(output)
    saved = load_workbook(output, read_only=True)
    try:
        controls = {
            row[1]: row for row in list(saved["Data_SecurityControls"].values)[1:]
        }
        assert controls["secret_scanning"][2:] == (status, "github", None, None, False)
        assert controls["dependency_graph"][2:5] == (
            expected_sbom,
            "github",
            str(expected_flag),
        )
        assert controls["sbom_export"][2:5] == (
            expected_sbom,
            "github",
            str(expected_flag),
        )
    finally:
        saved.close()


@pytest.mark.parametrize("target", [None, "other/example"])
def test_configuration_cannot_be_attributed_without_matching_target(tmp_path, target):
    security = {
        "github": {
            "available": True,
            "provider_available": True,
            "security_and_analysis_available": True,
            "security_and_analysis_target": target,
            "security_and_analysis": {"secret_scanning": {"status": "disabled"}},
            "secret_scanning_status": "disabled",
            "secret_scanning_alerts": None,
            "sbom_document": {
                "name": "owner/example",
                "SPDXID": "SPDXRef-DOCUMENT",
                "spdxVersion": "SPDX-2.3",
                "package_count": 0,
            },
            "sbom_status": "enabled",
            "sbom_exportable": True,
            "dependency_graph_status": "enabled",
            "dependency_graph_enabled": True,
        }
    }
    assert scanner_export(security, "secret_scanning", full_name="owner/example") == (
        "unavailable",
        None,
        None,
        False,
    )
    report = report_for(security)
    path = write_warehouse_snapshot(report, tmp_path)
    with sqlite3.connect(path) as conn:
        status = conn.execute(
            "SELECT status FROM security_controls WHERE control_name='secret_scanning'"
        ).fetchone()[0]
        assert status == "unavailable"
        assert not conn.execute("SELECT 1 FROM security_alerts").fetchall()
    rows = build_core_hidden_rows(
        report.to_dict(), None, None, trend_history_window=3, tier_order=[]
    )
    assert (
        next(
            row for row in rows["security_control_rows"] if row[1] == "secret_scanning"
        )[2]
        == "unavailable"
    )


def test_fresh_disabled_scanners_with_empty_results_remain_exact(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from github_repo_auditor.github_client import GitHubClient
    from github_repo_auditor.portfolio_intelligence import (
        build_portfolio_security_posture,
        saved_scanner_total,
        scanner_status_label,
    )
    from github_repo_auditor.reporter import write_markdown_report
    from github_repo_auditor.security_intelligence import load_github_security
    from github_repo_auditor.web_export import _security_overview_section

    client = GitHubClient()

    def fetch(url, params=None):
        if url.endswith("/repos/owner/example"):
            return {
                "full_name": "owner/example",
                "security_and_analysis": {
                    "code_scanning": {"status": "disabled"},
                    "secret_scanning": {"status": "disabled"},
                },
            }
        return {}

    def get(url, **kwargs):
        assert kwargs["allow_redirects"] is False
        assert url.endswith(("/code-scanning/alerts", "/secret-scanning/alerts"))
        return SimpleNamespace(
            status_code=200, headers={}, json=list, raise_for_status=lambda: None
        )

    monkeypatch.setattr(client, "_fetch_json", fetch)
    monkeypatch.setattr(client.session, "get", get)
    metadata = SimpleNamespace(full_name="owner/example", private=True)
    github = load_github_security(metadata, client)
    report = report_for({"github": github})
    report.security_posture = build_portfolio_security_posture(report.audits)
    data = json.loads(json.dumps(report.to_dict()))
    saved = data["audits"][0]["security_posture"]
    for scanner in ("code_scanning", "secret_scanning"):
        assert scanner_export(saved, scanner, full_name="owner/example") == (
            "disabled",
            0,
            0,
            True,
        )
        assert (
            scanner_status_label(saved["github"], scanner, full_name="owner/example")
            == "disabled"
        )
        assert saved_scanner_total(data, scanner) == 0
    assert '<div class="lens-score">0</div>' in _security_overview_section(data)
    markdown = write_markdown_report(report, tmp_path / "markdown").read_text()
    assert "Open alerts: code scanning 0, secret scanning 0" in markdown
    assert "code scanning disabled, secret scanning disabled" in markdown

    path = write_warehouse_snapshot(report, tmp_path / "warehouse")
    with sqlite3.connect(path) as conn:
        assert dict(
            conn.execute("SELECT alert_type, open_count FROM security_alerts")
        ) == {"code_scanning": 0, "secret_scanning": 0}
        for scanner in ("code_scanning", "secret_scanning"):
            status, details = conn.execute(
                "SELECT status, details_json FROM security_controls WHERE control_name=?",
                (scanner,),
            ).fetchone()
            assert status == "disabled"
            assert json.loads(details) == {
                "open_alerts": 0,
                "observed_alerts": 0,
                "complete": True,
            }

    rows = build_core_hidden_rows(
        data, None, None, trend_history_window=3, tier_order=[]
    )
    book = Workbook()
    write_hidden_data_tables(book, defaultdict(list, rows), trend_history_window=3)
    output = tmp_path / "disabled.xlsx"
    book.save(output)
    saved_book = load_workbook(output, read_only=True)
    try:
        controls = {
            r[1]: r for r in list(saved_book["Data_SecurityControls"].values)[1:]
        }
        alerts = {r[1]: r for r in list(saved_book["Data_SecurityAlerts"].values)[1:]}
        for scanner in ("code_scanning", "secret_scanning"):
            assert controls[scanner][2:] == ("disabled", "github", "0", 0, True)
            assert alerts[scanner][2:] == (0, "disabled", 0, True)
    finally:
        saved_book.close()
