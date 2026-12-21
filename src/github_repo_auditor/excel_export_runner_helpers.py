from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Any, Callable

from openpyxl import Workbook
from openpyxl.utils import get_column_letter

from github_repo_auditor.excel_export_truth_helpers import load_reckoning_truth
from github_repo_auditor.excel_memory_writer import render_private_workbook
from github_repo_auditor.reckoning_overlay import ReckoningOverlay
from github_repo_auditor.excel_formula_safety import track_workbook_formulas
from github_repo_auditor.report_display import (
    validate_repo_display_identities,
    workbook_display_copy,
)
from github_repo_auditor.report_workbook_sink import DatedWorkbookSink
from github_repo_auditor.strict_json import load_unique_json


def build_excel_workbook(
    wb: Workbook,
    data: dict[str, Any],
    *,
    trend_data: list[dict[str, Any]] | None,
    diff_data: dict[str, Any] | None,
    score_history: dict[str, list[float]] | None,
    portfolio_profile: str,
    collection: str | None,
    excel_mode: str,
    risk_lookup: dict[str, str] | None,
    run_workbook_build_steps,
    build_dashboard,
    build_all_repos,
    build_portfolio_explorer,
    build_portfolio_catalog_sheet,
    build_scorecards_sheet,
    build_repo_detail,
    build_by_lens,
    build_by_collection,
    build_trend_summary,
    build_run_changes,
    build_heatmap,
    build_quick_wins,
    build_badges,
    build_tech_stack,
    build_trends,
    build_tier_breakdown,
    build_activity,
    build_repo_profiles,
    build_security,
    build_security_controls,
    build_supply_chain,
    build_security_debt,
    build_campaigns,
    build_initiative_tracker,
    build_writeback_audit,
    build_governance_controls,
    build_governance_audit,
    build_review_queue,
    build_review_history_sheet,
    build_hotspots,
    build_implementation_hotspots,
    build_operator_outcomes,
    build_approval_ledger,
    build_historical_intelligence,
    build_compare_sheet,
    build_scenario_planner,
    build_executive_summary,
    build_print_pack,
    build_changes,
    build_reconciliation,
    build_dependency_graph,
    build_score_explainer,
    build_action_items,
    build_hidden_data_sheets,
    build_navigation,
    inject_sheet_navigation,
    apply_workbook_named_ranges,
    finalize_workbook_structure,
    core_visible_sheets: set[str],
    template_info_sheet: str,
    preferred_order: list[str],
    build_reckoning_sheet: Callable[..., Any] | None = None,
    reckoning_overlay: ReckoningOverlay | None = None,
    portfolio_truth: dict[str, Any] | None = None,
) -> None:
    run_workbook_build_steps(
        [
            (
                build_dashboard,
                (wb, data, diff_data, score_history),
                {"excel_mode": excel_mode, "risk_lookup": risk_lookup},
            ),
            (build_all_repos, (wb, data, score_history), {"risk_lookup": risk_lookup}),
            (
                build_portfolio_explorer,
                (wb, data),
                {"portfolio_profile": portfolio_profile, "collection": collection},
            ),
            (build_portfolio_catalog_sheet, (wb, data), {}),
            (build_scorecards_sheet, (wb, data), {}),
            (build_repo_detail, (wb, data), {}),
            (
                build_by_lens,
                (wb, data),
                {"portfolio_profile": portfolio_profile, "collection": collection},
            ),
            (build_by_collection, (wb, data), {"portfolio_profile": portfolio_profile}),
            (build_trend_summary, (wb, data, trend_data, score_history), {}),
            (build_run_changes, (wb, data, diff_data), {}),
            (build_heatmap, (wb, data), {}),
            (build_quick_wins, (wb, data), {}),
            (build_badges, (wb, data), {}),
            (build_tech_stack, (wb, data), {}),
            (build_trends, (wb, data, trend_data), {}),
            (build_tier_breakdown, (wb, data), {}),
            (build_activity, (wb, data), {}),
            (build_repo_profiles, (wb, data), {}),
            (build_security, (wb, data), {}),
            (build_security_controls, (wb, data), {}),
            (build_supply_chain, (wb, data), {}),
            (build_security_debt, (wb, data), {}),
            (build_campaigns, (wb, data), {}),
            (build_initiative_tracker, (wb, data), {}),
            (build_writeback_audit, (wb, data), {}),
            (build_governance_controls, (wb, data), {}),
            (build_governance_audit, (wb, data), {}),
            (build_review_queue, (wb, data), {"excel_mode": excel_mode}),
            (build_review_history_sheet, (wb, data), {}),
            (build_hotspots, (wb, data), {}),
            (build_implementation_hotspots, (wb, data), {}),
            (build_operator_outcomes, (wb, data), {}),
            (build_approval_ledger, (wb, data), {}),
            (build_historical_intelligence, (wb, data), {}),
            (build_compare_sheet, (wb, diff_data), {}),
            (
                build_scenario_planner,
                (wb, data),
                {"portfolio_profile": portfolio_profile, "collection": collection},
            ),
            (
                build_executive_summary,
                (wb, data, diff_data),
                {
                    "portfolio_profile": portfolio_profile,
                    "collection": collection,
                    "excel_mode": excel_mode,
                },
            ),
            (
                build_print_pack,
                (wb, data, diff_data),
                {
                    "portfolio_profile": portfolio_profile,
                    "collection": collection,
                    "excel_mode": excel_mode,
                },
            ),
            (build_changes, (wb, data, diff_data), {}),
            (build_reconciliation, (wb, data), {}),
            (build_dependency_graph, (wb, data), {}),
            (build_score_explainer, (wb,), {}),
            (build_action_items, (wb, data), {}),
            (
                build_hidden_data_sheets,
                (wb, data, trend_data, score_history, diff_data),
                {"risk_lookup": risk_lookup},
            ),
            (
                build_navigation,
                (wb, data),
                {
                    "excel_mode": excel_mode,
                    "portfolio_profile": portfolio_profile,
                    "collection": collection,
                },
            ),
        ]
    )
    if reckoning_overlay is not None:
        if build_reckoning_sheet is None:
            raise ValueError("Reckoning requires a sheet builder")
        build_reckoning_sheet(wb, portfolio_truth, reckoning_overlay)
    inject_sheet_navigation(wb)
    apply_workbook_named_ranges(
        wb,
        data,
        portfolio_profile=portfolio_profile,
        collection=collection,
        excel_mode=excel_mode,
    )
    finalize_workbook_structure(
        wb,
        core_visible_sheets=core_visible_sheets,
        template_info_sheet=template_info_sheet,
        preferred_order=preferred_order,
    )


