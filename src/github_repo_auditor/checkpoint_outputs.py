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
    raw_data = raw_metadata_data(report)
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
