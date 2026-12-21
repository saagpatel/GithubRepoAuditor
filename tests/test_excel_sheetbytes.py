"""Exercise private workbook rendering without opening report or output paths."""

import json
import zipfile
from io import BytesIO

import pytest
import openpyxl.worksheet._writer as worksheet_writer

from github_repo_auditor.excel_export import export_excel
from github_repo_auditor.excel_template import load_workbook_allowing_native_sparklines


@pytest.mark.parametrize("mode", ["standard", "template"])
def test_private_workbook_matches_normal_export(tmp_path, mode, monkeypatch):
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
    monkeypatch.setattr(
        worksheet_writer,
        "create_temporary_file",
        lambda *args, **kwargs: pytest.fail("private worksheet used a temporary file"),
    )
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


def test_private_workbook_callback_requires_report_bytes(tmp_path):
    with pytest.raises(ValueError, match="requires report_json"):
        export_excel(
            tmp_path / "missing.json",
            tmp_path / "missing.xlsx",
            emit_workbook=lambda *_: None,
        )
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("mode", ["standard", "template"])
def test_private_report_bytes_can_write_output_directly(tmp_path, mode, monkeypatch):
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
    monkeypatch.setattr(
        worksheet_writer,
        "create_temporary_file",
        lambda *args, **kwargs: pytest.fail("private worksheet used a temporary file"),
    )
    source, output = tmp_path / "missing.json", tmp_path / "result.xlsx"
    assert export_excel(source, output, excel_mode=mode, report_json=data) == output
    assert not source.exists()
    workbook = load_workbook_allowing_native_sparklines(output)
    try:
        assert "Dashboard" in workbook.sheetnames
    finally:
        workbook.close()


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


def test_private_template_rejects_custom_input_before_loading(tmp_path):
    with pytest.raises(ValueError, match="bundled workbook"):
        export_excel(
            tmp_path / "source.json",
            tmp_path / "dashboard.xlsx",
            excel_mode="template",
            template_path=tmp_path / "unverified.xlsx",
            report_json=b"{}",
            emit_workbook=lambda *_: pytest.fail("unexpected emission"),
        )
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("mode", ["standard", "template"])
def test_ambiguous_workbook_input_never_emits_a_report(tmp_path, mode):
    with pytest.raises(ValueError, match="duplicate keys"):
        export_excel(
            tmp_path / "source.json",
            tmp_path / "dashboard.xlsx",
            excel_mode=mode,
            report_json=b'{"generated_at":null,"generated_at":"2026-04-01T00:00:00Z"}',
            emit_workbook=lambda *_: pytest.fail("unexpected emission"),
        )
    assert not list(tmp_path.iterdir())


def test_workbook_date_labels_validate_the_whole_value_without_changing_history(
    tmp_path,
):
    from github_repo_auditor.history import load_trend_data
    from github_repo_auditor.report_display import (
        report_display_date,
        workbook_display_copy,
    )

    assert report_display_date("2026-03-29") == "2026-03-29"
    assert report_display_date("2026-03-29T23:45:00-05:00") == "2026-03-29"
    for invalid in (
        None,
        1,
        {},
        "2026-03-29invalid",
        "2026-03-29T25:30:00Z",
        "2026-02-29",
    ):
        assert report_display_date(invalid) == "unknown-date"
    source = {"generated_at": "2026-03-29\x00T12:00:00Z", "title": "\x00=1+1"}
    original = json.dumps(source)
    path = tmp_path / "audit-report-example-2026-03-29.json"
    path.write_text(original)
    assert load_trend_data(tmp_path)[0]["date"] == "unknown-date"
    assert path.read_text() == original
    assert workbook_display_copy(source) == {
        "generated_at": "unknown-date",
        "title": "�=1+1",
    }
    assert json.dumps(source) == original
    with pytest.raises(ValueError, match="keys collide"):
        workbook_display_copy({"A\x00": 1, "A�": 2})
