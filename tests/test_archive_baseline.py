"""Preserve explicitly selected comparison evidence during regeneration."""

import json

import pytest

from github_repo_auditor import cli
from github_repo_auditor.app import run_audit
from github_repo_auditor.history import (
    archive_conflicts_with_baseline,
    archive_report,
    find_previous,
    paths_alias,
)
from github_repo_auditor.report_state import report_from_dict
from github_repo_auditor.reporter import write_json_report
from github_repo_auditor.models import AuditReport, RepoAudit


def report_data(metadata):
    audit = RepoAudit(
        metadata=metadata,
        analyzer_results=[],
        overall_score=0.5,
        completeness_tier="functional",
    )
    return AuditReport.from_audits("testuser", [audit], [], 1).to_dict()


@pytest.mark.parametrize("alias", ["same", "symlink", "hardlink"])
def test_archive_collision_detected(tmp_path, alias):
    history = tmp_path / "history"
    history.mkdir()
    archive = history / "audit-report-user-2026-01-01.json"
    archive.write_text("original")
    baseline = archive
    if alias != "same":
        baseline = tmp_path / "baseline.json"
        if alias == "symlink":
            baseline.symlink_to(archive)
        else:
            baseline.hardlink_to(archive)
    assert paths_alias(archive, baseline)
    assert archive_conflicts_with_baseline(tmp_path / archive.name, baseline, history)
    assert archive.read_text() == "original"


def test_index_alias_detected(tmp_path):
    history = tmp_path / "history"
    history.mkdir()
    baseline = tmp_path / "baseline.json"
    baseline.write_text("original")
    (history / "index.json").hardlink_to(baseline)
    assert archive_conflicts_with_baseline(tmp_path / "report.json", baseline, history)


def test_campaign_keeps_same_named_archive_across_regenerations(
    tmp_path, monkeypatch, sample_metadata
):
    monkeypatch.chdir(tmp_path)
    data = report_data(sample_metadata)
    data["average_score"] = 0.8
    data["audits"][0]["overall_score"] = 0.8
    source = write_json_report(report_from_dict(data), tmp_path / "output")
    baseline = tmp_path / "output/history" / source.name
    baseline.parent.mkdir(parents=True)
    old = json.loads(source.read_text())
    old["average_score"] = 0.2
    old["audits"][0]["overall_score"] = 0.2
    baseline.write_text(json.dumps(old))
    original = baseline.read_bytes()
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", lambda *a, **k: None)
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
    args = cli.build_parser().parse_args(["testuser"])
    for _ in range(2):
        report = report_from_dict(json.loads(source.read_text()))
        run_audit._write_report_outputs(
            report, args, source.parent, diff_source=baseline
        )
        diff = json.loads(next(source.parent.glob("audit-diff-*.json")).read_text())
        assert diff["average_score_delta"] == 0.6
        assert baseline.read_bytes() == original
    copies = list(baseline.parent.glob("comparison-archive-*/" + source.name))
    assert len(copies) == 2
    assert all(json.loads(copy.read_text())["average_score"] == 0.8 for copy in copies)


def test_current_report_cannot_be_its_own_baseline(
    tmp_path, sample_metadata, monkeypatch
):
    data = report_data(sample_metadata)
    report = report_from_dict(data)
    source = write_json_report(report, tmp_path)
    original = source.read_bytes()
    monkeypatch.setattr(
        run_audit, "_apply_ops_writeback", lambda *a, **k: pytest.fail("writeback")
    )
    args = cli.build_parser().parse_args(["testuser"])
    with pytest.raises(ValueError, match="baseline aliases"):
        run_audit._write_report_outputs(report, args, tmp_path, diff_source=source)
    assert source.read_bytes() == original


@pytest.mark.parametrize("collision", ["archive", "index"])
def test_archive_collision_creates_private_dated_copy(tmp_path, collision):
    history = tmp_path / "history"
    history.mkdir()
    report = tmp_path / "audit-report-user-2026-01-01.json"
    report.write_text('{"new": true}')
    protected = history / (report.name if collision == "archive" else "index.json")
    protected.write_text('{"original": true}')
    before = protected.read_bytes()
    copied = archive_report(report, history, protected=protected)
    assert copied.name == report.name
    assert copied.parent.parent == history
    assert copied.parent.stat().st_mode & 0o077 == 0
    assert copied.read_bytes() == report.read_bytes()
    assert protected.read_bytes() == before
    assert find_previous("different.json", history) != copied
    assert archive_report(report, history, protected=protected) != copied


def test_implicit_target_baseline_survives_same_day_update(
    tmp_path, monkeypatch, sample_metadata
):
    monkeypatch.chdir(tmp_path)
    data = report_data(sample_metadata)
    data["average_score"] = 0.2
    data["audits"][0]["overall_score"] = 0.2
    report = report_from_dict(data)
    source = write_json_report(report, tmp_path / "output")
    report.average_score = 0.8
    report.audits[0].overall_score = 0.8
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", lambda *a, **k: None)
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
    args = cli.build_parser().parse_args(["testuser"])
    run_audit._write_report_outputs(
        report, args, source.parent, diff_source=source, implicit_target_baseline=True
    )
    assert json.loads(source.read_text())["average_score"] == 0.8
    assert (
        json.loads(next(source.parent.glob("audit-diff-*.json")).read_text())[
            "average_score_delta"
        ]
        == 0.6
    )


