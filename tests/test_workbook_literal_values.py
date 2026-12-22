"""User-provided text stays literal beside intentional workbook formulas."""

import pytest


def _report():
    return {
        "username": "example",
        "generated_at": "2026-03-29T00:00:00+00:00",
        "average_score": 0.7,
        "repos_audited": 1,
        "audits": [
            {
                "metadata": {"name": "Repo�A", "full_name": "owner/Repo�A"},
                "overall_score": 0.7,
                "grade": "B",
                "completeness_tier": "functional",
                "analyzer_results": [],
            }
        ],
    }


@pytest.mark.parametrize("mode", ["standard", "template"])
@pytest.mark.parametrize("text", ["=AVERAGE(C2:C2)", "#N/A", "=1+1"])
def test_ordinary_export_preserves_literal_cells_and_formulas(tmp_path, mode, text):
    import json
    from openpyxl import load_workbook
    from github_repo_auditor.excel_export import export_excel
    from github_repo_auditor.excel_all_repos_helpers import ALL_REPOS_HEADERS

    report = _report()
    report["audits"][0]["metadata"]["description"] = text
    source = tmp_path / "source.json"
    data = json.dumps(report).encode()
    source.write_bytes(data)
    result = export_excel(
        source, tmp_path / "new.xlsx", excel_mode=mode, truth_dir=tmp_path
    )
    workbook = load_workbook(result, read_only=True)
    try:
        sheet = workbook["All Repos"]
        cell = sheet.cell(2, ALL_REPOS_HEADERS.index("Description") + 1)
        assert cell.data_type == "s"
        assert cell.value == text
        assert sheet["C3"].data_type == "f"
        assert workbook["Repo Detail"]["B11"].data_type == "f"
        assert source.read_bytes() == data
    finally:
        workbook.close()
