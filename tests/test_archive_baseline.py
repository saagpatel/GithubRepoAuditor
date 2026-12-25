"""Preserve explicitly selected comparison evidence during regeneration."""

import json
import os
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

import pytest

from github_repo_auditor import cli
from github_repo_auditor.app import run_audit
from github_repo_auditor.history import (
    archive_conflicts_with_baseline,
    archive_report,
    find_previous,
    paths_alias,
)
from github_repo_auditor.models import AuditReport, RepoAudit
from github_repo_auditor.report_state import report_from_dict
from github_repo_auditor.reporter import write_json_report

REAL_RECONCILIATION = run_audit._apply_requested_reconciliation


def report_data(metadata):
    audit = RepoAudit(
        metadata=metadata,
        analyzer_results=[],
        overall_score=0.5,
        completeness_tier="functional",
    )
    return AuditReport.from_audits("testuser", [audit], [], 1).to_dict()


@pytest.fixture
def offline_outputs(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", lambda *a, **k: None)
    monkeypatch.setattr(run_audit, "_apply_requested_reconciliation", lambda *a: None)
    monkeypatch.setattr(run_audit, "_print_output_summary", lambda *a: None)
    monkeypatch.setattr(
        "github_repo_auditor.excel_export.export_excel",
        lambda *a, **k: tmp_path / "a.xlsx",
    )
    monkeypatch.setattr("github_repo_auditor.history.load_trend_data", lambda: [])
    monkeypatch.setattr(
        "github_repo_auditor.history.load_repo_score_history", lambda: {}
    )
    monkeypatch.setattr(
        "github_repo_auditor.warehouse.write_warehouse_snapshot",
        lambda *a, **k: tmp_path / "w.db",
    )


def comparison_files(tmp_path, metadata):
    data = report_data(metadata)
    data["average_score"] = 0.8
    data["audits"][0]["overall_score"] = 0.8
    current = write_json_report(report_from_dict(data), tmp_path / "output")
    baseline = tmp_path / "output/history" / current.name
    baseline.parent.mkdir(parents=True)
    data["average_score"] = 0.2
    data["audits"][0]["overall_score"] = 0.2
    baseline.write_text(json.dumps(data))
    return current, baseline


@pytest.mark.parametrize("mode", ["full", "incremental"])
def test_entrypoints_use_explicit_baseline_for_diff_and_archive(
    tmp_path, sample_metadata, monkeypatch, offline_outputs, mode
):
    current, baseline = comparison_files(tmp_path, sample_metadata)
    original = baseline.read_bytes()
    args = cli.build_parser().parse_args(
        [
            "testuser",
            "--output-dir",
            str(current.parent),
            "--diff",
            str(baseline),
            "--no-cache",
            "--preflight-mode",
            "off",
            "--summary",
        ]
    )
    summaries = []
    monkeypatch.setattr("github_repo_auditor.diff.print_diff_summary", summaries.append)
    if mode == "full":
        monkeypatch.setattr(
            run_audit, "_fetch_repo_metadata", lambda *a: ([sample_metadata], [])
        )
        monkeypatch.setattr(
            run_audit,
            "_analyze_repos",
            lambda *a, **k: [
                RepoAudit(
                    metadata=sample_metadata,
                    analyzer_results=[],
                    overall_score=0.8,
                    completeness_tier="functional",
                )
            ],
        )
        monkeypatch.setattr(run_audit, "_print_filter_summary", lambda *a: None)
        monkeypatch.setattr(run_audit, "GitHubClient", lambda **k: None)
        run_audit._run_main_audit_cycle(args, None)
    else:
        args.campaign = "test-campaign"
        monkeypatch.setattr(
            "github_repo_auditor.history.load_fingerprints",
            lambda *a: {
                sample_metadata.name: {
                    "pushed_at": sample_metadata.pushed_at.isoformat()
                }
            },
        )
        run_audit._run_incremental_audit(
            args,
            None,
            current.parent,
            all_repos=[sample_metadata],
            errors=[],
            custom_weights=None,
            scoring_profile_name="baseline",
        )
    diff = json.loads(next(current.parent.glob("audit-diff-*.json")).read_text())
    assert diff["average_score_delta"] == 0.6
    assert len(summaries) == 1
    assert baseline.read_bytes() == original
    assert len(list(baseline.parent.glob("comparison-archive-*/" + current.name))) == 1


@pytest.mark.parametrize("linked_output", ["current", "raw_metadata.json"])
def test_default_full_run_checks_fallback_before_output(
    tmp_path, sample_metadata, monkeypatch, offline_outputs, linked_output
):
    current, baseline = comparison_files(tmp_path, sample_metadata)
    previous = baseline.with_name("audit-report-testuser-2000-01-01.json")
    baseline.rename(previous)
    target = current if linked_output == "current" else current.parent / linked_output
    if target.exists():
        target.unlink()
    target.hardlink_to(previous)
    original = previous.read_bytes()
    args = cli.build_parser().parse_args(
        [
            "testuser",
            "--output-dir",
            str(current.parent),
            "--no-cache",
            "--preflight-mode",
            "off",
        ]
    )
    monkeypatch.setattr(
        run_audit, "_fetch_repo_metadata", lambda *a: ([sample_metadata], [])
    )
    monkeypatch.setattr(
        run_audit,
        "_analyze_repos",
        lambda *a, **k: [
            RepoAudit(
                metadata=sample_metadata,
                analyzer_results=[],
                overall_score=0.8,
                completeness_tier="functional",
            )
        ],
    )
    monkeypatch.setattr(run_audit, "_print_filter_summary", lambda *a: None)
    monkeypatch.setattr(run_audit, "GitHubClient", lambda **k: None)
    monkeypatch.setattr(
        run_audit, "_apply_ops_writeback", lambda *a: pytest.fail("writeback")
    )
    with pytest.raises(ValueError, match="baseline aliases|Report output is"):
        run_audit._run_main_audit_cycle(args, None)
    assert previous.read_bytes() == original


def test_targeted_distinct_symlink_is_not_same_entry(
    tmp_path, sample_metadata, monkeypatch, offline_outputs
):
    report = report_from_dict(report_data(sample_metadata))
    destination = write_json_report(report, tmp_path / "output")
    alias = destination.with_name("audit-report-testuser-2000-01-01.json")
    alias.symlink_to(destination)
    original = destination.read_bytes()
    args = cli.build_parser().parse_args(["testuser"])
    monkeypatch.setattr(
        run_audit, "_apply_ops_writeback", lambda *a: pytest.fail("writeback")
    )
    with pytest.raises(ValueError, match="baseline aliases"):
        run_audit._write_report_outputs(
            report,
            args,
            destination.parent,
            diff_source=alias,
            implicit_target_baseline=True,
        )
    assert destination.read_bytes() == original


def test_targeted_entrypoint_rejects_link_before_analyzer(
    tmp_path, sample_metadata, monkeypatch, offline_outputs
):
    current, _ = comparison_files(tmp_path, sample_metadata)
    alias = current.with_name("audit-report-testuser-2000-01-01.json")
    alias.symlink_to(current)
    original = current.read_bytes()
    args = cli.build_parser().parse_args(["testuser", "--repos", sample_metadata.name])
    monkeypatch.setattr(
        run_audit, "_ensure_partial_run_baseline_compatible", lambda *a: True
    )
    monkeypatch.setattr(
        run_audit, "_analyze_repos", lambda *a, **k: pytest.fail("cache opened")
    )
    with pytest.raises(ValueError, match="Merge input aliases"):
        run_audit._run_targeted_audit(
            args,
            None,
            current.parent,
            all_repos=[sample_metadata],
            errors=[],
            custom_weights=None,
            scoring_profile_name="baseline",
            existing_report_path=alias,
            existing_report_data=json.loads(alias.read_text()),
        )
    assert current.read_bytes() == original


def test_targeted_checks_warehouse_before_analyzers(
    tmp_path, sample_metadata, monkeypatch, offline_outputs
):
    current, baseline = comparison_files(tmp_path, sample_metadata)
    journal = current.parent / "portfolio-warehouse.db-journal"
    journal.hardlink_to(baseline)
    args = cli.build_parser().parse_args(
        [
            "testuser",
            "--repos",
            sample_metadata.name,
            "--diff",
            str(baseline),
        ]
    )
    monkeypatch.setattr(
        run_audit, "_ensure_partial_run_baseline_compatible", lambda *a: True
    )
    monkeypatch.setattr(
        run_audit, "_analyze_repos", lambda *a, **k: pytest.fail("cache opened")
    )
    original = baseline.read_bytes()
    with pytest.raises(ValueError, match="warehouse"):
        run_audit._run_targeted_audit(
            args,
            None,
            current.parent,
            all_repos=[sample_metadata],
            errors=[],
            custom_weights=None,
            scoring_profile_name="baseline",
            existing_report_path=current,
            existing_report_data=json.loads(current.read_text()),
        )
    assert baseline.read_bytes() == original


def test_archive_export_uses_preflighted_date_after_midnight(
    tmp_path, sample_metadata, monkeypatch, offline_outputs
):
    current, baseline = comparison_files(tmp_path, sample_metadata)
    original = baseline.read_bytes()
    (current.parent / "archive-candidates-2030-01-02.md").hardlink_to(baseline)

    class BeforeMidnight(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2030, 1, 1, 23, 59, tzinfo=timezone.utc)

    class AfterMidnight(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2030, 1, 2, 0, 1, tzinfo=timezone.utc)

    monkeypatch.setattr(run_audit, "datetime", BeforeMidnight)
    monkeypatch.setattr(
        "github_repo_auditor.archive_candidates.datetime", AfterMidnight
    )
    monkeypatch.setattr(
        "github_repo_auditor.archive_candidates.find_archive_candidates",
        lambda *a: [{"name": "test-repo", "last_scores": [0.1]}],
    )
    args = cli.build_parser().parse_args(
        [
            "testuser",
            "--diff",
            str(baseline),
            "--auto-archive",
        ]
    )
    run_audit._write_report_outputs(
        report_from_dict(json.loads(current.read_text())), args, current.parent
    )
    assert (
        "Generated: 2030-01-01"
        in (current.parent / "archive-candidates-2030-01-01.md").read_text()
    )
    assert baseline.read_bytes() == original


@pytest.mark.parametrize("explicit", [False, True])
def test_no_change_incremental_without_campaign_only_compares_when_requested(
    tmp_path, sample_metadata, monkeypatch, offline_outputs, explicit
):
    current, baseline = comparison_files(tmp_path, sample_metadata)
    args = cli.build_parser().parse_args(["testuser"])
    if explicit:
        args.diff = baseline
    monkeypatch.setattr(
        "github_repo_auditor.history.find_previous",
        lambda *a: pytest.fail("implicit diff"),
    )
    monkeypatch.setattr(
        "github_repo_auditor.history.load_fingerprints",
        lambda *a: {
            sample_metadata.name: {"pushed_at": sample_metadata.pushed_at.isoformat()}
        },
    )
    run_audit._run_incremental_audit(
        args,
        None,
        current.parent,
        all_repos=[sample_metadata],
        errors=[],
        custom_weights=None,
        scoring_profile_name="baseline",
    )
    diffs = list(current.parent.glob("audit-diff-*.json"))
    assert len(diffs) == int(explicit)
    if explicit:
        assert json.loads(diffs[0].read_text())["average_score_delta"] == 0.6


def test_reconciliation_alias_stops_targeted_before_analysis(
    tmp_path, sample_metadata, monkeypatch, offline_outputs
):
    current, baseline = comparison_files(tmp_path, sample_metadata)
    path = (
        current.parent
        / f"cache-reconcile-testuser-{datetime.now().date().isoformat()}.json"
    )
    path.hardlink_to(baseline)
    args = cli.build_parser().parse_args(
        [
            "testuser",
            "--repos",
            sample_metadata.name,
            "--diff",
            str(baseline),
            "--reconcile-cache",
        ]
    )
    monkeypatch.setattr(
        run_audit, "_ensure_partial_run_baseline_compatible", lambda *a: True
    )
    monkeypatch.setattr(
        run_audit, "_analyze_repos", lambda *a, **k: pytest.fail("analysis started")
    )
    before = baseline.read_bytes()
    with pytest.raises(ValueError, match="cache reconciliation"):
        run_audit._run_targeted_audit(
            args,
            None,
            current.parent,
            all_repos=[sample_metadata],
            errors=[],
            custom_weights=None,
            scoring_profile_name="baseline",
            existing_report_path=current,
            existing_report_data=json.loads(current.read_text()),
        )
    assert baseline.read_bytes() == before


def test_reconciliation_uses_prepared_path_across_midnight(
    tmp_path, sample_metadata, monkeypatch, offline_outputs
):
    from contextlib import contextmanager
    from types import SimpleNamespace

    class FirstDay:
        @staticmethod
        def today():
            return datetime(2030, 1, 1).date()

    class NextDay:
        @staticmethod
        def today():
            return datetime(2030, 1, 2).date()

    args = cli.build_parser().parse_args(
        ["testuser", "--reconcile-cache", "--output-dir", str(tmp_path)]
    )
    monkeypatch.setattr(run_audit, "date", FirstDay)
    path = run_audit._prepare_analysis_outputs(args, None, tmp_path)
    monkeypatch.setattr(run_audit, "date", NextDay)

    @contextmanager
    def clones(*a, **k):
        yield {sample_metadata.name: tmp_path}

    monkeypatch.setattr(run_audit, "clone_workspace", clones)
    monkeypatch.setattr(
        run_audit, "_use_analysis_progress", lambda *a: False, raising=False
    )
    monkeypatch.setattr(run_audit, "run_all_analyzers", lambda *a, **k: [])
    monkeypatch.setattr(
        run_audit,
        "score_repo",
        lambda *a, **k: RepoAudit(
            metadata=sample_metadata,
            analyzer_results=[],
            overall_score=0.5,
            completeness_tier="functional",
        ),
    )
    monkeypatch.setattr(
        "github_repo_auditor.analyzer_cache.reconcile",
        lambda *a, **k: {
            "checked": 1,
            "matched": 0,
            "divergent": [
                {
                    "repo": sample_metadata.name,
                    "analyzer": "test",
                    "diff_summary": "different",
                }
            ],
        },
    )
    with pytest.raises(SystemExit):
        run_audit._analyze_repos(
            [sample_metadata],
            args=args,
            client=SimpleNamespace(token=None, cache=None),
            portfolio_lang_freq={},
            custom_weights=None,
            reconcile_path=path,
        )
    assert path.read_text()
    assert not (tmp_path / "cache-reconcile-testuser-2030-01-02.json").exists()


def test_full_audit_crossing_midnight_keeps_selected_baseline(
    tmp_path, sample_metadata, monkeypatch, offline_outputs
):
    class StartDay(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2030, 1, 1, 23, 59, tzinfo=timezone.utc)

    history = tmp_path / "output/history"
    history.mkdir(parents=True)
    data = report_data(sample_metadata)
    data["generated_at"] = "2030-01-02T00:00:00+00:00"
    data["average_score"] = 0.2
    data["audits"][0]["overall_score"] = 0.2
    baseline = history / "audit-report-testuser-2030-01-02.json"
    baseline.write_text(json.dumps(data))
    original = baseline.read_bytes()
    monkeypatch.setattr(run_audit, "datetime", StartDay)
    build_report = AuditReport.from_audits

    def finish_report(*args, **kwargs):
        report = build_report(*args, **kwargs)
        report.generated_at = datetime(2030, 1, 2, 0, 1, tzinfo=timezone.utc)
        return report

    monkeypatch.setattr(AuditReport, "from_audits", finish_report)
    monkeypatch.setattr(
        run_audit, "_fetch_repo_metadata", lambda *a: ([sample_metadata], [])
    )
    monkeypatch.setattr(
        run_audit,
        "_analyze_repos",
        lambda *a, **k: [
            RepoAudit(
                metadata=sample_metadata,
                analyzer_results=[],
                overall_score=0.8,
                completeness_tier="functional",
            )
        ],
    )
    monkeypatch.setattr(run_audit, "_print_filter_summary", lambda *a: None)
    monkeypatch.setattr(run_audit, "GitHubClient", lambda **k: None)
    args = cli.build_parser().parse_args(
        [
            "testuser",
            "--output-dir",
            str(tmp_path / "output"),
            "--no-cache",
            "--preflight-mode",
            "off",
        ]
    )
    run_audit._run_main_audit_cycle(args, None)
    diff = json.loads(
        (tmp_path / "output/audit-diff-testuser-2030-01-02.json").read_text()
    )
    assert diff["average_score_delta"] == 0.6
    assert baseline.read_bytes() == original
    assert len(list(history.glob("comparison-archive-*/" + baseline.name))) == 1


@pytest.mark.parametrize("link", ["hardlink_to", "symlink_to"])
def test_targeted_separate_diff_protects_linked_merge_input(
    tmp_path, sample_metadata, monkeypatch, offline_outputs, link
):
    current, comparison = comparison_files(tmp_path, sample_metadata)
    original = tmp_path / "older-archive.json"
    original.write_bytes(current.read_bytes())
    current.unlink()
    getattr(current, link)(original)
    before = original.read_bytes()
    args = cli.build_parser().parse_args(
        [
            "testuser",
            "--repos",
            sample_metadata.name,
            "--diff",
            str(comparison),
        ]
    )
    monkeypatch.setattr(
        run_audit, "_ensure_partial_run_baseline_compatible", lambda *a: True
    )
    monkeypatch.setattr(
        run_audit, "_analyze_repos", lambda *a, **k: pytest.fail("analysis started")
    )
    with pytest.raises(ValueError, match="Merge input aliases|Report output is"):
        run_audit._run_targeted_audit(
            args,
            None,
            current.parent,
            all_repos=[sample_metadata],
            errors=[],
            custom_weights=None,
            scoring_profile_name="baseline",
        )
    assert original.read_bytes() == before


def test_resolved_warehouse_sidecar_is_protected(
    tmp_path, sample_metadata, monkeypatch, offline_outputs
):
    current, baseline = comparison_files(tmp_path, sample_metadata)
    store = tmp_path / "store"
    store.mkdir()
    (current.parent / "portfolio-warehouse.db").symlink_to(store / "audit.db")
    (store / "audit.db-journal").hardlink_to(baseline)
    args = cli.build_parser().parse_args(
        [
            "testuser",
            "--repos",
            sample_metadata.name,
            "--diff",
            str(baseline),
        ]
    )
    monkeypatch.setattr(
        run_audit, "_ensure_partial_run_baseline_compatible", lambda *a: True
    )
    monkeypatch.setattr(
        run_audit, "_analyze_repos", lambda *a, **k: pytest.fail("analysis started")
    )
    before = baseline.read_bytes()
    with pytest.raises(ValueError, match="warehouse"):
        run_audit._run_targeted_audit(
            args,
            None,
            current.parent,
            all_repos=[sample_metadata],
            errors=[],
            custom_weights=None,
            scoring_profile_name="baseline",
        )
    assert baseline.read_bytes() == before


@pytest.mark.parametrize(
    "kind", ["missing", "json", "shape", "encoding", "broken-link", "nan"]
)
def test_invalid_comparison_stops_before_analysis_and_writeback(
    tmp_path, sample_metadata, monkeypatch, offline_outputs, kind
):
    current, _ = comparison_files(tmp_path, sample_metadata)
    invalid = tmp_path / "invalid.json"
    if kind == "json":
        invalid.write_text("{")
    elif kind == "shape":
        invalid.write_text('{"audits": [], "average_score": "bad"}')
    elif kind == "encoding":
        invalid.write_bytes(b"\xff\xfe")
    elif kind == "broken-link":
        invalid.symlink_to(tmp_path / "missing-target")
    elif kind == "nan":
        invalid.write_text('{"audits": [], "average_score": NaN}')
    original = current.read_bytes()
    args = cli.build_parser().parse_args(
        [
            "testuser",
            "--output-dir",
            str(current.parent),
            "--no-cache",
            "--preflight-mode",
            "off",
            "--diff",
            str(invalid),
        ]
    )
    monkeypatch.setattr(
        run_audit, "_fetch_repo_metadata", lambda *a: ([sample_metadata], [])
    )
    monkeypatch.setattr(run_audit, "_print_filter_summary", lambda *a: None)
    monkeypatch.setattr(run_audit, "GitHubClient", lambda **k: None)
    monkeypatch.setattr(
        run_audit, "_analyze_repos", lambda *a, **k: pytest.fail("analysis started")
    )
    monkeypatch.setattr(
        run_audit, "_apply_ops_writeback", lambda *a: pytest.fail("writeback")
    )
    with pytest.raises(ValueError, match="Invalid audit report input"):
        run_audit._run_main_audit_cycle(args, None)
    assert current.read_bytes() == original


def test_comparison_uses_the_single_validated_read(
    tmp_path, sample_metadata, monkeypatch, offline_outputs
):
    current, baseline = comparison_files(tmp_path, sample_metadata)
    original_read = Path.read_text
    reads = []

    def read_once(path, *args, **kwargs):
        if path == baseline:
            reads.append(path)
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_once)
    monkeypatch.setattr(
        "github_repo_auditor.intervention_ledger.load_repo_score_history",
        lambda *a, **k: {},
    )
    args = cli.build_parser().parse_args(["testuser", "--diff", str(baseline)])
    run_audit._write_report_outputs(
        report_from_dict(json.loads(current.read_text())), args, current.parent
    )
    assert reads == [baseline]
    diff = json.loads(next(current.parent.glob("audit-diff-*.json")).read_text())
    assert diff["average_score_delta"] == 0.6


