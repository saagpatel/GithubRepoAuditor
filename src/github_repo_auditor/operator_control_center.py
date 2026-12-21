from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from github_repo_auditor.baseline_context import build_watch_guidance
from github_repo_auditor.governance_activation import build_governance_summary
from github_repo_auditor.github_security_coverage import (
    GITHUB_SECURITY_RECEIPT_FILENAME,
    validate_security_coverage_receipt,
)
from github_repo_auditor.intervention_ledger import load_intervention_ledger_bundle
from github_repo_auditor.linux_publication_mount import require_linux_mount
from github_repo_auditor.replacement_metadata import require_private_access
from github_repo_auditor.operator_acknowledgments import (
    is_change_acknowledged,
    load_acknowledgments,
)
from github_repo_auditor.operator_effectiveness import (
    build_operator_effectiveness_bundle,
)
from github_repo_auditor.portfolio_truth_reconcile import _build_security_fields
from github_repo_auditor.portfolio_truth_types import truth_latest_path
from github_repo_auditor.portfolio_truth_validate import (
    canonicalize_truth_snapshot_payload,
)
from github_repo_auditor.recurring_review import build_review_bundle
from github_repo_auditor.security_admission import derive_security_admission
from github_repo_auditor.warehouse import (
    load_operator_calibration_history,
    load_operator_state_history,
    load_recent_campaign_history,
    load_recent_operator_changes,
    load_recent_operator_evidence,
    load_review_history,
)

logger = logging.getLogger(__name__)

LANE_ORDER = {"blocked": 0, "urgent": 1, "ready": 2, "deferred": 3}
LANE_LABELS = {
    "blocked": "Blocked",
    "urgent": "Needs Attention Now",
    "ready": "Ready for Manual Action",
    "deferred": "Safe to Defer",
}
QUIET_HANDOFF = (
    "No new blocking or urgent drift is surfaced in the latest operator snapshot."
)
ATTENTION_LANES = {"blocked", "urgent"}
HISTORY_WINDOW_RUNS = 10
CALIBRATION_WINDOW_RUNS = 20
VALIDATION_WINDOW_RUNS = 2
TRUST_RECOVERY_WINDOW_RUNS = 3
EXCEPTION_RETIREMENT_WINDOW_RUNS = 4
FOLLOW_THROUGH_RETIREMENT_WINDOW_RUNS = 3
CLASS_NORMALIZATION_WINDOW_RUNS = 4
CLASS_MEMORY_FRESHNESS_WINDOW_RUNS = 4
CLASS_REWEIGHTING_WINDOW_RUNS = 4
CLASS_TRANSITION_WINDOW_RUNS = 4
CLASS_PENDING_RESOLUTION_WINDOW_RUNS = 4
CLASS_TRANSITION_CLOSURE_WINDOW_RUNS = 4
CLASS_PENDING_DEBT_WINDOW_RUNS = HISTORY_WINDOW_RUNS
PENDING_DEBT_FRESHNESS_WINDOW_RUNS = 4
CLASS_CLOSURE_FORECAST_REWEIGHTING_WINDOW_RUNS = 4
CLASS_CLOSURE_FORECAST_TRANSITION_WINDOW_RUNS = 4
CLASS_CLOSURE_FORECAST_FRESHNESS_WINDOW_RUNS = 4
CLASS_CLOSURE_FORECAST_REFRESH_WINDOW_RUNS = 4
CLASS_REACQUISITION_PERSISTENCE_WINDOW_RUNS = 4
CLASS_REACQUISITION_FRESHNESS_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_PERSISTENCE_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_FRESHNESS_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_REFRESH_REBUILD_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_REBUILD_PERSISTENCE_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_REBUILD_FRESHNESS_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_REBUILD_REFRESH_REENTRY_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_REBUILD_REENTRY_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_REBUILD_REENTRY_FRESHNESS_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_REBUILD_REENTRY_REFRESH_RESTORE_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_REBUILD_REENTRY_RESTORE_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_REBUILD_REENTRY_RESTORE_FRESHNESS_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_REBUILD_REENTRY_RESTORE_REFRESH_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_REBUILD_REENTRY_RESTORE_RERESTORE_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_REBUILD_REENTRY_RESTORE_RERESTORE_FRESHNESS_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_REBUILD_REENTRY_RESTORE_RERESTORE_REFRESH_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_REBUILD_REENTRY_RESTORE_RERERESTORE_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_REBUILD_REENTRY_RESTORE_RERERESTORE_FRESHNESS_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_REBUILD_REENTRY_RESTORE_RERERESTORE_REFRESH_WINDOW_RUNS = 4
CLASS_RESET_REENTRY_REBUILD_REENTRY_RESTORE_RERERERESTORE_WINDOW_RUNS = 4
CLASS_MEMORY_RECENCY_WEIGHTS = (1.0, 1.0, 0.7, 0.7, 0.4, 0.4, 0.4, 0.2, 0.2, 0.2)
GENERIC_RECOMMENDATION_PHRASES = (
    "continue the normal audit/control-center loop",
    "continue the normal operator loop",
    "review the latest state",
    "inspect the latest changes and decide on next action",
    "monitor future audits",
    "open the repo queue details",
)
GENERIC_MONITOR_PHRASES = (
    "keep the operator loop light",
    "keep the operator loop lightweight",
)
GENERIC_BASELINE_PHRASES = (
    "run the next full audit to refresh the baseline",
    "refresh the baseline before relying on incremental results",
)


def normalize_review_state(
    report_data: dict,
    *,
    output_dir: Path,
    diff_data: dict | None = None,
    portfolio_profile: str = "default",
    collection_name: str | None = None,
) -> dict:
    """Return report data with normalized review fields populated when possible."""
    data = dict(report_data)
    if _has_normalized_review_state(data):
        data["review_targets"] = [
            _normalize_review_target(item) for item in data.get("review_targets") or []
        ]
        data["review_history"] = [
            _normalize_review_history_item(item)
            for item in data.get("review_history") or []
        ]
        data["review_summary"] = _normalize_review_summary(
            data.get("review_summary") or {}
        )
        _apply_acknowledgment_filter(data, output_dir)
        return data
    try:
        bundle = build_review_bundle(
            data,
            output_dir=output_dir,
            diff_data=diff_data,
            materiality="standard",
            portfolio_profile=portfolio_profile,
            collection_name=collection_name,
            watch_state=data.get("watch_state") or {},
            emit_when_quiet=False,
        )
    except Exception:
        bundle = {
            "review_summary": {
                "status": "unavailable",
                "safe_to_defer": False,
                "material_change_count": 0,
                "reason": "Review state could not be reconstructed from the latest report.",
            },
            "review_alerts": [],
            "material_changes": [],
            "review_targets": [],
            "review_history": [],
            "watch_state": data.get("watch_state") or {},
        }
    bundle["review_targets"] = [
        _normalize_review_target(item) for item in bundle.get("review_targets") or []
    ]
    bundle["review_history"] = [
        _normalize_review_history_item(item)
        for item in bundle.get("review_history") or []
    ]
    bundle["review_summary"] = _normalize_review_summary(
        bundle.get("review_summary") or {}
    )
    data.update(bundle)
    _apply_acknowledgment_filter(data, output_dir)
    return data


