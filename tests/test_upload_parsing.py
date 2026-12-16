from __future__ import annotations

from io import BytesIO
import zipfile

from openpyxl import Workbook
import pytest

from app.analysis import parsing


def test_delimited_upload_requires_headers_unique_columns_and_rectangular_rows():
    with pytest.raises(ValueError, match="header row"):
        parsing.parse_upload(b"", "empty.csv", "t")
    with pytest.raises(ValueError, match="unique"):
        parsing.parse_upload(b"Name,name\na,b\n", "duplicate.csv", "t")
    with pytest.raises(ValueError, match="more cells"):
        parsing.parse_upload(b"a,b\n1,2,3\n", "wide.csv", "t")
    with pytest.raises(ValueError, match="non-empty and unique"):
        parsing.parse_upload(b",b\n1,2\n", "blank.csv", "t")


def test_csv_size_row_column_and_cell_limits(monkeypatch):
    monkeypatch.setattr(parsing, "MAX_UPLOAD_BYTES", 5)
    with pytest.raises(ValueError, match="20 MiB"):
        parsing.parse_upload(b"a,b\n1,2\n", "large.csv", "t")
    monkeypatch.setattr(parsing, "MAX_UPLOAD_BYTES", 100)
    monkeypatch.setattr(parsing, "MAX_COLUMNS", 2)
    with pytest.raises(ValueError, match="at most 2 columns"):
        parsing.parse_upload(b"a,b,c\n1,2,3\n", "wide.csv", "t")
    monkeypatch.setattr(parsing, "MAX_COLUMNS", 200)
    monkeypatch.setattr(parsing, "MAX_ROWS_PER_TABLE", 1)
    with pytest.raises(ValueError, match="at most 1 non-empty rows"):
        parsing.parse_upload(b"a\n1\n2\n", "rows.csv", "t")
    monkeypatch.setattr(parsing, "MAX_ROWS_PER_TABLE", 100_000)
    monkeypatch.setattr(parsing, "MAX_CELLS_PER_UPLOAD", 1)
    with pytest.raises(ValueError, match="populated cells"):
        parsing.parse_upload(b"a,b\n1,2\n", "cells.csv", "t")


def _xlsx_bytes(*, external_link=False):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Sales"
    sheet.append(["sales_date", "line_sales"])
    sheet.append(["2026-11-01", 12])
    workbook.create_sheet("Empty")
    output = BytesIO()
    workbook.save(output)
    content = output.getvalue()
    if not external_link:
        return content
    copied = BytesIO()
    with zipfile.ZipFile(BytesIO(content), "r") as source, zipfile.ZipFile(copied, "w", zipfile.ZIP_DEFLATED) as target:
        for item in source.infolist():
            target.writestr(item, source.read(item.filename))
        target.writestr("xl/externalLinks/externalLink1.xml", "<externalLink/>")
    return copied.getvalue()


def _replace_xlsx_entry(content: bytes, filename: str, old: bytes, new: bytes) -> bytes:
    copied = BytesIO()
    replaced = False
    with zipfile.ZipFile(BytesIO(content), "r") as source, zipfile.ZipFile(copied, "w", zipfile.ZIP_DEFLATED) as target:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename == filename:
                assert old in data
                data = data.replace(old, new, 1)
                replaced = True
            target.writestr(item, data)
    assert replaced
    return copied.getvalue()


def test_xlsx_supports_multiple_worksheets_and_skips_empty_sheets():
    parsed = parsing.parse_upload(_xlsx_bytes(), "workbook.xlsx", "table")
    assert parsed.extension == ".xlsx"
    assert len(parsed.tables) == 1
    assert parsed.tables[0].columns == ["sales_date", "line_sales"]
    assert parsed.tables[0].rows == [{"sales_date": "2026-11-01", "line_sales": 12}]
    assert parsed.warnings == ["Sheet 'Empty' is empty and was skipped."]


def test_xlsx_ignores_inaccurate_dimension_metadata_without_dropping_rows():
    content = _replace_xlsx_entry(
        _xlsx_bytes(),
        "xl/worksheets/sheet1.xml",
        b'<dimension ref="A1:B2" />',
        b'<dimension ref="A1:A1" />',
    )
    parsed = parsing.parse_upload(content, "bad-dimension.xlsx", "table")
    assert parsed.tables[0].columns == ["sales_date", "line_sales"]
    assert parsed.tables[0].rows == [{"sales_date": "2026-11-01", "line_sales": 12}]


def test_xlsx_rejects_invalid_archives_external_links_and_processing_caps(monkeypatch):
    with pytest.raises(ValueError, match="not a valid workbook"):
        parsing.parse_upload(b"not a zip", "broken.xlsx", "t")
    with pytest.raises(ValueError, match="external links"):
        parsing.parse_upload(_xlsx_bytes(external_link=True), "linked.xlsx", "t")
    monkeypatch.setattr(parsing, "MAX_UNCOMPRESSED_XLSX_BYTES", 1)
    with pytest.raises(ValueError, match="100 MiB"):
        parsing.parse_upload(_xlsx_bytes(), "oversized-expansion.xlsx", "t")
    monkeypatch.setattr(parsing, "MAX_UNCOMPRESSED_XLSX_BYTES", 100 * 1024 * 1024)
    monkeypatch.setattr(parsing, "MAX_WORKSHEETS", 1)
    with pytest.raises(ValueError, match="at most 1 worksheets"):
        parsing.parse_upload(_xlsx_bytes(), "too-many-sheets.xlsx", "t")
