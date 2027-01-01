"""Control-center application flow."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from github_repo_auditor.cli_output import print_info
from github_repo_auditor.control_center_presentation import (
    _control_center_next_step_hint,
    _print_control_center_summary,
)
from github_repo_auditor.control_center_snapshot import (
    enrich_control_center_snapshot_from_report,
)
from github_repo_auditor.diff import diff_reports
from github_repo_auditor.governance_activation import build_governance_summary
from github_repo_auditor.history import find_previous
from github_repo_auditor.operator_control_center import (
    build_operator_snapshot,
    normalize_review_state,
)
from github_repo_auditor.operator_control_center_artifacts import (
    _sanitized_snapshot_for_rendering,
    write_control_center_artifacts,
)
from github_repo_auditor.report_state import (
    load_latest_report,
    parse_iso_datetime,
    report_artifact_datetime,
)
from github_repo_auditor.timestamps import source_datetime


def run_control_center_mode(args: Any, parser: Any) -> None:
    output_dir = Path(args.output_dir)
    report_path, report_data = load_latest_report(output_dir)
    if not report_path or not report_data:
        parser.error("No existing audit report found in output directory")
    diff_dict = None
    previous_path = find_previous(report_path.name)
    if previous_path:
        diff_dict = diff_reports(
            previous_path,
            report_path,
            portfolio_profile=args.portfolio_profile,
            collection_name=args.collection,
        ).to_dict()
    report_data["latest_report_path"] = str(report_path)
    normalized = normalize_review_state(
        report_data,
        output_dir=output_dir,
        diff_data=diff_dict,
        portfolio_profile=args.portfolio_profile,
        collection_name=args.collection,
    )
    normalized["governance_summary"] = build_governance_summary(normalized)
    # An unusable report clock stays in `normalized` for the freshness verdict. The
    # snapshot's age logic treats it as unknown instead of failing on it.
    snapshot_source = (
        normalized
        if source_datetime(normalized.get("generated_at")) is not None
        else {**normalized, "generated_at": None}
    )
    snapshot = build_operator_snapshot(
        snapshot_source, output_dir=output_dir, triage_view=args.triage_view
    )
    snapshot = enrich_control_center_snapshot_from_report(normalized, snapshot, args)
    try:
        report_clock = parse_iso_datetime(normalized.get("generated_at"))
    except (AttributeError, TypeError, ValueError, OverflowError):
        # An unusable report clock is judged by the freshness check, not here.
        report_clock = None
    artifact_generated_at = report_artifact_datetime(
        report_path, report_clock or datetime.now(timezone.utc)
    )
    json_artifact, md_artifact, weekly_json, weekly_md, payload = (
        write_control_center_artifacts(
            normalized,
            snapshot,
            output_dir,
            username=normalized.get("username", args.username),
            generated_at=artifact_generated_at,
            security_max_age_hours=getattr(
                args, "portfolio_truth_security_max_age_hours", 24
            ),
            report_reference=str(report_path),
            diff_dict=diff_dict,
        )
    )
    weekly_digest = payload.get("weekly_command_center_digest_v1", {})
    source_freshness = weekly_digest.get("source_freshness", {})
    if source_freshness.get("status") and source_freshness.get("status") != "current":
        print_info(
            weekly_digest.get("headline") or "Refresh the audit report before acting."
        )
        print_info(
            source_freshness.get("summary")
            or "Control-center source freshness could not be proven."
        )
        print_info(
            weekly_digest.get("decision") or "Refresh the audit report, then rerun."
        )
        if source_freshness.get("status") == "unknown":
            review_items = [
                item
                for item in snapshot.get("operator_queue") or []
                if isinstance(item, dict) and item.get("kind") == "review"
            ]
            safe_queue = _sanitized_snapshot_for_rendering(
                {"operator_queue": review_items}
            )["operator_queue"]
            if safe_queue:
                print_info(f"Retained review items: {len(safe_queue)}")
    else:
        _print_control_center_summary(snapshot)
    print_info(f"Control center JSON: {json_artifact}")
    print_info(f"Control center Markdown: {md_artifact}")
    print_info(f"Weekly command center JSON: {weekly_json}")
    print_info(f"Weekly command center Markdown: {weekly_md}")
    print_info(_control_center_next_step_hint())