def _apply_acknowledgment_filter(data: dict, output_dir: Path) -> None:
    acknowledgments = load_acknowledgments(output_dir, data.get("username", ""))
    if not acknowledgments:
        return
    raw_changes = data.get("material_changes") or []
    filtered_changes = [
        change
        for change in raw_changes
        if not is_change_acknowledged(change, acknowledgments)
    ]
    if len(filtered_changes) == len(raw_changes):
        return
    raw_repos = {
        change.get("repo_name") for change in raw_changes if change.get("repo_name")
    }
    remaining_repos = {
        change.get("repo_name")
        for change in filtered_changes
        if change.get("repo_name")
    }
    fully_acknowledged_repos = raw_repos - remaining_repos
    data["material_changes"] = filtered_changes
    data["review_targets"] = [
        target
        for target in data.get("review_targets") or []
        if target.get("repo") not in fully_acknowledged_repos
    ]
    if not filtered_changes and "review_summary" in data:
        summary = dict(data["review_summary"])
        summary["safe_to_defer"] = True
        summary["material_change_count"] = 0
        summary["top_change_types"] = []
        data["review_summary"] = summary
    elif "review_summary" in data:
        summary = dict(data["review_summary"])
        summary["material_change_count"] = len(filtered_changes)
        summary["top_change_types"] = sorted(
            {
                change.get("change_type", "")
                for change in filtered_changes
                if change.get("change_type")
            }
        )
        data["review_summary"] = summary


