"""Exercise saved preflight diagnostics through incremental output regeneration."""

import json
from datetime import datetime, timezone

import pytest

from github_repo_auditor.app import run_audit
from github_repo_auditor.operator_control_center import build_operator_snapshot
from tests.test_cli_hardening import _make_args, _make_report_dict


@pytest.mark.parametrize(
    ("summary", "expected", "errors", "warnings"),
    [
        (["invalid"], "Preflight summary is unreadable", "Unknown", "Unknown"),
        (
            {"status": "=1+1", "checks": []},
            "unreadable or inconsistent",
            "Unknown",
            "Unknown",
        ),
        (
            {
                "status": "ready",
                "blocking_errors": 10**350,
                "warnings": 0,
                "checks": [],
            },
            "unreadable or inconsistent",
            "Unknown",
            "0",
        ),
        (
            {
                "status": "blocked",
                "blocking_errors": 9007199254740993,
                "warnings": 0,
                "checks": [],
            },
            "unreadable or inconsistent",
            "9007199254740993",
            "0",
        ),
        (
            {
                "status": "blocked",
                "blocking_errors": None,
                "warnings": 2,
                "checks": [
                    None,
                    {
                        "category": "setup",
                        "summary": "Review required",
                        "status": "error",
                    },
                ],
            },
            "Review required",
            "Unknown",
            "2",
        ),
        (
            {
                "status": "error",
                "blocking_errors": 2,
                "warnings": 0,
                "checks": [
                    {"key": "github", "status": "error", "summary": "Review required"},
                    {"key": "notion", "status": "error", "summary": 42},
                ],
            },
            "Review required",
            "2",
            "0",
        ),
        (
            {
                "status": "warning",
                "blocking_errors": 0,
                "warnings": 2,
                "checks": [
                    {"status": "warning", "summary": "Review required"},
                    {"status": "warning", "summary": "Check configuration"},
                ],
            },
            "Review required",
            "0",
            "2",
        ),
    ],
)
def test_saved_preflight_regenerates_real_outputs(
    tmp_path, monkeypatch, sample_metadata, summary, expected, errors, warnings
):
    from github_repo_auditor import history, warehouse

    monkeypatch.chdir(tmp_path)
    output = tmp_path / "output"
    output.mkdir()
    data = _make_report_dict(sample_metadata)
    data["preflight_summary"] = summary
    data["next_apply_candidate"] = {"apply_command": "STALE_SENTINEL --writeback-apply"}
    data["apply_readiness_summary"] = {"summary": "STALE_SENTINEL"}
    path = output / "audit-report-testuser-2026-03-29.json"
    path.write_text(json.dumps(data))
    original = path.read_bytes()
    args = _make_args(username="testuser", html=True)
    args._preflight_summary = {
        "status": "ok",
        "blocking_errors": 0,
        "warnings": 0,
        "checks": [],
    }

    monkeypatch.setattr(run_audit, "_apply_ops_writeback", lambda *a: None)
    monkeypatch.setattr(run_audit, "_apply_governance_view_filter", lambda *a: None)
    monkeypatch.setattr(run_audit, "_apply_portfolio_catalog", lambda r, *a: r)
    monkeypatch.setattr(run_audit, "_apply_scorecards", lambda r, *a: r)
    monkeypatch.setattr(run_audit, "_apply_operating_paths", lambda r: r)
    monkeypatch.setattr(history, "load_trend_data", lambda: [])
    monkeypatch.setattr(history, "load_repo_score_history", lambda: {})
    monkeypatch.setattr(
        warehouse, "write_warehouse_snapshot", lambda *a, **k: output / "unused.db"
    )
    monkeypatch.setattr(
        run_audit, "write_pcc_export", lambda *a: output / "unused.json"
    )
    monkeypatch.setattr(
        run_audit, "write_raw_metadata", lambda *a: output / "unused.json"
    )

    run_audit._regenerate_outputs_from_latest_report(
        args, output, client=None, existing_report_path=path, existing_report_data=data
    )
    markdown = next(output.glob("audit-report-*.md")).read_text()
    html = next(output.glob("*.html")).read_text()
    assert expected in markdown and expected in html
    assert f"Errors: {errors} | Warnings: {warnings}" in markdown
    assert f"<strong>Errors:</strong> {errors}" in html
    assert f"<strong>Warnings:</strong> {warnings}" in html
    from openpyxl import load_workbook

    workbook = load_workbook(next(output.glob("*.xlsx")), read_only=True)
    try:
        for sheet in workbook:
            assert not any(
                "STALE_SENTINEL" in str(cell) for row in sheet.values for cell in row
            )
        for sheet in ("Executive Summary", "Print Pack"):
            rows = list(workbook[sheet].values)
            position = next(
                i for i, row in enumerate(rows) if row[0] == "Preflight Diagnostics"
            )

            def expected_cell(value):
                return int(value) if value.isdecimal() and len(value) <= 15 else value

            error_cell = expected_cell(errors)
            warning_cell = expected_cell(warnings)
            assert rows[position + 2][:2] == ("Errors", error_cell)
            assert rows[position + 3][:2] == ("Warnings", warning_cell)
            if errors == "9007199254740993":
                assert workbook[sheet].cell(row=position + 3, column=2).data_type == "s"
            if isinstance(summary, dict) and summary.get("status") == "=1+1":
                assert rows[position + 1][:2] == ("Status", "unknown")
                cell = workbook[sheet].cell(row=position + 2, column=2)
                assert cell.data_type == "s"
    finally:
        workbook.close()
    snapshot = build_operator_snapshot(data, output_dir=output)
    assert snapshot["operator_setup_health"]["blocking_errors"] == (
        int(errors) if errors.isdecimal() else None
    )
    if isinstance(summary, dict) and summary.get("status") == "error":
        assert any(item["title"] == expected for item in snapshot["operator_queue"])
    assert json.loads(path.read_text())["preflight_summary"] == summary
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    ("summary", "expected"),
    [
        (
            {"status": "ready", "blocking_errors": 0, "warnings": 0, "checks": [None]},
            {"blocking_errors": 0, "warnings": 0},
        ),
        (
            {"status": "blocked", "blocking_errors": None, "warnings": 2, "checks": []},
            {"warnings": 2},
        ),
    ],
)
def test_durable_control_center_keeps_unknown_counts(
    tmp_path, monkeypatch, summary, expected
):
    from github_repo_auditor import operator_control_center_artifacts as artifacts

    monkeypatch.setattr(
        artifacts, "load_latest_portfolio_truth", lambda *_: (None, None)
    )
    monkeypatch.setattr(
        artifacts, "build_weekly_command_center_digest", lambda *a, **k: {}
    )
    monkeypatch.setattr(
        artifacts,
        "write_weekly_command_center_artifacts",
        lambda *a, **k: (tmp_path / "weekly.json", tmp_path / "weekly.md"),
    )
    report = {"preflight_summary": summary}
    snapshot = build_operator_snapshot(report, output_dir=tmp_path)
    json_path, md_path, *_ = artifacts.write_control_center_artifacts(
        report,
        snapshot,
        tmp_path,
        username="testuser",
        generated_at=datetime(2026, 12, 21, tzinfo=timezone.utc),
        report_reference="report",
    )
    health = json.loads(json_path.read_text())["operator_setup_health"]
    assert {
        k: health[k] for k in ("blocking_errors", "warnings") if k in health
    } == expected
    markdown = md_path.read_text()
    assert f"Errors: {expected.get('blocking_errors', 'Unknown')}" in markdown
    assert f"Warnings: {expected.get('warnings', 'Unknown')}" in markdown


