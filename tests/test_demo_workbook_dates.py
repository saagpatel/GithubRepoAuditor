"""Synthetic report clocks must be represented consistently in each sheet."""

from io import BytesIO
import json
from pathlib import Path

import pytest
from openpyxl import load_workbook

from github_repo_auditor.demo_render import render_demo_workbook


@pytest.mark.parametrize(
    ("value", "display"),
    [
        ("2026-03-29T00:00:00Z", "2026-03-29"),
        ("2026-03-29", "2026-03-29"),
        ("2026-03-29invalid", "unknown-date"),
        ("2026-03-29\x01T00:00:00Z", "unknown-date"),
        ("2026-03-29T12:00:00-00:00", "unknown-date"),
        ("2026-02-29T12:00:00Z", "unknown-date"),
        (None, "unknown-date"),
    ],
)
def test_demo_workbook_clocks(value, display):
    fixture = Path(__file__).resolve().parents[1] / "fixtures/demo/sample-report.json"
    report = json.loads(fixture.read_text(encoding="utf-8"))
    report["generated_at"] = value
    diff = {"previous_date": value, "current_date": value}
    content = render_demo_workbook(report, diff)
    book = load_workbook(BytesIO(content))
    try:
        assert (
            book["Dashboard"]["A2"].value == f"Generated: {display} | 3 repos audited"
        )
        assert book["Compare"]["A2"].value == f"Previous: {display}"
        assert book["Compare"]["A3"].value == f"Current: {display}"
        assert book["Data_PortfolioHistory"]["B2"].value == display
        assert (
            report["generated_at"]
            == diff["previous_date"]
            == diff["current_date"]
            == value
        )
    finally:
        book.close()
