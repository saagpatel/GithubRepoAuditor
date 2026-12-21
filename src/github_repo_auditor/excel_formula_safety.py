"""Preserve workbook-generated formulas while writing report text literally."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from openpyxl import Workbook


_FORMULAS: ContextVar[set[str] | None] = ContextVar("workbook_formulas", default=None)


def workbook_formula(value: str) -> str:
    """Register a formula constructed by workbook code from trusted parameters."""
    formulas = _FORMULAS.get()
    if formulas is not None:
        formulas.add(value)
    return value


@contextmanager
def track_workbook_formulas(wb: Workbook) -> Iterator[None]:
    existing = existing_workbook_formulas(wb)
    formulas: set[str] = set()
    token = _FORMULAS.set(formulas)
    try:
        yield
        literalize_report_formulas(wb, existing, formulas)
    finally:
        _FORMULAS.reset(token)


def existing_workbook_formulas(wb: Workbook) -> dict[tuple[str, str], str]:
    """Remember formulas from the starting workbook before adding report data."""
    return {
        (ws.title, cell.coordinate): cell.value
        for ws in wb.worksheets
        for cell in ws._cells.values()
        if cell.data_type == "f"
    }


def literalize_report_formulas(
    wb: Workbook, existing: dict[tuple[str, str], str], formulas: set[str]
) -> None:
    """Keep generated/template formulas and store all other text literally."""
    for ws in wb.worksheets:
        for cell in ws._cells.values():
            if cell.data_type == "e":
                # openpyxl also infers Excel errors from ordinary report text.
                cell.data_type = "s"
                continue
            if cell.data_type != "f":
                continue
            if (
                cell.value not in formulas
                and existing.get((ws.title, cell.coordinate)) != cell.value
            ):
                cell.data_type = "s"
