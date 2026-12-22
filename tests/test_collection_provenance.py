"""Collection identity across production, comparison and workbook output."""

import json
from types import SimpleNamespace

from openpyxl import load_workbook

from github_repo_auditor.analyst_views import (
    build_analyst_context,
    summarize_collection_views,
)
from github_repo_auditor.excel_export import export_excel
from github_repo_auditor.diff import diff_reports
from github_repo_auditor.portfolio_intelligence import build_default_collections


def audit(owner):
    return {
        "metadata": {"name": "service", "full_name": owner + "/service"},
        "overall_score": 0.7,
        "completeness_tier": "functional",
        "grade": "B",
        "analyzer_results": [],
    }


def report(audits, members):
    return {
        "username": "example",
        "generated_at": "2026-03-29T00:00:00Z",
        "repos_audited": len(audits),
        "average_score": 0.7,
        "audits": audits,
        "collections": {"ops": {"repos": members}},
    }


def test_generated_collections_preserve_same_name_owners():
    inputs = [
        SimpleNamespace(
            metadata=SimpleNamespace(name="service", full_name=owner + "/service"),
            lenses={"showcase_value": {"score": 0.8}},
            security_posture={"score": 0.5},
            overall_score=0.7,
            interest_score=0.5,
            analyzer_results=[],
            completeness_tier="functional",
            flags=[],
        )
        for owner in ("alpha", "beta")
    ]
    data = report([audit("alpha"), audit("beta")], [])
    data["collections"] = build_default_collections(inputs)
    assert {r["full_name"] for r in data["collections"]["showcase"]["repos"]} == {
        "alpha/service",
        "beta/service",
    }
    context = build_analyst_context(data, collection_name="showcase")
    assert len(context["ranked_audits"]) == 2


def test_diff_adding_second_owner_preserves_first_membership(tmp_path):
    member = {"name": "service", "full_name": "alpha/service"}
    before = report([audit("alpha")], [member])
    after = report([audit("alpha"), audit("beta")], [member])
    previous, current = tmp_path / "previous.json", tmp_path / "current.json"
    previous.write_text(json.dumps(before))
    current.write_text(json.dumps(after))
    assert diff_reports(previous, current).collection_changes == []


def test_workbook_collection_count_and_literal_identifier(tmp_path):
    data = report(
        [audit("alpha")],
        [
            "service",
            "alpha/service",
            {"name": "service", "full_name": "=outside/service"},
        ],
    )
    assert summarize_collection_views(data)[0]["count"] == 1
    source = tmp_path / "report.json"
    source.write_text(json.dumps(data))
    output = export_excel(source, tmp_path / "report.xlsx", truth_dir=tmp_path)
    workbook = load_workbook(output, read_only=True)
    try:
        rows = workbook["By Collection"].iter_rows(values_only=True)
        assert any(row[0] == "ops" and row[1] == 1 for row in rows)
        sheet = workbook["Data_Collections"]
        cells = [row[1] for row in sheet.iter_rows(min_row=2)]
        literal = next(cell for cell in cells if cell.value == "=outside/service")
        assert literal.data_type == "s"
    finally:
        workbook.close()


def test_diff_still_reports_verified_membership_changes(tmp_path):
    before = report([audit("alpha")], [])
    after = report(
        [audit("alpha")], [{"name": "service", "full_name": "alpha/service"}]
    )
    previous, current = tmp_path / "previous.json", tmp_path / "current.json"
    previous.write_text(json.dumps(before))
    current.write_text(json.dumps(after))
    assert diff_reports(previous, current).collection_changes == [
        {"name": "service", "old": [], "new": ["ops"]}
    ]