def _reject_output_alias(output: Path, protected: Path) -> None:
    """Reject lexical, symlink and hard-link aliases of protected evidence."""
    if output.resolve() == protected.resolve():
        raise ValueError("Workbook output must be separate from report and template")
    try:
        same = output.samefile(protected)
    except FileNotFoundError:
        same = False
    if same:
        raise ValueError("Workbook output must be separate from report and template")


def export_excel_workbook(
    report_path: Path,
    output_path: Path,
    *,
    trend_data: list[dict[str, Any]] | None,
    diff_data: dict[str, Any] | None,
    score_history: dict[str, list[float]] | None,
    portfolio_profile: str,
    collection: str | None,
    excel_mode: str,
    template_path: Path | None,
    truth_dir: Path | None,
    load_risk_truth,
    default_template_path: Path,
    resolve_template_path,
    load_workbook_allowing_native_sparklines,
    build_excel_workbook,
    build_risk_summary_sheet,
    inject_native_sparklines_bytes,
    build_template_sparkline_specs,
    reckoning_overlay: ReckoningOverlay | None = None,
    report_json: bytes | None = None,
    emit_workbook: Callable[[Path, bytes], Path | None] | None = None,
) -> Path:
    if emit_workbook is not None and report_json is None:
        raise ValueError("emit_workbook requires report_json")
    if report_json is not None and emit_workbook is None:
        raise ValueError("report_json requires an explicit emit_workbook sink")
    if report_json is not None and not isinstance(report_json, bytes):
        raise TypeError("report_json must be bytes")
    if emit_workbook is not None and not callable(emit_workbook):
        raise TypeError("emit_workbook must be callable")
    # Only the exact new-only writer can safely handle a name already
    # occupied by a link to the report or template. Other callbacks must
    # see a separate destination, even when no file is written here.
    if emit_workbook is None:
        emit_workbook = DatedWorkbookSink(output_path.parent)
    if (
        type(emit_workbook) is not DatedWorkbookSink
        or output_path.suffix != ".xlsx"
        or output_path in (report_path, default_template_path, template_path)
    ):
        _reject_output_alias(output_path, report_path)
        _reject_output_alias(output_path, default_template_path)
        if template_path is not None:
            _reject_output_alias(output_path, template_path)
    # Workbook cells have XML constraints that do not apply to the saved
    # evidence. Work exclusively on presentation copies from this point.
    raw_data = load_unique_json(
        report_json if report_json is not None else report_path.read_text()
    )
    risk_lookup, risk_posture = load_risk_truth(truth_dir)
    validate_repo_display_identities(raw_data, score_history, risk_lookup)
    data = workbook_display_copy(raw_data)
    diff_data = workbook_display_copy(diff_data)
    trend_data = workbook_display_copy(trend_data)
    score_history = workbook_display_copy(score_history)

    portfolio_truth = None
    if reckoning_overlay is not None:
        portfolio_truth = workbook_display_copy(
            load_reckoning_truth(truth_dir or report_path.parent)
        )

    risk_lookup = workbook_display_copy(risk_lookup)
    risk_posture = workbook_display_copy(risk_posture)

    if excel_mode not in {"template", "standard"}:
        raise ValueError(f"Unsupported excel mode: {excel_mode}")

    template_source = template_path or default_template_path
    if report_json is not None and excel_mode == "template":
        if template_source.resolve() == report_path.resolve():
            raise ValueError("Template must be separate from report and output paths")
        if template_source != default_template_path:
            raise ValueError("Private reports require the bundled workbook template")

    reckoning_kwargs = {}
    if reckoning_overlay is not None:
        reckoning_kwargs = {
            "reckoning_overlay": reckoning_overlay,
            "portfolio_truth": portfolio_truth,
        }

    def populate(wb: Workbook) -> None:
        with track_workbook_formulas(wb):
            build_excel_workbook(
                wb,
                data,
                trend_data=trend_data,
                diff_data=diff_data,
                score_history=score_history,
                portfolio_profile=portfolio_profile,
                collection=collection,
                excel_mode=excel_mode,
                risk_lookup=risk_lookup,
                **reckoning_kwargs,
            )
            if risk_posture:
                build_risk_summary_sheet(wb, risk_posture)

    specs = (
        build_template_sparkline_specs(
            data, trend_data=trend_data, score_history=score_history
        )
        if excel_mode == "template"
        else []
    )
    if excel_mode == "template" and template_source != default_template_path:
        # Existing path-based callers can supply their own template. Never
        # copy it over a destination or reopen the destination for updates.
        template = resolve_template_path(template_source)
        wb = load_workbook_allowing_native_sparklines(template)
        populate(wb)
        stream = BytesIO()
        wb.save(stream)
        content = stream.getvalue()
    else:
        content = render_private_workbook(
            populate, bundled_template=excel_mode == "template"
        )
    if excel_mode == "template":
        content = inject_native_sparklines_bytes(content, specs)
    selected = emit_workbook(output_path, content)
    return output_path if selected is None else selected


