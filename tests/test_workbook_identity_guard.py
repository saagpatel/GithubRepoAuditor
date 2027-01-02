"""Workbook short-name selectors must identify one audit before any write."""

import json

import pytest
from openpyxl import load_workbook

from github_repo_auditor import excel_export


def report(names):
    return {
        "username": "example",
        "generated_at": "2026-03-29T00:00:00Z",
        "repos_audited": len(names),
        "average_score": 0.7,
        "audits": [
            {
                "metadata": {"name": name, "full_name": full},
                "overall_score": 0.7,
                "grade": "B",
                "completeness_tier": "functional",
                "analyzer_results": [],
            }
            for name, full in names
        ],
    }


@pytest.mark.parametrize("mode", ["standard", "template"])
@pytest.mark.parametrize(
    "names",
    [
        [("service", "alpha/service"), ("service", "beta/service")],
        [("Service", "alpha/Service"), ("service", None)],
        [("service", None), ("service", None)],
    ],
)
def test_ambiguous_names_leave_outputs_untouched(tmp_path, mode, names):
    source = tmp_path / "report.json"
    original = json.dumps(report(names)).encode("utf-8")
    source.write_bytes(original)
    destination = tmp_path / "result.xlsx"
    destination.write_bytes(b"existing workbook")
    with pytest.raises(ValueError, match="ambiguous short name"):
        excel_export.export_excel(
            source, destination, excel_mode=mode, truth_dir=tmp_path
        )
    assert source.read_bytes() == original
    assert destination.read_bytes() == b"existing workbook"


@pytest.mark.parametrize("mode", ["standard", "template"])
def test_unique_names_export(tmp_path, mode):
    source = tmp_path / "report.json"
    source.write_text(
        json.dumps(report([("service", "alpha/service"), ("other", "beta/other")])),
        encoding="utf-8",
    )
    destination = tmp_path / "result.xlsx"
    result = excel_export.export_excel(
        source, destination, excel_mode=mode, truth_dir=tmp_path
    )
    assert result == destination
    book = load_workbook(result, read_only=True)
    try:
        assert "Data_Repos" in book.sheetnames
    finally:
        book.close()


@pytest.mark.parametrize("mode", ["standard", "template"])
@pytest.mark.parametrize("value", [None, "", "   ", 42])
def test_missing_selector_does_not_create_a_workbook(tmp_path, mode, value):
    record = report([(value, "example/repo")])
    if value is None:
        del record["audits"][0]["metadata"]["name"]
    source = tmp_path / "report.json"
    original = json.dumps(record).encode("utf-8")
    source.write_bytes(original)
    destination = tmp_path / "nested" / "result.xlsx"
    with pytest.raises(ValueError, match="nonempty short name"):
        excel_export.export_excel(
            source, destination, excel_mode=mode, truth_dir=tmp_path
        )
    assert source.read_bytes() == original
    assert not destination.parent.exists()
