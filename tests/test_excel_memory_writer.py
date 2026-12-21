"""Offline checks for the private, file-free workbook serializer."""

from io import BytesIO
from zipfile import ZipFile

import openpyxl.worksheet._writer as worksheet_writer
import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.comments import Comment
from openpyxl.worksheet.table import Table, TableColumn, XMLColumnProps

import github_repo_auditor.excel_memory_writer as memory_writer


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
    content = memory_writer._serialize_workbook(workbook)
    result = load_workbook(BytesIO(content))
    try:
        assert result.sheetnames == ["Data", "Other"]
        assert list(result["Data"].values) == [("Name", "Value"), ("Example", 3)]
        assert result["Data"]["A2"].comment.text == "Evidence"
        assert "DataTable" in result["Data"].tables
        assert len(result["Data"]._charts) == 1
        assert result["Other"]["A1"].value == "Second sheet"
        second = load_workbook(BytesIO(memory_writer._serialize_workbook(result)))
        try:
            assert list(second["Data"].values) == [("Name", "Value"), ("Example", 3)]
            assert second["Data"]["A2"].comment.text == "Evidence"
            assert "DataTable" in second["Data"].tables
            original_chart = result["Data"]._charts[0]
            saved_chart = second["Data"]._charts[0]
            assert (
                saved_chart.series[0].val.numRef.f
                == original_chart.series[0].val.numRef.f
            )
            assert saved_chart.series[0].val.numRef.f == "'Data'!$B$2"
            assert (saved_chart.anchor._from.col, saved_chart.anchor._from.row) == (
                original_chart.anchor._from.col,
                original_chart.anchor._from.row,
            )
        finally:
            second.close()
    finally:
        result.close()


def test_memory_writer_rejects_streaming_and_chartsheet_layouts():
    with pytest.raises(ValueError, match="Unsupported layout"):
        memory_writer._serialize_workbook(Workbook(write_only=True))
    workbook = Workbook()
    workbook.create_chartsheet("Chart")
    with pytest.raises(ValueError, match="Unsupported layout"):
        memory_writer._serialize_workbook(workbook)


def test_memory_writer_drops_drawing_after_last_comment_removed():
    workbook = Workbook()
    cell = workbook.active["A1"]
    cell.value = "Retained"
    cell.comment = Comment("First save", "Reviewer")
    with ZipFile(BytesIO(memory_writer._serialize_workbook(workbook))) as archive:
        assert "xl/drawings/commentsDrawing1.vml" in archive.namelist()
    cell.comment = None
    content = memory_writer._serialize_workbook(workbook)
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
        {
            "tableColumns": [
                TableColumn(
                    id=1,
                    name="Data",
                    xmlColumnPr=XMLColumnProps(
                        mapId=1, xpath="/root/data", xmlDataType="string"
                    ),
                )
            ]
        },
    ],
)
def test_memory_writer_rejects_tables_with_nonlocal_data(options):
    workbook = Workbook()
    workbook.active.append(["Data"])
    workbook.active.append([3])
    workbook.active.add_table(Table(displayName="DataTable", ref="A1:A2", **options))
    with pytest.raises(ValueError, match="Unsupported layout"):
        memory_writer._serialize_workbook(workbook)


@pytest.mark.parametrize("bundled", [False, True])
def test_private_renderer_uses_known_layouts_without_sheet_files(monkeypatch, bundled):
    monkeypatch.setattr(
        worksheet_writer,
        "create_temporary_file",
        lambda *args, **kwargs: pytest.fail("worksheet used a temporary file"),
    )
    content = memory_writer.render_private_workbook(
        lambda workbook: setattr(workbook.active["A1"], "value", "Report"),
        bundled_template=bundled,
    )
    result = load_workbook(BytesIO(content))
    try:
        assert result.active["A1"].value == "Report"
        if bundled:
            assert "Dashboard" in result.sheetnames
    finally:
        result.close()


def test_private_renderer_rejects_connection_only_template_before_loading(
    tmp_path, monkeypatch
):
    original = memory_writer.render_private_workbook(lambda workbook: None)
    candidate = tmp_path / "template.xlsx"
    with ZipFile(BytesIO(original)) as source, ZipFile(candidate, "w") as target:
        for item in source.infolist():
            content = source.read(item.filename)
            if item.filename == "xl/_rels/workbook.xml.rels":
                content = content.replace(
                    b"</Relationships>",
                    b'<Relationship Id="rId99" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/connections" Target="connections.xml"/></Relationships>',
                )
            target.writestr(item, content)
        target.writestr("xl/connections.xml", b"<connections/>")
    monkeypatch.setattr(memory_writer, "DEFAULT_TEMPLATE_PATH", candidate)
    monkeypatch.setattr(
        memory_writer,
        "load_workbook_allowing_native_sparklines",
        lambda *_: pytest.fail("unverified template was loaded"),
    )
    with pytest.raises(ValueError, match="template identity"):
        memory_writer.render_private_workbook(
            lambda workbook: None, bundled_template=True
        )


def test_private_renderer_rejects_loaded_background_relationship():
    original = memory_writer.render_private_workbook(lambda workbook: None)
    altered = BytesIO()
    with ZipFile(BytesIO(original)) as source, ZipFile(altered, "w") as target:
        for item in source.infolist():
            content = source.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                content = content.replace(
                    b"</worksheet>",
                    b'<picture xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:id="rId1"/></worksheet>',
                )
            target.writestr(item, content)
        target.writestr(
            "xl/worksheets/_rels/sheet1.xml.rels",
            b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            b'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
            b'Target="../media/background.png"/></Relationships>',
        )
        target.writestr("xl/media/background.png", b"synthetic")
    loaded = load_workbook(BytesIO(altered.getvalue()))
    try:
        assert loaded.active._rels
        with pytest.raises(ValueError, match="Unsupported layout"):
            memory_writer._serialize_workbook(loaded)
    finally:
        loaded.close()
