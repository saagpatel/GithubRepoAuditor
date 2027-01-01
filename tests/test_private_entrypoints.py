"""Private campaign and inventory guards before external effects."""

from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from github_repo_auditor import plan_campaign, private_identity
from github_repo_auditor.app import campaign_workflow, run_audit


def test_approved_ledger_refused(monkeypatch, tmp_path):
    monkeypatch.setenv("GHRA_IDENTITY_FILE", "fixture")
    action = SimpleNamespace(
        state="approved",
        action_type="update_description",
        repo_name="Widget",
        target="fixture",
    )
    packet = SimpleNamespace(goal="fixture", actions=[action])
    monkeypatch.setattr(
        plan_campaign, "load_approved_campaign_plans", lambda _: [packet]
    )
    write = Mock(side_effect=AssertionError)
    monkeypatch.setattr(plan_campaign, "mark_campaign_applied", write)
    monkeypatch.setattr(plan_campaign, "record_campaign_apply_failure", write)
    monkeypatch.setattr(
        "github_repo_auditor.repo_improver.apply_metadata_updates", write
    )
    with pytest.raises(private_identity.IdentityError):
        campaign_workflow._run_campaign_from_ledger_mode(
            SimpleNamespace(
                output_dir=tmp_path,
                dry_run=False,
                no_cache=True,
                token=None,
                username="sample",
                writeback_apply=True,
            )
        )
    with pytest.raises(private_identity.IdentityError):
        plan_campaign.dispatch_action(
            action, client=Mock(), owner="sample", dry_run=False
        )
    write.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_private_watch_targets(monkeypatch):
    monkeypatch.setenv("GHRA_IDENTITY_FILE", "fixture")
    cycle = Mock(side_effect=AssertionError)
    monkeypatch.setattr(run_audit, "_run_main_audit_cycle", cycle)
    args = SimpleNamespace(notion=True, repos=["elsewhere/Widget"])
    with pytest.raises(ValueError, match="cannot discard"):
        run_audit._run_watch_mode(args, None)
    assert args.repos == ["elsewhere/Widget"]
    cycle.assert_not_called()


def test_private_growth_needs_refresh(monkeypatch, tmp_path, sample_metadata):
    from copy import deepcopy

    monkeypatch.setenv("GHRA_IDENTITY_FILE", "fixture")
    write = Mock(side_effect=AssertionError)
    monkeypatch.setattr(run_audit, "_write_report_outputs", write)
    other = deepcopy(sample_metadata)
    other.name = "another"
    other.full_name = "user/another"
    monkeypatch.setattr(
        run_audit, "build_baseline_context_from_args", lambda *a, **kw: kw
    )
    monkeypatch.setattr(
        run_audit,
        "_ensure_partial_run_baseline_compatible",
        lambda old, new: (
            old["portfolio_baseline_size"] == new["portfolio_baseline_size"]
        ),
    )
    args = SimpleNamespace(
        notion=True,
        repos=["another"],
        incremental=True,
        username="user",
        skip_archived=False,
        skip_forks=False,
    )
    with pytest.raises(ValueError, match="compatible baseline"):
        run_audit._run_targeted_audit(
            args,
            Mock(),
            tmp_path,
            all_repos=[sample_metadata, other],
            errors=[],
            custom_weights=None,
            scoring_profile_name="default",
            existing_report_data={"portfolio_baseline_size": 1},
        )
    write.assert_not_called()


