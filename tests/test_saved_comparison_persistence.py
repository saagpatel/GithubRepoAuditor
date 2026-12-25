"""Saved display evidence survives repeated regeneration without gaining authority."""

import json

import pytest
from github_repo_auditor import cli
from github_repo_auditor.app import run_audit
from github_repo_auditor.models import AuditReport, RepoAudit
from github_repo_auditor.report_state import report_from_dict
from github_repo_auditor.reporter import write_json_report


def report_data(metadata):
    audit = RepoAudit(
        metadata=metadata,
        analyzer_results=[],
        overall_score=0.5,
        completeness_tier="functional",
    )
    return AuditReport.from_audits("testuser", [audit], [], 1).to_dict()


def test_file_projection_preserves_display_only_fields(sample_metadata, tmp_path):
    data = report_data(sample_metadata)
    data.pop("repos_audited")
    data["diff_data"] = {"score_improvements": [{"name": "example"}]}
    report = report_from_dict(data)
    assert "diff_data" not in report.to_dict()
    saved = json.loads(write_json_report(report, tmp_path).read_text())
    assert saved["diff_data"] == data["diff_data"]
    assert "repos_audited" not in saved


@pytest.mark.parametrize("explicit", [False, True])
def test_campaign_regeneration_keeps_comparison_and_honors_baseline(
    monkeypatch, tmp_path, sample_metadata, explicit
):
    monkeypatch.chdir(tmp_path)
    data = report_data(sample_metadata)
    data.pop("repos_audited")
    data["diff_data"] = {"score_improvements": [{"name": "saved"}]}
    source = write_json_report(report_from_dict(data), tmp_path)
    source.write_text(json.dumps(data))
    baseline = tmp_path / "baseline.json"
    baseline.write_text("{}")
    selected = []

    def diff_reports(previous, current, **kwargs):
        selected.append(previous)

        class Result:
            tier_changes = []
            score_changes = []

            def to_dict(self):
                return {"score_improvements": [{"name": "explicit"}]}

        return Result()

    monkeypatch.setattr("github_repo_auditor.diff.diff_reports", diff_reports)
    monkeypatch.setattr("github_repo_auditor.diff.format_diff_markdown", lambda _: "")
    monkeypatch.setattr(
        "github_repo_auditor.history.find_previous",
        lambda *_: pytest.fail("Regeneration must not discover an automatic baseline"),
    )
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", lambda *a, **k: None)
    enrich = run_audit._enrich_report_with_operator_state

    def check_enrichment(report, *args, **kwargs):
        assert "diff_data" not in report.to_dict()
        assert kwargs["diff_dict"] is None or explicit
        return enrich(report, *args, **kwargs)

    monkeypatch.setattr(
        run_audit, "_enrich_report_with_operator_state", check_enrichment
    )
    monkeypatch.setattr(
        "github_repo_auditor.excel_export.export_excel",
        lambda *a, **k: tmp_path / "a.xlsx",
    )
    monkeypatch.setattr(
        run_audit, "write_pcc_export", lambda *a, **k: tmp_path / "pcc.json"
    )
    monkeypatch.setattr(
        run_audit, "write_raw_metadata", lambda *a, **k: tmp_path / "raw.json"
    )
    monkeypatch.setattr("github_repo_auditor.history.load_trend_data", lambda: [])
    monkeypatch.setattr(
        "github_repo_auditor.history.load_repo_score_history", lambda: {}
    )
    monkeypatch.setattr(
        "github_repo_auditor.warehouse.write_warehouse_snapshot",
        lambda *a, **k: tmp_path / "warehouse.db",
    )
    monkeypatch.setattr(cli, "_gh_auth_token", lambda: None)
    args = cli.build_parser().parse_args(["testuser", "--campaign", "security-review"])
    args.diff = baseline if explicit else None
    for _ in range(2):
        run_audit._regenerate_outputs_from_latest_report(
            args,
            tmp_path,
            client=None,
            existing_report_path=source,
            existing_report_data=json.loads(source.read_text()),
        )
        saved = json.loads(source.read_text())
        assert "repos_audited" not in saved
        assert saved["diff_data"]["score_improvements"] == [
            {"name": "explicit" if explicit else "saved"}
        ]
    assert selected == ([baseline, baseline] if explicit else [])
    assert baseline.read_text() == "{}"


@pytest.mark.parametrize("mode", ["standard", "template"])
@pytest.mark.parametrize("tiers", [None, {"skeleton": None}, {"functional": 1}])
def test_missing_audited_count_still_exports_workbook(
    tmp_path, mode, sample_metadata, tiers
):
    from openpyxl import load_workbook
    from github_repo_auditor.excel_export import export_excel

    data = report_data(sample_metadata)
    data.pop("repos_audited")
    data["tier_distribution"] = tiers
    source = write_json_report(report_from_dict(data), tmp_path)
    original = source.read_bytes()
    path = export_excel(
        source, tmp_path / "audit.xlsx", excel_mode=mode, truth_dir=tmp_path
    )
    book = load_workbook(path, read_only=True)
    try:
        assert "Unknown repos audited" in book["Dashboard"]["A2"].value
    finally:
        book.close()
    assert source.read_bytes() == original
    assert "repos_audited" not in json.loads(original)
