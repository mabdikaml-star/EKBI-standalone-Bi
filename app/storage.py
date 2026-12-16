from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import json
from typing import Any
import uuid

from cryptography.fernet import Fernet, InvalidToken
from flask import current_app
from werkzeug.utils import secure_filename

from .analysis.parsing import ParsedUpload, parse_upload
from .analysis.types import TableInput
from .models import Upload


def _cipher() -> Fernet:
    return current_app.extensions["ekbi_fernet"]


def encrypt_bytes(value: bytes) -> bytes:
    return _cipher().encrypt(value)


def decrypt_bytes(value: bytes) -> bytes:
    try:
        return _cipher().decrypt(value)
    except InvalidToken as exc:
        raise ValueError("Encrypted data could not be verified.") from exc


def _cell_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, float):
        return str(Decimal(str(value)))
    if isinstance(value, int):
        return str(value)
    return str(value)


def normalize_parsed_upload(parsed: ParsedUpload) -> tuple[bytes, list[dict[str, Any]]]:
    tables_json: list[dict[str, Any]] = []
    configs: list[dict[str, Any]] = []
    for index, table in enumerate(parsed.tables, start=1):
        table_key = str(uuid.uuid4())
        columns = table.columns or sorted({key for row in table.rows for key in row})
        rows = [{str(key): _cell_text(value) for key, value in row.items()} for row in table.rows]
        tables_json.append({
            "table_key": table_key,
            "label": f"Table {index}",
            "columns": columns,
            "rows": rows,
            "row_numbers": table.row_numbers or list(range(2, 2 + len(rows))),
        })
        configs.append({
            "table_key": table_key,
            "label": f"Table {index}",
            "role": "unassigned",
            "mapping": {},
            "grain_confirmed": None,
            "included_statuses": [],
            "all_rows_eligible_confirmed": False,
            "confirmations": {},
        })
    return json.dumps(tables_json, separators=(",", ":"), ensure_ascii=False).encode("utf-8"), configs


def create_upload(owner_id: str, filename: str, content: bytes, title: str | None = None) -> Upload:
    safe_name = secure_filename(filename)[:255]
    parsed = parse_upload(content, safe_name or "upload.csv", f"tbl-{uuid.uuid4().hex[:10]}")
    parsed_json, table_configs = normalize_parsed_upload(parsed)
    display_title = (title or (safe_name.rsplit(".", 1)[0] if safe_name else "Uploaded dataset"))[:120].strip() or "Uploaded dataset"
    extension = "." + safe_name.rsplit(".", 1)[-1].lower() if "." in safe_name else parsed.extension
    upload = Upload(
        owner_id=owner_id,
        original_filename=safe_name or f"uploaded{parsed.extension}",
        title=display_title,
        file_extension=extension,
        file_size_bytes=len(content),
        encrypted_file=encrypt_bytes(content),
        encrypted_tables=encrypt_bytes(parsed_json),
        table_configs=table_configs,
    )
    return upload


def load_upload_tables(upload: Upload) -> list[TableInput]:
    try:
        data = json.loads(decrypt_bytes(upload.encrypted_tables).decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError("Stored table data is unreadable.") from exc
    configs = {item["table_key"]: item for item in (upload.table_configs or [])}
    result: list[TableInput] = []
    for item in data:
        config = configs.get(item["table_key"], {})
        result.append(TableInput(
            table_id=item["table_key"],
            role=config.get("role", "unassigned"),
            rows=item.get("rows", []),
            mapping=dict(config.get("mapping") or {}),
            display_name=item.get("label", "Uploaded table"),
            row_numbers=[int(value) for value in item.get("row_numbers", [])],
            columns=list(item.get("columns", [])),
        ))
    return result


def preview_metadata(upload: Upload) -> list[dict[str, Any]]:
    tables = load_upload_tables(upload)
    config_lookup = {item["table_key"]: item for item in upload.table_configs or []}
    output = []
    for table in tables:
        status_field = "po_state" if table.role == "supplier" else "status"
        source_column = table.mapping.get(status_field)
        statuses: list[str] = []
        if source_column:
            seen: set[str] = set()
            for row in table.rows:
                value = row.get(source_column)
                if value is not None and str(value).strip() and value not in seen:
                    seen.add(value)
                    statuses.append(value)
                    if len(statuses) >= 50:
                        break
        output.append({
            "table_key": table.table_id,
            "label": table.display_name,
            "columns": table.columns,
            "row_count": len(table.rows),
            "role": table.role,
            "mapping": table.mapping,
            "grain_confirmed": config_lookup.get(table.table_id, {}).get("grain_confirmed"),
            "included_statuses": config_lookup.get(table.table_id, {}).get("included_statuses", []),
            "all_rows_eligible_confirmed": config_lookup.get(table.table_id, {}).get("all_rows_eligible_confirmed", False),
            "status_field": status_field,
            "status_values": statuses,
            "confirmations": config_lookup.get(table.table_id, {}).get("confirmations", {}),
        })
    return output