@pytest.mark.parametrize("kind", ["metadata", "readme", "ledger"])
def test_improvement_campaign_guard(monkeypatch, tmp_path, kind):
    from github_repo_auditor import draft_readmes, repo_improver
    from github_repo_auditor.app import improvement_application

    monkeypatch.setenv("GHRA_IDENTITY_SHA256", "fixture")
    args = SimpleNamespace(
        apply_metadata=kind == "metadata",
        apply_readmes=kind != "metadata",
        improvements_file=None if kind == "ledger" else str(tmp_path / "updates.json"),
        dry_run=False,
        no_cache=True,
        token=None,
        username="sample",
        output_dir=tmp_path,
    )
    row = {
        "repo": "other/widget",
        "readme": "fixture",
        "description": "fixture",
        "content": "fixture",
        "path": "fixture",
    }
    if args.improvements_file:
        (tmp_path / "updates.json").write_text(
            '{"other/widget":{"description":"fixture","readme":"fixture"}}'
        )
    approved = Mock(
        return_value=[
            SimpleNamespace(repo_name="widget", readme="fixture", state="approved")
        ]
    )
    monkeypatch.setattr(draft_readmes, "load_approved_drafts", approved)
    mark = Mock(side_effect=AssertionError)
    monkeypatch.setattr(draft_readmes, "mark_draft_applied", mark)
    with pytest.raises(private_identity.IdentityError):
        improvement_application._run_apply_improvements_mode(args, Mock())
    approved.assert_not_called()
    mark.assert_not_called()
    client = Mock()
    for writer in (
        repo_improver.apply_metadata_updates,
        repo_improver.apply_readme_updates,
        repo_improver.apply_file_updates,
    ):
        with pytest.raises(private_identity.IdentityError):
            writer(client, "sample", [row])
        assert writer(client, "sample", [row], dry_run=True)
    assert not client.mock_calls


@pytest.mark.parametrize("change", ["push", "profile"])
def test_private_resume_reanalyzes_full_inventory(
    monkeypatch, tmp_path, sample_metadata, change
):
    from copy import deepcopy
    from github_repo_auditor.models import RepoAudit, AnalyzerResult

    monkeypatch.setenv("GHRA_IDENTITY_FILE", "fixture")
    args = SimpleNamespace(
        preflight_mode="off",
        token=None,
        no_cache=True,
        username="user",
        output_dir=tmp_path,
        skip_archived=False,
        skip_forks=False,
        repos=[],
        incremental=False,
        resume=True,
        notion=True,
        campaign=None,
        scoring_profile=None,
        portfolio_profile="default",
        collection=None,
    )
    other = deepcopy(sample_metadata)
    other.name = "another"
    other.full_name = "user/another"
    inventory = [sample_metadata, other]
    fresh = [
        RepoAudit(
            metadata=item,
            analyzer_results=[AnalyzerResult("quality", 0.7, 1, [])],
            overall_score=0.7,
            completeness_tier="functional",
        )
        for item in inventory
    ]
    stale = fresh[0].to_dict()
    stale["overall_score"] = 0.1
    if change == "push":
        stale["metadata"]["pushed_at"] = "2020-01-01T00:00:00Z"
    load = Mock(
        return_value=(
            [stale],
            {"scoring_profile": "old" if change == "profile" else "default"},
        )
    )
    monkeypatch.setattr("github_repo_auditor.progress.load_progress", load)
    monkeypatch.setattr(run_audit, "GitHubClient", Mock())
    monkeypatch.setattr(run_audit, "_fetch_repo_metadata", lambda *_: (inventory, []))
    analyze = Mock(return_value=fresh)
    monkeypatch.setattr(run_audit, "_analyze_repos", analyze)
    monkeypatch.setattr(run_audit, "_apply_requested_reconciliation", Mock())
    monkeypatch.setattr(run_audit, "_print_output_summary", Mock())
    monkeypatch.setattr(run_audit, "_finish_notion_sync", Mock())
    output = Mock(return_value={})
    monkeypatch.setattr(run_audit, "_write_report_outputs", output)
    run_audit._run_main_audit_cycle(args, None)
    load.assert_not_called()
    assert analyze.call_args.args[0] == inventory
    report = output.call_args.args[0]
    assert report.portfolio_baseline_size == 2 and report.audits == fresh
    assert analyze.call_args.kwargs[
        "portfolio_lang_freq"
    ] == run_audit._portfolio_lang_freq_for_filtered_baseline(inventory)
    args.resume = False
    args.incremental = True
    args.diff = None
    baseline = deepcopy(report.to_dict())
    # Identical metadata and profile name can conceal old cohort scores or weights.
    baseline["audits"][0]["interest_score"] = 0.777
    baseline["audits"][1]["overall_score"] = 0.888
    monkeypatch.setattr(
        run_audit,
        "_load_latest_report",
        lambda _: (tmp_path / "report.json", baseline),
    )
    monkeypatch.setattr(
        "github_repo_auditor.history.load_fingerprints",
        lambda _: {
            r.name: {"pushed_at": r.pushed_at.isoformat() if r.pushed_at else None}
            for r in inventory
        },
    )
    regenerate = Mock()
    monkeypatch.setattr(run_audit, "_regenerate_outputs_from_latest_report", regenerate)
    run_audit._run_main_audit_cycle(args, None)
    regenerate.assert_not_called()
    assert output.call_args.args[0].audits == fresh
    assert analyze.call_count == 2
    assert analyze.call_args.args[0] == inventory
    assert output.call_args.kwargs["expected_repositories"] == {
        r.full_name for r in inventory
    }


