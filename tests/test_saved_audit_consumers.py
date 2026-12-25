"""Saved audit readers share the strict JSON contract."""

import pytest

from github_repo_auditor import governance_activation, portfolio_truth_status
from github_repo_auditor.excel_export import export_excel


def test_saved_audit_consumers_reject_duplicate_fields(tmp_path, monkeypatch):
    report = tmp_path / "audit-report-user-2026-03-21.json"
    report.write_text('{"audits": [], "average_score": 0.8, "average_score": 0.2}')
    monkeypatch.setattr(
        governance_activation, "load_audit_report_path", lambda *_: report
    )
    with pytest.raises(ValueError, match="duplicate"):
        governance_activation.load_report_data_for_run(tmp_path, "run")
    for reader in (
        portfolio_truth_status.load_release_count_by_name,
        portfolio_truth_status.load_degraded_dimensions_by_name,
        portfolio_truth_status.load_repo_status_from_audit_by_name,
    ):
        assert reader(output_dir=tmp_path, username="user") is None
    output = tmp_path / "output.xlsx"
    with pytest.raises(ValueError, match="duplicate"):
        export_excel(report, output)
    assert not output.exists()