def build_operator_snapshot(
    report_data: dict,
    *,
    output_dir: Path,
    triage_view: str = "all",
    semantic_index: object | None = None,
    security_max_age_hours: int = 24,
    evaluation_time: datetime | None = None,
) -> dict:
    queue: list[dict] = []
    # Presentation and history expect a string. An empty timestamp grants
    # no clearance and leaves the original report untouched.
    if not isinstance(report_data.get("generated_at"), str):
        report_data = {**report_data, "generated_at": ""}
    age_reference = _parse_report_datetime(
        report_data.get("generated_at")
    ) or datetime.now(timezone.utc)
    preflight = report_data.get("preflight_summary") or {}
    review_summary = report_data.get("review_summary") or {}
    review_targets = report_data.get("review_targets") or []
    managed_state_drift = report_data.get("managed_state_drift") or []
    governance_drift = report_data.get("governance_drift") or []
    governance_preview = report_data.get("governance_preview") or {}
    governance_summary = report_data.get(
        "governance_summary"
    ) or build_governance_summary(report_data)
    campaign_summary = report_data.get("campaign_summary") or {}
    writeback_preview = report_data.get("writeback_preview") or {}
    rollback_preview = report_data.get("rollback_preview") or {}
    if evaluation_time is None:
        evaluation_time = datetime.now(timezone.utc)
    # A missing or ambiguous source clock cannot establish that clearance is newer.
    report_time = _security_report_datetime(report_data.get("generated_at"))
    cleared_security_repos = (
        _latest_truth_cleared_security_repos(
            output_dir,
            evaluation_time=evaluation_time,
            security_max_age_hours=security_max_age_hours,
            report_time=report_time,
        )
        if report_time is not None
        else set()
    )
    report_repositories = _report_repository_identities(report_data.get("audits"))
    target_sources: dict[tuple[str, str, str], list[bool]] = {}
    for change in report_data.get("material_changes") or []:
        key = (
            change.get("repo_name"),
            change.get("summary"),
            change.get("recommended_next_step"),
        )
        if all(isinstance(value, str) for value in key):
            target_sources.setdefault(key, []).append(
                _is_security_change(change)
                and _is_cleared_security_posture_item(
                    change, cleared_security_repos, report_repositories
                )
            )

    for check in preflight.get("checks") or []:
        status = check.get("status", check.get("severity", "warning"))
        if status != "error":
            continue
        queue.append(
            _queue_item(
                item_id=f"setup:{check.get('key', check.get('category', 'issue'))}",
                kind="setup",
                lane="blocked",
                priority=100,
                repo="",
                title=check.get("summary", "Setup issue"),
                summary=check.get("details") or check.get("summary", "Setup issue"),
                recommended_action=check.get(
                    "recommended_fix", "Resolve the setup blocker before the next run."
                ),
                source_run_id=review_summary.get("source_run_id", ""),
                age_reference=age_reference,
                links=[],
            )
        )

    for drift in managed_state_drift:
        queue.append(
            _queue_item(
                item_id=f"campaign-drift:{drift.get('action_id', drift.get('repo_full_name', drift.get('repo', 'unknown')))}:{drift.get('target', '')}",
                kind="campaign",
                lane="urgent",
                priority=85,
                repo=_repo_name(drift),
                title=f"{_repo_name(drift) or 'Campaign'} drift needs review",
                summary=drift.get(
                    "drift_state",
                    drift.get("drift_type", "Managed state drift detected."),
                ),
                recommended_action="Inspect the managed issue, topics, or custom properties before closing or applying more campaign work.",
                source_run_id=review_summary.get("source_run_id", ""),
                age_reference=age_reference,
                links=_links_from_payload(drift),
            )
        )

    for drift in governance_drift:
        lane = (
            "blocked"
            if drift.get("drift_type")
            in {"approval-invalidated", "requires-reapproval"}
            else "urgent"
        )
        queue.append(
            _queue_item(
                item_id=f"governance-drift:{drift.get('action_id', drift.get('repo_full_name', drift.get('repo', 'unknown')))}:{drift.get('control_key', drift.get('target', ''))}",
                kind="governance",
                lane=lane,
                priority=90 if lane == "blocked" else 80,
                repo=_repo_name(drift),
                title=f"{_repo_name(drift) or 'Governance'} drift needs review",
                summary=drift.get("drift_type", "Governance drift detected."),
                recommended_action="Review the governed control state and re-approve before any apply step if the fingerprint changed.",
                source_run_id=review_summary.get("source_run_id", ""),
                age_reference=age_reference,
                links=_links_from_payload(drift),
            )
        )

    if governance_summary.get("needs_reapproval") and not governance_drift:
        queue.append(
            _queue_item(
                item_id="governance:needs-reapproval",
                kind="governance",
                lane="blocked",
                priority=92,
                repo="",
                title="Governed controls need re-approval",
                summary=governance_summary.get(
                    "headline",
                    "Governed controls need re-approval before any apply step.",
                ),
                recommended_action="Review the governed controls and re-approve them before the next manual apply step.",
                source_run_id=review_summary.get("source_run_id", ""),
                age_reference=age_reference,
                links=[],
            )
        )

    for change in report_data.get("material_changes") or []:
        if change.get("severity", 0.0) < 0.8:
            continue
        if _is_cleared_security_posture_item(
            change, cleared_security_repos, report_repositories
        ) and _is_security_change(change):
            continue
        queue.append(
            _queue_item(
                item_id=f"review-change:{change.get('change_key', change.get('title', 'change'))}",
                kind="review",
                lane="urgent",
                priority=int(round(change.get("severity", 0.0) * 100)),
                repo=change.get("repo_name", ""),
                title=change.get("title", "High-severity review change"),
                summary=change.get("summary", ""),
                recommended_action=change.get(
                    "recommended_next_step",
                    "Review the repo before reprioritizing work.",
                ),
                source_run_id=review_summary.get("source_run_id", ""),
                age_reference=age_reference,
                links=[],
            )
        )

    for target in review_targets:
        target_key = (
            target.get("repo"),
            target.get("reason"),
            target.get("recommended_next_step"),
        )
        if (
            all(isinstance(value, str) for value in target_key)
            and target_sources.get(target_key) == [True]
            and _is_cleared_security_posture_item(
                target, cleared_security_repos, report_repositories
            )
        ):
            continue
        recommended = target.get("recommended_next_step", "")
        safe_to_defer = "safe to defer" in recommended.lower()
        lane = "deferred" if safe_to_defer else "ready"
        priority = (
            30 if safe_to_defer else int(round(target.get("severity", 0.0) * 100)) or 60
        )
        queue.append(
            _queue_item(
                item_id=f"review-target:{target.get('repo', 'portfolio')}:{target.get('reason', '')}",
                kind="review",
                lane=lane,
                priority=priority,
                repo=target.get("repo", ""),
                title=f"Review {_repo_or_portfolio(target)}",
                summary=target.get("reason", "Needs analyst review."),
                recommended_action=recommended
                or (
                    "Safe to defer."
                    if safe_to_defer
                    else "Inspect the latest changes and decide on next action."
                ),
                source_run_id=review_summary.get("source_run_id", ""),
                age_reference=age_reference,
                links=[],
            )
        )

    if campaign_summary.get("action_count", 0):
        queue.append(
            _queue_item(
                item_id=f"campaign-ready:{campaign_summary.get('campaign_type', 'campaign')}",
                kind="campaign",
                lane="ready",
                priority=70,
                repo="",
                title=f"{campaign_summary.get('label', campaign_summary.get('campaign_type', 'Campaign'))} is ready for review",
                summary=f"{campaign_summary.get('action_count', 0)} actions across {campaign_summary.get('repo_count', 0)} repos.",
                recommended_action=f"Review the {writeback_preview.get('sync_mode', 'reconcile')} queue before any manual writeback.",
                source_run_id=review_summary.get("source_run_id", ""),
                age_reference=age_reference,
                links=[],
            )
        )

    for action in governance_preview.get("actions", []) or []:
        if not action.get("applyable"):
            continue
        queue.append(
            _queue_item(
                item_id=f"governance-ready:{action.get('action_id', action.get('repo_full_name', 'governance'))}",
                kind="governance",
                lane="ready",
                priority=75,
                repo=_repo_name(action),
                title=action.get("title", "Governed control ready"),
                summary=action.get(
                    "why", "A governed control is ready for operator review."
                ),
                recommended_action="Review prerequisites and approve the governed control if the repo is ready.",
                source_run_id=review_summary.get("source_run_id", ""),
                age_reference=age_reference,
                links=_links_from_payload(action),
            )
        )

    if rollback_preview.get("available") and not rollback_preview.get(
        "fully_reversible_count", 0
    ):
        queue.append(
            _queue_item(
                item_id="rollback-exposure",
                kind="campaign",
                lane="urgent",
                priority=78,
                repo="",
                title="Rollback coverage is only partial",
                summary=f"{rollback_preview.get('item_count', 0)} managed changes exist but not all are fully reversible.",
                recommended_action="Review rollback exposure before the next manual apply or close decision.",
                source_run_id=review_summary.get("source_run_id", ""),
                age_reference=age_reference,
                links=[],
            )
        )

    # Arc F Sprint-1: surface README staleness and GHAS critical alerts from audit data.
    ghas_lookup: dict = report_data.get("ghas_alerts") or {}
    for audit in report_data.get("audits", []):
        meta = audit.get("metadata", {})
        repo_name = meta.get("name", "")
        details_map = {
            r["dimension"]: r.get("details", {})
            for r in audit.get("analyzer_results", [])
        }
        # README stale → Needs Attention Now
        readme_details = details_map.get("readme", {})
        if readme_details.get("readme_stale") is True:
            queue.append(
                _queue_item(
                    item_id=f"arc-f:readme-stale:{repo_name}",
                    kind="review",
                    lane="urgent",
                    priority=55,
                    repo=repo_name,
                    title=f"{repo_name}: README is stale",
                    summary=(
                        f"README last touched {readme_details.get('readme_last_touched_days', '?')} days ago "
                        f"vs code last touched {readme_details.get('code_last_touched_days', '?')} days ago "
                        f"(ratio {readme_details.get('readme_staleness_ratio', '?'):.1f}x)."
                        if isinstance(
                            readme_details.get("readme_staleness_ratio"), (int, float)
                        )
                        else "README has not been updated to reflect recent code activity."
                    ),
                    recommended_action="Update the README to reflect the current state of the project.",
                    source_run_id=review_summary.get("source_run_id", ""),
                    age_reference=age_reference,
                    links=[{"label": "Open Repo", "url": meta.get("html_url", "")}]
                    if meta.get("html_url")
                    else [],
                )
            )
        # GHAS critical counts → Blocked (any critical Dependabot, CodeQL, or open Secret scanning)
        ghas_entry = ghas_lookup.get(repo_name, {})
        if ghas_entry:
            dep_critical = ghas_entry.get("dependabot", {}).get("critical", 0) or 0
            cs_critical = ghas_entry.get("code_scanning", {}).get("critical", 0) or 0
            ss_open = ghas_entry.get("secret_scanning", {}).get("open", 0) or 0
            if (
                (
                    ghas_entry.get("dependabot", {}).get("available")
                    and dep_critical >= 1
                )
                or (
                    ghas_entry.get("code_scanning", {}).get("available")
                    and cs_critical >= 1
                )
                or (
                    ghas_entry.get("secret_scanning", {}).get("available")
                    and ss_open >= 1
                )
            ):
                parts = []
                if dep_critical:
                    parts.append(f"{dep_critical} Dependabot critical")
                if cs_critical:
                    parts.append(f"{cs_critical} CodeQL critical")
                if ss_open:
                    parts.append(f"{ss_open} secret-scanning open")
                queue.append(
                    _queue_item(
                        item_id=f"arc-f:ghas-critical:{repo_name}",
                        kind="review",
                        lane="blocked",
                        priority=88,
                        repo=repo_name,
                        title=f"{repo_name}: critical GHAS alerts",
                        summary=f"Open security alerts: {', '.join(parts)}.",
                        recommended_action="Resolve or dismiss critical GHAS alerts before shipping.",
                        source_run_id=review_summary.get("source_run_id", ""),
                        age_reference=age_reference,
                        links=[{"label": "Open Repo", "url": meta.get("html_url", "")}]
                        if meta.get("html_url")
                        else [],
                    )
                )
        # OSSF Scorecard low score → flag in operator brief (no lane change)
        ossf = audit.get("ossf_scorecard", {})
        if (
            ossf.get("available")
            and isinstance(ossf.get("score"), (int, float))
            and ossf["score"] < 5.0
        ):
            queue.append(
                _queue_item(
                    item_id=f"arc-f:ossf-low:{repo_name}",
                    kind="review",
                    lane="ready",
                    priority=40,
                    repo=repo_name,
                    title=f"{repo_name}: low OSSF Scorecard ({ossf['score']:.1f}/10)",
                    summary=f"OSSF Scorecard score {ossf['score']:.1f}/10 is below the 5.0 threshold.",
                    recommended_action="Review OSSF Scorecard checks and improve the weakest controls.",
                    source_run_id=review_summary.get("source_run_id", ""),
                    age_reference=age_reference,
                    links=[{"label": "Open Repo", "url": meta.get("html_url", "")}]
                    if meta.get("html_url")
                    else [],
                )
            )

    # Arc F S3.4: surface cross-repo duplicate groups when a semantic index is available.
    if semantic_index is not None:
        try:
            from github_repo_auditor.semantic_index import DuplicateGroup

            dup_groups: list[DuplicateGroup] = semantic_index.find_duplicate_groups()  # type: ignore[union-attr]
            for group in dup_groups:
                members_str = ", ".join(group.members)
                lane = "ready"
                queue.append(
                    _queue_item(
                        item_id=f"arc-f:duplicate-group:{group.representative}",
                        kind="review",
                        lane=lane,
                        priority=35,
                        repo=group.representative,
                        title=f"Possible duplicate group: {members_str}",
                        summary=(
                            f"Repos {members_str} are semantically similar "
                            f"(min pairwise cosine {group.min_pairwise_cosine:.3f}). "
                            "Consider picking a canonical repo and archiving or merging the others."
                        ),
                        recommended_action=(
                            f"Review {members_str} — pick one canonical project, "
                            "archive or merge the rest to reduce portfolio fragmentation."
                        ),
                        source_run_id=review_summary.get("source_run_id", ""),
                        age_reference=age_reference,
                        links=[],
                    )
                )
        except Exception as exc:
            logger.warning(
                "arc-f:duplicate-groups: failed to build lane entries: %s", exc
            )

    queue = _dedupe_queue(queue)
    queue.sort(
        key=lambda item: (
            LANE_ORDER.get(item["lane"], 99),
            -item["priority"],
            -item["age_days"],
            item["title"],
        )
    )
    if triage_view != "all":
        queue = [item for item in queue if item["lane"] == triage_view]

    recent_changes = load_recent_operator_changes(
        output_dir, report_data.get("username", ""), limit=12
    )
    evidence_bundle = load_recent_operator_evidence(
        output_dir,
        report_data.get("username", ""),
        snapshot_limit=HISTORY_WINDOW_RUNS,
        event_limit=30,
    )
    history = evidence_bundle.get("history") or load_operator_state_history(
        output_dir,
        report_data.get("username", ""),
        limit=HISTORY_WINDOW_RUNS - 1,
    )
    setup_health = {
        "status": preflight.get("status", "unknown"),
        "blocking_errors": preflight.get("blocking_errors", 0),
        "warnings": preflight.get("warnings", 0),
    }
    counts = {
        lane: sum(1 for item in queue if item["lane"] == lane) for lane in LANE_ORDER
    }
    watch_guidance = build_watch_guidance(report_data.get("watch_state") or {})
    calibration_history = load_operator_calibration_history(
        output_dir,
        report_data.get("username", ""),
        limit=CALIBRATION_WINDOW_RUNS,
    )
    from github_repo_auditor import (
        operator_decision_quality as _operator_decision_quality,
    )
    from github_repo_auditor import operator_follow_through as _operator_follow_through
    from github_repo_auditor import (
        operator_resolution_trend as _operator_resolution_trend,
    )
    from github_repo_auditor import (
        operator_snapshot_packaging as _operator_snapshot_packaging,
    )

    confidence_calibration = _operator_decision_quality.build_confidence_calibration(
        calibration_history
    )
    operator_effectiveness = build_operator_effectiveness_bundle(
        state_history=[
            _operator_resolution_trend._snapshot_from_queue(
                queue, generated_at=report_data.get("generated_at", "")
            )
        ]
        + history[: CALIBRATION_WINDOW_RUNS - 1],
        calibration_history=calibration_history,
        campaign_history=load_recent_campaign_history(
            output_dir,
            report_data.get("username", ""),
            limit=200,
        ),
        review_history=load_review_history(
            output_dir,
            report_data.get("username", ""),
            limit=CALIBRATION_WINDOW_RUNS,
        ),
        evidence_events=evidence_bundle.get("events") or [],
    )
    queue = _operator_resolution_trend._attach_portfolio_catalog_context(
        queue, report_data
    )
    resolution_trend = _operator_resolution_trend._build_resolution_trend(
        queue,
        history,
        evidence_bundle.get("events") or [],
        confidence_calibration=confidence_calibration,
        current_generated_at=report_data.get("generated_at", ""),
    )
    queue = _operator_follow_through._project_queue_follow_through(
        queue,
        recent_runs=[
            _operator_resolution_trend._snapshot_from_queue(
                queue,
                generated_at=report_data.get("generated_at", ""),
            )
        ]
        + [
            _operator_resolution_trend._snapshot_from_history(entry)
            for entry in history[: HISTORY_WINDOW_RUNS - 1]
        ],
        resolution_trend=resolution_trend,
        current_generated_at=report_data.get("generated_at", ""),
    )
    from github_repo_auditor.action_sync_automation import (
        build_action_sync_automation_bundle,
    )
    from github_repo_auditor.action_sync_outcomes import (
        load_action_sync_outcomes_bundle,
    )
    from github_repo_auditor.action_sync_packets import build_action_sync_packets_bundle
    from github_repo_auditor.action_sync_readiness import (
        build_action_sync_readiness_bundle,
    )
    from github_repo_auditor.action_sync_tuning import load_action_sync_tuning_bundle
    from github_repo_auditor.approval_ledger import load_approval_ledger_bundle

    action_sync = build_action_sync_readiness_bundle(report_data, queue)
    action_sync_packets = build_action_sync_packets_bundle(
        report_data,
        action_sync,
        action_sync.get("operator_queue", queue),
    )
    queue = action_sync_packets.get(
        "operator_queue", action_sync.get("operator_queue", queue)
    )
    action_sync_outcomes = load_action_sync_outcomes_bundle(
        output_dir, report_data, queue
    )
    queue = action_sync_outcomes.get("operator_queue", queue)
    action_sync_tuning = load_action_sync_tuning_bundle(
        output_dir,
        report_data,
        action_sync,
        action_sync_packets,
        action_sync_outcomes,
        queue,
    )
    queue = action_sync_tuning.get("operator_queue", queue)
    intervention_ledger = load_intervention_ledger_bundle(
        output_dir, report_data, queue
    )
    queue = intervention_ledger.get("operator_queue", queue) or queue
    action_sync_automation = build_action_sync_automation_bundle(
        report_data,
        action_sync,
        action_sync_packets,
        action_sync_outcomes,
        action_sync_tuning,
        intervention_ledger,
        queue,
    )
    queue = action_sync_automation.get("operator_queue", queue) or queue
    approval_ledger = load_approval_ledger_bundle(output_dir, report_data, queue)
    queue = approval_ledger.get("operator_queue", queue) or queue
    resolution_trend = _operator_resolution_trend._build_resolution_trend(
        queue,
        history,
        evidence_bundle.get("events") or [],
        confidence_calibration=confidence_calibration,
        current_generated_at=report_data.get("generated_at", ""),
    )
    follow_through = _operator_follow_through._build_follow_through_with_queue(
        resolution_trend, queue
    )
    raw_next_action = _operator_snapshot_packaging._next_operator_action(
        resolution_trend.get("primary_target") or (queue[0] if queue else {}),
        watch_guidance,
        follow_through,
        resolution_trend,
    )
    confidence = _operator_resolution_trend._operator_confidence_summary(
        resolution_trend.get("primary_target") or {},
        raw_next_action,
        watch_guidance,
        confidence_calibration,
    )
    decision_quality = _operator_decision_quality.build_decision_quality_v1(
        confidence_calibration=confidence_calibration,
        confidence=confidence,
        resolution_trend=resolution_trend,
        evidence_window_runs=CALIBRATION_WINDOW_RUNS,
        validation_window_runs=VALIDATION_WINDOW_RUNS,
    )
    handoff = _operator_snapshot_packaging._build_operator_handoff(
        queue,
        recent_changes,
        setup_health,
        watch_guidance,
        follow_through,
        resolution_trend,
        confidence_calibration,
        confidence,
        raw_next_action,
    )
    summary = _operator_snapshot_packaging.build_operator_summary(
        triage_view=triage_view,
        review_summary=review_summary,
        report_data=report_data,
        setup_health=setup_health,
        recent_changes=recent_changes,
        watch_guidance=watch_guidance,
        handoff=handoff,
        follow_through=follow_through,
        resolution_trend=resolution_trend,
        confidence_calibration=confidence_calibration,
        confidence=confidence,
        decision_quality=decision_quality,
        operator_effectiveness=operator_effectiveness,
        action_sync=action_sync,
        action_sync_packets=action_sync_packets,
        action_sync_outcomes=action_sync_outcomes,
        action_sync_tuning=action_sync_tuning,
        intervention_ledger=intervention_ledger,
        action_sync_automation=action_sync_automation,
        approval_ledger=approval_ledger,
        queue=queue,
        counts=counts,
    )
    return {
        "operator_summary": summary,
        "operator_queue": queue,
        "operator_setup_health": setup_health,
        "operator_recent_changes": recent_changes,
        "portfolio_outcomes_summary": operator_effectiveness[
            "portfolio_outcomes_summary"
        ],
        "operator_effectiveness_summary": operator_effectiveness[
            "operator_effectiveness_summary"
        ],
        "high_pressure_queue_history": operator_effectiveness[
            "high_pressure_queue_history"
        ],
        "campaign_readiness_summary": action_sync["campaign_readiness_summary"],
        "action_sync_summary": action_sync["action_sync_summary"],
        "next_action_sync_step": action_sync_tuning["next_action_sync_step"],
        "action_sync_packets": action_sync_packets["action_sync_packets"],
        "apply_readiness_summary": action_sync_packets["apply_readiness_summary"],
        "next_apply_candidate": action_sync_tuning["next_apply_candidate"],
        "action_sync_outcomes": action_sync_outcomes["action_sync_outcomes"],
        "campaign_outcomes_summary": action_sync_outcomes["campaign_outcomes_summary"],
        "next_monitoring_step": action_sync_outcomes["next_monitoring_step"],
        "action_sync_tuning": action_sync_tuning["action_sync_tuning"],
        "campaign_tuning_summary": action_sync_tuning["campaign_tuning_summary"],
        "next_tuned_campaign": action_sync_tuning["next_tuned_campaign"],
        "top_ready_to_apply_packets": action_sync_tuning["top_ready_to_apply_packets"],
        "top_needs_approval_packets": action_sync_tuning["top_needs_approval_packets"],
        "top_review_drift_packets": action_sync_tuning["top_review_drift_packets"],
        "top_monitor_now_campaigns": action_sync_outcomes["top_monitor_now_campaigns"],
        "top_holding_clean_campaigns": action_sync_outcomes[
            "top_holding_clean_campaigns"
        ],
        "top_reopened_campaigns": action_sync_outcomes["top_reopened_campaigns"],
        "top_drift_returned_campaigns": action_sync_outcomes[
            "top_drift_returned_campaigns"
        ],
        "top_apply_ready_campaigns": action_sync_tuning["top_apply_ready_campaigns"],
        "top_preview_ready_campaigns": action_sync_tuning[
            "top_preview_ready_campaigns"
        ],
        "top_drift_review_campaigns": action_sync_tuning["top_drift_review_campaigns"],
        "top_blocked_campaigns": action_sync_tuning["top_blocked_campaigns"],
        "top_proven_campaigns": action_sync_tuning["top_proven_campaigns"],
        "top_caution_campaigns": action_sync_tuning["top_caution_campaigns"],
        "top_thin_evidence_campaigns": action_sync_tuning[
            "top_thin_evidence_campaigns"
        ],
        "historical_portfolio_intelligence": intervention_ledger[
            "historical_portfolio_intelligence"
        ],
        "intervention_ledger_summary": intervention_ledger[
            "intervention_ledger_summary"
        ],
        "next_historical_focus": intervention_ledger["next_historical_focus"],
        "top_relapsing_repos": intervention_ledger["top_relapsing_repos"],
        "top_persistent_pressure_repos": intervention_ledger[
            "top_persistent_pressure_repos"
        ],
        "top_improving_repos": intervention_ledger["top_improving_repos"],
        "top_holding_repos": intervention_ledger["top_holding_repos"],
        "action_sync_automation": action_sync_automation["action_sync_automation"],
        "automation_guidance_summary": action_sync_automation[
            "automation_guidance_summary"
        ],
        "next_safe_automation_step": action_sync_automation[
            "next_safe_automation_step"
        ],
        "top_preview_safe_campaigns": action_sync_automation[
            "top_preview_safe_campaigns"
        ],
        "top_apply_manual_campaigns": action_sync_automation[
            "top_apply_manual_campaigns"
        ],
        "top_approval_first_campaigns": action_sync_automation[
            "top_approval_first_campaigns"
        ],
        "top_follow_up_safe_campaigns": action_sync_automation[
            "top_follow_up_safe_campaigns"
        ],
        "top_manual_only_campaigns": action_sync_automation[
            "top_manual_only_campaigns"
        ],
        "approval_ledger": approval_ledger["approval_ledger"],
        "approval_workflow_summary": approval_ledger["approval_workflow_summary"],
        "next_approval_review": approval_ledger["next_approval_review"],
        "top_ready_for_review_approvals": approval_ledger[
            "top_ready_for_review_approvals"
        ],
        "top_needs_reapproval_approvals": approval_ledger[
            "top_needs_reapproval_approvals"
        ],
        "top_overdue_approval_followups": approval_ledger[
            "top_overdue_approval_followups"
        ],
        "top_due_soon_approval_followups": approval_ledger[
            "top_due_soon_approval_followups"
        ],
        "top_approved_manual_approvals": approval_ledger[
            "top_approved_manual_approvals"
        ],
        "top_blocked_approvals": approval_ledger["top_blocked_approvals"],
    }


