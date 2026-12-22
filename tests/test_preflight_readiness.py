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
