"""Refresh the report state consumed by control-center flows."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from github_repo_auditor.diff import diff_reports
from github_repo_auditor.governance_activation import build_governance_summary
from github_repo_auditor.history import find_previous
from github_repo_auditor.models import AuditReport
from github_repo_auditor.operator_control_center import normalize_review_state
from github_repo_auditor.report_operator_state import enrich_report_with_operator_state
from github_repo_auditor.report_portfolio_catalog import apply_portfolio_catalog
from github_repo_auditor.report_state import (
    load_latest_report,
    parse_iso_datetime,
    report_artifact_datetime,
    report_from_dict,
)


def saved_report_artifact_datetime(report_path: Path, source_clock: object) -> datetime:
    """Choose a display date without changing the source clock used for clearance."""
    try:
        fallback = (
            parse_iso_datetime(source_clock) if isinstance(source_clock, str) else None
        )
    except (TypeError, ValueError, OverflowError):
        fallback = None
    if fallback is None:
        fallback = datetime.now(timezone.utc)
    try:
        return report_artifact_datetime(report_path, fallback)
    except (TypeError, ValueError, OverflowError):
        return fallback


def refresh_latest_report_state(
    output_dir: Path,
    args: Any,
) -> tuple[Path, dict, AuditReport]:
    report_path, report_data = load_latest_report(output_dir)
    if not report_path or not report_data:
        raise FileNotFoundError("No existing audit report found in output directory")
    diff_dict = None
    previous_path = find_previous(report_path.name)
    if previous_path:
        diff_dict = diff_reports(
            previous_path,
            report_path,
            portfolio_profile=args.portfolio_profile,
            collection_name=args.collection,
        ).to_dict()
    report = report_from_dict(report_data)
    report_data = normalize_review_state(
        report.to_dict(),
        output_dir=output_dir,
        diff_data=diff_dict,
        portfolio_profile=args.portfolio_profile,
        collection_name=args.collection,
    )
    report_data["latest_report_path"] = str(report_path)
    report_data["governance_summary"] = build_governance_summary(report_data)
    report = report_from_dict(report_data)
    report = apply_portfolio_catalog(report, args)
    report = enrich_report_with_operator_state(
        report,
        output_dir=output_dir,
        diff_dict=diff_dict,
        triage_view=getattr(args, "triage_view", "all"),
        portfolio_profile=args.portfolio_profile,
        collection=args.collection,
        security_max_age_hours=getattr(
            args, "portfolio_truth_security_max_age_hours", 24
        ),
    )
    return report_path, diff_dict or {}, report