def render_control_center_markdown(
    snapshot: dict, username: str, generated_at: str
) -> str:
    from github_repo_auditor.operator_control_center_rendering import (
        render_control_center_markdown as _render_control_center_markdown,
    )

    return _render_control_center_markdown(snapshot, username, generated_at)


def control_center_artifact_payload(report_data: dict, snapshot: dict) -> dict:
    from github_repo_auditor.operator_snapshot_packaging import (
        control_center_artifact_payload as _control_center_artifact_payload,
    )

    return _control_center_artifact_payload(report_data, snapshot)


def _has_normalized_review_state(report_data: dict) -> bool:
    return any(
        report_data.get(key)
        for key in (
            "review_summary",
            "review_alerts",
            "material_changes",
            "review_targets",
            "review_history",
        )
    )


def _queue_item(
    *,
    item_id: str,
    kind: str,
    lane: str,
    priority: int,
    repo: str,
    title: str,
    summary: str,
    recommended_action: str,
    source_run_id: str,
    age_reference: datetime | None = None,
    links: list[dict],
) -> dict:
    age_days = _age_days_from_run_id(source_run_id, age_reference=age_reference)
    lane_label = LANE_LABELS.get(lane, lane.replace("-", " ").title())
    return {
        "item_id": item_id,
        "kind": kind,
        "lane": lane,
        "lane_label": lane_label,
        "lane_reason": _lane_reason(lane, kind),
        "priority": priority,
        "repo": repo,
        "title": title,
        "summary": summary,
        "recommended_action": recommended_action,
        "source_run_id": source_run_id,
        "age_days": age_days,
        "links": links,
    }