@pytest.mark.parametrize("mode", ["full", "targeted"])
@pytest.mark.parametrize("link", ["hardlink_to", "symlink_to"])
def test_linked_destination_is_rejected_independently_of_sources(
    tmp_path, sample_metadata, monkeypatch, offline_outputs, mode, link
):
    current, comparison = comparison_files(tmp_path, sample_metadata)
    older = tmp_path / "older-archive.json"
    current.rename(older)
    os.utime(older, (100, 100))
    yesterday = current.with_name("audit-report-testuser-2000-01-01.json")
    yesterday.write_bytes(older.read_bytes())
    os.utime(yesterday, (200, 200))
    getattr(current, link)(older)
    before = older.read_bytes()
    args = cli.build_parser().parse_args(
        [
            "testuser",
            "--output-dir",
            str(current.parent),
            "--diff",
            str(comparison),
            "--no-cache",
            "--preflight-mode",
            "off",
        ]
    )
    monkeypatch.setattr(
        run_audit, "_fetch_repo_metadata", lambda *a: ([sample_metadata], [])
    )
    monkeypatch.setattr(run_audit, "_print_filter_summary", lambda *a: None)
    monkeypatch.setattr(run_audit, "GitHubClient", lambda **k: None)
    monkeypatch.setattr(
        run_audit, "_ensure_partial_run_baseline_compatible", lambda *a: True
    )
    monkeypatch.setattr(
        run_audit, "_analyze_repos", lambda *a, **k: pytest.fail("analysis started")
    )
    monkeypatch.setattr(
        run_audit, "_apply_ops_writeback", lambda *a: pytest.fail("writeback")
    )
    with pytest.raises(ValueError, match="Report output is"):
        if mode == "full":
            run_audit._run_main_audit_cycle(args, None)
        else:
            args.repos = [sample_metadata.name]
            run_audit._run_targeted_audit(
                args,
                None,
                current.parent,
                all_repos=[sample_metadata],
                errors=[],
                custom_weights=None,
                scoring_profile_name="baseline",
            )
    assert older.read_bytes() == before


