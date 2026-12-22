"""Render a checkpoint workbook from the exact final report bytes, in memory."""

from __future__ import annotations

from copy import copy

from github_repo_auditor.checkpoint_codec import MAX_CHECKPOINT_BYTES
from github_repo_auditor.checkpoint_outputs import (
    CHECKPOINT_SCOPE_NOTICE,
    validate_finalized_checkpoint_report,
)
from github_repo_auditor.excel_export import (
    _build_excel_workbook,
)
from github_repo_auditor.excel_formula_safety import track_workbook_formulas
from github_repo_auditor.excel_memory_writer import render_private_workbook


def render_checkpoint_workbook(report_json: bytes) -> bytes:
    """Build the standard workbook solely from finalized JSON, without file I/O.

    History, local initiatives, risk truth and custom templates are deliberately
    unavailable here. The ordinary export path retains its existing behavior.
    """
    report = validate_finalized_checkpoint_report(report_json)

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