@pytest.mark.parametrize(
    ("summary", "expected"),
    [
        (
            {"status": "ok", "blocking_errors": 0, "warnings": 0, "checks": []},
            {"blocking_errors": 0, "warnings": 0},
        ),
        (
            {
                "status": "error",
                "blocking_errors": 1,
                "warnings": 0,
                "checks": [
                    {"key": "github", "status": "error", "summary": "Token unavailable"}
                ],
            },
            {"blocking_errors": 1, "warnings": 0},
        ),
        (
            {"status": "blocked", "blocking_errors": None, "warnings": 2, "checks": []},
            {"warnings": 2},
        ),
    ],
)
def test_approval_refresh_preserves_measured_setup_counts(
    tmp_path, monkeypatch, summary, expected
):
    from github_repo_auditor import report_shared_artifacts as shared
    from tests.test_reporter import _make_report

    monkeypatch.chdir(tmp_path)
    report = _make_report()
    report.preflight_summary = summary
    monkeypatch.setattr(shared, "write_warehouse_snapshot", lambda *a, **k: None)
    paths = shared.refresh_shared_artifacts_from_report(report, tmp_path, _make_args())
    health = json.loads(paths["control_center_json"].read_text(encoding="utf-8"))[
        "operator_setup_health"
    ]
    assert {
        k: health[k] for k in ("blocking_errors", "warnings") if k in health
    } == expected
    text = paths["control_center_md"].read_text(encoding="utf-8")
    assert f"Errors: {expected.get('blocking_errors', 'Unknown')}" in text
    assert f"Warnings: {expected.get('warnings', 'Unknown')}" in text
    assert (
        json.loads(paths["json_path"].read_text(encoding="utf-8"))["preflight_summary"]
        == summary
    )
