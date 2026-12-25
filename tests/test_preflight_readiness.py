"""Malformed saved preflight evidence cannot advertise an apply-ready campaign."""

import pytest

from github_repo_auditor.action_sync_readiness import build_action_sync_readiness_bundle
from github_repo_auditor.operator_control_center import build_operator_snapshot
from tests.test_action_sync_readiness import _campaign, _report_data


@pytest.mark.parametrize(
    "summary",
    [
        None,
        ["invalid"],
        {"checks": None},
        {"checks": [None]},
        {"checks": [{"status": "warning", "summary": "Review required"}, None]},
        {"checks": [{"status": None}]},
        {"checks": [{"status": "error"}]},
        {"checks": [{"status": "error", "category": None}]},
        {"checks": [], "blocking_errors": 1},
        {"checks": [], "warnings": 2},
        {"checks": [{"status": "error", "category": "github"}], "blocking_errors": 0},
        {"checks": [], "blocking_errors": True},
        {"checks": [], "status": "error"},
        {"status": None, "checks": []},
        {"status": "ok", "checks": []},
        {"status": "ready"},
        {"status": "ok", "blocking_errors": 0, "checks": []},
        {"status": "ok", "warnings": 0, "checks": []},
        {"blocking_errors": 0, "checks": []},
        {
            "status": "error",
            "blocking_errors": 1,
            "checks": [{"status": "error", "category": "notion-auth"}],
        },
        {
            "status": "blocked",
            "blocking_errors": 1,
            "checks": [{"status": "error", "summary": "Permission denied"}],
        },
        {"checks": [{"status": "ok", "severity": "error"}]},
        {"checks": [{"status": "error", "severity": "info", "category": "notion"}]},
    ],
)
def test_malformed_preflight_blocks_readiness_and_operator_handoff(tmp_path, summary):
    data = _report_data(
        preflight_summary=summary,
        campaign_summary={"campaign_type": "security-review"},
    )
    readiness = build_action_sync_readiness_bundle(data, [])
    security = _campaign(readiness, "security-review")
    assert security["recommended_target"] == "none"
    assert security["readiness_stage"] == "blocked"
    assert not readiness["top_apply_ready_campaigns"]
    assert not readiness["top_preview_ready_campaigns"]
    snapshot = build_operator_snapshot(data, output_dir=tmp_path)
    assert not snapshot["top_apply_ready_campaigns"]
    assert not snapshot["top_ready_to_apply_packets"]


@pytest.mark.parametrize(
    "summary",
    [
        {},
        {"checks": []},
        {"status": "ok", "blocking_errors": 0, "warnings": 0, "checks": []},
        {"status": "ready", "blocking_errors": 0, "warnings": 0},
    ],
)
def test_absent_or_measured_clean_preflight_retains_existing_readiness(summary):
    data = _report_data(
        preflight_summary=summary,
        campaign_summary={"campaign_type": "security-review"},
    )
    security = _campaign(
        build_action_sync_readiness_bundle(data, []), "security-review"
    )
    assert security["recommended_target"] == "all"
    assert security["readiness_stage"] == "apply-ready"


def test_valid_targeted_error_remains_scoped():
    data = _report_data(
        preflight_summary={
            "status": "error",
            "blocking_errors": 1,
            "warnings": 0,
            "checks": [{"status": "error", "category": "notion-auth"}],
        },
        campaign_summary={"campaign_type": "security-review"},
    )
    security = _campaign(
        build_action_sync_readiness_bundle(data, []), "security-review"
    )
    assert security["recommended_target"] == "github"


def test_legacy_check_only_error_remains_scoped(tmp_path):
    data = _report_data(
        preflight_summary={"checks": [{"status": "error", "category": "notion-auth"}]},
        campaign_summary={"campaign_type": "security-review"},
    )
    security = _campaign(
        build_action_sync_readiness_bundle(data, []), "security-review"
    )
    assert security["recommended_target"] == "github"
    snapshot = build_operator_snapshot(data, output_dir=tmp_path)
    assert snapshot["operator_setup_health"]["blocking_errors"] is None
    assert snapshot["operator_setup_health"]["warnings"] is None


