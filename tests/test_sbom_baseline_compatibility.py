"""Partial audit reuse must preserve effective SBOM scoring settings."""

from argparse import Namespace
from unittest.mock import Mock

import pytest

from github_repo_auditor.app import run_audit
from github_repo_auditor.baseline_context import (
    build_baseline_context_from_args,
    build_filter_signature_from_args,
    build_requested_baseline_context,
    compare_baseline_context,
    effective_sbom_settings,
)
from github_repo_auditor.recurring_review import choose_watch_plan


def args(**overrides):
    values = {
        "username": "example",
        "skip_forks": False,
        "skip_archived": False,
        "scorecard": False,
        "security_offline": False,
        "dry_run": False,
        "_explicit_github_sbom_generation": False,
        "sbom_source": "lockfile",
        "watch_strategy": "incremental",
        "repos": ["test-repo"],
    }
    return Namespace(**(values | overrides))


def context(options):
    return build_baseline_context_from_args(
        options, scoring_profile="default", portfolio_baseline_size=1
    )


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (args(sbom_source="github"), (False, "lockfile")),
        (args(_explicit_github_sbom_generation=True), (True, "lockfile")),
        (
            args(_explicit_github_sbom_generation=True, sbom_source="github"),
            (True, "github"),
        ),
        (
            args(
                _explicit_github_sbom_generation=True,
                sbom_source="github",
                security_offline=True,
            ),
            (False, "lockfile"),
        ),
        (
            args(
                _explicit_github_sbom_generation=True,
                sbom_source="github",
                dry_run=True,
            ),
            (False, "lockfile"),
        ),
        (
            args(_explicit_github_sbom_generation="true", sbom_source="github"),
            (False, "lockfile"),
        ),
    ],
)
def test_effective_settings_and_signatures(options, expected):
    settings = effective_sbom_settings(options)
    assert (settings["github_sbom_generation"], settings["sbom_source"]) == expected
    assert all(context(options)[k] == v for k, v in settings.items())
    requested = build_requested_baseline_context(options, scoring_profile="default")
    assert all(requested[k] == v for k, v in settings.items())
    assert requested["filter_signature"] == build_filter_signature_from_args(
        options, scoring_profile="default"
    )


@pytest.mark.parametrize(
    "old,new",
    [
        (args(_explicit_github_sbom_generation=True), args()),
        (
            args(_explicit_github_sbom_generation=True, sbom_source="github"),
            args(_explicit_github_sbom_generation=True),
        ),
        (args(), args(_explicit_github_sbom_generation=True)),
    ],
)
def test_targeted_and_watch_reject_changed_effective_settings(
    tmp_path, monkeypatch, sample_metadata, old, new
):
    from github_repo_auditor import recurring_review

    old.username = new.username = "example"
    old_context = context(old)
    report = {"baseline_context": old_context, "run_mode": "full"}
    assert compare_baseline_context(context(new), old_context)
    assert build_filter_signature_from_args(old, scoring_profile="default") != (
        build_filter_signature_from_args(new, scoring_profile="default")
    )
    monkeypatch.setattr(
        run_audit, "_analyze_repos", Mock(side_effect=AssertionError("analysis"))
    )
    new.repos = [sample_metadata.name]
    run_audit._run_targeted_audit(
        new,
        None,
        tmp_path,
        all_repos=[sample_metadata],
        errors=[],
        custom_weights=None,
        scoring_profile_name="default",
        existing_report_data=report,
    )
    monkeypatch.setattr(recurring_review, "load_watch_checkpoint", lambda *a: None)
    monkeypatch.setattr(
        recurring_review, "load_latest_audit_runs", lambda *a, **k: [report]
    )
    plan = choose_watch_plan(tmp_path, new, scoring_profile="default")
    assert plan.mode == "full"
    assert plan.reason == "filter-or-profile-changed"


def test_legacy_context_cannot_be_reused_even_for_no_change_incremental(
    tmp_path, monkeypatch, sample_metadata
):
    from github_repo_auditor import recurring_review

    legacy = context(args())
    del legacy["github_sbom_generation"]
    del legacy["sbom_source"]
    report = {"baseline_context": legacy, "run_mode": "full"}
    monkeypatch.setattr(
        run_audit, "_load_latest_report", lambda _: (tmp_path / "report.json", report)
    )
    monkeypatch.setattr(
        "github_repo_auditor.history.load_fingerprints", lambda _: {"repo": {}}
    )
    monkeypatch.setattr(
        run_audit,
        "_regenerate_outputs_from_latest_report",
        Mock(side_effect=AssertionError("regenerate")),
    )
    monkeypatch.setattr(
        run_audit, "_analyze_repos", Mock(side_effect=AssertionError("analysis"))
    )
    run_audit._run_incremental_audit(
        args(),
        None,
        tmp_path,
        all_repos=[sample_metadata],
        errors=[],
        custom_weights=None,
        scoring_profile_name="default",
    )
    monkeypatch.setattr(recurring_review, "load_watch_checkpoint", lambda *a: None)
    monkeypatch.setattr(
        recurring_review, "load_latest_audit_runs", lambda *a, **k: [report]
    )
    assert choose_watch_plan(tmp_path, args(), scoring_profile="default").mode == "full"


