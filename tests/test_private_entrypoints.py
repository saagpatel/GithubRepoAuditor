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
