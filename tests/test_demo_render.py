"""Synthetic parity checks for the in-memory demo renderers."""

import json
import sqlite3
import sys
import pytest
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

from openpyxl import load_workbook

from github_repo_auditor.demo_render import (
    render_demo_dashboard,
    render_demo_warehouse,
    render_demo_workbook,
)
from github_repo_auditor.excel_export import export_excel
from github_repo_auditor.models import AuditReport
from github_repo_auditor.warehouse import write_warehouse_snapshot
from github_repo_auditor.web_export import export_html_dashboard


@pytest.fixture(autouse=True)
def isolated_renderer_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def test_demo_warehouse_matches_portable_disk_snapshot(tmp_path):
    report = AuditReport(
        username="example",
        generated_at=datetime(2026, 3, 29, tzinfo=timezone.utc),
        total_repos=0,
        repos_audited=0,
        tier_distribution={},
        average_score=0,
        language_distribution={},
        audits=[],
        errors=[],
    )
    data = render_demo_warehouse(report)
    memory = sqlite3.connect(":memory:")
    disk = None
    try:
        memory.deserialize(data)
        path = write_warehouse_snapshot(
            report, tmp_path, Path("demo-report.json"), demo_relative=True
        )
        disk = sqlite3.connect(path)
        for table in ("audit_runs", "warehouse_meta", "repos", "repo_snapshots"):
            assert (
                memory.execute(f"SELECT * FROM {table}").fetchall()
                == disk.execute(f"SELECT * FROM {table}").fetchall()
            )
        assert memory.execute(
            "SELECT report_path, demo_report_base FROM audit_runs"
        ).fetchone() == ("demo-report.json", "warehouse-v1")
    finally:
        memory.close()
        if disk:
            disk.close()


def test_demo_dashboard_uses_supplied_snapshot(tmp_path):
    report = {
        "username": "example",
        "generated_at": "2026-03-29T00:00:00+00:00",
        "audits": [],
        "repos_audited": 0,
    }
    snapshot = {
        "projects": [
            {
                "identity": {
                    "display_name": "Example",
                    "repo_full_name": "owner/example",
                },
                "risk": {"risk_tier": "elevated", "risk_summary": "Synthetic risk"},
            }
        ]
    }
    (tmp_path / "portfolio-truth-latest.json").write_text(json.dumps(snapshot))
    actual = render_demo_dashboard(report, {}, snapshot)
    expected = export_html_dashboard(report, tmp_path, diff_data={})[
        "html_path"
    ].read_bytes()
    assert actual == expected
    assert b"Synthetic risk" in actual


def test_demo_workbook_matches_standard_without_sheet_files(tmp_path, monkeypatch):
    import openpyxl.worksheet._writer as writer

    report = {
        "username": "example",
        "generated_at": "2026-03-29T00:00:00+00:00",
        "audits": [
            {
                "metadata": {"name": "Example", "full_name": "owner/Example"},
                "overall_score": 0.7,
                "grade": "B",
                "completeness_tier": "functional",
                "analyzer_results": [],
            }
        ],
        "repos_audited": 1,
        "average_score": 0.7,
    }
    source = tmp_path / "report.json"
    source.write_text(json.dumps(report))
    if sys.platform == "linux":
        from github_repo_auditor import report_workbook_sink

        def synthetic_mount(fd, *, writable):
            assert writable
            assert (
                Path(f"/proc/self/fd/{fd}").resolve().is_relative_to(tmp_path.resolve())
            )

        monkeypatch.setattr(
            report_workbook_sink, "require_linux_mount", synthetic_mount
        )
    path = export_excel(source, tmp_path / "ordinary.xlsx", diff_data={})
    monkeypatch.setattr(
        writer,
        "create_temporary_file",
        lambda *a, **kw: (_ for _ in ()).throw(
            AssertionError("unexpected worksheet temporary file")
        ),
    )
    actual = load_workbook(BytesIO(render_demo_workbook(report, {})))
    expected = load_workbook(path)
    try:
        assert actual.sheetnames == expected.sheetnames
        for name in actual.sheetnames:
            assert list(actual[name].values) == list(expected[name].values), name
    finally:
        actual.close()
        expected.close()


@pytest.mark.parametrize("text", ["=AVERAGE(C2:C2)", "#N/A", "before\x01after"])
def test_workbook_preserves_literal_report_text_and_summary_formulas(text):
    from github_repo_auditor.excel_all_repos_helpers import ALL_REPOS_HEADERS

    report = {
        "username": "example",
        "generated_at": "2026-03-29T00:00:00+00:00",
        "audits": [
            {
                "metadata": {
                    "name": "Example",
                    "full_name": "owner/Example",
                    "description": text,
                },
                "overall_score": 0.7,
                "grade": "B",
                "completeness_tier": "functional",
                "analyzer_results": [],
            }
        ],
        "repos_audited": 1,
        "average_score": 0.7,
    }
    workbook = load_workbook(BytesIO(render_demo_workbook(report, {})))
    try:
        sheet = workbook["All Repos"]
        cell = sheet.cell(2, ALL_REPOS_HEADERS.index("Description") + 1)
        assert cell.data_type == "s"
        assert cell.value == text.replace("\x01", "\ufffd")
        assert sheet["C3"].data_type == "f"
        assert workbook["Repo Detail"]["B11"].data_type == "f"
        assert report["audits"][0]["metadata"]["description"] == text
    finally:
        workbook.close()


def test_demo_workbook_rejects_cross_input_repository_collision():

    report = {
        "username": "example",
        "generated_at": "2026-03-29T00:00:00+00:00",
        "audits": [{"metadata": {"name": "Repo�A"}}],
    }
    for key in ("repo_changes", "tier_changes", "score_changes", "security_changes"):
        with pytest.raises(ValueError, match="identities collide"):
            render_demo_workbook(report, {key: [{"name": "Repo\x01A"}]})


def test_repository_identity_validation_accepts_same_original():
    from github_repo_auditor.report_display import validate_repo_display_identities

    report = {
        "audits": [{"metadata": {"name": "Repo\x01A"}}],
        "operator_queue": [{"repo": "Repo\x01A"}],
        "collections": {"example": {"repos": [{"name": "Repo\x01A"}]}},
    }
    validate_repo_display_identities(
        report,
        {"Repo\x01A": [0.5]},
        None,
        {"repo_changes": [{"name": "Repo\x01A"}]},
    )


def test_repository_reference_collision_in_report_queue():
    from github_repo_auditor.report_display import validate_repo_display_identities

    with pytest.raises(ValueError, match="identities collide"):
        validate_repo_display_identities(
            {
                "audits": [{"metadata": {"name": "Repo�A"}}],
                "operator_queue": [{"repo": "Repo\x01A"}],
            },
            None,
            None,
        )


def test_governance_reference_cannot_collapse_into_audit_owner():
    from github_repo_auditor.report_display import validate_repo_display_identities

    data = {
        "audits": [{"metadata": {"name": "service", "full_name": "ow\x01ner/service"}}],
        "governance_drift": [{"repo_full_name": "ow\ufffdner/service"}],
    }
    with pytest.raises(ValueError, match="identities collide"):
        validate_repo_display_identities(data, None, None)
