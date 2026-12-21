"""Offline checks for the private, file-free workbook serializer."""

from io import BytesIO
from zipfile import ZipFile

import openpyxl.worksheet._writer as worksheet_writer
import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.comments import Comment
from openpyxl.worksheet.table import Table, TableColumn

from github_repo_auditor.excel_memory_writer import serialize_workbook_in_memory


def test_memory_writer_preserves_sheets_charts_and_relationships(monkeypatch):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Data"
    sheet.append(["Name", "Value"])
    sheet.append(["Example", 3])
    sheet["A2"].comment = Comment("Evidence", "Reviewer")
    sheet.add_table(Table(displayName="DataTable", ref="A1:B2"))
    chart = BarChart()
    chart.add_data(
        Reference(sheet, min_col=2, min_row=1, max_row=2), titles_from_data=True
    )
    sheet.add_chart(chart, "D2")
    workbook.create_sheet("Other")["A1"] = "Second sheet"

    def reject_temporary_file(*args, **kwargs):
        pytest.fail("worksheet serialization created a temporary file")

    monkeypatch.setattr(
        worksheet_writer, "create_temporary_file", reject_temporary_file
    )
    content = serialize_workbook_in_memory(workbook)
    result = load_workbook(BytesIO(content))
    try:
        assert result.sheetnames == ["Data", "Other"]
        assert list(result["Data"].values) == [("Name", "Value"), ("Example", 3)]
        assert result["Data"]["A2"].comment.text == "Evidence"
        assert "DataTable" in result["Data"].tables
        assert len(result["Data"]._charts) == 1
        assert result["Other"]["A1"].value == "Second sheet"
    finally:
        result.close()


def test_memory_writer_rejects_streaming_and_chartsheet_layouts():
    with pytest.raises(ValueError, match="Unsupported layout"):
        serialize_workbook_in_memory(Workbook(write_only=True))
    workbook = Workbook()
    workbook.create_chartsheet("Chart")
    with pytest.raises(ValueError, match="Unsupported layout"):
        serialize_workbook_in_memory(workbook)


def test_memory_writer_drops_drawing_after_last_comment_removed():
    workbook = Workbook()
    cell = workbook.active["A1"]
    cell.value = "Retained"
    cell.comment = Comment("First save", "Reviewer")
    with ZipFile(BytesIO(serialize_workbook_in_memory(workbook))) as archive:
        assert "xl/drawings/commentsDrawing1.vml" in archive.namelist()
    cell.comment = None
    content = serialize_workbook_in_memory(workbook)
    with ZipFile(BytesIO(content)) as archive:
        assert b"legacyDrawing" not in archive.read("xl/worksheets/sheet1.xml")
        for name in archive.namelist():
            assert not name.endswith(".vml")
            if name.endswith(".rels"):
                assert b"vmlDrawing" not in archive.read(name)
                assert b"commentsDrawing" not in archive.read(name)
    result = load_workbook(BytesIO(content))
    try:
        assert result.active["A1"].value == "Retained"
        assert result.active["A1"].comment is None
    finally:
        result.close()


@pytest.mark.parametrize(
    "options",
    [
        {"tableType": "queryTable"},
        {"connectionId": 0},
        {"tableType": "worksheet", "connectionId": 1},
        {"tableType": "xml"},
        {"tableColumns": [TableColumn(id=1, name="Data", queryTableFieldId=1)]},
    ],
)
def test_memory_writer_rejects_tables_with_nonlocal_data(options):
    workbook = Workbook()
    workbook.active.append(["Data"])
    workbook.active.append([3])
    workbook.active.add_table(Table(displayName="DataTable", ref="A1:A2", **options))
    with pytest.raises(ValueError, match="Unsupported layout"):
        serialize_workbook_in_memory(workbook)
