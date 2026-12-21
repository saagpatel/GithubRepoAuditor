"""Exercise private workbook rendering without opening report or output paths."""

import json
import zipfile
from io import BytesIO

import pytest

from github_repo_auditor.excel_export import export_excel
from github_repo_auditor.excel_template import load_workbook_allowing_native_sparklines


@pytest.mark.parametrize("mode", ["standard", "template"])
def test_private_workbook_matches_normal_export(tmp_path, mode):
    data = json.dumps(
        {
            "username": "example",
            "generated_at": "2026-03-29T10:00:00+00:00",
            "audits": [
                {
                    "metadata": {"name": "Example", "full_name": "example/Example"},
                    "overall_score": 0.7,
                    "grade": "B",
                    "completeness_tier": "functional",
                    "analyzer_results": [],
                }
            ],
            "repos_audited": 1,
            "average_score": 0.7,
        }
    ).encode()
    source = tmp_path / "ordinary.json"
    source.write_bytes(data)
    ordinary = export_excel(source, tmp_path / "ordinary.xlsx", excel_mode=mode)
    missing_source = tmp_path / "never-open-report.json"
    missing_output = tmp_path / "never-open-workbook.xlsx"
    emitted = []
    result = export_excel(
        missing_source,
        missing_output,
        excel_mode=mode,
        report_json=data,
        emit_workbook=lambda path, content: emitted.append((path, content)),
    )
    assert result == missing_output
    assert not missing_source.exists() and not missing_output.exists()
    assert len(emitted) == 1 and emitted[0][0] == missing_output
    content = emitted[0][1]
    normal = load_workbook_allowing_native_sparklines(ordinary)
    private = load_workbook_allowing_native_sparklines(BytesIO(content))
    try:
        assert normal.sheetnames == private.sheetnames
        for name in normal.sheetnames:
            assert list(normal[name].values) == list(private[name].values), name
        assert set(normal.defined_names) == set(private.defined_names)
    finally:
        normal.close()
        private.close()
    if mode == "template":
        with (
            zipfile.ZipFile(ordinary) as disk,
            zipfile.ZipFile(BytesIO(content)) as memory,
        ):

            def sparkline_sheets(archive):
                return {
                    name
                    for name in archive.namelist()
                    if name.startswith("xl/worksheets/sheet")
                    and b"sparklineGroups" in archive.read(name)
                }

            assert sparkline_sheets(disk) == sparkline_sheets(memory)
            assert sparkline_sheets(memory)


@pytest.mark.parametrize(
    "kwargs",
    [{"report_json": b"{}"}, {"emit_workbook": lambda *_: None}],
)
def test_private_workbook_requires_both_hooks(tmp_path, kwargs):
    with pytest.raises(ValueError, match="supplied together"):
        export_excel(tmp_path / "missing.json", tmp_path / "missing.xlsx", **kwargs)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("alias", ["report", "output"])
def test_private_template_cannot_be_the_report_or_output(tmp_path, alias):
    report = tmp_path / "report.json"
    output = tmp_path / "output.xlsx"
    with pytest.raises(ValueError, match="Template must be separate"):
        export_excel(
            report,
            output,
            excel_mode="template",
            template_path=report if alias == "report" else output,
            report_json=b"{}",
            emit_workbook=lambda *_: pytest.fail("unexpected emission"),
        )
    assert not list(tmp_path.iterdir())