def _evidence_identity(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _check_evidence_file(fd: int, initial: os.stat_result) -> None:
    require_linux_mount(fd)
    if sys.platform == "darwin":
        require_private_access(fd, directory=False, parent=True)
    if _evidence_identity(os.fstat(fd)) != _evidence_identity(initial):
        raise ValueError("Clearance evidence changed during verification.")


@contextmanager
def _pinned_input(path, flags: int, *, directory: int | None = None):
    fd = os.open(path, flags, dir_fd=directory)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _clearance_inputs(output_dir: Path):
    """Keep both standard files pinned in the same trusted local CLI directory."""
    if sys.platform not in {"linux", "darwin"}:
        raise OSError("Unsupported local evidence filesystem.")
    with _pinned_input(
        output_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    ) as directory:

        def check_directory():
            require_linux_mount(directory)
            info = os.fstat(directory)
            if (
                info.st_uid != os.getuid()
                or info.st_mode & 0o022
                or not os.path.samestat(info, output_dir.lstat())
            ):
                raise ValueError("Untrusted operator output directory.")
            if sys.platform == "darwin":
                require_private_access(directory, directory=True, parent=True)

        @contextmanager
        def evidence(name: str):
            initial = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if (
                not stat.S_ISREG(initial.st_mode)
                or initial.st_nlink != 1
                or initial.st_uid != os.getuid()
                or initial.st_mode & 0o022
                or initial.st_size > 32 * 1024 * 1024
            ):
                raise ValueError("Invalid clearance evidence file.")
            flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
            with _pinned_input(name, flags, directory=directory) as fd:
                _check_evidence_file(fd, initial)
                yield _read_clearance_json(fd, initial.st_size)
                _check_evidence_file(fd, initial)
                if _evidence_identity(
                    os.stat(name, dir_fd=directory, follow_symlinks=False)
                ) != _evidence_identity(initial):
                    raise ValueError("Clearance evidence was replaced.")

        check_directory()
        with (
            evidence(truth_latest_path(output_dir).name) as truth,
            evidence(GITHUB_SECURITY_RECEIPT_FILENAME) as receipt,
        ):
            yield truth, receipt
        check_directory()


def _read_clearance_json(fd: int, size: int) -> tuple[object, str]:
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate clearance evidence field")
            result[key] = value
        return result

    with os.fdopen(fd, "rb", closefd=False) as handle:
        raw = handle.read(size + 1)
    if len(raw) != size:
        raise ValueError("Clearance evidence length changed.")
    return json.loads(raw, object_pairs_hook=unique_object), hashlib.sha256(
        raw
    ).hexdigest()


def _latest_truth_cleared_security_repos(
    output_dir: Path,
    *,
    evaluation_time: datetime | None,
    security_max_age_hours: int = 24,
    report_time: datetime | None = None,
) -> set[str]:
    """Return unambiguous identities backed by current, exact receipt evidence."""
    if (
        evaluation_time is None
        or evaluation_time.tzinfo is None
        or type(security_max_age_hours) is not int
        or security_max_age_hours <= 0
    ):
        return set()
    try:
        with _clearance_inputs(output_dir) as ((truth, _), (receipt, digest)):
            if not isinstance(truth, dict):
                return set()
            canonical = canonicalize_truth_snapshot_payload(
                truth, security_max_age_hours=security_max_age_hours
            )
            # Reject conflicting serialized projections before reconstruction can erase them.
            if json.dumps(truth, sort_keys=True, allow_nan=False) != json.dumps(
                canonical, sort_keys=True
            ):
                return set()
            metadata = truth["inputs"]["github_security"]
            receipt_path = output_dir / GITHUB_SECURITY_RECEIPT_FILENAME
            if (
                not isinstance(metadata, dict)
                or not metadata.get("receipt_id")
                or not metadata.get("content_sha256")
                or not isinstance(metadata.get("path"), str)
                or os.path.abspath(metadata["path"]) != os.path.abspath(receipt_path)
                or Path(metadata["path"]).resolve(strict=True)
                != receipt_path.resolve(strict=True)
            ):
                return set()
            generated_at = _security_report_datetime(truth["generated_at"])
            if generated_at is None or generated_at > evaluation_time:
                return set()
            loaded = validate_security_coverage_receipt(
                receipt,
                max_age_hours=security_max_age_hours,
                expected_cohort_count=None,
                expected_producer_commit=metadata["producer_commit"],
                now=generated_at,
                source_path=str(receipt_path),
                content_sha256=digest,
            )
            if (
                loaded.receipt_id != metadata["receipt_id"]
                or loaded.content_sha256 != metadata["content_sha256"]
                or loaded.produced_at != metadata["produced_at"]
                or loaded.cohort_policy != metadata["cohort_policy"]
                or len(loaded.cohort_repositories)
                != metadata["cohort_repository_count"]
                or loaded.receipt_state != "fresh"
                or metadata["state"] != "fresh"
            ):
                return set()
            window = timedelta(hours=security_max_age_hours)
            # Validate original text before normalization can replace an unknown offset.
            produced = _security_report_datetime(receipt["produced_at"])
            if (
                produced is None
                or not timedelta(0) <= evaluation_time - produced <= window
            ):
                return set()
            if report_time is not None and (
                report_time.tzinfo is None or produced < report_time
            ):
                return set()
            projects = truth["projects"]
            cohort_names = [
                project["identity"]["repo_full_name"]
                for project in projects
                if project["security"]["cohort_member"]
            ]
            if len(cohort_names) != len(set(cohort_names)) or set(cohort_names) != set(
                loaded.cohort_repositories
            ):
                return set()
            cleared: set[str] = set()
            for project in projects:
                identity, security = project["identity"], project["security"]
                entry = loaded.entries_by_full_name.get(identity["repo_full_name"])
                if entry is None or not security["cohort_member"]:
                    continue
                if json.dumps(
                    project["repository_state"].get("remote_default_branch"),
                    sort_keys=True,
                    allow_nan=False,
                ) != json.dumps(entry["repository"], sort_keys=True, allow_nan=False):
                    return set()
                if json.dumps(security, sort_keys=True, allow_nan=False) != json.dumps(
                    _build_security_fields(entry).to_dict(),
                    sort_keys=True,
                    allow_nan=False,
                ):
                    return set()
                raw = receipt["repositories"][identity["repo_full_name"]]
                repository = entry["repository"]
                if (
                    repository.get("state") != "observed"
                    or raw["repository"].get("state") != "observed"
                    or not raw["repository"].keys() <= repository.keys()
                ):
                    continue
                repository_clock = _security_report_datetime(
                    repository.get("observed_at")
                )
                if (
                    repository_clock is None
                    or not timedelta(0) <= evaluation_time - repository_clock <= window
                    or (report_time is not None and repository_clock < report_time)
                ):
                    continue
                if (
                    not security["alerts_available"]
                    or derive_security_admission(security).status != "pass"
                ):
                    continue
                raw_providers = raw["providers"]
                if raw_providers.keys() != entry["providers"].keys():
                    continue
                # Receipt loading normalizes some legacy values. Clearance must
                # also establish the original JSON types before trusting them.
                if any(
                    not provider.keys() <= entry["providers"][name].keys()
                    or provider.get("state") != "observed"
                    or provider.get("pagination_complete") is not True
                    or any(
                        type(count) is not int for count in provider["counts"].values()
                    )
                    or provider["conditional"].keys() != {"requested", "result"}
                    for name, provider in raw_providers.items()
                ):
                    continue
                clocks = [
                    _security_report_datetime(provider["observed_at"])
                    for provider in raw_providers.values()
                ]
                if any(
                    clock is None
                    or not timedelta(0) <= evaluation_time - clock <= window
                    or (report_time is not None and clock < report_time)
                    for clock in clocks
                ):
                    continue
                cleared.add(identity["repo_full_name"])
            return cleared
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        OSError,
        OverflowError,
        RecursionError,
    ):
        # Invalid or unavailable evidence cannot remove an operator item.
        return set()