def test_broken_destination_link_rejected_without_comparison(
    tmp_path, sample_metadata, monkeypatch
):
    report = report_from_dict(report_data(sample_metadata))
    destination = (
        tmp_path / f"audit-report-testuser-{report.generated_at:%Y-%m-%d}.json"
    )
    destination.symlink_to(tmp_path / "missing")
    args = cli.build_parser().parse_args(["testuser"])
    monkeypatch.setattr(
        run_audit, "_apply_ops_writeback", lambda *a: pytest.fail("writeback")
    )
    with pytest.raises(ValueError, match="Report output is"):
        run_audit._write_report_outputs(report, args, tmp_path, baseline_resolved=True)


def test_completion_day_destination_checked_after_midnight(
    tmp_path, sample_metadata, monkeypatch, offline_outputs
):
    class StartDay(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2030, 1, 1, 23, 59, tzinfo=timezone.utc)

    output = tmp_path / "output"
    output.mkdir()
    archive = tmp_path / "older.json"
    archive.write_text("preserved")
    (output / "audit-report-testuser-2030-01-02.json").hardlink_to(archive)
    build_report = AuditReport.from_audits

    def finish_report(*args, **kwargs):
        report = build_report(*args, **kwargs)
        report.generated_at = datetime(2030, 1, 2, 0, 1, tzinfo=timezone.utc)
        return report

    monkeypatch.setattr(run_audit, "datetime", StartDay)
    monkeypatch.setattr(AuditReport, "from_audits", finish_report)
    monkeypatch.setattr(
        run_audit, "_fetch_repo_metadata", lambda *a: ([sample_metadata], [])
    )
    monkeypatch.setattr(run_audit, "_print_filter_summary", lambda *a: None)
    monkeypatch.setattr(run_audit, "GitHubClient", lambda **k: None)
    monkeypatch.setattr(
        run_audit,
        "_analyze_repos",
        lambda *a, **k: [
            RepoAudit(
                metadata=sample_metadata,
                analyzer_results=[],
                overall_score=0.8,
                completeness_tier="functional",
            )
        ],
    )
    monkeypatch.setattr(
        run_audit, "_apply_ops_writeback", lambda *a: pytest.fail("writeback")
    )
    args = cli.build_parser().parse_args(
        [
            "testuser",
            "--output-dir",
            str(output),
            "--no-cache",
            "--preflight-mode",
            "off",
        ]
    )
    with pytest.raises(ValueError, match="Report output is"):
        run_audit._run_main_audit_cycle(args, None)
    assert archive.read_text() == "preserved"


