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


def _load_add_licenses():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "scripts" / "add_licenses.py"
    spec = importlib.util.spec_from_file_location("add_licenses_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_license_script_rejects_duplicate_repository_names(tmp_path):
    audit = tmp_path / "audit.json"
    audit.write_text(
        '{"audits":[{"metadata":{"name":"A","name":"B"},"analyzer_results":[]}]}'
    )
    with pytest.raises(ValueError, match="duplicate"):
        _load_add_licenses().get_targets_from_audit(audit)
