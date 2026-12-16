from __future__ import annotations

import csv
import io
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from .types import TableInput

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_ROWS_PER_TABLE = 100_000
MAX_COLUMNS = 200
MAX_WORKSHEETS = 20
MAX_CELLS_PER_UPLOAD = 1_000_000
MAX_UNCOMPRESSED_XLSX_BYTES = 100 * 1024 * 1024


def parse_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    text = str(value).strip()
    if not text:
        return None
    # Accept only an explicit base-10 decimal token (optionally exponent
    # notation); currency symbols and locale-specific separators are not guessed.
    if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", text):
        return None
    try:
        result = Decimal(text)
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def parse_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    text = str(value).strip().casefold()
    if text in {"true", "yes", "y", "1", "confirmed", "approved"}:
        return True
    if text in {"false", "no", "n", "0", "unconfirmed", "not approved"}:
        return False
    return None


def parse_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None:
        return None
    text = str(value)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def truthy(value: Any) -> bool:
    return parse_bool(value) is True


@dataclass
class ParsedUpload:
    filename: str
    extension: str
    tables: list[TableInput]
    warnings: list[str]


def _decode_text(content: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-16", "cp1252"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError("The file encoding is not supported; use UTF-8 CSV/TSV.")


def parse_delimited(content: bytes, filename: str, table_prefix: str) -> ParsedUpload:
    if len(content) > MAX_UPLOAD_BYTES:
        raise ValueError("The upload exceeds the 20 MiB size limit.")
    csv.field_size_limit(1_000_000)
    text = _decode_text(content)
    sample = text[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|")
    except csv.Error:
        dialect = csv.excel_tab if "\t" in sample and sample.count("\t") > sample.count(",") else csv.excel
    reader = csv.DictReader(io.StringIO(text, newline=""), dialect=dialect)
    if not reader.fieldnames:
        raise ValueError("The file must include a header row.")
    headers = [str(h).strip() if h is not None else "" for h in reader.fieldnames]
    if len(headers) > MAX_COLUMNS:
        raise ValueError(f"A table may contain at most {MAX_COLUMNS} columns.")
    if not all(headers) or len({h.casefold() for h in headers}) != len(headers):
        raise ValueError("Column names must be non-empty and unique (case-insensitive).")
    rows: list[dict[str, Any]] = []
    row_numbers: list[int] = []
    for raw in reader:
        if None in raw:
            raise ValueError(f"Row {reader.line_num} has more cells than the header.")
        if all(v is None or str(v).strip() == "" for v in raw.values()):
            continue
        rows.append({headers[i]: raw.get(reader.fieldnames[i]) for i in range(len(headers))})
        row_numbers.append(reader.line_num)
        if len(rows) > MAX_ROWS_PER_TABLE:
            raise ValueError(f"A table may contain at most {MAX_ROWS_PER_TABLE:,} non-empty rows.")
        if len(rows) * len(headers) > MAX_CELLS_PER_UPLOAD:
            raise ValueError(f"A file may contain at most {MAX_CELLS_PER_UPLOAD:,} populated cells.")
    table = TableInput(table_id=table_prefix, role="unassigned", rows=rows, mapping={}, display_name=filename, row_numbers=row_numbers, columns=headers)
    return ParsedUpload(filename, ".tsv" if "\t" in (dialect.delimiter or "") else ".csv", [table], [])


def parse_xlsx(content: bytes, filename: str, table_prefix: str) -> ParsedUpload:
    if len(content) > MAX_UPLOAD_BYTES:
        raise ValueError("The upload exceeds the 20 MiB size limit.")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > 2_000:
                raise ValueError("The workbook contains too many compressed entries.")
            total_uncompressed = sum(item.file_size for item in entries)
            if total_uncompressed > MAX_UNCOMPRESSED_XLSX_BYTES:
                raise ValueError("The workbook expands beyond the 100 MiB processing limit.")
            if any(item.compress_size and item.file_size / item.compress_size > 1000 for item in entries):
                raise ValueError("The workbook contains an unsafe compression ratio.")
            if any(name.startswith("xl/externalLinks/") for name in archive.namelist()):
                raise ValueError("Workbooks containing external links are not supported.")
    except zipfile.BadZipFile as exc:
        raise ValueError("The XLSX file is not a valid workbook.") from exc
    try:
        from openpyxl import load_workbook
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:
        raise ValueError("The workbook is invalid, encrypted, or unsupported.") from exc
    tables: list[TableInput] = []
    warnings: list[str] = []
    if len(workbook.worksheets) > MAX_WORKSHEETS:
        workbook.close()
        raise ValueError(f"A workbook may contain at most {MAX_WORKSHEETS} worksheets.")
    total_cells = 0
    for index, sheet in enumerate(workbook.worksheets):
        if sheet.max_column and sheet.max_column > MAX_COLUMNS:
            workbook.close()
            raise ValueError(f"Worksheet {sheet.title!r} exceeds the {MAX_COLUMNS}-column limit.")
        if sheet.max_row and sheet.max_row > MAX_ROWS_PER_TABLE + 1:
            workbook.close()
            raise ValueError(f"Worksheet {sheet.title!r} exceeds the {MAX_ROWS_PER_TABLE:,}-row limit.")
        # Excel writers occasionally emit incorrect <dimension> metadata. Do
        # not let a too-small reported range silently truncate actual source
        # cells; stream the worksheet itself and enforce limits below.
        sheet.reset_dimensions()
        iterator = sheet.iter_rows(values_only=True)
        header_raw = next(iterator, None)
        if not header_raw or all(value is None or str(value).strip() == "" for value in header_raw):
            warnings.append(f"Sheet {sheet.title!r} is empty and was skipped.")
            continue
        headers = [str(v).strip() if v is not None else "" for v in header_raw]
        while headers and not headers[-1]:
            headers.pop()
        if len(headers) > MAX_COLUMNS:
            workbook.close()
            raise ValueError(f"Worksheet {sheet.title!r} exceeds the {MAX_COLUMNS}-column limit.")
        if not headers or not all(headers) or len({h.casefold() for h in headers}) != len(headers):
            raise ValueError(f"Sheet {sheet.title!r} needs non-empty, unique column headers.")
        rows: list[dict[str, Any]] = []
        row_numbers: list[int] = []
        for row_number, raw in enumerate(iterator, start=2):
            if row_number > MAX_ROWS_PER_TABLE + 1:
                workbook.close()
                raise ValueError(f"Worksheet {sheet.title!r} exceeds the {MAX_ROWS_PER_TABLE:,}-row limit.")
            if len(raw) > MAX_COLUMNS:
                workbook.close()
                raise ValueError(f"Worksheet {sheet.title!r} exceeds the {MAX_COLUMNS}-column limit.")
            if len(raw) > len(headers) and any(value is not None and str(value).strip() for value in raw[len(headers):]):
                workbook.close()
                raise ValueError(f"Row {row_number} in worksheet {sheet.title!r} has more cells than the header.")
            values = list(raw[: len(headers)])
            values.extend([None] * (len(headers) - len(values)))
            if all(v is None or str(v).strip() == "" for v in values):
                continue
            rows.append(dict(zip(headers, values, strict=True)))
            row_numbers.append(row_number)
            total_cells += len(headers)
            if total_cells > MAX_CELLS_PER_UPLOAD:
                workbook.close()
                raise ValueError(f"A file may contain at most {MAX_CELLS_PER_UPLOAD:,} populated cells.")
        tables.append(TableInput(
            table_id=f"{table_prefix}-{index + 1}", role="unassigned", rows=rows,
            mapping={}, display_name=f"{filename} · {sheet.title}", row_numbers=row_numbers, columns=headers,
        ))
    workbook.close()
    if not tables:
        raise ValueError("The workbook contains no non-empty worksheets.")
    return ParsedUpload(filename, ".xlsx", tables, warnings)


def parse_upload(content: bytes, filename: str, table_prefix: str) -> ParsedUpload:
    extension = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if extension in {".csv", ".tsv"}:
        return parse_delimited(content, filename, table_prefix)
    if extension == ".xlsx":
        return parse_xlsx(content, filename, table_prefix)
    raise ValueError("Only CSV, TSV, and XLSX files are accepted.")