def test_matching_incremental_baseline_still_regenerates(
    tmp_path, monkeypatch, sample_metadata
):
    report = {"baseline_context": context(args()), "run_mode": "full"}
    monkeypatch.setattr(
        run_audit, "_load_latest_report", lambda _: (tmp_path / "report.json", report)
    )
    monkeypatch.setattr(
        "github_repo_auditor.history.load_fingerprints",
        lambda _: {
            sample_metadata.name: {"pushed_at": sample_metadata.pushed_at.isoformat()}
        },
    )
    regenerate = Mock()
    monkeypatch.setattr(run_audit, "_regenerate_outputs_from_latest_report", regenerate)
    run_audit._run_incremental_audit(
        args(),
        None,
        tmp_path,
        all_repos=[sample_metadata],
        errors=[],
        custom_weights=None,
        scoring_profile_name="default",
    )
    regenerate.assert_called_once()


@pytest.mark.parametrize(
    "saved_settings",
    [None, {"github_sbom_generation": True, "sbom_source": "lockfile"}],
)
def test_resume_rejects_unknown_or_different_sbom_settings(
    tmp_path, monkeypatch, sample_metadata, saved_settings
):
    options = args(
        preflight_mode="off",
        scoring_profile=None,
        token=None,
        no_cache=True,
        output_dir=str(tmp_path),
        repos=None,
        incremental=False,
        resume=True,
    )
    monkeypatch.setattr(
        run_audit, "_fetch_repo_metadata", lambda *a: ([sample_metadata], [])
    )
    monkeypatch.setattr(run_audit, "_print_filter_summary", lambda *a: None)
    metadata = {} if saved_settings is None else {"baseline_context": saved_settings}
    monkeypatch.setattr(
        "github_repo_auditor.progress.load_progress",
        lambda _: ([{"saved": "row"}], metadata),
    )
    monkeypatch.setattr(
        run_audit, "_analyze_repos", Mock(side_effect=AssertionError("analysis"))
    )
    run_audit._run_main_audit_cycle(options, None)


def test_resume_accepts_known_matching_sbom_settings(
    tmp_path, monkeypatch, sample_metadata
):
    from github_repo_auditor.models import RepoAudit

    options = args(
        preflight_mode="off",
        scoring_profile=None,
        token=None,
        no_cache=True,
        output_dir=str(tmp_path),
        repos=None,
        incremental=False,
        resume=True,
    )
    audit = RepoAudit(
        metadata=sample_metadata,
        analyzer_results=[],
        overall_score=0.5,
        completeness_tier="functional",
    )
    monkeypatch.setattr(
        run_audit, "_fetch_repo_metadata", lambda *a: ([sample_metadata], [])
    )
    monkeypatch.setattr(run_audit, "_print_filter_summary", lambda *a: None)
    monkeypatch.setattr(
        "github_repo_auditor.progress.load_progress",
        lambda _: ([audit.to_dict()], {"baseline_context": context(options)}),
    )

    captured = []

    def analyze(repos, **kwargs):
        assert repos == []
        assert kwargs["portfolio_lang_freq"] == {"Example": 1.0}
        return []

    def capture(report, *args, **kwargs):
        captured.append(report)
        return {}

    def frequencies(repos):
        assert repos == [sample_metadata]
        return {"Example": 1.0}

    monkeypatch.setattr(
        run_audit, "_portfolio_lang_freq_for_filtered_baseline", frequencies
    )
    monkeypatch.setattr(run_audit, "_analyze_repos", analyze)
    monkeypatch.setattr(run_audit, "_apply_requested_reconciliation", lambda *a: None)
    monkeypatch.setattr(run_audit, "_write_report_outputs", capture)
    monkeypatch.setattr(run_audit, "_print_output_summary", lambda *a: None)
    run_audit._run_main_audit_cycle(options, None)

    (report,) = captured
    assert report.portfolio_baseline_size == report.repos_audited == 1
    expected = context(options)
    assert report.watch_state["baseline_context"] == report.baseline_context == expected
    assert run_audit._ensure_partial_run_baseline_compatible(report.to_dict(), expected)
