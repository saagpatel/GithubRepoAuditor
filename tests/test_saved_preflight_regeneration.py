"""Exercise saved preflight diagnostics through incremental output regeneration."""

import json

import pytest

from github_repo_auditor.app import run_audit
from github_repo_auditor.operator_control_center import build_operator_snapshot
from tests.test_cli_hardening import _make_args, _make_report_dict


@pytest.mark.parametrize(
    ("summary", "expected", "errors", "warnings"),
    [
        (["invalid"], "Preflight summary is unreadable", "Unknown", "Unknown"),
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
    path = output / "audit-report-testuser-2026-03-29.json"
    path.write_text(json.dumps(data))
    args = _make_args(username="testuser", html=True)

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
        for sheet in ("Executive Summary", "Print Pack"):
            rows = list(workbook[sheet].values)
            position = next(
                i for i, row in enumerate(rows) if row[0] == "Preflight Diagnostics"
            )
            assert rows[position + 2][:2] == ("Errors", errors)
            assert rows[position + 3][:2] == ("Warnings", warnings)
    finally:
        workbook.close()
    snapshot = build_operator_snapshot(data, output_dir=output)
    assert snapshot["operator_setup_health"]["blocking_errors"] is None
    if expected == "Review required":
        assert any(item["title"] == expected for item in snapshot["operator_queue"])
    assert json.loads(path.read_text())["preflight_summary"] == summary
