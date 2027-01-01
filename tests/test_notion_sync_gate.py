"""Exercise the report writer with real event export and no provider access."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from github_repo_auditor import (
    notion_client,
    notion_dashboard,
    notion_export,
    notion_sync,
)
from github_repo_auditor.app import run_audit
from github_repo_auditor.models import (
    AuditReport,
    RepoAudit,
    RepoMetadata,
    AnalyzerResult,
)

OK = {"created": 1, "deduped": 0, "updated_projects": 1, "errors": 0}


@pytest.mark.parametrize(
    "outcome,expected",
    [
        ({"skipped": True, "reason": "private detail"}, "failed"),
        ({**OK, "skipped": True}, "failed"),
        ({**OK, "partial": True}, "failed"),
        ({**OK, "errors": 1}, "failed"),
        ({**OK, "errors": False}, "failed"),
        ({**OK, "created": -1, "deduped": 2}, "failed"),
        ({**OK, "created": 0, "updated_projects": 0}, "failed"),
        ({**OK, "updated_projects": 2}, "failed"),
        (None, "failed"),
        (None, "targeted"),
        (None, "unchanged"),
        (RuntimeError("private detail"), "failed"),
        ({}, "failed"),
        (OK, "success"),
        (OK, "private"),
        ({**OK, "updated_projects": 0}, "private_missing_update"),
        (OK, "private_target"),
        (OK, "private_merged"),
        (OK, "private_incompatible"),
        (
            {"created": 0, "deduped": 0, "errors": 0, "updated_projects": 0},
            "private_unmapped",
        ),
        (OK, "private_unchanged"),
        ({**OK, "created": 0, "deduped": 1, "updated_projects": 0}, "success"),
        ({**OK, "created": 0, "updated_projects": 0}, "empty"),
        (None, "export"),
        (None, "watch"),
        (OK, "missing_credentials"),
        (OK, "config_error"),
        (None, "project_rejected"),
    ],
)
def test_sync_gate_preserves_local_reports(
    outcome: object,
    expected: str,
    tmp_path: Path,
    sample_metadata: RepoMetadata,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "github_repo_auditor.notion_sync._private_lock_root", lambda: tmp_path
    )
    report = AuditReport.from_audits(
        "example",
        [
            RepoAudit(
                metadata=sample_metadata,
                analyzer_results=[
                    AnalyzerResult(
                        dimension="quality", score=0.7, max_score=1, findings=[]
                    )
                ],
                overall_score=0.7,
                completeness_tier="functional",
            )
        ],
        [],
        1,
    )
    args = SimpleNamespace(
        preflight_mode="off",
        scoring_profile=None,
        token=None,
        no_cache=True,
        output_dir=str(tmp_path),
        skip_forks=False,
        skip_archived=False,
        repos=[sample_metadata.name]
        if expected
        in ("targeted", "private_target", "private_unmapped", "private_merged")
        else None,
        diff=None,
        campaign=None,
        incremental=expected
        in ("unchanged", "private_unchanged", "private_incompatible"),
        username="example",
        create_issues=True,
        portfolio_profile="default",
        collection=None,
        excel_mode="standard",
        html=True,
        badges=False,
        notion=True,
        notion_sync=expected != "export",
        portfolio_readme=False,
        readme_suggestions=False,
        pdf=False,
        review_pack=False,
        auto_archive=False,
        narrative=False,
        governance_view="all",
        watch=expected == "watch",
    )
    if expected.startswith("private"):
        args.username = report.username = "user"
    if expected in (
        "targeted",
        "unchanged",
        "private_target",
        "private_unchanged",
        "private_unmapped",
        "private_merged",
        "private_incompatible",
    ):
        report.baseline_context = run_audit.build_baseline_context_from_args(
            args,
            scoring_profile="old" if expected == "private_incompatible" else "default",
            portfolio_baseline_size=2 if expected == "private_merged" else 1,
        )
        report.baseline_signature = report.baseline_context["baseline_signature"]
        prior = tmp_path / "baseline.json"
        prior.write_text(json.dumps(report.to_dict()))
        monkeypatch.setattr(
            run_audit,
            "_load_latest_report",
            Mock(return_value=(prior, report.to_dict())),
        )
        pushed = sample_metadata.pushed_at
        monkeypatch.setattr(
            "github_repo_auditor.history.load_fingerprints",
            Mock(
                return_value={
                    sample_metadata.name: {
                        "pushed_at": pushed.isoformat() if pushed else None
                    }
                }
            ),
        )
    inventory = [sample_metadata]
    if expected in ("private_target", "private_unmapped", "private_merged"):
        from copy import deepcopy

        other = deepcopy(sample_metadata)
        other.name = "another"
        other.full_name = "user/another"
        inventory.append(other)
        if expected == "private_merged":
            previous = report.to_dict()
            retained = deepcopy(report.audits[0])
            retained.metadata = other
            previous["audits"].append(retained.to_dict())
            prior.write_text(json.dumps(previous))
            monkeypatch.setattr(
                run_audit, "_load_latest_report", Mock(return_value=(prior, previous))
            )
        else:
            monkeypatch.setattr(
                run_audit, "_load_latest_report", Mock(return_value=(None, None))
            )
    monkeypatch.setattr(run_audit, "GitHubClient", Mock())
    monkeypatch.setattr(
        run_audit, "_fetch_repo_metadata", Mock(return_value=(inventory, []))
    )
    monkeypatch.setattr(run_audit, "_analyze_repos", Mock(return_value=report.audits))
    monkeypatch.setattr(run_audit, "_apply_requested_reconciliation", Mock())
    for name in ("archive_report", "save_fingerprints"):
        monkeypatch.setattr("github_repo_auditor.history." + name, Mock())
    issues = Mock(return_value={"created": [], "skipped": []})
    monkeypatch.setattr("github_repo_auditor.issue_creator.create_audit_issues", issues)
    for name in ("_apply_ops_writeback", "_apply_governance_view_filter"):
        monkeypatch.setattr(run_audit, name, Mock())
    for name in (
        "_apply_portfolio_catalog",
        "_enrich_report_with_operator_state",
        "_apply_scorecards",
        "_apply_operating_paths",
    ):
        monkeypatch.setattr(run_audit, name, Mock(return_value=report))
    for name in (
        "history.load_trend_data",
        "history.load_repo_score_history",
        "history.find_previous",
        "warehouse.write_warehouse_snapshot",
        "excel_export.export_excel",
    ):
        monkeypatch.setattr("github_repo_auditor." + name, Mock(return_value=None))
    html = Mock(return_value={"html_path": "local.html"})
    monkeypatch.setattr("github_repo_auditor.web_export.export_html_dashboard", html)
    mapping = (
        {}
        if expected == "empty"
        else {sample_metadata.name: {"localProjectId": "project"}}
    )
    monkeypatch.setattr(notion_export, "_load_project_map", Mock(return_value=mapping))
    if expected.startswith("private"):
        monkeypatch.setenv("GHRA_IDENTITY_FILE", "fixture")
        monkeypatch.setattr(
            "github_repo_auditor.private_identity.private_identity",
            Mock(
                return_value={
                    "owner": "user",
                    "projects": {"another": "approved"}
                    if expected == "private_unmapped"
                    else {"TEST-REPO": "approved", "another": "retained"}
                    if expected == "private_merged"
                    else {"TEST-REPO": "approved"},
                    "required_projects": {"another": "approved"}
                    if expected == "private_unmapped"
                    else {"TEST-REPO": "approved", "another": "retained"}
                    if expected == "private_merged"
                    else {"TEST-REPO": "approved"},
                }
            ),
        )
    sync = Mock(return_value=outcome)
    if expected == "project_rejected":
        sync = Mock(wraps=notion_sync.sync_notion_events)
        monkeypatch.setattr(notion_sync, "get_notion_token", lambda: "fixture")
        monkeypatch.setattr(
            notion_sync, "_load_notion_config", lambda _: {"events_database_id": "db"}
        )
        monkeypatch.setattr(notion_sync, "_query_existing_event_keys", lambda *_: set())
        monkeypatch.setattr(notion_sync, "_create_event_page", lambda *_: "page")
        monkeypatch.setattr(notion_sync, "_update_project_fields", lambda *_: False)
        monkeypatch.setattr(notion_sync.time, "sleep", lambda _: None)
        monkeypatch.setattr(
            notion_sync, "_notion_request", Mock(side_effect=AssertionError)
        )
    if isinstance(outcome, Exception):
        sync.side_effect = outcome
    monkeypatch.setattr(notion_sync, "sync_notion_events", sync)
    monkeypatch.setattr(
        notion_client,
        "get_notion_token",
        lambda: "" if expected == "missing_credentials" else "fixture",
    )
    monkeypatch.setattr(
        notion_client, "load_notion_config", lambda _: {"events_database_id": "db"}
    )
    if expected == "private":
        token_loader = Mock(side_effect=["fixture", AssertionError])
        config_loader = Mock(side_effect=[{"events_database_id": "db"}, AssertionError])
        monkeypatch.setattr(notion_client, "get_notion_token", token_loader)
        monkeypatch.setattr(notion_client, "load_notion_config", config_loader)
    if expected == "config_error":
        monkeypatch.setattr(
            notion_client,
            "load_notion_config",
            Mock(side_effect=RuntimeError("private detail")),
        )
    followups = []
    for name in (
        "create_recommendation_run",
        "create_audit_action_requests",
        "patch_weekly_review",
        "create_audit_history_entry",
        "patch_project_completeness_cards",
        "check_recommendation_followup",
        "create_notion_dashboard",
    ):
        fn = Mock()
        monkeypatch.setattr(
            notion_dashboard if name == "create_notion_dashboard" else notion_sync,
            name,
            fn,
        )
        followups.append(fn)

    def run() -> None:
        run_audit._run_main_audit_cycle(args, None)

    if expected == "private_incompatible":
        with pytest.raises(ValueError, match="compatible baseline"):
            run()
        sync.assert_not_called()
        assert not list(tmp_path.glob("notion-audit-events-*.json"))
        return
    if expected in (
        "failed",
        "private_missing_update",
        "missing_credentials",
        "config_error",
        "project_rejected",
        "targeted",
        "unchanged",
    ):
        with pytest.raises(SystemExit) as exit_status:
            run()
        assert exit_status.value.code == 1
        err = capsys.readouterr().err
        if expected == "unchanged":
            assert "No changes. Regenerating" in err
        if expected == "targeted":
            assert "Targeted audit:" in err
        if expected == "project_rejected":
            assert "1 created, 0 deduped, 0 projects updated, 1 errors" in err
        if expected in ("missing_credentials", "config_error"):
            assert "Notion event sync completed" in err
            assert "credentials or configuration unavailable" in err
            assert "Notion sync incomplete" not in err
        else:
            assert "Notion sync incomplete" in err
        assert "private detail" not in err
    elif expected == "watch":
        with pytest.raises(RuntimeError, match="Notion sync incomplete"):
            run()
    else:
        run()
    if expected == "private":
        token_loader.assert_called_once()
        config_loader.assert_called_once()
        assert sync.call_args.kwargs["connection"] == (
            "fixture",
            {"events_database_id": "db"},
        )
    assert sync.call_count == int(expected != "export")
    assert [fn.call_count for fn in followups] == [
        int(expected in ("success", "empty"))
    ] * 7
    if expected in (
        "targeted",
        "unchanged",
        "private_target",
        "private_unchanged",
        "private_unmapped",
        "private_merged",
        "private_incompatible",
    ):
        issues.assert_not_called()
    else:
        issues.assert_called_once()
    html.assert_called_once()
    pattern = (
        ".private-audit/events-*.json"
        if expected.startswith("private")
        else "notion-audit-events-*.json"
    )
    events = next(tmp_path.glob(pattern))
    assert len(json.loads(events.read_text())["events"]) == int(
        expected not in ("empty", "private_unmapped")
    )
    if expected == "private_missing_update":
        return
    if expected.startswith("private") and expected != "private_unmapped":
        assert (
            json.loads(events.read_text())["events"][0]["localProjectId"] == "approved"
        )
        if expected in ("private_target", "private_merged"):
            assert (
                len(json.loads(sync.call_args.kwargs["event_payload"])["events"]) == 1
            )
            return
        if expected == "private":
            token_loader.side_effect = None
            token_loader.return_value = "fixture"
            config_loader.side_effect = None
            config_loader.return_value = {"events_database_id": "db"}
            sync.return_value = {
                **OK,
                "created": 0,
                "updated_projects": 0,
                "deduped": 1,
            }
            run()
            assert sync.call_count == 2
            assert not any(fn.called for fn in followups)