def _security_report_datetime(value: object) -> datetime | None:
    """Accept only an explicit, unambiguous source timestamp for clearance."""
    if (
        not isinstance(value, str)
        or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
            value,
        )
        or value.endswith("-00:00")
    ):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _report_repository_identities(audits: object) -> dict[str, str]:
    """Resolve audit names only when their owner-qualified metadata is unique."""
    if not isinstance(audits, list):
        return {}
    candidates: dict[str, list[str | None]] = {}
    for audit in audits:
        metadata = audit.get("metadata") if isinstance(audit, dict) else None
        if not isinstance(metadata, dict):
            continue
        name, full = metadata.get("name"), metadata.get("full_name")
        valid = (
            isinstance(name, str)
            and isinstance(full, str)
            and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", full) is not None
            and full.rsplit("/", 1)[-1] == name
        )
        if valid:
            for field in ("html_url", "clone_url"):
                if field not in metadata:
                    continue
                url = metadata[field]
                # Report reconstruction supplies an empty string for an absent URL.
                if isinstance(url, str) and url == "":
                    continue
                # URL parsing can silently remove control characters.
                expected = f"https://github.com/{full}".lower()
                if field == "clone_url":
                    expected += ".git"
                valid = (
                    isinstance(url, str) and url.isascii() and url.lower() == expected
                )
                if not valid:
                    break
        for alias in {v.lower() for v in (name, full) if _repository_identifier(v)}:
            candidates.setdefault(alias, []).append(full if valid else None)
    return {
        alias: values[0]
        for alias, values in candidates.items()
        if len(values) == 1 and values[0] is not None
    }