def test_targeted_explicit_diff_rejects_reverse_history_symlink(
    tmp_path, sample_metadata, monkeypatch, offline_outputs
):
    current, history = comparison_files(tmp_path, sample_metadata)
    comparison = tmp_path / "comparison.json"
    comparison.write_bytes(history.read_bytes())
    history.unlink()
    history.symlink_to(current)
    original = current.read_bytes()
    args = cli.build_parser().parse_args(
        [
            "testuser",
            "--repos",
            sample_metadata.name,
            "--diff",
            str(comparison),
        ]
    )
    monkeypatch.setattr(
        run_audit, "_ensure_partial_run_baseline_compatible", lambda *a: True
    )
    monkeypatch.setattr(
        run_audit,
        "_analyze_repos",
        lambda *a, **k: [
            RepoAudit(
                metadata=sample_metadata,
                analyzer_results=[],
                overall_score=0.8,
                completeness_tier="functional",
            )
        ],
    )
    monkeypatch.setattr(
        run_audit, "_apply_ops_writeback", lambda *a: pytest.fail("writeback")
    )
    with pytest.raises(ValueError, match="historical evidence"):
        run_audit._run_targeted_audit(
            args,
            None,
            current.parent,
            all_repos=[sample_metadata],
            errors=[],
            custom_weights=None,
            scoring_profile_name="baseline",
        )
    assert current.read_bytes() == history.read_bytes() == original


