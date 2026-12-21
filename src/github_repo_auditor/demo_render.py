"""In-memory renderers for the synthetic demo artifacts."""

import sqlite3

from github_repo_auditor.excel_export import _build_excel_workbook
from github_repo_auditor.excel_formula_safety import track_workbook_formulas
from github_repo_auditor.report_display import (
    validate_repo_display_identities,
    workbook_display_copy,
)
from github_repo_auditor.excel_memory_writer import render_private_workbook
from github_repo_auditor.models import AuditReport
from github_repo_auditor.report_enrichment import (
    risk_lookup_from_snapshot,
    risk_posture_from_snapshot,
)
from github_repo_auditor.warehouse import _ensure_column, _ensure_schema, _insert_run
from github_repo_auditor.web_export import _render_html


def render_demo_dashboard(report: dict, diff: dict, snapshot: dict) -> bytes:
    """Render the demo using the supplied truth snapshot."""
    # A missing language history ordinarily enables the local history reader.
    # An explicit empty sequence selects the report's own distribution instead.
    if report.get("language_trends") is None:
        report = {**report, "language_trends": []}
    lookup = risk_lookup_from_snapshot(snapshot)
    return _render_html(
        report,
        diff_data=diff,
        risk_lookup=lookup,
        risk_posture=risk_posture_from_snapshot(snapshot),
    ).encode("utf-8")


def render_demo_warehouse(report: AuditReport) -> bytes:
    """Serialize a portable, standalone demo warehouse."""
    conn = sqlite3.connect(":memory:")
    try:
        _ensure_schema(conn)
        _insert_run(conn, report, "demo-report.json")
        _ensure_column(conn, "audit_runs", "demo_report_base", "TEXT")
        conn.execute(
            "UPDATE audit_runs SET demo_report_base = 'warehouse-v1' WHERE run_id = ?",
            (f"{report.username}:{report.generated_at.isoformat()}",),
        )
        conn.commit()
        return conn.serialize()
    finally:
        conn.close()


def render_demo_workbook(report: dict, diff: dict) -> bytes:
    """Render the standard workbook without worksheet temporary files."""

    validate_repo_display_identities(report, None, None, diff)
    data = workbook_display_copy(report)
    changes = workbook_display_copy(diff)

    def populate(workbook):
        with track_workbook_formulas(workbook):
            _build_excel_workbook(
                workbook, data, diff_data=changes, include_local_data=False
            )

    return render_private_workbook(populate)
