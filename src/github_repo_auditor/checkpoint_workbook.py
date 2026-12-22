"""Render a checkpoint workbook from the exact final report bytes, in memory."""

from __future__ import annotations

import json
import math
from copy import copy
from typing import Any

from github_repo_auditor.cache import contains_sensitive_data
from github_repo_auditor.checkpoint_codec import MAX_CHECKPOINT_BYTES
from github_repo_auditor.checkpoint_outputs import (
    CHECKPOINT_SCOPE_NOTICE,
    require_checkpoint_report_scope,
)
from github_repo_auditor.excel_export import (
    _build_excel_workbook,
)
from github_repo_auditor.excel_formula_safety import track_workbook_formulas
from github_repo_auditor.excel_memory_writer import render_private_workbook
from github_repo_auditor.reporter import _sanitize_for_json


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate key in checkpoint report JSON.")
        result[key] = value
    return result


def _reject_constant(_value: str) -> None:
    raise ValueError("Non-finite number in checkpoint report JSON.")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite number in checkpoint report JSON.")
    return number


def render_checkpoint_workbook(report_json: bytes) -> bytes:
    """Build the standard workbook solely from finalized JSON, without file I/O.

    History, local initiatives, risk truth and custom templates are deliberately
    unavailable here. The ordinary export path retains its existing behavior.
    """
    if (
        type(report_json) is not bytes
        or not 0 < len(report_json) <= MAX_CHECKPOINT_BYTES
    ):
        raise ValueError(
            "Checkpoint report must be nonempty bytes within the 64 MiB limit."
        )
    try:
        report = json.loads(
            report_json.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ValueError("Invalid checkpoint report JSON.") from exc
    if not isinstance(report, dict) or not isinstance(report.get("audits"), list):
        raise ValueError("Checkpoint report must contain an audits list.")
    if not all(isinstance(audit, dict) for audit in report["audits"]):
        raise ValueError("Checkpoint audits must be objects.")
    if not all(isinstance(audit.get("metadata"), dict) for audit in report["audits"]):
        raise ValueError("Checkpoint audit metadata must be an object.")
    require_checkpoint_report_scope(report)
    # The direct renderer accepts finalized report bytes only. Never silently
    # normalize a different input or pass unverified values to a worksheet.
    if contains_sensitive_data(report) or _sanitize_for_json(report) != report:
        raise ValueError(
            "Checkpoint workbook requires a sanitized, credential-free report."
        )

    def populate(workbook):
        with track_workbook_formulas(workbook):
            _build_excel_workbook(
                workbook,
                report,
                trend_data=[],
                score_history=None,
                risk_lookup={},
                local_initiatives=False,
            )
            dashboard = workbook["Dashboard"]
            summary = dashboard["A3"]
            summary.value = f"{CHECKPOINT_SCOPE_NOTICE}\n{summary.value}"
            alignment = copy(summary.alignment)
            alignment.wrap_text = True
            alignment.vertical = "top"
            summary.alignment = alignment
            dashboard.row_dimensions[3].height = 90

    content = render_private_workbook(populate)
    if len(content) > MAX_CHECKPOINT_BYTES:
        raise ValueError("Checkpoint workbook exceeds the 64 MiB limit.")
    return content