def test_fractional_tier_count_rejected_before_writeback(
    tmp_path, sample_metadata, monkeypatch, offline_outputs
):
    current, baseline = comparison_files(tmp_path, sample_metadata)
    data = json.loads(baseline.read_text())
    data["tier_distribution"] = {"functional": 1.5}
    baseline.write_text(json.dumps(data))
    original = current.read_bytes()
    args = cli.build_parser().parse_args(["testuser", "--diff", str(baseline)])
    monkeypatch.setattr(
        run_audit, "_apply_ops_writeback", lambda *a: pytest.fail("writeback")
    )
    with pytest.raises(ValueError, match="Invalid audit report input"):
        run_audit._write_report_outputs(
            report_from_dict(json.loads(original)), args, current.parent
        )
    assert current.read_bytes() == original


@pytest.mark.parametrize("mode", ["full", "targeted"])
def test_registry_sync_waits_for_output_preflight(
    tmp_path, sample_metadata, monkeypatch, offline_outputs, mode
):
    current, baseline = comparison_files(tmp_path, sample_metadata)
    (current.parent / "raw_metadata.json").hardlink_to(baseline)
    registry = tmp_path / "registry.md"
    registry.write_text(
        "## Standalone Projects\n\n| Project | Status | Notes |\n|---|---|---|\n\n---\n"
    )
    original = registry.read_bytes()
    current_bytes = current.read_bytes()
    monkeypatch.setattr(
        run_audit, "_apply_requested_reconciliation", REAL_RECONCILIATION
    )
    monkeypatch.setattr(
        run_audit, "_fetch_repo_metadata", lambda *a: ([sample_metadata], [])
    )
    monkeypatch.setattr(run_audit, "_print_filter_summary", lambda *a: None)
    monkeypatch.setattr(run_audit, "GitHubClient", lambda **k: None)
    monkeypatch.setattr(
        run_audit, "_ensure_partial_run_baseline_compatible", lambda *a: True
    )
    monkeypatch.setattr(
        run_audit,
        "_analyze_repos",
        lambda *a, **k: [
            RepoAudit(
                metadata=sample_metadata,
                analyzer_results=[],
                overall_score=0.8,
                completeness_tier="functional",
            )
        ],
    )
    monkeypatch.setattr(
        "github_repo_auditor.registry_parser.sync_new_repos",
        lambda *a: pytest.fail("registry sync"),
    )
    monkeypatch.setattr(
        run_audit, "_apply_ops_writeback", lambda *a: pytest.fail("writeback")
    )
    args = cli.build_parser().parse_args(
        [
            "testuser",
            "--output-dir",
            str(current.parent),
            "--diff",
            str(baseline),
            "--registry",
            str(registry),
            "--sync-registry",
            "--no-cache",
            "--preflight-mode",
            "off",
        ]
    )
    with pytest.raises(ValueError, match="baseline aliases"):
        if mode == "full":
            run_audit._run_main_audit_cycle(args, None)
        else:
            args.repos = [sample_metadata.name]
            run_audit._run_targeted_audit(
                args,
                None,
                current.parent,
                all_repos=[sample_metadata],
                errors=[],
                custom_weights=None,
                scoring_profile_name="baseline",
            )
    assert registry.read_bytes() == original
    assert current.read_bytes() == current_bytes


