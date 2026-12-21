"""Serialize supported openpyxl workbooks without worksheet temporary files."""

from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl.drawing.spreadsheet_drawing import SpreadsheetDrawing
from openpyxl.workbook.workbook import Workbook
from openpyxl.worksheet._writer import WorksheetWriter
from openpyxl.worksheet.worksheet import Worksheet
from openpyxl.writer.excel import ExcelWriter


class _MemoryExcelWriter(ExcelWriter):
    """Keep openpyxl's workbook packaging and replace its sheet file step."""

    def write_worksheet(self, ws: Worksheet) -> None:
        # Only comment drawings are supported. Regenerate the VML relationship
        # from current comments, even when this workbook was already saved.
        ws.legacy_drawing = None
        ws._drawing = SpreadsheetDrawing()
        ws._drawing.charts = ws._charts
        ws._drawing.images = ws._images
        sheet = BytesIO()
        writer = WorksheetWriter(ws, out=sheet)
        writer.write()
        ws._rels = writer._rels
        self._archive.writestr(ws.path[1:], sheet.getvalue())
        self.manifest.append(ws)


def serialize_workbook_in_memory(workbook: Workbook) -> bytes:
    """Serialize ordinary worksheets and charts without opening sheet files.

    Support ordinary worksheet tables only. The package writer does not
    preserve data connections, XML mappings or external workbook links.
    The normal openpyxl save path remains available for those layouts.
    """
    if (
        workbook.write_only
        or workbook.read_only
        or workbook.chartsheets
        or workbook.vba_archive is not None
        or workbook._external_links
        or any(
            type(ws) is not Worksheet
            or ws._images
            or ws._pivots
            or any(
                table.tableType not in (None, "worksheet")
                or table.connectionId is not None
                or any(
                    column.queryTableFieldId is not None
                    or column.xmlColumnPr is not None
                    for column in table.tableColumns
                )
                for table in ws.tables.values()
            )
            for ws in workbook.worksheets
        )
    ):
        raise ValueError("Unsupported layout for private workbook serialization")

    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED, allowZip64=True) as archive:
        workbook.properties.modified = datetime.now(timezone.utc).replace(tzinfo=None)
        _MemoryExcelWriter(workbook, archive).write_data()
    return buffer.getvalue()
