"""Catalog and scorecard enrichment for control-center snapshots."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from github_repo_auditor.portfolio_catalog import (
    DEFAULT_CATALOG_PATH,
    build_catalog_line,
    catalog_entry_for_repo,
    evaluate_intent_alignment,
    load_portfolio_catalog,
)
from github_repo_auditor.report_enrichment import build_operator_focus
from github_repo_auditor.report_operating_paths import apply_operating_paths
from github_repo_auditor.report_portfolio_catalog import apply_portfolio_catalog
from github_repo_auditor.report_scorecards import apply_scorecards
from github_repo_auditor.report_state import parse_iso_datetime, report_from_dict


def _usable_report_clock(value: object) -> str:
    fallback = "1970-01-01T00:00:00+00:00"
    if not isinstance(value, str):
        return fallback
    try:
        return value if parse_iso_datetime(value) else fallback
    except ValueError:
        return fallback


def enrich_control_center_snapshot_from_report(
    report_data: dict,
    snapshot: dict,
    args: Any,
) -> dict:
    report = report_from_dict(
        {
            **report_data,
            # Reconstruction needs some clock. The original value stays in
            # report_data for the freshness decision, which treats it as unknown.
            "generated_at": _usable_report_clock(report_data.get("generated_at")),
            "operator_summary": snapshot.get("operator_summary", {}),
            "operator_queue": snapshot.get("operator_queue", []),
        }
    )
    catalog_path = getattr(args, "catalog", None) or DEFAULT_CATALOG_PATH
    catalog_data = load_portfolio_catalog(Path(catalog_path))
    queue_by_repo = {
        str(item.get("repo") or item.get("repo_name") or "").strip(): item
        for item in report.operator_queue
        if str(item.get("repo") or item.get("repo_name") or "").strip()
    }
    for audit in report.audits:
        if (audit.portfolio_catalog or {}).get("has_explicit_entry"):
            continue
        base_entry = catalog_entry_for_repo(audit.metadata.to_dict(), catalog_data)
        if not base_entry.get("has_explicit_entry"):
            continue
        operator_focus = build_operator_focus(
            queue_by_repo.get(audit.metadata.name, {})
        )
        intent_alignment, intent_alignment_reason = evaluate_intent_alignment(
            base_entry,
            completeness_tier=audit.completeness_tier,
            archived=audit.metadata.archived,
            operator_focus=operator_focus,
        )
        audit.portfolio_catalog = {
            **base_entry,
            "catalog_line": build_catalog_line(base_entry),
            "intent_alignment": intent_alignment,
            "intent_alignment_reason": intent_alignment_reason,
            "intent_alignment_line": f"{intent_alignment}: {intent_alignment_reason}",
            "operator_focus": operator_focus,
        }
    if any(audit.portfolio_catalog for audit in report.audits):
        audit_lookup = {
            audit.metadata.name: audit.portfolio_catalog for audit in report.audits
        }
        for item in report.operator_queue:
            catalog_entry = audit_lookup.get(
                str(item.get("repo") or item.get("repo_name") or "").strip(), {}
            )
            if catalog_entry:
                item["portfolio_catalog"] = dict(catalog_entry)
                item["catalog_line"] = catalog_entry.get("catalog_line", "")
                item["intent_alignment"] = catalog_entry.get(
                    "intent_alignment", "missing-contract"
                )
                item["intent_alignment_reason"] = catalog_entry.get(
                    "intent_alignment_reason", ""
                )
    else:
        report = apply_portfolio_catalog(report, args)
    report = apply_scorecards(report, args)
    report = apply_operating_paths(report)
    snapshot["operator_summary"] = report.operator_summary
    snapshot["operator_queue"] = report.operator_queue
    return snapshot