def test_registry_sync_runs_after_successful_preflight(
    tmp_path, sample_metadata, monkeypatch, offline_outputs
):
    registry = tmp_path / "registry.md"
    registry.write_text(
        "## Standalone Projects\n\n| Project | Status | Notes |\n|---|---|---|\n\n---\n"
    )
    report = report_from_dict(report_data(sample_metadata))
    args = cli.build_parser().parse_args(
        ["testuser", "--registry", str(registry), "--sync-registry"]
    )
    REAL_RECONCILIATION(report, args, report.audits)
    run_audit._write_report_outputs(
        report,
        args,
        tmp_path / "output",
        baseline_resolved=True,
        registry_audits=report.audits,
    )
    assert sample_metadata.name in registry.read_text()


def test_sanitized_identity_collision_rejected_before_sync_or_writeback(
    tmp_path, sample_metadata, monkeypatch, offline_outputs
):
    current, baseline = comparison_files(tmp_path, sample_metadata)
    original = current.read_bytes()
    report = report_from_dict(json.loads(original))
    report.audits[0].metadata.name = "service"
    report.audits[0].metadata.full_name = "user/service"
    duplicate = deepcopy(report.audits[0])
    duplicate.metadata.name = "service\x01"
    duplicate.metadata.full_name = "user/service\x01"
    report.audits.append(duplicate)
    registry = tmp_path / "registry.md"
    registry.write_text("## Standalone Projects\n\n---\n")
    registry_before = registry.read_bytes()
    args = cli.build_parser().parse_args(
        [
            "testuser",
            "--diff",
            str(baseline),
            "--registry",
            str(registry),
            "--sync-registry",
        ]
    )
    REAL_RECONCILIATION(report, args, report.audits)
    monkeypatch.setattr(
        "github_repo_auditor.registry_parser.sync_new_repos",
        lambda *a: pytest.fail("sync"),
    )
    monkeypatch.setattr(
        run_audit, "_apply_ops_writeback", lambda *a: pytest.fail("writeback")
    )
    with pytest.raises(ValueError, match="sanitization changes a repository identity"):
        run_audit._write_report_outputs(
            report, args, current.parent, registry_audits=report.audits
        )
    assert current.read_bytes() == original
    assert registry.read_bytes() == registry_before