def build_template_sparkline_specs(
    data: dict[str, Any],
    *,
    trend_data: list[dict[str, Any]] | None,
    score_history: dict[str, list[float]] | None,
    extend_score_history_with_current,
    extend_portfolio_trend_with_current,
    sparkline_spec_cls,
    trend_history_window: int,
) -> list[Any]:
    specs: list[Any] = []
    extended_score_history = extend_score_history_with_current(data, score_history)
    row_map = {
        repo_name: index + 2
        for index, repo_name in enumerate(extended_score_history.keys())
    }
    audits_sorted = sorted(
        data.get("audits", []),
        key=lambda audit: audit.get("overall_score", 0),
        reverse=True,
    )

    for offset, audit in enumerate(audits_sorted, 2):
        repo_name = audit.get("metadata", {}).get("name", "")
        scores = extended_score_history.get(repo_name)
        matrix_row = row_map.get(repo_name)
        if scores and matrix_row:
            start = max(1, trend_history_window - len(scores) + 1)
            end = trend_history_window
            specs.append(
                sparkline_spec_cls(
                    sheet_name="All Repos",
                    location=f"AA{offset}",
                    data_range=(
                        f"Data_TrendMatrix!"
                        f"{get_column_letter(start + 1)}{matrix_row}:"
                        f"{get_column_letter(end + 1)}{matrix_row}"
                    ),
                )
            )

    extended_trends = extend_portfolio_trend_with_current(data, trend_data)
    if extended_trends:
        specs.append(
            sparkline_spec_cls(
                sheet_name="Dashboard",
                location="L7",
                data_range=f"Data_PortfolioHistory!C2:C{len(extended_trends) + 1}",
            )
        )
    return specs