def _repository_identifier(value: object) -> bool:
    """Accept only ASCII repository names before case-insensitive matching."""
    return (
        isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?", value) is not None
    )


def _is_security_change(item: dict) -> bool:
    details = item.get("details")
    return item.get("change_type") == "security-change" or (
        item.get("change_type") == "lens-delta"
        and isinstance(details, dict)
        and details.get("lens") == "security_posture"
    )


def _is_cleared_security_posture_item(
    item: dict, cleared_security_repos: set[str], report_repositories: dict[str, str]
) -> bool:
    names = [
        item[key] for key in ("repo_name", "repo", "repo_full_name") if key in item
    ]
    details = item.get("details")
    if isinstance(details, dict):
        names.extend(
            details[key] for key in ("name", "repo", "repo_full_name") if key in details
        )
    if not names or any(not _repository_identifier(name) for name in names):
        return False
    resolved = [report_repositories.get(name.lower()) for name in names]
    return (
        resolved[0] is not None
        and all(name == resolved[0] for name in resolved)
        and resolved[0] in cleared_security_repos
    )


def _normalize_review_summary(summary: dict) -> dict:
    normalized = dict(summary)
    decision_state = normalized.get("decision_state")
    if not decision_state:
        decisions = normalized.get("decisions") or []
        decision_values = [
            item.get("decision") for item in decisions if isinstance(item, dict)
        ]
        if "approve-governance" in decision_values:
            decision_state = "ready-for-governance-approval"
        elif "preview-campaign" in decision_values:
            decision_state = "ready-for-campaign-preview"
        elif normalized.get("safe_to_defer"):
            decision_state = "safe-to-defer"
        else:
            decision_state = "needs-review"
    normalized.setdefault("status", "open")
    normalized.setdefault("sync_state", "local-only")
    normalized["decision_state"] = decision_state
    normalized.setdefault("synced_targets", [])
    return normalized


def _normalize_review_target(item: dict) -> dict:
    normalized = dict(item)
    next_step = (
        normalized.get("next_step") or normalized.get("recommended_next_step") or ""
    )
    normalized.setdefault("title", normalized.get("repo", "Portfolio review target"))
    normalized.setdefault(
        "reason", normalized.get("summary", normalized.get("reason", ""))
    )
    normalized["recommended_next_step"] = next_step
    normalized["next_step"] = next_step
    normalized.setdefault(
        "decision_hint",
        "safe-to-defer" if "safe to defer" in next_step.lower() else "needs-review",
    )
    normalized.setdefault("safe_to_defer", "safe to defer" in next_step.lower())
    return normalized