def test_planned_diff_matches_serialized_report_after_campaign_and_view_updates(
    tmp_path, sample_metadata, monkeypatch, offline_outputs
):
    current, baseline = comparison_files(tmp_path, sample_metadata)
    report = report_from_dict(json.loads(current.read_text()))
    report.audits[0].metadata.description = "hello\x01world"
    report.governance_preview = {"actions": [{"applyable": False}]}
    args = cli.build_parser().parse_args(
        [
            "testuser",
            "--diff",
            str(baseline),
            "--governance-view",
            "ready",
        ]
    )

    def campaign_update(updated, *a):
        updated.campaign_summary = {"updated": True}
        updated.action_runs = [{"status": "applied"}]

    monkeypatch.setattr(run_audit, "_apply_ops_writeback", campaign_update)
    run_audit._write_report_outputs(report, args, current.parent)
    from github_repo_auditor.diff import diff_reports

    actual = json.loads(next(current.parent.glob("audit-diff-*.json")).read_text())
    assert actual == diff_reports(baseline, current).to_dict()
    published = json.loads(current.read_text())
    assert published["audits"][0]["metadata"]["description"] == "helloworld"
    assert published["campaign_summary"]["updated"] is True
    assert published["governance_preview"]["actions"] == []


def test_distinct_owners_can_publish_without_a_short_name_comparison(
    tmp_path, sample_metadata, monkeypatch, offline_outputs
):
    report = report_from_dict(report_data(sample_metadata))
    other = deepcopy(report.audits[0])
    other.metadata.full_name = f"other/{other.metadata.name}"
    report.audits.append(other)
    args = cli.build_parser().parse_args(["testuser"])
    output = run_audit._write_report_outputs(
        report, args, tmp_path, baseline_resolved=True
    )
    published = json.loads(output["json_path"].read_text())
    assert [a["metadata"]["full_name"] for a in published["audits"]] == [
        sample_metadata.full_name,
        other.metadata.full_name,
    ]
    assert output["md_path"].is_file()


