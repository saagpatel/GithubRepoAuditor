"""Multi-format reports continue when a workbook selector is ambiguous."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from github_repo_auditor.app import run_audit
from github_repo_auditor.models import AuditReport, RepoAudit, RepoMetadata
from github_repo_auditor import report_shared_artifacts as shared


def fixture_report():
    now = datetime(2026, 3, 29, tzinfo=timezone.utc)
    audits = []
    for owner in ("alpha", "beta"):
        metadata = RepoMetadata(
            name="service",
            full_name=f"{owner}/service",
            description=None,
            language=None,
            languages={},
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
            html_url="",
            clone_url="",
        )
        audits.append(
            RepoAudit(
                metadata=metadata,
                analyzer_results=[],
                overall_score=0.7,
                completeness_tier="functional",
            )
        )
    return AuditReport.from_audits("example", audits, [], 2)


@pytest.mark.parametrize("caller", ["audit", "shared"])
@pytest.mark.parametrize("mode", ["standard", "template"])
def test_ambiguous_workbook_does_not_stop_other_formats(
    tmp_path, monkeypatch, caller, mode
):
    _exercise_caller(tmp_path, monkeypatch, caller, mode)


@pytest.mark.parametrize("caller", ["audit", "shared"])
def test_non_selector_workbook_errors_propagate(tmp_path, monkeypatch, caller):
    failure = ValueError("unrelated workbook failure")

    def fail(*args, **kwargs):
        raise failure

    if caller == "shared":
        monkeypatch.setattr(shared, "export_excel", fail)
    else:
        monkeypatch.setattr("github_repo_auditor.excel_export.export_excel", fail)
    with pytest.raises(ValueError) as caught:
        _exercise_caller(tmp_path, monkeypatch, caller, "standard")
    assert caught.value is failure


def _exercise_caller(tmp_path, monkeypatch, caller, mode):
    report = fixture_report()
    report.generated_at = datetime(2026, 3, 29, tzinfo=timezone.utc)
    source = tmp_path / "source.json"
    original = json.dumps(report.to_dict()).encode("utf-8")
    source.write_bytes(original)
    workbook = tmp_path / "audit-dashboard-example-2026-03-29.xlsx"
    workbook.write_bytes(b"existing workbook")
    args = SimpleNamespace(
        portfolio_profile="default",
        collection=None,
        excel_mode=mode,
        html=True,
        badges=False,
        upload_badges=False,
        notion=False,
        notion_sync=False,
        portfolio_readme=False,
        readme_suggestions=False,
        pdf=False,
        review_pack=False,
        auto_archive=False,
        narrative=False,
        governance_view="all",
    )
    warnings = []
    monkeypatch.setattr("github_repo_auditor.history.load_trend_data", lambda: [])
    monkeypatch.setattr(
        "github_repo_auditor.history.load_repo_score_history", lambda: {}
    )
    monkeypatch.setattr(
        "github_repo_auditor.warehouse.write_warehouse_snapshot",
        lambda *a, **k: tmp_path / "warehouse.db",
    )
    monkeypatch.setattr("github_repo_auditor.history.load_language_trends", lambda: [])
    if caller == "audit":
        monkeypatch.setattr(run_audit, "print_warning", warnings.append)
        monkeypatch.setattr(run_audit, "_apply_ops_writeback", lambda *a: None)
        monkeypatch.setattr(run_audit, "_apply_governance_view_filter", lambda *a: None)
        monkeypatch.setattr(run_audit, "_apply_portfolio_catalog", lambda r, a: r)
        monkeypatch.setattr(
            run_audit, "_enrich_report_with_operator_state", lambda r, **k: r
        )
        monkeypatch.setattr(run_audit, "_apply_scorecards", lambda r, a: r)
        monkeypatch.setattr(run_audit, "_apply_operating_paths", lambda r: r)
        outputs = run_audit._write_report_outputs(
            report,
            args,
            tmp_path,
            json_path=source,
            write_json=False,
            archive=False,
            save_fingerprint_data=False,
        )
        assert outputs["excel_path"] is None
        assert outputs["md_path"].is_file()
        assert ".html" in outputs["html_info"]
    else:
        monkeypatch.setattr(shared, "print_warning", warnings.append)
        monkeypatch.setattr(shared, "write_json_report", lambda *a: source)
        monkeypatch.setattr(
            shared,
            "write_approval_center_artifacts",
            lambda *a, **k: (tmp_path / "approval.json", tmp_path / "approval.md", {}),
        )
        monkeypatch.setattr(shared, "export_review_pack", lambda *a, **k: None)
        monkeypatch.setattr(
            shared,
            "write_control_center_artifacts",
            lambda *a, **k: (
                tmp_path / "control.json",
                tmp_path / "control.md",
                tmp_path / "weekly.json",
                tmp_path / "weekly.md",
                {},
            ),
        )
        shared.refresh_shared_artifacts_from_report(report, tmp_path, args)
        assert list(tmp_path.glob("audit-report-*.md"))
    assert list(tmp_path.glob("dashboard-*.html"))
    assert warnings and "Workbook skipped" in warnings[0]
    assert source.read_bytes() == original
    assert workbook.read_bytes() == b"existing workbook"
