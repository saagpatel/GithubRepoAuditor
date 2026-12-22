"""In-memory preparation for a fresh checkpoint run's report artifacts.

The caller owns publication and must bind all names to its verified output
directory. This module performs no filesystem access.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

from github_repo_auditor.cache import contains_sensitive_data
from github_repo_auditor.models import AuditReport
from github_repo_auditor.reporter import (
    _sanitize_for_json,
    pcc_export_data,
    raw_metadata_data,
    render_markdown_report,
)

_SAFE_USERNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")

CHECKPOINT_SCOPE_NOTICE = (
    "Checkpoint report. Excludes the local portfolio catalog, initiatives, "
    "scorecards, operator files, prior history and risk overlays."
)


def _checkpoint_scope() -> dict[str, Any]:
    return {
        "mode": "checkpoint_report_only",
        "excluded_supplemental_inputs": [
            "local_portfolio_catalog",
            "local_initiatives",
            "local_scorecards",
            "operator_files",
            "prior_history",
            "risk_overlays",
        ],
    }


# These fields are populated by the ordinary local catalog, scorecard,
# operator/history and comparison enrichers. Fields computed directly by
# AuditReport.from_audits (including security previews, collections, action
# backlog and baseline/watch state) remain available to checkpoint reports.
_SUPPLEMENTAL_REPORT_FIELDS = frozenset(
    {
        "portfolio_catalog",
        "portfolio_catalog_summary",
        "intent_alignment_summary",
        "operating_paths_summary",
        "scorecard",
        "scorecards_summary",
        "scorecard_programs",
        "operator_summary",
        "operator_queue",
        "portfolio_outcomes_summary",
        "operator_effectiveness_summary",
        "high_pressure_queue_history",
        "campaign_readiness_summary",
        "action_sync_summary",
        "next_action_sync_step",
        "action_sync_packets",
        "apply_readiness_summary",
        "next_apply_candidate",
        "action_sync_outcomes",
        "campaign_outcomes_summary",
        "next_monitoring_step",
        "action_sync_tuning",
        "campaign_tuning_summary",
        "next_tuned_campaign",
        "historical_portfolio_intelligence",
        "intervention_ledger_summary",
        "next_historical_focus",
        "action_sync_automation",
        "automation_guidance_summary",
        "next_safe_automation_step",
        "approval_ledger",
        "approval_workflow_summary",
        "next_approval_review",
        "review_summary",
        "review_alerts",
        "material_changes",
        "review_targets",
        "review_history",
        "campaign_summary",
        "writeback_preview",
        "writeback_results",
        "action_runs",
        "external_refs",
        "managed_state_drift",
        "rollback_preview",
        "governance_preview",
        "governance_approval",
        "governance_results",
        "governance_history",
        "governance_drift",
        "governance_summary",
        "preflight_summary",
        "reconciliation",
        "ossf_scorecard",
        "campaign_history",
        "run_change_summary",
        "run_change_counts",
        "local_portfolio_catalog",
        "local_initiatives",
        "initiatives",
        "initiative_tracker",
        "local_scorecards",
        "scorecards",
        "operator_files",
        "operator_state",
        "prior_history",
        "history",
    }
)
_SUPPLEMENTAL_AUDIT_FIELDS = _SUPPLEMENTAL_REPORT_FIELDS
_OVERLAY_FIELDS = frozenset(
    {
        "risk",
        "risk_lookup",
        "risk_overlay",
        "risk_overlays",
        "risk_tier",
        "risk_summary",
        "risk_posture",
        "risk_truth",
        "risk_score",
        "portfolio_truth",
        "reckoning_overlay",
    }
)


def require_checkpoint_report_scope(data: dict) -> None:
    """Reject reports carrying excluded supplemental data before labeling them.

    Missing fields are permitted for a clean minimal workbook input. Derived
    security posture and security governance previews from the current audit remain valid.
    """

    def require_empty_fields(mapping: dict, fields: frozenset[str]) -> None:
        for key, value in mapping.items():
            if key in fields or key in _OVERLAY_FIELDS:
                if value is not None and not (
                    type(value) in (dict, list, str) and not value
                ):
                    raise ValueError("Checkpoint report contains supplemental inputs")

    if type(data) is not dict or type(data.get("audits")) is not list:
        raise ValueError("Invalid checkpoint report")
    if "checkpoint_scope" in data and data["checkpoint_scope"] != _checkpoint_scope():
        raise ValueError("Checkpoint report has an incompatible supplemental scope")
    require_empty_fields(data, _SUPPLEMENTAL_REPORT_FIELDS)
    watch = data.get("watch_state")
    if isinstance(watch, dict):
        require_empty_fields(watch, frozenset({"latest_trusted_baseline"}))
    for audit in data["audits"]:
        if type(audit) is not dict:
            raise ValueError("Invalid checkpoint audit")
        require_empty_fields(audit, _SUPPLEMENTAL_AUDIT_FIELDS)
        metadata = audit.get("metadata")
        if isinstance(metadata, dict):
            require_empty_fields(metadata, _SUPPLEMENTAL_AUDIT_FIELDS)


def _validate_json(value: Any) -> None:
    """Reject non-JSON values, non-string keys and invalid Unicode."""
    if isinstance(value, str):
        value.encode("utf-8", errors="strict")
    elif isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("Checkpoint output requires string JSON keys")
            _validate_json(key)
            _validate_json(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _validate_json(item)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Checkpoint output contains a non-finite number")
    elif value is not None and not isinstance(value, (bool, int, float)):
        raise ValueError("Checkpoint output contains a non-JSON value")


def _json_bytes(value: Any) -> bytes:
    _validate_json(value)
    # The standard encoder rejects NaN and infinity with allow_nan=False.
    return json.dumps(value, indent=2, allow_nan=False).encode("utf-8")


def _fingerprints(audits: list[dict]) -> dict[str, dict]:
    fingerprints: dict[str, dict] = {}
    for audit in audits:
        metadata = audit.get("metadata", {})
        name = metadata.get("name", "")
        if name:
            fingerprints[name] = {
                "pushed_at": metadata.get("pushed_at"),
                "overall_score": audit.get("overall_score", 0),
                "completeness_tier": audit.get("completeness_tier", ""),
            }
    return fingerprints


def prepare_checkpoint_outputs(
    report: AuditReport,
    *,
    diff_data: dict | None = None,
    risk_lookup: dict | None = None,
) -> dict[str, bytes]:
    """Prepare relative output names for an empty, dedicated history directory.

    Supplemental local inputs and comparisons are excluded. The archive uses
    the exact report bytes.
    Credential-shaped data is rejected without including it in an error.
    """
    if not _SAFE_USERNAME.fullmatch(report.username):
        raise ValueError("Unsafe checkpoint output username")
    if diff_data is not None or risk_lookup is not None:
        raise ValueError("Checkpoint outputs do not accept supplemental inputs")
    report_data = report.to_dict()
    require_checkpoint_report_scope(report_data)
    raw_data = raw_metadata_data(report)
    require_checkpoint_report_scope(raw_data)
    report_data["checkpoint_scope"] = _checkpoint_scope()
    raw_data["checkpoint_scope"] = _checkpoint_scope()
    pcc_data = pcc_export_data(report)
    for value in (report_data, raw_data, pcc_data, diff_data, risk_lookup):
        _validate_json(value)
        if contains_sensitive_data(value):
            raise ValueError("Checkpoint output contains credential-shaped data")

    # Validate original data above before the report control-character filter.
    report_bytes = _json_bytes(_sanitize_for_json(report_data))
    markdown = render_markdown_report(
        report, diff_data=diff_data, risk_lookup=risk_lookup
    )
    heading, separator, body = markdown.partition("\n")
    markdown = f"{heading}{separator}\n> {CHECKPOINT_SCOPE_NOTICE}\n{body}"
    if contains_sensitive_data(markdown):
        raise ValueError("Checkpoint output contains credential-shaped data")
    markdown_bytes = markdown.encode("utf-8", errors="strict")
    date = report.generated_at.strftime("%Y-%m-%d")
    report_name = f"audit-report-{report.username}-{date}.json"
    index = [
        {
            "filename": report_name,
            "generated_at": report_data.get("generated_at", ""),
            "repos_audited": report_data.get("repos_audited", 0),
            "average_score": report_data.get("average_score", 0),
            "tier_distribution": report_data.get("tier_distribution", {}),
        }
    ]
    return {
        report_name: report_bytes,
        f"audit-report-{report.username}-{date}.md": markdown_bytes,
        f"pcc-import-{report.username}-{date}.json": _json_bytes(pcc_data),
        "raw_metadata.json": _json_bytes(raw_data),
        ".audit-fingerprints.json": _json_bytes(_fingerprints(report_data["audits"])),
        f"history/{report_name}": report_bytes,
        "history/index.json": _json_bytes(index),
    }