def test_producer_writeback_scopes_and_untrusted_text(monkeypatch):
    from types import SimpleNamespace

    from github_repo_auditor import diagnostics

    monkeypatch.setattr(
        diagnostics, "_resolve_github_token", lambda *_: ("token", "test")
    )
    monkeypatch.setattr(
        diagnostics,
        "_inspect_json_file",
        lambda *_: {
            "ok": True,
            "exists": True,
            "data": {"campaign_runs_db_id": "test"},
            "message": "",
        },
    )
    monkeypatch.setenv("NOTION_TOKEN", "test")
    checks = []
    args = SimpleNamespace(writeback_apply=True, writeback_target="all", campaign=None)
    diagnostics._add_writeback_checks(checks, args)
    diagnostics._add_notion_checks(checks, args, full=False)
    by_key = {check.key: check.to_dict() for check in checks if check.status == "error"}
    assert "campaign-selection" in by_key
    assert "notion-writeback-actions" in by_key
    for key, expected in (
        ("campaign-selection", "none"),
        ("notion-writeback-actions", "github"),
    ):
        data = _report_data(
            preflight_summary={"checks": [by_key[key]]},
            campaign_summary={"campaign_type": "security-review"},
        )
        security = _campaign(
            build_action_sync_readiness_bundle(data, []), "security-review"
        )
        assert security["recommended_target"] == expected


@pytest.mark.parametrize(
    "check",
    [
        {
            "key": "output-dir",
            "category": "filesystem",
            "details": "/tmp/github/output",
        },
        {"key": "unknown", "category": "notion-auth"},
        {"key": "github-token", "category": "notion"},
        {"category": "filesystem", "summary": "GitHub output failed"},
    ],
)
def test_unknown_conflicting_or_path_only_scopes_block_both(check):
    data = _report_data(
        preflight_summary={"checks": [{**check, "status": "error"}]},
        campaign_summary={"campaign_type": "security-review"},
    )
    security = _campaign(
        build_action_sync_readiness_bundle(data, []), "security-review"
    )
    assert security["recommended_target"] == "none"
    assert security["readiness_stage"] == "blocked"


def test_shared_filesystem_diagnostic_is_readable_and_blocks_both(tmp_path):
    from github_repo_auditor.report_enrichment import preflight_diagnostics

    summary = {
        "status": "error",
        "blocking_errors": 1,
        "warnings": 0,
        "checks": [
            {
                "key": "output-dir",
                "category": "filesystem",
                "status": "error",
                "severity": "error",
                "summary": "Output location is not writable.",
                "details": "Cannot write under output.",
            }
        ],
    }
    data = _report_data(
        preflight_summary=summary, campaign_summary={"campaign_type": "security-review"}
    )
    security = _campaign(
        build_action_sync_readiness_bundle(data, []), "security-review"
    )
    assert security["recommended_target"] == "none"
    assert security["readiness_stage"] == "blocked"
    snapshot = build_operator_snapshot(data, output_dir=tmp_path)
    setup = [item for item in snapshot["operator_queue"] if item["kind"] == "setup"]
    assert [item["title"] for item in setup] == ["Output location is not writable."]
    diagnostics = preflight_diagnostics(summary)
    assert not any(row.get("_notice") for row in diagnostics[3])


@pytest.mark.parametrize(
    "category,readable,target",
    [
        ("notion-auth", True, "github"),
        ("unknown-category", False, "none"),
        ("filesystem", False, "none"),
    ],
)
def test_category_only_legacy_scope_is_separate_from_display(
    category, readable, target
):
    from github_repo_auditor.preflight_evidence import interpret_preflight

    summary = {"checks": [{"status": "error", "category": category}]}
    evidence = interpret_preflight(summary)
    assert evidence.readable is readable
    assert bool(evidence.unreadable_rows) is not readable
    data = _report_data(
        preflight_summary=summary, campaign_summary={"campaign_type": "security-review"}
    )
    security = _campaign(
        build_action_sync_readiness_bundle(data, []), "security-review"
    )
    assert security["recommended_target"] == target