def test_short_name_comparison_across_owners_stops_before_writeback(
    tmp_path, sample_metadata, monkeypatch, offline_outputs
):
    current, baseline = comparison_files(tmp_path, sample_metadata)
    data = json.loads(baseline.read_text())
    data["audits"][0]["metadata"]["full_name"] = f"other/{sample_metadata.name}"
    baseline.write_text(json.dumps(data))
    original = current.read_bytes()
    args = cli.build_parser().parse_args(["testuser", "--diff", str(baseline)])
    monkeypatch.setattr(
        run_audit, "_apply_ops_writeback", lambda *a: pytest.fail("writeback")
    )
    with pytest.raises(ValueError, match="ambiguous short name"):
        run_audit._write_report_outputs(
            report_from_dict(json.loads(original)), args, current.parent
        )
    assert current.read_bytes() == original


def test_automatic_ambiguous_comparison_skips_only_comparison(
    tmp_path, sample_metadata, monkeypatch, offline_outputs
):
    current, baseline = comparison_files(tmp_path, sample_metadata)
    original = baseline.read_bytes()
    data = json.loads(original)
    other = deepcopy(data["audits"][0])
    other["metadata"]["full_name"] = f"other/{sample_metadata.name}"
    data["audits"].append(other)
    baseline.write_text(json.dumps(data))
    baseline_bytes = baseline.read_bytes()
    report = report_from_dict(json.loads(current.read_text()))
    report.audits.append(deepcopy(report.audits[0]))
    report.audits[1].metadata.full_name = other["metadata"]["full_name"]
    args = cli.build_parser().parse_args(["testuser", "--html"])
    warnings = []
    monkeypatch.setattr(run_audit, "print_warning", warnings.append)
    comparison = run_audit._load_comparison_data(baseline, args, allow_ambiguous=True)
    outputs = run_audit._write_report_outputs(
        report,
        args,
        current.parent,
        diff_source=baseline,
        baseline_resolved=True,
        comparison_data=comparison,
        allow_ambiguous_comparison=True,
    )
    assert outputs["md_path"].is_file()
    assert list(current.parent.glob("dashboard-*.html"))
    assert not list(current.parent.glob("audit-diff-*.json"))
    assert any("Comparison skipped" in warning for warning in warnings)
    assert baseline.read_bytes() == baseline_bytes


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
    with pytest.raises(ValueError, match="baseline aliases|Report output is"):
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
    with pytest.raises(ValueError, match="baseline aliases|Report output"):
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
