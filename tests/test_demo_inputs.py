"""Synthetic renderers must never consult the operator's working directory."""

import json
from io import BytesIO
from pathlib import Path

import pytest
from openpyxl import load_workbook

from github_repo_auditor import excel_export, excel_initiative_tracker_helpers, history
from github_repo_auditor.demo_render import render_demo_dashboard, render_demo_workbook


@pytest.fixture
def synthetic_report(tmp_path, monkeypatch):
    fixture = Path(__file__).resolve().parents[1] / "fixtures/demo/sample-report.json"
    report = json.loads(fixture.read_text(encoding="utf-8"))
    monkeypatch.chdir(tmp_path)

    def forbidden(*args, **kwargs):
        pytest.fail("Synthetic render attempted a local data read")

    monkeypatch.setattr(history, "load_language_trends", forbidden)
    monkeypatch.setattr(history, "load_trend_data", forbidden)
    monkeypatch.setattr(excel_export, "load_trend_data", forbidden)
    monkeypatch.setattr(excel_initiative_tracker_helpers, "load_initiatives", forbidden)
    return report


@pytest.mark.parametrize("source", ["missing", "null", "supplied"])
def test_demo_dashboard_uses_only_supplied_trends(synthetic_report, source):
    report = synthetic_report
    if source == "null":
        report["language_trends"] = None
    elif source == "supplied":
        report["language_trends"] = [
            {"language": "SyntheticLang", "current_count": 1, "repos_per_run": [1]}
        ]
    before = json.dumps(report)
    html = render_demo_dashboard(report, {}, {}).decode("utf-8")
    radar = html.split("<h2>Tech Radar</h2>")[1].split("</table>")[0]
    expected = (
        "SyntheticLang"
        if source == "supplied"
        else next(iter(report["language_distribution"]))
    )
    assert expected in radar
    assert json.dumps(report) == before


def test_demo_workbook_never_loads_local_initiatives_or_history(synthetic_report):
    raw = render_demo_workbook(synthetic_report, {})
    workbook = load_workbook(BytesIO(raw))
    try:
        assert "Initiative Tracker" in workbook.sheetnames
        assert "Dashboard" in workbook.sheetnames
    finally:
        workbook.close()