@pytest.mark.parametrize(
    "sidecar", ["raw_metadata.json", "pcc-import", "dashboard", "review-pack"]
)
def test_sidecar_hardlink_rejected_before_writeback(
    tmp_path, sample_metadata, monkeypatch, sidecar
):
    report = report_from_dict(report_data(sample_metadata))
    output = tmp_path / "output"
    output.mkdir()
    from github_repo_auditor.reporter import _file_path

    extension = {"pcc-import": "json", "dashboard": "html", "review-pack": "md"}
    target = (
        output / sidecar
        if sidecar == "raw_metadata.json"
        else _file_path(
            output, sidecar, report.username, report.generated_at, extension[sidecar]
        )
    )
    baseline = tmp_path / "baseline.json"
    baseline.write_text("original")
    target.hardlink_to(baseline)
    monkeypatch.setattr(
        run_audit, "_apply_ops_writeback", lambda *a, **k: pytest.fail("writeback")
    )
    args = cli.build_parser().parse_args(["testuser"])
    if sidecar == "dashboard":
        args.html = True
    if sidecar == "review-pack":
        args.review_pack = True
    with pytest.raises(ValueError, match="baseline aliases"):
        run_audit._write_report_outputs(report, args, output, diff_source=baseline)
    assert baseline.read_text() == "original"


@pytest.mark.parametrize("link", ["hardlink_to", "symlink_to"])
def test_same_day_targeted_run_preserves_linked_history(
    tmp_path, sample_metadata, monkeypatch, link
):
    monkeypatch.chdir(tmp_path)
    report = report_from_dict(report_data(sample_metadata))
    source = write_json_report(report, tmp_path / "output")
    archive = source.parent / "history" / source.name
    archive.parent.mkdir()
    getattr(archive, link)(source)
    original = source.read_bytes()
    report.average_score = 0.3
    monkeypatch.setattr(
        run_audit, "_apply_ops_writeback", lambda *a, **k: pytest.fail("writeback")
    )
    with pytest.raises(ValueError, match="baseline aliases"):
        run_audit._write_report_outputs(
            report,
            object(),
            source.parent,
            diff_source=source,
            implicit_target_baseline=True,
        )
    assert archive.read_bytes() == source.read_bytes() == original


@pytest.mark.parametrize(
    ("option", "filename"),
    [
        ("portfolio_readme", "PORTFOLIO.md"),
        ("readme_suggestions", "readme-suggestions-2026-03-29.md"),
        ("html", "dashboard-testuser-2026-03-29.html"),
        ("pdf", "audit-report-testuser-2026-03-29.pdf"),
        ("narrative", "narrative-2026-03-29.md"),
        ("briefing", "briefing-testuser-2026-03-29.md"),
        ("notion", "notion-audit-events-2026-03-29.json"),
        ("ossf_scorecard", "ossf-scorecard-testuser-2026-03-29.json"),
    ],
)
@pytest.mark.parametrize("link", ["hardlink_to", "symlink_to"])
def test_optional_output_alias_rejected_before_writeback(
    tmp_path, sample_metadata, monkeypatch, option, filename, link
):
    report = report_from_dict(report_data(sample_metadata))
    filename = filename.replace("2026-03-29", report.generated_at.strftime("%Y-%m-%d"))
    baseline = tmp_path / "baseline.json"
    baseline.write_text('{"original": true}')
    getattr(tmp_path / filename, link)(baseline)
    args = cli.build_parser().parse_args(["testuser"])
    setattr(args, option, True)
    monkeypatch.setattr(
        run_audit, "_apply_ops_writeback", lambda *a, **k: pytest.fail("writeback")
    )
    with pytest.raises(ValueError, match="baseline aliases"):
        run_audit._write_report_outputs(report, args, tmp_path, diff_source=baseline)
    assert baseline.read_text() == '{"original": true}'


def test_optional_output_alias_checked_for_implicit_target(
    tmp_path, sample_metadata, monkeypatch
):
    report = report_from_dict(report_data(sample_metadata))
    source = write_json_report(report, tmp_path)
    original = source.read_bytes()
    (tmp_path / "PORTFOLIO.md").symlink_to(source)
    args = cli.build_parser().parse_args(["testuser"])
    args.portfolio_readme = True
    monkeypatch.setattr(
        run_audit, "_apply_ops_writeback", lambda *a, **k: pytest.fail("writeback")
    )
    with pytest.raises(ValueError, match="baseline aliases"):
        run_audit._write_report_outputs(
            report, args, tmp_path, diff_source=source, implicit_target_baseline=True
        )
    assert source.read_bytes() == original


@pytest.mark.parametrize(
    ("filename", "options"),
    [
        ("portfolio-warehouse.db-journal", ()),
        ("badges/portfolio-grade.json", ("badges",)),
        (".badge-gist-id-testuser", ("badges", "upload_badges")),
        ("run-telemetry.jsonl", ("briefing",)),
    ],
)
def test_auxiliary_output_alias_rejected_before_writeback(
    tmp_path, sample_metadata, monkeypatch, filename, options
):
    report = report_from_dict(report_data(sample_metadata))
    baseline = tmp_path / "baseline.json"
    baseline.write_text("original")
    output = tmp_path / filename
    output.parent.mkdir(parents=True, exist_ok=True)
    output.hardlink_to(baseline)
    args = cli.build_parser().parse_args(["testuser"])
    for option in options:
        setattr(args, option, True)
    monkeypatch.setattr(
        run_audit, "_apply_ops_writeback", lambda *a, **k: pytest.fail("writeback")
    )
    with pytest.raises(ValueError, match="baseline aliases"):
        run_audit._write_report_outputs(report, args, tmp_path, diff_source=baseline)
    assert baseline.read_text() == "original"