@pytest.mark.parametrize(
    "field",
    [
        "pushed_at",
        "full_name",
        "archived",
        "fork",
        "stars",
        "generated_at",
        "findings",
        "max_score",
        "grade",
        "overall_score",
        "interest_score",
        "analyzer_results",
        "language",
    ],
)
@pytest.mark.parametrize("also_changed", [False, True])
def test_fingerprint_cannot_mask_stale_audit(
    monkeypatch, tmp_path, sample_metadata, field, also_changed
):
    from copy import deepcopy

    monkeypatch.setenv("GHRA_IDENTITY_FILE", "fixture")
    other = deepcopy(sample_metadata)
    other.name = "another"
    other.full_name = "user/another"
    inventory = [sample_metadata, other]
    pushed = (
        sample_metadata.pushed_at.isoformat() if sample_metadata.pushed_at else None
    )
    if field == "language":
        sample_metadata.language = "Rust"
        other.language = "Python"
        for name in ("third", "fourth"):
            extra = deepcopy(other)
            extra.name = name
            extra.full_name = f"user/{name}"
            inventory.append(extra)
    meta = [r.to_dict() for r in inventory]
    if field in ("archived", "fork"):
        setattr(sample_metadata, field, not getattr(sample_metadata, field))
    elif field == "stars":
        sample_metadata.stars += 1
    elif field == "language":
        other.language = "Rust"
    elif field in ("pushed_at", "full_name"):
        meta[0][field] = (
            "other/widget" if field == "full_name" else "1999-01-01T00:00:00Z"
        )
    baseline = {
        "generated_at": "2026-01-01T12:00:00Z",
        "audits": [
            dict(
                metadata=m,
                grade="B",
                completeness_tier="functional",
                overall_score=0.7,
                interest_score=0.4,
                badges=[],
                flags=[],
                analyzer_results=[
                    {
                        "dimension": "quality",
                        "score": 0.7,
                        "max_score": 1,
                        "findings": [],
                    }
                ],
            )
            for m in meta
        ],
    }
    if field in ("grade", "overall_score", "interest_score", "analyzer_results"):
        del baseline["audits"][0][field]
    if field in ("findings", "max_score"):
        del baseline["audits"][0]["analyzer_results"][0][field]
    if field == "generated_at":
        del baseline["generated_at"]
    monkeypatch.setattr(
        run_audit, "_load_latest_report", lambda _: (tmp_path / "report.json", baseline)
    )
    monkeypatch.setattr(
        "github_repo_auditor.history.load_fingerprints",
        lambda _: {
            **{repo.name: {"pushed_at": pushed} for repo in inventory},
            other.name: {"pushed_at": "outdated" if also_changed else pushed},
        },
    )
    analyze = Mock()
    monkeypatch.setattr(run_audit, "_run_targeted_audit", analyze)
    monkeypatch.setattr(
        run_audit,
        "_regenerate_outputs_from_latest_report",
        Mock(side_effect=AssertionError),
    )
    args = SimpleNamespace(notion=True, skip_forks=False, skip_archived=False)

    def refresh():
        run_audit._run_incremental_audit(
            args,
            Mock(),
            tmp_path,
            all_repos=inventory,
            errors=[],
            custom_weights=None,
            scoring_profile_name="default",
        )

    refresh()
    assert analyze.call_args.args[0].repos == [r.name for r in inventory]
    assert analyze.call_args.kwargs["incremental_refresh"] is True