def _normalize_review_history_item(item: dict) -> dict:
    normalized = dict(item)
    normalized.setdefault("status", "open")
    normalized.setdefault("decision_state", "needs-review")
    normalized.setdefault("sync_state", "local-only")
    normalized.setdefault(
        "safe_to_defer", normalized.get("decision_state") == "safe-to-defer"
    )
    return normalized


def _build_confidence_calibration(history: list[dict]) -> dict:
    from github_repo_auditor import (
        operator_decision_quality as _operator_decision_quality,
    )

    return _operator_decision_quality.build_confidence_calibration(history)


def _calibration_outcome(run: dict, future_runs: list[dict]) -> tuple[str, int | None]:
    if len(future_runs) < VALIDATION_WINDOW_RUNS:
        return "insufficient_future_runs", None
    summary = run.get("operator_summary") or {}
    target = summary.get("primary_target") or {}
    target_key = _queue_identity(target)
    original_lane = _target_lane(run, target_key, target)
    future_matches = [
        _run_target_match(candidate, target_key) for candidate in future_runs
    ]
    future_lanes = [match.get("lane") if match else None for match in future_matches]
    clear_index = next(
        (
            index
            for index, lane in enumerate(future_lanes, start=1)
            if lane is None or lane not in ATTENTION_LANES
        ),
        None,
    )
    if clear_index is not None and any(
        lane in ATTENTION_LANES for lane in future_lanes[clear_index:]
    ):
        return "reopened", VALIDATION_WINDOW_RUNS
    if clear_index is not None:
        final_match = future_matches[-1]
        if final_match is None:
            return "validated", clear_index
        return "partially_validated", clear_index
    if _has_pressure_drop(original_lane, future_lanes):
        return "partially_validated", _first_pressure_drop_run(
            original_lane, future_lanes
        )
    return "unresolved", VALIDATION_WINDOW_RUNS


def _target_label(target: dict) -> str:
    repo = target.get("repo", "")
    title = target.get("title", "")
    if repo and title:
        return f"{repo}: {title}"
    return title or repo or "Operator target"


def _queue_identity(item: dict) -> str:
    if item.get("item_id"):
        return item["item_id"]
    repo = item.get("repo", "")
    title = item.get("title", "")
    return f"{repo}:{title}"


def _run_target_match(run: dict, target_key: str) -> dict | None:
    for item in run.get("operator_queue") or []:
        if _queue_identity(item) == target_key:
            return item
    return None


def _target_lane(run: dict, target_key: str, target: dict) -> str:
    match = _run_target_match(run, target_key)
    if match:
        return match.get("lane", "")
    return target.get("lane", "")


def _lane_pressure(lane: str | None) -> int:
    if lane == "blocked":
        return 3
    if lane == "urgent":
        return 2
    if lane == "ready":
        return 1
    if lane == "deferred":
        return 0
    return -1


def _has_pressure_drop(original_lane: str, future_lanes: list[str | None]) -> bool:
    origin_pressure = _lane_pressure(original_lane)
    return any(
        lane is not None and _lane_pressure(lane) < origin_pressure
        for lane in future_lanes
    )


def _first_pressure_drop_run(
    original_lane: str, future_lanes: list[str | None]
) -> int | None:
    origin_pressure = _lane_pressure(original_lane)
    for index, lane in enumerate(future_lanes, start=1):
        if lane is not None and _lane_pressure(lane) < origin_pressure:
            return index
    return None


def _confidence_health_state(confidence_label: str, outcome: str) -> str:
    if confidence_label == "high":
        if outcome == "validated":
            return "healthy"
        if outcome in {"unresolved", "reopened"}:
            return "overstated"
        return "mixed"
    if confidence_label == "medium":
        if outcome in {"validated", "partially_validated"}:
            return "healthy"
        return "mixed"
    if confidence_label == "low":
        if outcome in {"unresolved", "reopened", "insufficient_future_runs"}:
            return "healthy"
        return "mixed"
    return "mixed"


def _confidence_validation_status(
    *,
    judged_count: int,
    high_confidence_hit_rate: float,
    reopened_recommendation_count: int,
    reopened_high_count: int,
) -> str:
    from github_repo_auditor import (
        operator_decision_quality as _operator_decision_quality,
    )

    return _operator_decision_quality.confidence_validation_status(
        judged_count=judged_count,
        high_confidence_hit_rate=high_confidence_hit_rate,
        reopened_recommendation_count=reopened_recommendation_count,
        reopened_high_count=reopened_high_count,
    )


def _confidence_calibration_summary(
    *,
    confidence_validation_status: str,
    high_confidence_hit_rate: float,
    medium_confidence_hit_rate: float,
    low_confidence_caution_rate: float,
    reopened_recommendation_count: int,
    judged_count: int,
) -> str:
    from github_repo_auditor import (
        operator_decision_quality as _operator_decision_quality,
    )

    return _operator_decision_quality.confidence_calibration_summary(
        confidence_validation_status=confidence_validation_status,
        high_confidence_hit_rate=high_confidence_hit_rate,
        medium_confidence_hit_rate=medium_confidence_hit_rate,
        low_confidence_caution_rate=low_confidence_caution_rate,
        reopened_recommendation_count=reopened_recommendation_count,
        judged_count=judged_count,
    )


def _lane_reason(lane: str, kind: str) -> str:
    if lane == "blocked":
        return "This item cannot move forward safely until the blocker is cleared."
    if lane == "urgent":
        return "This item shows live drift, high-severity change, or rollback exposure."
    if lane == "ready":
        if kind == "review":
            return "This item is actionable now and ready for a human decision."
        return "This item is ready for manual preview, approval, or apply review."
    return "This item is explicitly safe to defer for now."


def _repo_name(payload: dict) -> str:
    repo = payload.get("repo") or payload.get("repo_name")
    if repo:
        return repo
    full_name = payload.get("repo_full_name", "")
    return full_name.split("/")[-1] if full_name else ""


def _repo_or_portfolio(payload: dict) -> str:
    return payload.get("repo", "") or "portfolio"


def _links_from_payload(payload: dict) -> list[dict]:
    links: list[dict] = []
    for key in ("url", "html_url"):
        if payload.get(key):
            links.append({"label": key, "url": payload[key]})
    return links


def _parse_report_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return dt.astimezone(timezone.utc)
    except OverflowError:
        return None


def _age_days_from_run_id(
    source_run_id: str, *, age_reference: datetime | None = None
) -> int:
    if not source_run_id or ":" not in source_run_id:
        return 0
    timestamp = source_run_id.split(":", 1)[1]
    try:
        dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    reference = age_reference or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    return max(
        0, (reference.astimezone(timezone.utc) - dt.astimezone(timezone.utc)).days
    )


def _dedupe_queue(queue: list[dict]) -> list[dict]:
    deduped: list[dict] = []
    seen: set[str] = set()
    for item in queue:
        if item["item_id"] in seen:
            continue
        seen.add(item["item_id"])
        deduped.append(item)
    return deduped
