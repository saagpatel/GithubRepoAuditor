"""Serialize supported openpyxl workbooks without worksheet temporary files."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl import Workbook as NewWorkbook
from openpyxl.drawing.spreadsheet_drawing import SpreadsheetDrawing
from openpyxl.workbook.workbook import Workbook
from openpyxl.worksheet._writer import WorksheetWriter
from openpyxl.worksheet.worksheet import Worksheet
from openpyxl.writer.excel import ExcelWriter

from github_repo_auditor.excel_template import (
    DEFAULT_TEMPLATE_PATH,
    load_workbook_allowing_native_sparklines,
)

_TEMPLATE_SHA256 = "7b756a57b2572dd9506ca43b46cba3fe3a769b670a18152f6d62d8ff14285a9c"
_REL_PREFIX = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
_SUPPORTED_SHEET_RELATIONSHIPS = {
    _REL_PREFIX + name
    for name in ("drawing", "table", "hyperlink", "comments", "vmlDrawing")
}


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


def render_private_workbook(
    populate: Callable[[Workbook], None], *, bundled_template: bool = False
) -> bytes:
    """Create a report workbook from trusted code and a known starting layout.

    The callback is trusted application code. Imported workbooks and custom
    templates are outside this API's supported inputs.
    """
    if type(bundled_template) is not bool:
        raise TypeError("bundled_template must be a boolean")
    if bundled_template:
        content = DEFAULT_TEMPLATE_PATH.read_bytes()
        if sha256(content).hexdigest() != _TEMPLATE_SHA256:
            raise ValueError("Bundled workbook template identity differs")
        workbook = load_workbook_allowing_native_sparklines(BytesIO(content))
    else:
        workbook = NewWorkbook()
    populate(workbook)
    return _serialize_workbook(workbook)


def _serialize_workbook(workbook: Workbook) -> bytes:
    """Serialize a workbook created by the trusted report builder.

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
                rel.Type not in _SUPPORTED_SHEET_RELATIONSHIPS
                or (
                    rel.TargetMode == "External"
                    and rel.Type != _REL_PREFIX + "hyperlink"
                )
                for rel in ws._rels
            )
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
