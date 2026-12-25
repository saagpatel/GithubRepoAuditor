"""Repository labels remain text in workbook tables and collection leaders."""

import json

from openpyxl import load_workbook

from github_repo_auditor.excel_export import export_excel


def test_qualified_name_with_formula_like_component_is_literal(tmp_path):
    data = {
        "username": "example",
        "repos_audited": 1,
        "average_score": 0.7,
        "generated_at": "2026-03-29T00:00:00Z",
        "audits": [
            {
                "metadata": {"name": "alpha/=service", "full_name": "alpha/=service"},
                "overall_score": 0.7,
                "grade": "B",
                "completeness_tier": "functional",
                "analyzer_results": [],
            }
        ],
        "collections": {"showcase": {"repos": ["alpha/=service"]}},
        "lenses": {"showcase_value": {}},
    }
    source = tmp_path / "report.json"
    source.write_text(json.dumps(data), encoding="utf-8")
    result = export_excel(source, tmp_path / "result.xlsx", truth_dir=tmp_path)
    workbook = load_workbook(result)
    try:
        for sheet, column, first_row in (
            ("Data_Collections", "B", 2),
            ("Data_Rollups", "F", 2),
            ("By Collection", "D", 6),
        ):
            cells = [
                row[0]
                for row in workbook[sheet][
                    f"{column}{first_row}:{column}{workbook[sheet].max_row}"
                ]
                if row[0].value in ("=service", "alpha/=service")
            ]
            expected = "alpha/=service" if sheet == "Data_Collections" else "=service"
            assert any(cell.value == expected for cell in cells), sheet
            assert all(cell.data_type == "s" for cell in cells), sheet
    finally:
        workbook.close()
