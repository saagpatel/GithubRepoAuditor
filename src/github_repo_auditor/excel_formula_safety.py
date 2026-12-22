"""Preserve workbook-generated formulas while writing report text literally."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from openpyxl import Workbook
from openpyxl.cell.cell import Cell

_FORMULAS: ContextVar[dict[tuple[str, str], str] | None] = ContextVar(
    "workbook_formulas", default=None
)


def set_workbook_formula(cell: Cell, value: str) -> Cell:
    """Write a formula constructed by workbook code to its intended cell."""
    cell.value = value
    formulas = _FORMULAS.get()
    if formulas is not None:
        formulas[(cell.parent.title, cell.coordinate)] = cell.value
    return cell


@contextmanager
def track_workbook_formulas(wb: Workbook) -> Iterator[None]:
    existing = {
        (ws.title, cell.coordinate): cell.value
        for ws in wb.worksheets
        for cell in ws._cells.values()
        if cell.data_type == "f"
    }
    existing_errors = {
        (ws.title, cell.coordinate): cell.value
        for ws in wb.worksheets
        for cell in ws._cells.values()
        if cell.data_type == "e"
    }
    formulas: dict[tuple[str, str], str] = {}
    token = _FORMULAS.set(formulas)
    try:
        yield
        for ws in wb.worksheets:
            for cell in ws._cells.values():
                if cell.data_type == "e":
                    # openpyxl also infers Excel errors from ordinary report text.
                    key = (ws.title, cell.coordinate)
                    if existing_errors.get(key) is not cell.value:
                        cell.data_type = "s"
                elif cell.data_type == "f":
                    key = (ws.title, cell.coordinate)
                    if (
                        formulas.get(key) is not cell.value
                        and existing.get(key) is not cell.value
                    ):
                        cell.data_type = "s"
    finally:
        _FORMULAS.reset(token)
