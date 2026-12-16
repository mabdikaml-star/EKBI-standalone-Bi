#!/usr/bin/env python3
"""Standalone preview: deterministic reports plus optional, report-scoped AI interpretation.

Uploaded-data Q&A is bound to its confirmed in-memory report. Optional AI receives
only the opted-in question and calculation metadata, never report values or raw rows.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from email.parser import BytesParser
from email.policy import default as EMAIL_POLICY
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
_default_engine_root = ROOT / "ekbi-intelligence-agent"
_engine_root_setting = os.environ.get("EKBI_ENGINE_ROOT", "").strip()
ENGINE_ROOT = (
    Path(_engine_root_setting).expanduser().resolve()
    if _engine_root_setting else _default_engine_root.resolve()
)
ENGINE_SCRIPTS = ENGINE_ROOT / "scripts"
if not (ENGINE_SCRIPTS / "ekbi_core").is_dir():
    raise RuntimeError(
        "The standalone preview requires the separate EKBI analysis engine. "
        "Set EKBI_ENGINE_ROOT to a compatible engine checkout containing scripts/ekbi_core."
    )
sys.path.insert(0, str(ENGINE_SCRIPTS))

from ekbi_core import __version__ as ANALYSIS_ENGINE_VERSION  # noqa: E402
from ekbi_core.analysis import analyze_demo, analyze_files  # noqa: E402
if ANALYSIS_ENGINE_VERSION != "0.4.1":
    raise RuntimeError(
        f"Unsupported EKBI analysis engine version {ANALYSIS_ENGINE_VERSION!r}; expected 0.4.1."
    )
from ekbi_core.input import InputError, count_rows_with_limit, discover_sources, processing_time_limit  # noqa: E402
from ekbi_core.inspection import inspect_paths  # noqa: E402
from ekbi_core.schema import ROLE_ALIASES, ROLES, map_fields  # noqa: E402
from customer_analysis import customer_analysis_payload, prepare_analysis_config  # noqa: E402
from report_exports import EXPORT_MIME_TYPES, ExportError, available_export_formats, render_report_export  # noqa: E402
from session_store import EphemeralSessionStore  # noqa: E402
import credential_vault  # noqa: E402
import generative_ai  # noqa: E402

HTML_PATH = Path(__file__).resolve().parent / "index.html"
PREVIEW_VERSION = "0.10.0"
MAX_BODY_BYTES = 8_192
MAX_CLARIFICATION_BODY_BYTES = 2 * 1024 * 1024
MAX_QUESTION_CHARS = 500
MAX_CUSTOMER_CHAT_TURNS = 20
MAX_CLARIFICATION_CHARS = 2_000
MAX_CLARIFICATION_QUESTIONS = 200
MAX_PREVIEW_TABLES = 100
MAX_UPLOAD_BODY_BYTES = 48 * 1024 * 1024
MAX_UPLOAD_FILE_BYTES = 25 * 1024 * 1024
MAX_UPLOAD_TOTAL_BYTES = 40 * 1024 * 1024
MAX_UPLOAD_FILES = 20
MAX_UPLOAD_CONFIG_BYTES = 1024 * 1024
SUPPORTED_UPLOAD_EXTENSIONS = {".csv", ".tsv", ".xlsx"}
UPLOAD_LIMITS = {
    "max_file_mib": 25,
    "max_total_file_mib": 40,
    "max_xlsx_uncompressed_mib": 256,
    "max_total_xlsx_uncompressed_mib": 512,
    "max_rows": 500_000,
    "max_total_rows": 1_000_000,
    "max_columns": 2_000,
    "max_aggregate_keys": 25_000,
    "max_output_rows": 1_000,
}
MAX_WORKER_THREADS = 32
MAX_CONCURRENT_UPLOADS = 1
HTTP_REQUEST_TIMEOUT_SECONDS = 30
HTTP_HEADER_TOTAL_TIMEOUT_SECONDS = 15
HTTP_BODY_TOTAL_TIMEOUT_SECONDS = 120
MAX_UPLOAD_PROCESSING_SECONDS = 60
MAX_MULTIPART_PART_HEADER_BYTES = 16 * 1024
MAX_MULTIPART_PARTS = MAX_UPLOAD_FILES + 1  # file parts plus one optional config part
MAX_MULTIPART_DELIMITERS = MAX_MULTIPART_PARTS + 1  # include the closing delimiter
UPLOAD_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_UPLOADS)
SESSION_HEADER = "X-EKBI-Session"


def _request_host_allowed(value: str, server_port: int) -> bool:
    """Accept loopback preview hosts and the platform's port-prefixed proxy host."""
    if not isinstance(value, str) or not value or len(value) > 255 or value.strip() != value:
        return False
    if any(not character.isprintable() for character in value):
        return False
    try:
        parsed = urlsplit("//" + value)
        hostname = parsed.hostname.casefold() if parsed.hostname else ""
        port = parsed.port
    except ValueError:
        return False
    if parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
        return False
    if hostname in {"localhost", "127.0.0.1", "::1"}:
        return port in {None, server_port}
    preview_host = re.fullmatch(
        rf"{re.escape(str(server_port))}-[a-z0-9-]+\.e2b\.app", hostname,
    )
    return bool(preview_host and port in {None, 443})
CHART_REQUEST = re.compile(r"\b(?:chart|charts|graph|graphs|plot|plots|visuali[sz]e|visuali[sz]ation|draw)\b", re.IGNORECASE)
RECOMMENDATION_REQUEST = re.compile(
    r"\b(?:recommend(?:ation|ations|ed)?|what should (?:i|we)|should (?:i|we)|"
    r"what do (?:i|we) do|next steps|action plan|what actions?|review actions?|"
    r"suggest(?:ion|ions|ed)? actions?|how should)\b",
    re.IGNORECASE,
)
SESSION_STORE = EphemeralSessionStore(analyze_demo)


def _generate_session_interpretation(
    session: Any, context: dict[str, Any], *, allow_operator_fallback: bool,
) -> tuple[str, dict[str, Any] | None]:
    """Use the current tab's decrypted key transiently, or an allowed demo fallback."""
    stored = SESSION_STORE.customer_openai_ciphertext(session.token)
    if stored is None:
        return "unavailable", None
    encrypted_key, model = stored
    if encrypted_key is None:
        if allow_operator_fallback:
            return generative_ai.generate_interpretation(context)
        return "not_configured", None
    try:
        api_key = credential_vault.decrypt_api_key(session.token, encrypted_key)
    except credential_vault.CredentialStoreError:
        return "unavailable", None
    try:
        return generative_ai.generate_interpretation(context, api_key=api_key, model=model)
    finally:
        # Python strings cannot be reliably zeroized; keep the clear key's lifetime
        # limited to this server-side call and never store or log it.
        del api_key


def _safe_upload_name(raw_name: str) -> tuple[str, str]:
    """Return a bounded display basename and conservative on-disk basename."""
    basename = PurePosixPath(str(raw_name).replace("\\", "/")).name
    display = "".join(character for character in basename if character.isprintable()).strip()
    if not display or display in {".", ".."}:
        raise InputError("Each uploaded file needs a valid filename.")
    display = display[:180]
    extension = Path(display).suffix.casefold()
    if extension not in SUPPORTED_UPLOAD_EXTENSIONS:
        raise InputError(f"{display!r}: supported upload formats are .csv, .tsv, and .xlsx.")
    safe_name = re.sub(r"[^A-Za-z0-9._ -]", "_", display).strip(" .")
    if not safe_name or Path(safe_name).suffix.casefold() not in SUPPORTED_UPLOAD_EXTENSIONS:
        raise InputError("An uploaded filename could not be safely normalized.")
    return display, safe_name


def _parse_upload_multipart(content_type: str, body: bytes) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if not content_type or len(content_type) > 512 or "\r" in content_type or "\n" in content_type:
        raise InputError("Upload must use a valid multipart/form-data request.")
    if not content_type.casefold().startswith("multipart/form-data"):
        raise InputError("Upload must use multipart/form-data.")
    try:
        header_bytes = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1")
        header_message = BytesParser(policy=EMAIL_POLICY).parsebytes(header_bytes)
    except (UnicodeEncodeError, ValueError) as exc:
        raise InputError("Upload multipart headers could not be parsed safely.") from exc
    if header_message.get_content_type().casefold() != "multipart/form-data":
        raise InputError("Upload must use multipart/form-data.")
    boundary = header_message.get_boundary()
    if not isinstance(boundary, str):
        raise InputError("Upload multipart boundary is missing or invalid.")
    try:
        boundary_bytes = boundary.encode("ascii")
    except UnicodeEncodeError as exc:
        raise InputError("Upload multipart boundary must use printable ASCII.") from exc
    if (
        not boundary_bytes or len(boundary_bytes) > 70
        or boundary_bytes[-1:] == b" "
        or any(byte < 32 or byte > 126 for byte in boundary_bytes)
    ):
        raise InputError("Upload multipart boundary is invalid or exceeds 70 characters.")

    # Bound MIME object creation before asking email.parser to materialize parts.
    delimiter_pattern = re.compile(
        rb"(?m)^--" + re.escape(boundary_bytes) + rb"(?P<closing>--)?[ \t]*\r?$"
    )
    delimiter_count = 0
    opening_count = 0
    closing_seen = False
    for match in delimiter_pattern.finditer(body):
        delimiter_count += 1
        if delimiter_count > MAX_MULTIPART_DELIMITERS:
            raise InputError(f"Upload contains more than {MAX_MULTIPART_PARTS} multipart fields.")
        is_closing = match.group("closing") is not None
        after_boundary = match.end()
        has_crlf = match.group(0).endswith(b"\r") and body[after_boundary:after_boundary + 1] == b"\n"
        if not has_crlf and not (is_closing and after_boundary == len(body)):
            raise InputError("Upload contains a malformed multipart boundary line.")
        if is_closing:
            if closing_seen or opening_count == 0:
                raise InputError("Upload multipart closing boundary is invalid.")
            closing_seen = True
            continue
        if closing_seen:
            raise InputError("Upload contains multipart fields after its closing boundary.")
        opening_count += 1
        if opening_count > MAX_MULTIPART_PARTS:
            raise InputError(f"Upload contains more than {MAX_MULTIPART_PARTS} multipart fields.")
        header_start = after_boundary + 1
        header_end = body.find(
            b"\r\n\r\n", header_start,
            header_start + MAX_MULTIPART_PART_HEADER_BYTES + 4,
        )
        if header_end < 0:
            raise InputError(
                f"Upload part headers are malformed or exceed {MAX_MULTIPART_PART_HEADER_BYTES:,} bytes."
            )
    if opening_count == 0 or not closing_seen:
        raise InputError("Upload multipart body is missing a valid opening or closing boundary.")

    try:
        envelope = header_bytes + body
        message = BytesParser(policy=EMAIL_POLICY).parsebytes(envelope)
    except (UnicodeEncodeError, ValueError) as exc:
        raise InputError("Upload multipart body could not be parsed safely.") from exc
    if message.get_content_type().casefold() != "multipart/form-data" or not message.is_multipart():
        raise InputError("Upload must contain multipart form fields.")

    files: list[dict[str, Any]] = []
    config: dict[str, Any] = {}
    config_seen = False
    total_bytes = 0
    for part in message.iter_parts():
        if part.get_content_disposition() != "form-data":
            continue
        field_name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        payload = part.get_payload(decode=True)
        if payload is None:
            payload = b""
        if field_name == "files" and filename is not None:
            if len(files) >= MAX_UPLOAD_FILES:
                raise InputError(f"Select no more than {MAX_UPLOAD_FILES} files in one inspection.")
            display_name, safe_name = _safe_upload_name(filename)
            if not payload:
                raise InputError(f"{display_name!r}: empty files cannot be inspected.")
            if len(payload) > MAX_UPLOAD_FILE_BYTES:
                raise InputError(f"{display_name!r}: exceeds the {MAX_UPLOAD_FILE_BYTES // (1024 * 1024)} MiB per-file preview limit.")
            total_bytes += len(payload)
            if total_bytes > MAX_UPLOAD_TOTAL_BYTES:
                raise InputError(f"Selected files exceed the {MAX_UPLOAD_TOTAL_BYTES // (1024 * 1024)} MiB total preview limit.")
            files.append({"display_name": display_name, "safe_name": safe_name, "content": payload})
        elif field_name == "config" and filename is None:
            if config_seen:
                raise InputError("Upload contains more than one configuration field.")
            config_seen = True
            if len(payload) > MAX_UPLOAD_CONFIG_BYTES:
                raise InputError("Upload configuration is too large.")
            try:
                decoded = json.loads(payload.decode("utf-8")) if payload else {}
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise InputError("Upload configuration must be valid UTF-8 JSON.") from exc
            if not isinstance(decoded, dict):
                raise InputError("Upload configuration must be a JSON object.")
            config = decoded
        elif field_name not in {None, ""}:
            raise InputError("Upload contained an unsupported form field.")

    if not files:
        raise InputError("Choose at least one CSV, TSV, or XLSX file to inspect.")
    return files, config


def _materialize_uploads(files: list[dict[str, Any]], directory: Path) -> tuple[list[Path], dict[str, str]]:
    name_counts = Counter(item["safe_name"] for item in files)
    paths: list[Path] = []
    display_names: dict[str, str] = {}
    for index, item in enumerate(files, start=1):
        safe_name = item["safe_name"]
        stored_name = f"{index:02d}-{safe_name}" if name_counts[safe_name] > 1 else safe_name
        path = directory / stored_name
        path.write_bytes(item["content"])
        paths.append(path)
        display_names[stored_name] = item["display_name"]
    return paths, display_names


def _header_row_from_config(config: dict[str, Any]) -> int:
    value = config.get("header_row", 1)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 10_000:
        raise InputError("Header row must be a whole number from 1 to 10,000.")
    return value


def _add_inspection_display_names(inspection: dict[str, Any], display_names: dict[str, str]) -> dict[str, Any]:
    for table in inspection.get("tables", []):
        if not isinstance(table, dict):
            continue
        stored_name = str(table.get("table_id", "")).split("::", 1)[0]
        table["display_name"] = display_names.get(stored_name, table.get("source_file", stored_name))
        headers = table.get("headers", [])
        table["mapping_catalog"] = {
            role: {
                "fields": list(ROLE_ALIASES[role]),
                "suggestions": map_fields(headers, role),
            }
            for role in ROLES
        }
    inspection["files"] = sorted(display_names.values())
    for index, question in enumerate(inspection.get("clarification_questions", []), start=1):
        if isinstance(question, dict):
            question["answer_key"] = f"q{index}"
    return inspection


def _inspect_upload(files: list[dict[str, Any]], config: dict[str, Any]) -> dict[str, Any]:
    unknown_config = set(config) - {"header_row"}
    if unknown_config:
        raise InputError("Inspection accepts only the header_row option; KPI and report settings are not supported in this phase.")
    header_row = _header_row_from_config(config)
    with tempfile.TemporaryDirectory(prefix="ekbi-preview-inspect-") as temporary:
        directory = Path(temporary)
        paths, display_names = _materialize_uploads(files, directory)
        path_strings = [str(path) for path in paths]
        sources, _ = discover_sources(
            path_strings,
            header_row=header_row,
            max_file_mib=UPLOAD_LIMITS["max_file_mib"],
            max_xlsx_uncompressed_mib=UPLOAD_LIMITS["max_xlsx_uncompressed_mib"],
            max_total_file_mib=UPLOAD_LIMITS["max_total_file_mib"],
            max_total_xlsx_uncompressed_mib=UPLOAD_LIMITS["max_total_xlsx_uncompressed_mib"],
            max_rows=UPLOAD_LIMITS["max_rows"],
            max_columns=UPLOAD_LIMITS["max_columns"],
        )
        if len(sources) > MAX_PREVIEW_TABLES:
            raise InputError(f"This preview can inspect at most {MAX_PREVIEW_TABLES} tables or worksheets per request.")
        inspection = inspect_paths(
            path_strings,
            header_row=header_row,
            max_file_mib=UPLOAD_LIMITS["max_file_mib"],
            max_xlsx_uncompressed_mib=UPLOAD_LIMITS["max_xlsx_uncompressed_mib"],
            max_total_file_mib=UPLOAD_LIMITS["max_total_file_mib"],
            max_total_xlsx_uncompressed_mib=UPLOAD_LIMITS["max_total_xlsx_uncompressed_mib"],
            max_rows=UPLOAD_LIMITS["max_rows"],
            max_total_rows=UPLOAD_LIMITS["max_total_rows"],
            max_columns=UPLOAD_LIMITS["max_columns"],
        )
        tables = inspection.get("tables", [])
        questions = inspection.get("clarification_questions", [])
        if len(tables) > MAX_PREVIEW_TABLES:
            raise InputError(f"This preview can inspect at most {MAX_PREVIEW_TABLES} tables or worksheets per request.")
        if len(questions) > MAX_CLARIFICATION_QUESTIONS:
            raise InputError(f"This preview can return at most {MAX_CLARIFICATION_QUESTIONS} clarification questions per request; split the input files.")
        inspection.setdefault("limits_applied", {})["max_processing_seconds"] = MAX_UPLOAD_PROCESSING_SECONDS
        return _add_inspection_display_names(inspection, display_names)


def _analysis_upload_signature_from_source(source: Any) -> tuple[Any, ...]:
    file_format = "xlsx" if source.xlsx else ("tsv" if source.sheet_name == "TSV" else "csv")
    return (
        source.table_id,
        file_format,
        source.sheet_name,
        source.visibility,
        source.header_row,
        tuple(source.headers),
    )


def _analysis_upload_signature_from_inspection(table: dict[str, Any]) -> tuple[Any, ...]:
    return (
        table.get("table_id"),
        table.get("format"),
        table.get("sheet_name"),
        table.get("visibility"),
        table.get("header_row_1_based"),
        tuple(table.get("headers", [])),
    )


def _analyze_upload(
    files: list[dict[str, Any]],
    request_config: dict[str, Any],
    inspection: dict[str, Any],
) -> dict[str, Any]:
    """Analyze a freshly reselected copy after strict role/mapping/definition review."""
    engine_config, review = prepare_analysis_config(
        inspection, request_config, upload_limits=UPLOAD_LIMITS,
    )
    header_row = engine_config["header_row"]
    with tempfile.TemporaryDirectory(prefix="ekbi-preview-analysis-") as temporary:
        directory = Path(temporary)
        paths, display_names = _materialize_uploads(files, directory)
        path_strings = [str(path) for path in paths]
        sources, _ = discover_sources(
            path_strings,
            header_row=header_row,
            max_file_mib=UPLOAD_LIMITS["max_file_mib"],
            max_xlsx_uncompressed_mib=UPLOAD_LIMITS["max_xlsx_uncompressed_mib"],
            max_total_file_mib=UPLOAD_LIMITS["max_total_file_mib"],
            max_total_xlsx_uncompressed_mib=UPLOAD_LIMITS["max_total_xlsx_uncompressed_mib"],
            max_rows=UPLOAD_LIMITS["max_rows"],
            max_columns=UPLOAD_LIMITS["max_columns"],
        )
        if len(sources) > MAX_PREVIEW_TABLES:
            raise InputError(f"This preview can analyze at most {MAX_PREVIEW_TABLES} tables or worksheets per request.")
        expected_tables = inspection.get("tables", [])
        expected_by_id = {
            str(item.get("table_id")): _analysis_upload_signature_from_inspection(item)
            for item in expected_tables if isinstance(item, dict)
        }
        actual_by_id = {
            source.table_id: _analysis_upload_signature_from_source(source)
            for source in sources
        }
        if set(expected_by_id) != set(actual_by_id) or any(
            expected_by_id[table_id] != actual_by_id[table_id]
            for table_id in expected_by_id.keys() & actual_by_id.keys()
        ):
            raise InputError(
                "The reselected files do not match this tab's inspection (table names, sheets, headers, visibility, or header row changed). "
                "Inspect the files again and reconfirm roles, mappings, and definitions."
            )
        if sorted(display_names.values()) != sorted(inspection.get("files", [])):
            raise InputError("The reselected file names differ from the current inspection. Inspect them again before analysis.")
        discovered_rows = count_rows_with_limit(sources, UPLOAD_LIMITS["max_total_rows"])
        expected_rows = inspection.get("run_resource_usage", {}).get("discovered_data_rows_preflighted")
        if expected_rows is not None and discovered_rows != expected_rows:
            raise InputError("The reselected files contain a different number of data rows from the inspected sources. Inspect them again before analysis.")

        report = analyze_files(path_strings, engine_config)
        report.setdefault("run_limits_applied", {})["max_processing_seconds"] = MAX_UPLOAD_PROCESSING_SECONDS
        return customer_analysis_payload(report, review, display_names=display_names)


def _metric(module: dict[str, Any], metric_id: str) -> dict[str, Any] | None:
    for item in module.get("metrics", []):
        if item.get("id") == metric_id:
            return item
    return None


def _value(module: dict[str, Any], metric_id: str, default: str = "Not available") -> str:
    item = _metric(module, metric_id)
    if not item or item.get("value") is None:
        return default
    return str(item["value"])


def _money(value: Any) -> str:
    try:
        amount = Decimal(str(value))
        if not amount.is_finite():
            return str(value)
        formatted = f"{amount:,.2f}".replace(",", " ").replace(".", ",")
        return f"R {formatted}"
    except (InvalidOperation, TypeError, ValueError):
        return str(value)


def _card(module: dict[str, Any], metric_id: str, label: str | None = None, sub: str = "") -> dict[str, str] | None:
    item = _metric(module, metric_id)
    if not item or item.get("value") is None:
        return None
    unit = str(item.get("unit", ""))
    value = str(item["value"])
    if unit.casefold() == "zar":
        value = _money(value)
    elif unit.casefold() == "percent":
        value = f"{value}%"
    elif unit:
        value = f"{value} {unit}"
    return {
        "label": label or str(item.get("label", metric_id)),
        "value": value,
        "sub": sub or str(item.get("formula", "")),
    }


def _evidence(items: list[dict[str, Any] | None]) -> list[str]:
    result = []
    for item in items:
        if not item:
            continue
        fields = ", ".join(item.get("source_fields", [])) or "not specified"
        tables = ", ".join(item.get("source_tables", [])) or "bundled demo source"
        formula = item.get("formula", "")
        result.append(f"{item.get('label', item.get('id'))}: {formula} · fields: {fields} · source: {tables}")
    return result


def _module_caveats(module: dict[str, Any], limit: int = 3) -> list[str]:
    return [str(item) for item in module.get("limitations", [])[:limit]]


def _chart_number(value: Any) -> float:
    try:
        number = Decimal(str(value))
        return float(number) if number.is_finite() else 0.0
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return 0.0


def _month_label(value: Any) -> str:
    try:
        return datetime.strptime(str(value), "%Y-%m").strftime("%b %Y")
    except (TypeError, ValueError):
        return str(value)


def _bar_chart(title: str, labels: list[str], series: list[tuple[str, list[Any]]], unit: str, caption: str) -> dict[str, Any]:
    return {
        "kind": "bar",
        "title": title,
        "labels": labels,
        "series": [{"name": name, "values": [_chart_number(value) for value in values]} for name, values in series],
        "unit": unit,
        "caption": caption,
    }


def _pie_chart(title: str, labels: list[str], values: list[Any], unit: str, caption: str) -> dict[str, Any]:
    return {
        "kind": "pie",
        "title": title,
        "labels": labels,
        "values": [_chart_number(value) for value in values],
        "unit": unit,
        "caption": caption,
    }


def _sales_charts(modules: dict[str, Any], question: str, context_only: bool) -> list[dict[str, Any]]:
    sales = modules.get("sales", {})
    segments = sales.get("segments", {})
    text = question.casefold()
    if "customer" in text:
        rows = segments.get("sales_by_customer", [])
        labels = [str(row.get("label", "Customer")) for row in rows]
        values = [row.get("net_sales", 0) for row in rows]
        axis_title = "Net sales by masked customer"
        pie_title = "Customer sales mix"
    elif any(word in text for word in ("product", "sku")):
        rows = segments.get("sales_by_product", [])
        labels = [str(row.get("label", "Product")) for row in rows]
        values = [row.get("net_sales", 0) for row in rows]
        axis_title = "Net sales by masked product"
        pie_title = "Product sales mix"
    elif any(word in text for word in ("margin", "gross profit", "profitability")):
        rows = segments.get("profitability_by_category", [])
        labels = [str(row.get("category", "Category")) for row in rows]
        values = [row.get("gross_profit", 0) for row in rows]
        sales_values = [row.get("net_sales_ex_vat", 0) for row in rows]
        if rows:
            caption = "Transaction-time gross profit and net sales by category; values use the confirmed synthetic population."
            return [
                _bar_chart("Gross profit and sales by category", labels, [
                    ("Gross profit", values), ("Net sales", sales_values),
                ], "ZAR", caption),
                _pie_chart("Gross profit mix by category", labels, values, "ZAR", "Each slice is one category's share of total positive gross profit."),
            ]
        rows = segments.get("sales_by_category", [])
        labels = [str(row.get("label", "Category")) for row in rows]
        values = [row.get("net_sales", 0) for row in rows]
        axis_title = "Net sales by category"
        pie_title = "Category sales mix"
    elif any(word in text for word in ("category", "mix")):
        rows = segments.get("sales_by_category", [])
        labels = [str(row.get("label", "Category")) for row in rows]
        values = [row.get("net_sales", 0) for row in rows]
        axis_title = "Net sales by category"
        pie_title = "Category sales mix"
    else:
        rows = segments.get("sales_by_month", [])
        labels = [_month_label(row.get("month")) for row in rows]
        values = [row.get("sales_value", 0) for row in rows]
        categories = segments.get("sales_by_category", [])
        pie_labels = [str(row.get("label", "Category")) for row in categories]
        pie_values = [row.get("net_sales", 0) for row in categories]
        note = "Observed demo sales by month; the bar chart is historical and is not a forecast."
        pie_note = "Each slice is one category's share of synthetic net sales."
        if context_only:
            note = "Context only: two historical synthetic sales months; this does not answer or forecast the question."
            pie_note = "Context only: synthetic sales mix, not an answer to the unsupported question."
        monthly_chart = _bar_chart("Monthly net sales", labels, [("Net sales", values)], "ZAR", note)
        if not context_only and "month" in text and "net sales" in text:
            return [monthly_chart]
        return [
            monthly_chart,
            _pie_chart("Sales mix by category", pie_labels, pie_values, "ZAR", pie_note),
        ]

    if not rows:
        labels, values = ["No segment data"], [0]
    caption = "Masked labels; values come from the current synthetic sales report."
    pie_caption = "Shares are calculated from the displayed synthetic sales values."
    if context_only:
        caption = "Context only: synthetic data; this does not answer or forecast the question."
        pie_caption = "Context only: synthetic sales mix, not an answer to the unsupported question."
    return [
        _bar_chart(axis_title, labels, [("Net sales" if "profit" not in axis_title.casefold() else "Gross profit", values)], "ZAR", caption),
        _pie_chart(pie_title, labels, values, "ZAR", pie_caption),
    ]


def _build_charts(module_key: str, report: dict[str, Any], question: str = "", context_only: bool = False) -> list[dict[str, Any]]:
    modules = report.get("modules", {})
    if context_only or module_key in {"unknown", "unsupported"}:
        return _sales_charts(modules, "", context_only=True)

    if module_key == "sales":
        return _sales_charts(modules, question, context_only=False)

    if module_key == "inventory":
        rows = modules.get("inventory", {}).get("segments", {}).get("stock_status", [])
        labels = [str(row.get("label", "SKU")) for row in rows]
        on_hand = [row.get("quantity_on_hand", row.get("quantity", 0)) for row in rows]
        reorder = [row.get("reorder_level", 0) for row in rows]
        counts = Counter(str(row.get("status", "Unclassified")) for row in rows)
        return [
            _bar_chart("On-hand units vs reorder point", labels, [
                ("On hand", on_hand), ("Reorder point", reorder),
            ], "units", "One masked synthetic snapshot; compare physical counts before ordering."),
            _pie_chart("Stock status by SKU count", list(counts), list(counts.values()), "records", "Counts of masked SKU records in the selected snapshot; not stock value."),
        ]

    if module_key == "supplier":
        module = modules.get("supplier", {})
        rows = module.get("segments", {}).get("supplier_delivery_scorecard", [])
        metric_item = _metric(module, "supplier_on_time_delivery_percent")
        on_time = metric_item.get("numerator", 0) if metric_item else 0
        denominator = metric_item.get("denominator", 0) if metric_item else 0
        late = max(0, denominator - on_time)
        labels = [str(row.get("label", "Supplier")) for row in rows]
        rates = [row.get("on_time_rate_percent", 0) for row in rows]
        return [
            _bar_chart("On-time delivery by masked supplier", labels, [("On time", rates)], "percent", "Eligible received POs only; small samples are not a guarantee of future performance."),
            _pie_chart("Eligible deliveries: on time vs late", ["On time", "Late"], [on_time, late], "orders", f"Based on {denominator} received POs with both dates; missing-date orders are excluded."),
        ]

    if module_key == "financial":
        rows = modules.get("financial", {}).get("segments", {}).get("budget_variance_by_period_category", [])
        labels = [f"{_month_label(row.get('period'))} · {row.get('category', 'Category')} · {row.get('department', 'Department')}" for row in rows]
        actual = [row.get("actual", 0) for row in rows]
        budget = [row.get("budget", 0) for row in rows]
        return [
            _bar_chart("Actual vs budget by period and category", labels, [("Actual", actual), ("Budget", budget)], "ZAR", "Segments are shown at period/category/department grain to avoid combining unlike budget keys."),
            _pie_chart("Actual expense mix", labels, actual, "ZAR", "Pie slices show positive amounts only; zero/negative adjustments remain in the data table and are not part-to-whole shares."),
        ]

    if module_key == "business_performance":
        module = modules.get("business_performance", {})
        segments = module.get("segments", {})
        text = question.casefold()
        if any(word in text for word in ("stock", "zero stock", "stockout", "out of stock")):
            rows = segments.get("stock_sales_comparison", [])
            labels = [str(row.get("product", "Product")) for row in rows]
            units_sold = [row.get("recorded_sales_quantity", 0) for row in rows]
            stock = [row.get("selected_stock_quantity", 0) for row in rows]
            counts = Counter(str(row.get("stock_observation", "Unclassified")) for row in rows)
            return [
                _bar_chart("Sales units vs snapshot stock", labels, [("Sales units in selected month", units_sold), ("Units at snapshot", stock)], "units", "Different time bases: sales period vs one snapshot. This is overlap only, not proof of lost sales."),
                _pie_chart("Snapshot stock observation by product count", list(counts), list(counts.values()), "products", "Count of products by snapshot observation; not sales share."),
            ]
        rows = segments.get("monthly_business_performance", [])
        labels = [_month_label(row.get("month")) for row in rows]
        sales = [row.get("net_sales_ex_vat", 0) for row in rows]
        operating = [row.get("simplified_operating_result", 0) for row in rows]
        gross_profit = [row.get("gross_profit", 0) for row in rows]
        return [
            _bar_chart("Monthly net sales and simplified operating result", labels, [("Net sales", sales), ("Operating result", operating)], "ZAR", "Observed monthly values; simplified result is not statutory profit or cash flow."),
            _pie_chart("Gross profit mix by month", labels, gross_profit, "ZAR", "Each slice is one month's share of positive gross profit in the selected synthetic period."),
        ]

    if module_key == "executive_reporting":
        business = modules.get("business_performance", {}).get("segments", {}).get("monthly_business_performance", [])
        labels = [_month_label(row.get("month")) for row in business]
        sales = [row.get("net_sales_ex_vat", 0) for row in business]
        operating = [row.get("simplified_operating_result", 0) for row in business]
        categories = modules.get("sales", {}).get("segments", {}).get("sales_by_category", [])
        return [
            _bar_chart("Monthly sales and operating result", labels, [("Net sales", sales), ("Operating result", operating)], "ZAR", "Observed synthetic demo values; operating result is simplified and the overall report is partial."),
            _pie_chart("Sales mix by category", [str(row.get("label", "Category")) for row in categories], [row.get("net_sales", 0) for row in categories], "ZAR", "Each slice is one category's share of the synthetic demo sales total."),
        ]

    return _sales_charts(modules, "", context_only=True)


def _classify(question: str) -> str:
    text = question.casefold()
    unsupported_signals = (
        "forecast", "predict", "prediction", "projection", "projected",
        "will sales", "will we", "next year", "next month", "in the future",
    )
    if any(signal in text for signal in unsupported_signals):
        return "unsupported"
    if any(word in text for word in ("business performance", "cross-module", "sales to stock", "stock to sales", "product comparison", "sales and inventory")):
        return "business_performance"
    if any(word in text for word in ("inventory", "stock", "reorder", "out of stock", "available")):
        return "inventory"
    if any(word in text for word in ("supplier", "vendor", "procurement", "purchase order", "purchase orders", "delivery", "lead time", "on time", "on-time")):
        return "supplier"
    if any(word in text for word in (
        "gross profit", "gross margin", "sales", "revenue", "order", "orders", "margin",
        "discount", "return", "october", "november", "month", "category", "product",
        "customer", "sku", "units sold", "mix",
    )):
        return "sales"
    if any(word in text for word in ("budget", "expense", "financial", "finance", "operating result", "operating profit", "profit")):
        return "financial"
    if any(word in text for word in ("summary", "summarize", "overall", "executive", "performance", "what can you", "help")):
        return "executive_reporting"
    if RECOMMENDATION_REQUEST.search(question):
        return "executive_reporting"
    return "unknown"


def _wants_charts(question: str) -> bool:
    return bool(CHART_REQUEST.search(question))


def _asks_recommendations(question: str) -> bool:
    return bool(RECOMMENDATION_REQUEST.search(question))


def _report_actions_for(report: dict[str, Any], module_key: str) -> list[dict[str, Any]]:
    """Return exact report-generated review actions, optionally scoped to a module."""
    executive = report.get("modules", {}).get("executive_reporting", {})
    actions = executive.get("actions", []) if isinstance(executive, dict) else []
    if not isinstance(actions, list):
        return []
    module_labels = {
        "sales": "Sales Intelligence",
        "inventory": "Inventory Intelligence",
        "supplier": "Supplier Intelligence",
        "financial": "Financial Intelligence",
        "business_performance": "Business Performance Intelligence",
    }
    selected_label = module_labels.get(module_key)
    output = []
    for action in actions:
        if not isinstance(action, dict) or not isinstance(action.get("id"), str):
            continue
        sources = action.get("source_modules", [])
        if selected_label and isinstance(sources, list) and selected_label not in sources:
            continue
        output.append({
            "id": str(action["id"]),
            "priority": str(action.get("priority", "Review")),
            "observed_evidence": str(action.get("observed_evidence", "")),
            "interpretation": str(action.get("interpretation", "")),
            "recommended_action": str(action.get("recommended_action", "")),
            "validation_measure": str(action.get("validation_measure", "")),
            "source_modules": [str(item) for item in sources if isinstance(item, str)] if isinstance(sources, list) else [],
        })
        if len(output) == 6:
            break
    return output


def _answer(question: str, report: dict[str, Any]) -> dict[str, Any]:
    chart_requested = _wants_charts(question)
    module_key = _classify(question)
    modules = report.get("modules", {})
    module = modules.get(module_key, {})
    cards: list[dict[str, str]] = []
    evidence: list[str] = []
    caveats: list[str] = []
    title = ""
    status = module.get("status", report.get("status", "not_available"))

    if module_key == "sales":
        title = "Sales Intelligence"
        net = _metric(module, "net_sales_ex_vat")
        change = _metric(module, "month_on_month_change_percent")
        gross_margin = _metric(module, "gross_margin_percent")
        orders = _metric(module, "completed_orders")
        for value in (
            _card(module, "net_sales_ex_vat", "Net sales · ex-VAT", "Confirmed eligible population"),
            _card(module, "month_on_month_change_percent", "Latest comparable-month change", "Observed comparison; not a forecast"),
            _card(module, "completed_orders", "Completed orders", "Distinct order IDs"),
            _card(module, "gross_margin_percent", "Gross margin", "Transaction-time cost basis"),
        ):
            if value:
                cards.append(value)
        segments = module.get("segments", {})
        question_text = question.casefold()
        if "customer" in question_text:
            rows = segments.get("sales_by_customer", [])
            top = max(rows, key=lambda item: _chart_number(item.get("net_sales", 0)), default=None)
            if top:
                response = f"The highest masked customer by net sales in this synthetic demo is {top.get('label')}, at {_money(top.get('net_sales'))} ({top.get('share_percent')}% of sales). Customer identifiers remain masked."
            else:
                response = "Customer-level sales segments are unavailable in the validated report."
            if "margin" in question_text or "profit" in question_text:
                response += " The demo does not provide a customer-level margin calculation."
        elif any(word in question_text for word in ("product", "sku")):
            rows = segments.get("sales_by_product", [])
            top = max(rows, key=lambda item: _chart_number(item.get("net_sales", 0)), default=None)
            if top:
                response = f"The highest masked product by net sales in this synthetic demo is {top.get('label')}, at {_money(top.get('net_sales'))} ({top.get('share_percent')}% of sales). Product identifiers remain masked."
            else:
                response = "Product-level sales segments are unavailable in the validated report."
            if "margin" in question_text or "profit" in question_text:
                response += " The displayed product segment is sales-only; product-level margin is not established by this demo."
        elif "category" in question_text and ("margin" in question_text or "profit" in question_text):
            rows = segments.get("profitability_by_category", [])
            if "margin" in question_text:
                top = max(rows, key=lambda item: _chart_number(item.get("gross_margin_percent", 0)), default=None)
                if top:
                    response = f"The highest gross-margin category in this synthetic demo is {top.get('category')} at {top.get('gross_margin_percent')}%. This uses the supplied transaction-time cost basis."
                else:
                    response = "Category gross-margin detail is unavailable in the validated report."
            else:
                top = max(rows, key=lambda item: _chart_number(item.get("gross_profit", 0)), default=None)
                if top:
                    response = f"The highest gross-profit category in this synthetic demo is {top.get('category')} at {_money(top.get('gross_profit'))}."
                else:
                    response = "Category gross-profit detail is unavailable in the validated report."
        elif "category" in question_text:
            rows = segments.get("sales_by_category", [])
            top = max(rows, key=lambda item: _chart_number(item.get("net_sales", 0)), default=None)
            response = (
                f"The highest-sales category in this synthetic demo is {top.get('label')} at {_money(top.get('net_sales'))} ({top.get('share_percent')}% of net sales)."
                if top else "Category-level sales detail is unavailable in the validated report."
            )
        else:
            monthly = segments.get("sales_by_month", [])
            monthly_text = "; ".join(
                f"{_month_label(item['month'])}: {_money(item['sales_value'])}"
                for item in monthly
            )
            if monthly_text:
                response = f"The synthetic demo reports net sales of {_money(_value(module, 'net_sales_ex_vat'))} ex-VAT across {_value(module, 'completed_orders')} completed orders. Monthly sales were {monthly_text}. The latest comparable-month change is {_value(module, 'month_on_month_change_percent')}%."
            else:
                response = f"The synthetic demo reports net sales of {_money(_value(module, 'net_sales_ex_vat'))} ex-VAT. A month comparison is unavailable from the validated report."
        evidence = _evidence([net, change, orders, gross_margin])
        caveats = _module_caveats(module)
    elif module_key == "inventory":
        title = "Inventory Intelligence"
        ids = ("stock_value_at_cost", "out_of_stock_sku_count", "at_or_below_reorder_count", "above_reorder_count")
        labels = ("Stock value at cost", "Out-of-stock records", "At/below reorder", "Above reorder")
        for metric_id, label in zip(ids, labels):
            value = _card(module, metric_id, label)
            if value:
                cards.append(value)
        statuses = module.get("segments", {}).get("stock_status", [])
        flagged = [item for item in statuses if item.get("status") in {"out of stock", "at/below reorder"}]
        if flagged:
            records = "; ".join(
                f"masked record {index}: {item.get('quantity')} units ({item.get('status')})"
                for index, item in enumerate(flagged[:5], start=1)
            )
            response = (
                "These are anonymized display ordinals, not source SKU or location identifiers; "
                "the preview does not provide a lookup back to the source IDs. "
                f"The {module.get('data_quality', {}).get('snapshot_date', 'selected')} demo snapshot includes these records to review: {records}. "
                "Confirm physical counts and open purchase orders before deciding quantities."
            )
        else:
            response = f"The demo reports {_money(_value(module, 'stock_value_at_cost'))} stock at cost and {_value(module, 'out_of_stock_sku_count')} out-of-stock record(s)."
        evidence = _evidence([_metric(module, metric_id) for metric_id in ids])
        caveats = _module_caveats(module)
    elif module_key == "supplier":
        title = "Supplier Intelligence"
        on_time = _metric(module, "supplier_on_time_delivery_percent")
        received = _metric(module, "received_purchase_orders")
        lead = _metric(module, "average_supplier_lead_time_days")
        for value in (
            _card(module, "supplier_on_time_delivery_percent", "On-time delivery", "Received POs with both promised and actual dates"),
            _card(module, "received_purchase_orders", "Received purchase orders", "Distinct PO IDs"),
            _card(module, "average_supplier_lead_time_days", "Average lead time", "Calendar days"),
            _card(module, "open_po_value_proxy", "Open PO value proxy", "Source PO value; not a paid liability"),
        ):
            if value:
                cards.append(value)
        numerator = on_time.get("numerator") if on_time else None
        denominator = on_time.get("denominator") if on_time else None
        if numerator is not None and denominator is not None:
            response = f"The synthetic demo shows {numerator} of {denominator} eligible received POs delivered on time ({_value(module, 'supplier_on_time_delivery_percent')}%). The denominator excludes orders without both dates."
        else:
            response = "The report does not have a complete eligible delivery-date denominator for an on-time rate."
        evidence = _evidence([on_time, received, lead, _metric(module, "open_po_value_proxy")])
        caveats = _module_caveats(module)
    elif module_key == "financial":
        title = "Financial Intelligence"
        variance = _metric(module, "expense_budget_variance_amount")
        percent = _metric(module, "expense_budget_variance_percent")
        actual = _metric(module, "mapped_expense_actuals_ex_vat")
        budget = _metric(module, "budget_total")
        for value in (
            _card(module, "mapped_expense_actuals_ex_vat", "Mapped expense actuals"),
            _card(module, "budget_total", "Budget total"),
            _card(module, "expense_budget_variance_amount", "Variance · actual minus budget"),
            _card(module, "expense_budget_variance_percent", "Variance percent", "Positive means over budget"),
            _card(module, "operating_result_before_nonoperating_and_tax", "Simplified operating result", "Not statutory profit or cash flow"),
        ):
            if value:
                cards.append(value)
        if variance and variance.get("value") is not None:
            direction = "over" if str(variance["value"]).startswith("+") or float(variance["value"]) > 0 else "under"
            response = f"Mapped operating expenses were {_money(_value(module, 'mapped_expense_actuals_ex_vat'))}; the selected budget total was {_money(_value(module, 'budget_total'))}. Actual minus budget is {_money(_value(module, 'expense_budget_variance_amount'))} ({_value(module, 'expense_budget_variance_percent')}%), so the supplied expense population is {direction} budget."
        else:
            response = "Budget variance is unavailable because the report could not establish complete aligned actuals and budget keys."
        evidence = _evidence([actual, budget, variance, percent])
        caveats = _module_caveats(module)
    elif module_key == "business_performance":
        title = "Business Performance Intelligence"
        for value in (
            _card(module, "business_performance_net_sales_ex_vat", "Aligned-period net sales"),
            _card(module, "business_performance_gross_profit", "Gross profit"),
            _card(module, "business_performance_operating_result", "Simplified operating result"),
            _card(module, "products_with_sales_and_zero_stock_at_snapshot", "Products with sales and zero stock"),
            _card(module, "recorded_sales_quantity_for_zero_stock_products", "Units sold for those products"),
        ):
            if value:
                cards.append(value)
        affected = _value(module, "products_with_sales_and_zero_stock_at_snapshot")
        noun = "product" if affected == "1" else "products"
        response = (
            f"For the synthetic comparison, {affected} {noun} had recorded sales in the selected month and zero/negative stock at the selected snapshot. "
            f"Recorded sales quantity for those products was {_value(module, 'recorded_sales_quantity_for_zero_stock_products')} units. This is a cross-period overlap, not proof of lost sales."
        )
        evidence = _evidence([
            _metric(module, "products_with_sales_and_zero_stock_at_snapshot"),
            _metric(module, "recorded_sales_quantity_for_zero_stock_products"),
        ])
        caveats = _module_caveats(module)
    elif module_key == "executive_reporting":
        title = "Executive Reporting"
        cards = [
            {"label": "Net sales · ex-VAT", "value": _money(_value(modules['sales'], 'net_sales_ex_vat')), "sub": "Completed demo sales"},
            {"label": "Gross margin", "value": f"{_value(modules['sales'], 'gross_margin_percent')}%", "sub": "Transaction-time cost basis"},
            {"label": "Stock at cost", "value": _money(_value(modules['inventory'], 'stock_value_at_cost')), "sub": "One dated snapshot"},
            {"label": "Supplier on-time", "value": f"{_value(modules['supplier'], 'supplier_on_time_delivery_percent')}%", "sub": "Eligible received orders only"},
            {"label": "Budget variance", "value": _money(_value(modules['financial'], 'expense_budget_variance_amount')), "sub": "Actual minus budget"},
        ]
        response = (
            f"The bundled synthetic data covers sales, one inventory snapshot, purchase orders, expenses and budgets. "
            f"Net sales were {_money(_value(modules['sales'], 'net_sales_ex_vat'))}; gross margin was {_value(modules['sales'], 'gross_margin_percent')}%; "
            f"supplier on-time delivery was {_value(modules['supplier'], 'supplier_on_time_delivery_percent')}%; and the budget variance was {_money(_value(modules['financial'], 'expense_budget_variance_amount'))} over the selected expense population. "
            "The overall report is partial because a single stock snapshot cannot establish turnover or days on hand."
        )
        evidence = [
            "Figures are read from a fresh `analyze_demo()` report produced by the package's deterministic six-module analysis core.",
            "The included demo files and their definitions are synthetic, not customer data.",
        ]
        caveats = ["The demo has one inventory snapshot and two sales months; it does not establish stock history or a reliable forecast."]
    else:
        title = "Outside demo capabilities" if module_key == "unsupported" else "Clarification needed"
        status = "needs_clarification"
        if module_key == "unsupported":
            response = "This preview reports observed results from synthetic sample data; it cannot forecast or establish causes. It can show the historical sales months and their observed change, which is not a forecast. No future-value chart was generated. Try a supported question or ask for a graph of the observed demo data."
        else:
            response = "I can answer questions about sales, inventory/reorder, suppliers/delivery, finance/budget, cross-module performance, or an overall summary. To see a visual, ask for a chart or graph of one of those topics."
        return {
            "title": title,
            "response": response,
            "cards": [],
            "charts": [],
            "evidence": ["No report metric was selected for this question; no figure was inferred."],
            "caveats": [],
            "status": status,
            "suggestions": [
                "How did November sales compare with October?",
                "Which stock items need a reorder check?",
                "What was the supplier on-time delivery rate?",
                "What was the budget variance?",
                "Summarize overall performance.",
            ],
        }

    charts = _build_charts(module_key, report, question) if chart_requested else []
    if chart_requested and charts:
        response += " I’ve included the requested interactive chart views below; they use the same synthetic report and caveats."

    payload = {
        "title": title,
        "response": response,
        "cards": cards,
        "charts": charts,
        "evidence": evidence,
        "caveats": caveats,
        "status": status,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if _asks_recommendations(question):
        actions = _report_actions_for(report, module_key)
        payload["report_actions"] = actions
        if actions:
            payload["response"] = (
                "The deterministic report includes the review actions below; their wording and observed evidence come from its calculated findings. "
                "They are review prompts, not prescriptions. " + payload["response"]
            )
            payload["evidence"].extend(
                f"{item['id']}: {item['observed_evidence']}" for item in actions[:3]
                if item.get("observed_evidence")
            )
        else:
            payload["response"] = (
                "No report-backed review action is available for this question, so no recommendation has been generated. "
                + payload["response"]
            )
    return payload


def _segment_rows(report: dict[str, Any], module_key: str, segment_key: str) -> list[dict[str, Any]]:
    module = report.get("modules", {}).get(module_key, {})
    rows = module.get("segments", {}).get(segment_key, []) if isinstance(module, dict) else []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _suggestions_for(module_key: str, report: dict[str, Any], question: str = "") -> list[str]:
    """Offer only prompts whose target segment exists in this calculated report."""
    candidates: list[str] = []
    if module_key == "sales":
        months = _segment_rows(report, "sales", "sales_by_month")
        products = _segment_rows(report, "sales", "sales_by_product")
        customers = _segment_rows(report, "sales", "sales_by_customer")
        categories = _segment_rows(report, "sales", "sales_by_category")
        if _metric(report.get("modules", {}).get("sales", {}), "gross_margin_percent"):
            candidates.append("Explain gross margin in plain language.")
        if len(months) > 1:
            candidates.append("Graph monthly net sales.")
        if products:
            candidates.extend(("Which product led net sales?", "Graph product sales."))
        if categories:
            candidates.append("Show sales by category.")
        if customers:
            candidates.append("Which customer contributed most to sales?")
    elif module_key == "inventory":
        if _segment_rows(report, "inventory", "stock_status"):
            candidates.extend(("Which stock items need a reorder check?", "Graph stock levels against reorder points."))
    elif module_key == "supplier":
        if _segment_rows(report, "supplier", "supplier_delivery_scorecard"):
            candidates.extend(("What was the supplier on-time delivery rate?", "Show the supplier delivery scorecard."))
    elif module_key == "financial":
        if _segment_rows(report, "financial", "budget_variance_by_period_category"):
            candidates.extend(("What was the budget variance?", "Break down budget variance by category.", "Graph budget variance."))
    elif module_key == "business_performance":
        if _segment_rows(report, "business_performance", "monthly_business_performance"):
            candidates.extend(("Summarize overall performance.", "Graph monthly sales and operating result."))
        if _segment_rows(report, "business_performance", "stock_sales_comparison"):
            candidates.append("Compare sales with the selected stock snapshot.")
    else:
        candidates = [
            "Explain gross margin in plain language.",
            "What are the report recommendations?",
        ]
        for key, segment in (
            ("sales", "sales_by_month"), ("inventory", "stock_status"),
            ("supplier", "supplier_delivery_scorecard"),
            ("financial", "budget_variance_by_period_category"),
        ):
            if _segment_rows(report, key, segment):
                candidates.extend(_suggestions_for(key, report, question)[:1])
    normal_question = " ".join(question.casefold().split())
    unique = []
    for candidate in candidates:
        normalized = " ".join(candidate.casefold().split())
        if normalized != normal_question and candidate not in unique:
            unique.append(candidate)
        if len(unique) == 3:
            break
    return unique


def _routed_evidence(result: dict[str, Any]) -> list[str]:
    evidence = result.get("evidence", {})
    if not isinstance(evidence, dict):
        return []
    lines: list[str] = []
    metric = evidence.get("metric")
    if isinstance(metric, dict):
        fields = ", ".join(str(item) for item in metric.get("source_fields", []) if item)
        tables = ", ".join(str(item) for item in metric.get("source_tables", []) if item)
        formula = str(metric.get("formula") or "report-grounded metric")
        grain = str(metric.get("aggregation_grain") or "report-defined grain")
        lines.append(f"{metric.get('label', 'Metric')}: {formula}; fields: {fields or 'not stated'}; source: {tables or 'current report'}; grain: {grain}.")
    if evidence.get("period"):
        lines.append(f"Selected report period: {evidence['period']}.")
    if evidence.get("segment_id"):
        row_count = evidence.get("rows_available", 1)
        lines.append(f"Detail came from the calculated {evidence['segment_id']} segment ({row_count} matching row(s)); no source row was inferred.")
    return lines


def _apply_question_result(payload: dict[str, Any], result: dict[str, Any], question: str) -> dict[str, Any]:
    """Use the existing report router for clarifications and period-aware follow-ups."""
    route = result.get("route", {})
    status = result.get("status", "not_available")
    payload["question_status"] = status
    payload["route"] = route
    if _classify(question) == "unsupported":
        return payload
    if status == "needs_clarification":
        payload.update({
            "title": "Clarification needed",
            "status": "needs_clarification",
            "response": str(result.get("answer_text") or "Please clarify which report measure you mean."),
            "cards": [],
            "charts": [],
            "evidence": [],
            "caveats": [],
        })
        return payload
    if status == "not_available":
        payload.update({
            "title": str(route.get("module_label") or "Not available in this report"),
            "status": "not_available",
            "response": str(result.get("answer_text") or "This measure is not available in the current report."),
            "cards": [],
            "charts": [],
            "evidence": _routed_evidence(result),
            "caveats": list(result.get("limitations", []))[:5],
        })
        return payload
    target_kind = route.get("target_kind")
    comparison_question = bool(re.search(r"\b(compare|compared|comparison|versus|vs|difference|change|growth|decline)\b", question, re.IGNORECASE))
    routed_follow_up = route.get("follow_up") and target_kind in {"metric", "period_metric", "segment", "period_segment"}
    direct_metric = target_kind in {"metric", "period_metric"} and not comparison_question
    if routed_follow_up or direct_metric:
        # The concise router answer names the amount but omits the sign's business
        # meaning. Keep the locally calculated answer's direction for this metric.
        preserve_budget_direction = (
            direct_metric
            and target_kind == "metric"
            and route.get("target_id") == "expense_budget_variance_amount"
            and bool(payload.get("response"))
        )
        if not preserve_budget_direction:
            payload["response"] = str(result.get("answer_text") or payload.get("response", ""))
        payload["cards"] = []  # avoid pairing a period-specific answer with report-wide KPI cards
        payload["evidence"] = _routed_evidence(result) or payload.get("evidence", [])
        payload["caveats"] = list(result.get("limitations", []))[:5] or payload.get("caveats", [])
        payload["title"] = str(route.get("module_label") or payload.get("title", "Analysis"))
    return payload


def _report_summary(report: dict[str, Any]) -> dict[str, Any]:
    modules = report.get("modules", {})
    metric_specs = [
        ("Net sales", "sales", "net_sales_ex_vat", "Ex-VAT"),
        ("Stock at cost", "inventory", "stock_value_at_cost", "Selected snapshot"),
        ("Supplier on-time", "supplier", "supplier_on_time_delivery_percent", "Eligible received POs"),
        ("Budget variance", "financial", "expense_budget_variance_amount", "Actual minus budget"),
    ]
    stats = []
    for label, module_id, metric_id, sub in metric_specs:
        module = modules.get(module_id, {}) if isinstance(modules, dict) else {}
        item = _metric(module, metric_id) if isinstance(module, dict) else None
        stats.append({
            "label": label,
            "value": item.get("value") if item else None,
            "unit": item.get("unit", "") if item else "",
            "sub": sub,
        })
    manifest = report.get("source_manifest", [])
    sources = [
        {
            "table_id": item.get("table_id"),
            "display_name": item.get("display_name", item.get("table_id")),
            "role": item.get("selected_role"),
        }
        for item in manifest if isinstance(item, dict) and item.get("selected") is True
    ] if isinstance(manifest, list) else []
    return {
        "overall_status": report.get("status", "unknown"),
        "source_count": len(sources),
        "sources": sources,
        "clarification_count": len(report.get("clarification_questions", [])),
        "stats": stats,
    }


def _conversation_payload(session: Any, *, include_report: bool = True) -> dict[str, Any]:
    payload = SESSION_STORE.snapshot(session)
    if include_report:
        summary = _report_summary(session.report)
        summary["charts"] = _build_charts("executive_reporting", session.report) if session.dataset.get("synthetic") is True else []
        payload["summary"] = summary
        payload["customer_chat"] = _customer_chat_payload(session)
    else:
        # Uploaded-data report/transcript stay outside the synthetic demo chat API.
        payload.pop("customer_analysis", None)
        payload.pop("customer_chat", None)
    messages = payload.get("messages", [])
    latest = next((item for item in reversed(messages) if item.get("role") == "assistant"), None)
    if latest and isinstance(latest.get("payload"), dict):
        payload["suggestions"] = latest["payload"].get("suggestions", [])
    else:
        payload["suggestions"] = _suggestions_for("executive_reporting", session.report)
    return payload


def _customer_chat_payload(session: Any) -> dict[str, Any] | None:
    """Return only the transcript for the report-specific assistant, never the report."""
    with session.lock:
        conversation = session.customer_conversation
        if conversation is None:
            return None
        analysis = session.customer_analysis if isinstance(session.customer_analysis, dict) else {}
        report = analysis.get("report", {}) if isinstance(analysis, dict) else {}
        return {
            "report_id": conversation.report_id,
            "conversation_id": conversation.conversation_id,
            "created_at": conversation.created_at,
            "updated_at": conversation.updated_at,
            "messages": deepcopy(conversation.messages),
            "suggestions": _customer_suggestions(report) if isinstance(report, dict) else [],
        }


def _customer_suggestions(report: dict[str, Any], question: str = "") -> list[str]:
    """Offer only questions whose deterministic target is present in this report."""
    modules = report.get("modules", {}) if isinstance(report, dict) else {}
    if not isinstance(modules, dict):
        return ["What can you analyze?"]
    candidates: list[str] = []
    sales = modules.get("sales", {}) if isinstance(modules.get("sales", {}), dict) else {}
    sales_segments = sales.get("segments", {}) if isinstance(sales.get("segments", {}), dict) else {}
    sales_metrics = sales.get("metrics", []) if isinstance(sales.get("metrics", []), list) else []
    if any(
        isinstance(item, dict) and item.get("id") == "net_sales_ex_vat"
        and item.get("value") is not None and item.get("available") is not False
        for item in sales_metrics
    ):
        candidates.append("What were net sales?")
    if sales_segments.get("sales_by_month"):
        candidates.append("Show sales by month.")
    if sales_segments.get("sales_by_category"):
        candidates.append("Show sales by category.")
    if sales_segments.get("profitability_by_category"):
        candidates.append("Show gross profit by category.")
    if sales_segments.get("sales_by_product"):
        candidates.append("Show sales by product.")
    if sales_segments.get("sales_by_customer"):
        candidates.append("Show sales by customer.")

    inventory = modules.get("inventory", {}) if isinstance(modules.get("inventory", {}), dict) else {}
    inventory_segments = inventory.get("segments", {}) if isinstance(inventory.get("segments", {}), dict) else {}
    if inventory_segments.get("stock_status"):
        candidates.append("Show stock status.")
    supplier = modules.get("supplier", {}) if isinstance(modules.get("supplier", {}), dict) else {}
    supplier_segments = supplier.get("segments", {}) if isinstance(supplier.get("segments", {}), dict) else {}
    if supplier_segments.get("supplier_delivery_scorecard"):
        candidates.append("What was the supplier on-time delivery rate?")
    financial = modules.get("financial", {}) if isinstance(modules.get("financial", {}), dict) else {}
    financial_metrics = financial.get("metrics", []) if isinstance(financial.get("metrics", []), list) else []
    if any(isinstance(item, dict) and item.get("id") == "expense_budget_variance_amount" for item in financial_metrics):
        candidates.append("What was the budget variance?")
    if isinstance(report.get("modules", {}).get("executive_reporting"), dict):
        candidates.append("Summarize overall performance.")
    normal_question = " ".join(question.casefold().split())
    suggestions = []
    for candidate in candidates:
        if " ".join(candidate.casefold().split()) == normal_question or candidate in suggestions:
            continue
        suggestions.append(candidate)
        if len(suggestions) == 3:
            break
    return suggestions or ["What can you analyze?"]


def _customer_chart(report: dict[str, Any], question: str, route: dict[str, Any]) -> list[dict[str, Any]]:
    """Build one bounded chart from an existing confirmed report segment only."""
    text = question.casefold()
    modules = report.get("modules", {})
    module_id = route.get("module") if isinstance(route.get("module"), str) else ""
    module = modules.get(module_id, {}) if isinstance(modules, dict) else {}
    segments = module.get("segments", {}) if isinstance(module, dict) else {}
    if not isinstance(segments, dict):
        return []

    segment_modules = {
        "sales_by_month": "sales",
        "sales_by_category": "sales",
        "profitability_by_category": "sales",
        "sales_by_customer": "sales",
        "sales_by_product": "sales",
        "stock_status": "inventory",
        "supplier_delivery_scorecard": "supplier",
        "supplier_received_value": "supplier",
        "budget_variance_by_period_category": "financial",
        "monthly_business_performance": "business_performance",
        "stock_sales_comparison": "business_performance",
    }
    target_id = route.get("target_id")
    if isinstance(target_id, str) and target_id in segment_modules:
        # The deterministic router is authoritative. In particular, stock-sales
        # comparison must not be mistaken for the inventory-only stock segment.
        module_id, segment_id = segment_modules[target_id], target_id
    elif any(word in text for word in ("month", "monthly", "trend")) and any(word in text for word in ("sales", "revenue", "performance")):
        if module_id == "business_performance":
            module_id, segment_id = "business_performance", "monthly_business_performance"
        else:
            module_id, segment_id = "sales", "sales_by_month"
    elif "margin" in text and "category" in text:
        module_id, segment_id = "sales", "profitability_by_category"
    elif "profit" in text and "category" in text:
        module_id, segment_id = "sales", "profitability_by_category"
    elif "category" in text:
        module_id, segment_id = "sales", "sales_by_category"
    elif "customer" in text:
        module_id, segment_id = "sales", "sales_by_customer"
    elif any(word in text for word in ("product", "sku")):
        module_id, segment_id = "sales", "sales_by_product"
    elif any(word in text for word in ("inventory", "stock", "reorder", "stockout", "out of stock")):
        module_id, segment_id = "inventory", "stock_status"
    elif any(word in text for word in ("supplier", "vendor", "delivery", "lead time", "procurement")):
        module_id, segment_id = "supplier", "supplier_delivery_scorecard"
    elif any(word in text for word in ("budget", "variance", "expense")):
        module_id, segment_id = "financial", "budget_variance_by_period_category"
    else:
        return []

    selected_module = modules.get(module_id, {}) if isinstance(modules, dict) else {}
    selected_segments = selected_module.get("segments", {}) if isinstance(selected_module, dict) else {}
    rows = selected_segments.get(segment_id, []) if isinstance(selected_segments, dict) else []
    if not isinstance(rows, list) or not rows:
        return []
    rows = [row for row in rows if isinstance(row, dict)]
    if not rows:
        return []

    def usable_rows(*fields: str) -> list[dict[str, Any]]:
        return [row for row in rows if all(row.get(field) is not None for field in fields)][:20]

    def metric_unit(key: str, fallback: str) -> str:
        selected = modules.get(key, {}) if isinstance(modules, dict) else {}
        metrics = selected.get("metrics", []) if isinstance(selected, dict) else []
        if isinstance(metrics, list):
            for item in metrics:
                if isinstance(item, dict) and item.get("value") is not None:
                    return str(item.get("unit", fallback))
        return fallback

    def labels_for(items: list[dict[str, Any]], key: str) -> list[str]:
        return [str(item.get(key, "Unknown"))[:120] for item in items]

    caption = "Observed aggregates from this confirmed report; not a forecast. Only masked or aggregate labels are shown where the report provides them."
    if segment_id == "sales_by_month":
        chart_rows = usable_rows("month", "sales_value")
        if not chart_rows:
            return []
        unit = metric_unit("sales", "source currency")
        labels = [_month_label(row.get("month")) for row in chart_rows]
        values = [row.get("sales_value") for row in chart_rows]
        chart = _bar_chart("Monthly net sales", labels, [("Net sales", values)], unit, caption)
    elif segment_id in {"sales_by_category", "sales_by_customer", "sales_by_product"}:
        chart_rows = usable_rows("label", "net_sales")
        if not chart_rows:
            return []
        unit = metric_unit("sales", "source currency")
        chart = _bar_chart("Net sales by category" if segment_id == "sales_by_category" else "Net sales by masked group", labels_for(chart_rows, "label"), [("Net sales", [row.get("net_sales") for row in chart_rows])], unit, caption)
    elif segment_id == "profitability_by_category":
        value_field = "gross_margin_percent" if "margin" in text else "gross_profit"
        chart_rows = usable_rows("category", value_field)
        if not chart_rows:
            return []
        if "margin" in text:
            chart = _bar_chart("Gross margin by category", labels_for(chart_rows, "category"), [("Gross margin", [row.get(value_field) for row in chart_rows])], "percent", caption)
        else:
            unit = metric_unit("sales", "source currency")
            chart = _bar_chart("Gross profit by category", labels_for(chart_rows, "category"), [("Gross profit", [row.get(value_field) for row in chart_rows])], unit, caption)
    elif segment_id == "stock_status":
        chart_rows = usable_rows("label", "quantity")
        if not chart_rows:
            return []
        chart = _bar_chart("Stock quantity by masked record", labels_for(chart_rows, "label"), [("Quantity", [row.get("quantity") for row in chart_rows])], "source units", caption)
    elif segment_id == "supplier_delivery_scorecard":
        chart_rows = usable_rows("label", "on_time_rate_percent")
        if not chart_rows:
            return []
        chart = _bar_chart("Supplier on-time delivery rate", labels_for(chart_rows, "label"), [("On-time rate", [row.get("on_time_rate_percent") for row in chart_rows])], "percent", caption)
    elif segment_id == "supplier_received_value":
        chart_rows = usable_rows("label", "value")
        if not chart_rows:
            return []
        chart = _bar_chart("Received supplier value", labels_for(chart_rows, "label"), [("Value", [row.get("value") for row in chart_rows])], metric_unit("supplier", "source currency"), caption)
    elif segment_id == "budget_variance_by_period_category":
        chart_rows = usable_rows("period", "category", "actual", "budget")
        if not chart_rows:
            return []
        labels = [f"{row.get('period', 'Unknown')} · {row.get('category', 'Category')}"[:120] for row in chart_rows]
        chart = _bar_chart("Actual expense vs budget", labels, [("Actual", [row.get("actual") for row in chart_rows]), ("Budget", [row.get("budget") for row in chart_rows])], metric_unit("financial", "source currency"), "Matched period/category rows only; unmatched keys are not treated as zero.")
    elif segment_id == "monthly_business_performance":
        chart_rows = usable_rows("month", "net_sales_ex_vat", "simplified_operating_result")
        if not chart_rows:
            return []
        labels = [_month_label(row.get("month")) for row in chart_rows]
        chart = _bar_chart("Monthly business performance", labels, [("Net sales", [row.get("net_sales_ex_vat") for row in chart_rows]), ("Simplified operating result", [row.get("simplified_operating_result") for row in chart_rows])], metric_unit("business_performance", "source currency"), caption)
    elif segment_id == "stock_sales_comparison":
        chart_rows = usable_rows("product", "recorded_sales_quantity", "selected_stock_quantity")
        if not chart_rows:
            return []
        chart = _bar_chart("Sales units vs snapshot stock", labels_for(chart_rows, "product"), [("Sales units in selected month", [row.get("recorded_sales_quantity") for row in chart_rows]), ("Units at snapshot", [row.get("selected_stock_quantity") for row in chart_rows])], "source units", "Different time bases: sales in the selected month vs one stock snapshot; not proof of lost sales.")
    else:
        return []
    return [chart]


def _customer_answer_payload(report: dict[str, Any], question: str, result: dict[str, Any]) -> dict[str, Any]:
    """Format only deterministic report evidence; never derive a new KPI here."""
    route = result.get("route", {}) if isinstance(result.get("route", {}), dict) else {}
    evidence = result.get("evidence", {}) if isinstance(result.get("evidence", {}), dict) else {}
    modules = report.get("modules", {}) if isinstance(report.get("modules", {}), dict) else {}
    module_id = route.get("module") if isinstance(route.get("module"), str) else None
    module = modules.get(module_id, {}) if module_id else {}
    result_status = result.get("status", "not_available")
    if result_status == "answered":
        if route.get("target_kind") == "module_summary":
            status = str(report.get("status", "partial"))
        else:
            status = str(module.get("status", report.get("status", "partial")))
        if status not in {"complete", "partial", "needs_clarification", "not_available"}:
            status = "complete"
    else:
        status = str(result_status)

    metric = evidence.get("metric") if isinstance(evidence.get("metric"), dict) else None
    cards: list[dict[str, Any]] = []
    if metric:
        cards.append({key: metric[key] for key in (
            "id", "label", "value", "unit", "formula", "source_fields", "source_tables",
            "aggregation_grain", "limitations", "available", "reason", "additional_inputs_needed",
        ) if key in metric})

    detail_table = None
    rows = evidence.get("rows")
    if isinstance(rows, list) and rows and all(isinstance(row, dict) for row in rows):
        bounded_rows = rows[:20]
        columns = list(dict.fromkeys(key for row in bounded_rows for key in row.keys()))[:16]
        detail_table = {"columns": columns, "rows": bounded_rows}
    elif isinstance(evidence.get("modules"), list):
        summary_rows: list[dict[str, Any]] = []
        for item in evidence["modules"][:6]:
            if not isinstance(item, dict):
                continue
            for item_metric in item.get("metrics", [])[:12] if isinstance(item.get("metrics", []), list) else []:
                if isinstance(item_metric, dict):
                    summary_rows.append({
                        "module": item.get("module_label", item.get("module", "Module")),
                        "metric": item_metric.get("label", item_metric.get("id", "Metric")),
                        "value": item_metric.get("value"),
                        "unit": item_metric.get("unit", ""),
                        "available": item_metric.get("available", item_metric.get("value") is not None),
                    })
                if len(summary_rows) >= 20:
                    break
            if len(summary_rows) >= 20:
                break
        if summary_rows:
            detail_table = {"columns": ["module", "metric", "value", "unit", "available"], "rows": summary_rows}

    caveats = [str(item) for item in result.get("limitations", []) if isinstance(item, str)][:8]
    if report.get("status") in {"partial", "needs_clarification"}:
        caveats.append(f"Overall report status: {str(report.get('status')).replace('_', ' ')}. Review unresolved definitions and module limitations before relying on this answer.")
    charts = _customer_chart(report, question, route) if CHART_REQUEST.search(question) else []
    answer = {
        "title": str(route.get("module_label") or ("Clarification needed" if result_status == "needs_clarification" else "Customer-data report")),
        "response": str(result.get("answer_text") or "The deterministic report did not return an answer."),
        "status": status,
        "question_status": result_status,
        "route": route,
        "cards": cards,
        "charts": charts,
        "detail_table": detail_table,
        "evidence": _routed_evidence(result),
        "caveats": list(dict.fromkeys(caveats))[:10],
        "suggestions": _customer_suggestions(report, question),
        "ai_status": "not_requested",
    }
    answer["verified_response"] = answer["response"]
    return answer


class PreviewHTTPServer(ThreadingHTTPServer):
    """Threaded preview server with a hard cap on concurrent request handlers."""

    daemon_threads = True
    request_queue_size = 32
    _busy_response = (
        b"HTTP/1.1 503 Service Unavailable\r\n"
        b"Connection: close\r\n"
        b"Cache-Control: no-store\r\n"
        b"Retry-After: 1\r\n"
        b"Content-Length: 0\r\n\r\n"
    )

    def __init__(
        self, server_address: tuple[str, int], handler_class: type[BaseHTTPRequestHandler],
        bind_and_activate: bool = True, *, max_workers: int = MAX_WORKER_THREADS,
    ) -> None:
        if isinstance(max_workers, bool) or not isinstance(max_workers, int) or max_workers < 1:
            raise ValueError("max_workers must be a positive integer")
        self.max_workers = max_workers
        self._worker_slots = threading.BoundedSemaphore(max_workers)
        super().__init__(server_address, handler_class, bind_and_activate=bind_and_activate)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._worker_slots.acquire(blocking=False):
            try:
                request.settimeout(1.0)
                request.sendall(self._busy_response)
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._worker_slots.release()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._worker_slots.release()


class PreviewHandler(BaseHTTPRequestHandler):
    server_version = f"EKBI-Preview/{PREVIEW_VERSION}"

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(HTTP_REQUEST_TIMEOUT_SECONDS)

    def _abort_connection(self) -> None:
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _read_body_bytes(self, length: int) -> bytes:
        deadline = time.monotonic() + HTTP_BODY_TOTAL_TIMEOUT_SECONDS
        timer = threading.Timer(HTTP_BODY_TOTAL_TIMEOUT_SECONDS, self._abort_connection)
        timer.daemon = True
        timer.start()
        try:
            body = self.rfile.read(length)
            if time.monotonic() >= deadline:
                raise TimeoutError("Request-body deadline exceeded")
            return body
        finally:
            timer.cancel()

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        if not hasattr(self.headers, "get_all"):
            return True
        host_values = self.headers.get_all("Host", [])
        if len(host_values) != 1 or not _request_host_allowed(host_values[0], self.server.server_port):
            self.send_error(400, "Invalid or missing Host header")
            return False
        content_lengths = self.headers.get_all("Content-Length", [])
        transfer_encodings = self.headers.get_all("Transfer-Encoding", [])
        invalid_content_length = any(not re.fullmatch(r"[0-9]+", value.strip()) for value in content_lengths)
        if transfer_encodings or len(content_lengths) > 1 or invalid_content_length:
            self.send_error(400, "Ambiguous or unsupported request framing")
            return False
        return True

    def handle_one_request(self) -> None:
        """Enforce an absolute deadline across the request line and all headers."""
        header_deadline = time.monotonic() + HTTP_HEADER_TOTAL_TIMEOUT_SECONDS
        timer = threading.Timer(HTTP_HEADER_TOTAL_TIMEOUT_SECONDS, self._abort_connection)
        timer.daemon = True
        timer.start()
        try:
            self.raw_requestline = self.rfile.readline(65537)
            if len(self.raw_requestline) > 65536:
                self.requestline = ""
                self.request_version = ""
                self.command = ""
                self.path = ""
                self.send_error(414)
                return
            if not self.raw_requestline:
                self.close_connection = True
                return
            if not self.parse_request():
                return
            if time.monotonic() >= header_deadline:
                self.close_connection = True
                return
        except (TimeoutError, OSError):
            self.close_connection = True
            return
        finally:
            timer.cancel()

        method_name = "do_" + self.command
        if not hasattr(self, method_name):
            self.send_error(501, "Unsupported method (%r)" % self.command)
            return
        method = getattr(self, method_name)
        method()
        self.wfile.flush()

    def _send(
        self, status: int, body: bytes, content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for name, value in (extra_headers or {}).items():
                self.send_header(name, value)
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; connect-src 'self'; img-src 'self' data:; frame-src 'self'; "
                "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
                "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'self'",
            )
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # Browsers can leave a request while navigating away; this is not a server failure.
            return

    def _json(
        self, status: int, payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", extra_headers)

    def _session(self) -> Any | None:
        return SESSION_STORE.get(self.headers.get(SESSION_HEADER))

    def _read_json_body(self, max_bytes: int = MAX_BODY_BYTES) -> tuple[dict[str, Any] | None, str | None]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except (TypeError, ValueError):
            return None, "Invalid content length."
        if length <= 0 or length > max_bytes:
            return None, "Request payload is empty or too large."
        try:
            body = self._read_body_bytes(length)
        except OSError:
            return None, "Request body could not be read completely or timed out."
        if len(body) != length:
            return None, "Request body ended before all bytes were received."
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None, "Request body must be valid UTF-8 JSON."
        if not isinstance(data, dict):
            return None, "Request body must be a JSON object."
        return data, None

    def _read_customer_ai_form(self) -> tuple[dict[str, str] | None, str | None]:
        """Read a bounded native form without exposing its secret field to page JavaScript."""
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().casefold()
        if content_type != "application/x-www-form-urlencoded":
            return None, "invalid_request"
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except (TypeError, ValueError):
            return None, "invalid_request"
        if length <= 0 or length > 4096:
            return None, "invalid_request"
        try:
            body = self._read_body_bytes(length)
            if len(body) != length:
                return None, "invalid_request"
            decoded = body.decode("utf-8")
            fields = parse_qs(decoded, keep_blank_values=True, strict_parsing=True, max_num_fields=3)
        except (OSError, TimeoutError, UnicodeDecodeError, ValueError):
            return None, "invalid_request"
        if set(fields) != {"session_token", "api_key", "model"} or any(len(values) != 1 for values in fields.values()):
            return None, "invalid_request"
        return {name: values[0] for name, values in fields.items()}, None

    def _send_customer_ai_form_result(self, code: str) -> None:
        """Post only a fixed status code from the credential iframe, never submitted data."""
        if code not in {
            "saved", "invalid_request", "invalid_session", "invalid_api_key",
            "unsupported_model", "encryption_not_configured",
            "encryption_configuration_invalid", "save_unavailable",
        }:
            code = "save_unavailable"
        payload = json.dumps({"type": "ekbi-customer-ai-settings", "code": code}).replace("<", "\\u003c")
        body = (
            "<!doctype html><meta charset=\"utf-8\"><title>Settings submitted</title>"
            f"<script>parent.postMessage({payload},location.origin);</script>"
        ).encode("utf-8")
        self._send(200, body, "text/html; charset=utf-8")

    def _handle_customer_ai_settings_form(self) -> None:
        fields, error = self._read_customer_ai_form()
        if error or fields is None:
            self._send_customer_ai_form_result("invalid_request")
            return
        token = fields["session_token"]
        session = SESSION_STORE.get(token)
        if session is None:
            self._send_customer_ai_form_result("invalid_session")
            return
        model = fields["model"]
        if not generative_ai.is_supported_customer_model(model):
            self._send_customer_ai_form_result("unsupported_model")
            return
        api_key = fields["api_key"].strip()
        encrypted_key = None
        if api_key:
            if not generative_ai.valid_customer_api_key(api_key):
                self._send_customer_ai_form_result("invalid_api_key")
                return
            try:
                encrypted_key = credential_vault.encrypt_api_key(token, api_key)
            except credential_vault.CredentialStoreError as exc:
                self._send_customer_ai_form_result(exc.code)
                return
        session = SESSION_STORE.store_customer_openai_settings(
            token, model=model, encrypted_key=encrypted_key,
        )
        self._send_customer_ai_form_result("saved" if session is not None else "save_unavailable")

    def _handle_customer_ai_settings_action(self, action: str) -> None:
        session = self._session()
        if session is None:
            self._json(401, {"error": "This tab's in-memory session expired. Reload before changing AI settings."})
            return
        data, body_error = self._read_json_body()
        if body_error:
            self._json(413 if "too large" in body_error else 400, {"error": "Send an empty JSON object for this AI settings action."})
            return
        if data != {}:
            self._json(400, {"error": "Send an empty JSON object for this AI settings action."})
            return
        if action == "remove":
            removed = SESSION_STORE.remove_customer_openai_key(session.token)
            if removed is None:
                self._json(401, {"error": "This tab's in-memory session expired. Reload before removing the key."})
                return
            self._json(200, {
                "ok": True,
                "key_saved": False,
                "message": "The saved key was removed from this tab's server-memory session.",
            }, {SESSION_HEADER: session.token})
            return

        settings = SESSION_STORE.customer_openai_ciphertext(session.token)
        if settings is None:
            self._json(401, {"error": "This tab's in-memory session expired. Reload before testing the connection."})
            return
        encrypted_key, model = settings
        if encrypted_key is None:
            self._json(409, {
                "status": "not_configured",
                "message": "Save a key for this tab before testing. No provider request was made.",
            }, {SESSION_HEADER: session.token})
            return
        try:
            api_key = credential_vault.decrypt_api_key(session.token, encrypted_key)
        except credential_vault.CredentialStoreError:
            self._json(503, {
                "status": "credential_unavailable",
                "message": "The encrypted key could not be opened by this server process. Replace it; no provider request was made.",
            }, {SESSION_HEADER: session.token})
            return
        try:
            status = generative_ai.test_customer_connection(api_key, model)
        finally:
            del api_key
        messages = {
            "available": "OpenAI recognized this key and model. This check sent no question, report, or BI data.",
            "invalid_api_key": "OpenAI did not accept this key. Replace it or confirm that it is active.",
            "unsupported_model": "Choose one of the supported models shown in this tab's settings.",
            "model_unavailable": "OpenAI did not make this model available to this key or account.",
            "rate_limited": "OpenAI temporarily limited the connection check. Try again later.",
            "busy": "The local optional-AI request limit is busy. Try again shortly.",
            "unavailable": "The connection check could not be completed. Deterministic answers remain available.",
        }
        http_status = 200 if status == "available" else 429 if status in {"rate_limited", "busy"} else 503
        self._json(http_status, {
            "status": status,
            "model": model,
            "message": messages.get(status, "The connection check could not be completed."),
        }, {SESSION_HEADER: session.token})

    def _read_upload_body(self) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None, str | None]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except (TypeError, ValueError):
            return None, None, "Invalid upload content length."
        if length <= 0:
            return None, None, "Choose at least one file to upload."
        if length > MAX_UPLOAD_BODY_BYTES:
            return None, None, f"Upload request exceeds the {MAX_UPLOAD_BODY_BYTES // (1024 * 1024)} MiB request limit."
        try:
            body = self._read_body_bytes(length)
        except OSError:
            return None, None, "Upload request could not be read completely or timed out."
        if len(body) != length:
            return None, None, "Upload request ended before all bytes were received."
        try:
            files, config = _parse_upload_multipart(self.headers.get("Content-Type", ""), body)
        except InputError as exc:
            return None, None, str(exc)
        return files, config, None

    def _handle_customer_chat(self) -> None:
        """Handle a separate report-bound Q&A thread; never route through demo chat."""
        session = self._session()
        if session is None:
            self._json(401, {"error": "This tab's in-memory session expired. Reload before asking about a customer report."})
            return
        data, body_error = self._read_json_body()
        if body_error:
            self._json(413 if "too large" in body_error else 400, {"error": body_error})
            return
        if data is None:
            self._json(400, {"error": "Request body must be a JSON object."})
            return

        if self.path == "/api/customer/conversation/new":
            if data:
                self._json(400, {"error": "Start a fresh customer-report conversation with an empty JSON object."})
                return
            session = SESSION_STORE.new_customer_conversation(session.token)
            if session is None:
                self._json(409, {"error": "Analyze a confirmed customer-data report in this tab before starting report questions."})
                return
            self._json(200, {"customer_chat": _customer_chat_payload(session)}, {SESSION_HEADER: session.token})
            return

        if set(data) - {"question", "use_ai"}:
            self._json(400, {"error": "The customer-report question request may contain only question and use_ai fields."})
            return
        question_value = data.get("question")
        if not isinstance(question_value, str):
            self._json(400, {"error": "Send a JSON object with a text question."})
            return
        use_ai = data.get("use_ai", False)
        if not isinstance(use_ai, bool):
            self._json(400, {"error": "use_ai must be a boolean opt-in."})
            return
        question = question_value.strip()
        if not question or len(question) > MAX_QUESTION_CHARS:
            self._json(400, {"error": f"Question must contain 1–{MAX_QUESTION_CHARS} characters."})
            return

        try:
            with session.lock:
                analysis = session.customer_analysis
                conversation = session.customer_conversation
                current_report_id = session.preflight.get("inspection_id") if session.preflight else None
                if not isinstance(analysis, dict) or conversation is None:
                    self._json(409, {"error": "Inspect, confirm, and analyze a customer-data report in this tab before asking report questions."})
                    return
                if current_report_id != conversation.report_id:
                    self._json(409, {"error": "The active customer report changed. Refresh the report assistant before asking another question."})
                    return
                report = analysis.get("report")
                if not isinstance(report, dict) or not isinstance(report.get("modules"), dict) or report.get("demo_mode") is not False:
                    self._json(409, {"error": "The report assistant is available only for a confirmed, non-demo customer-data report."})
                    return

                result = conversation.question_session.ask(question)
                answer = _customer_answer_payload(report, question, result)
                if use_ai:
                    route = result.get("route", {}) if isinstance(result.get("route", {}), dict) else {}
                    eligible = (
                        result.get("status") == "answered"
                        and route.get("target_kind") != "help"
                        and route.get("target_id") != "actions"
                        and not _asks_recommendations(question)
                    )
                    if not eligible:
                        answer["ai_status"] = "not_applicable"
                    else:
                        try:
                            ai_context = generative_ai.build_customer_report_context(question, result)
                            if generative_ai.contains_sensitive_input(ai_context):
                                answer["ai_status"] = "skipped_sensitive_input"
                            else:
                                ai_status, interpretation = _generate_session_interpretation(
                                    session, ai_context, allow_operator_fallback=False,
                                )
                                answer["ai_status"] = ai_status
                                if interpretation is not None:
                                    answer["ai_interpretation"] = interpretation
                        except Exception:
                            # The numerical answer remains the deterministic report result.
                            answer["ai_status"] = "unavailable"

                now = time.monotonic()
                timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
                conversation.messages.extend((
                    {"role": "user", "content": question, "created_at": timestamp},
                    {"role": "assistant", "content": answer["response"], "payload": deepcopy(answer), "created_at": timestamp},
                ))
                max_messages = MAX_CUSTOMER_CHAT_TURNS * 2
                if len(conversation.messages) > max_messages:
                    del conversation.messages[:len(conversation.messages) - max_messages]
                conversation.updated_at = timestamp
                session.last_activity = now
                response_payload = {
                    "answer": answer,
                    "customer_chat": _customer_chat_payload(session),
                }
            self._json(200, response_payload, {SESSION_HEADER: session.token})
        except Exception as exc:
            self._json(500, {"error": f"Customer-report question failed: {type(exc).__name__}. Check the preview server log."})

    def do_GET(self) -> None:  # noqa: N802
        if self.path in {"/", "/index.html"}:
            try:
                body = HTML_PATH.read_bytes()
            except OSError:
                self._send(500, b"Preview page unavailable", "text/plain; charset=utf-8")
                return
            self._send(200, body, "text/html; charset=utf-8")
            return
        if self.path == "/api/session":
            previous_token = self.headers.get(SESSION_HEADER)
            session, created = SESSION_STORE.get_or_create(previous_token)
            payload = _conversation_payload(session)
            if created and previous_token:
                payload["session_notice"] = (
                    "This tab's in-memory session was no longer available, so a fresh session was started. "
                    "Expired inspection metadata and clarification notes were discarded; upload bytes had already been deleted after inspection."
                )
            self._json(200, payload, {SESSION_HEADER: session.token})
            return
        if self.path == "/api/ai/settings":
            session = self._session()
            if session is None:
                self._json(401, {"error": "This tab's in-memory session expired. Reload before opening AI settings."})
                return
            stored = SESSION_STORE.customer_openai_settings(session.token)
            if stored is None:
                self._json(401, {"error": "This tab's in-memory session expired. Reload before opening AI settings."})
                return
            key_saved, model = stored
            encryption_status = credential_vault.configuration_status()
            key_usable = False
            if key_saved and encryption_status == "ready":
                encrypted_settings = SESSION_STORE.customer_openai_ciphertext(session.token)
                if encrypted_settings is not None and encrypted_settings[0] is not None:
                    try:
                        probe_key = credential_vault.decrypt_api_key(session.token, encrypted_settings[0])
                    except credential_vault.CredentialStoreError:
                        pass
                    else:
                        key_usable = True
                        del probe_key
            self._json(200, {
                "ok": True,
                "key_saved": key_saved,
                "key_usable": key_usable,
                "model": model,
                "supported_models": generative_ai.supported_customer_models(),
                "encryption_ready": encryption_status == "ready",
                "encryption_status": encryption_status,
                "credential_storage": "aes-256-gcm-encrypted-process-memory-per-tab-session",
                "credential_expires_after_idle_seconds": 30 * 60,
                "credential_cleared_on_restart": True,
                "credential_returned_to_browser": False,
            }, {SESSION_HEADER: session.token})
            return
        if self.path == "/api/health":
            provider_config = generative_ai.provider_configuration()
            self._json(200, {
                "ok": True,
                "preview": "interactive-local-bi-preview",
                "package_version": PREVIEW_VERSION,
                "analysis_engine_version": ANALYSIS_ENGINE_VERSION,
                "engine": "deterministic-local-analysis",
                "generative_model_connected": False,
                "generative_model_configured": provider_config["configured"],
                "generative_model_provider": provider_config["provider"],
                "generative_model": provider_config["model"],
                "generative_model_data_scope": "synthetic_demo_aggregates_only",
                "generative_model_requires_explicit_opt_in": True,
                "generative_model_response_storage_requested": provider_config["response_storage_requested"],
                "customer_report_ai_supported": True,
                "customer_report_ai_configured": False,
                "customer_report_ai_key_source": "per-tab-customer-managed-key-only",
                "customer_report_ai_connected": False,
                "customer_report_ai_requires_explicit_opt_in": True,
                "customer_managed_api_keys_supported": True,
                "customer_managed_api_key_encryption_ready": credential_vault.configuration_status() == "ready",
                "customer_report_ai_data_scope": "current_question_and_calculation_metadata_only_no_kpi_values_source_headers_files_or_rows",
                "customer_report_chat": True,
                "uses_customer_uploads": True,
                "upload_formats": ["csv", "tsv", "xlsx"],
                "upload_mode": "inspection_then_confirmation_gated_analysis",
                "uploaded_kpi_analysis": True,
                "uploaded_report_replacement": False,
                "uploaded_data_chat": True,
                "demo_chat_uses_customer_data": False,
                "uploaded_xlsx_export": "xlsx" in available_export_formats(),
                "customer_report_export_formats": available_export_formats(),
                "customer_pdf_export": False,
                "source_file_export": False,
                "upload_files_retained": False,
                "inspection_storage": "session-isolated-process-memory",
                "customer_analysis_storage": "session-isolated-process-memory",
                "session_idle_ttl_seconds": 30 * 60,
                "upload_request_limit_bytes": MAX_UPLOAD_BODY_BYTES,
                "max_worker_threads": MAX_WORKER_THREADS,
                "max_concurrent_file_requests": MAX_CONCURRENT_UPLOADS,
                "request_timeout_seconds": HTTP_REQUEST_TIMEOUT_SECONDS,
                "request_header_total_timeout_seconds": HTTP_HEADER_TOTAL_TIMEOUT_SECONDS,
                "request_body_total_timeout_seconds": HTTP_BODY_TOTAL_TIMEOUT_SECONDS,
                "max_upload_processing_seconds": MAX_UPLOAD_PROCESSING_SECONDS,
            })
            return
        if self.path == "/api/summary":
            try:
                report = analyze_demo()
                self._json(200, {
                    "package_version": report.get("package_version"),
                    "overall_status": report.get("status"),
                    "clarification_count": len(report.get("clarification_questions", [])),
                    "source_count": len([item for item in report.get("source_manifest", []) if item.get("selected")]),
                    "source_names": [item.get("table_id") for item in report.get("source_manifest", []) if item.get("selected")],
                    "net_sales": _value(report["modules"]["sales"], "net_sales_ex_vat"),
                    "stock_value": _value(report["modules"]["inventory"], "stock_value_at_cost"),
                    "on_time_rate": _value(report["modules"]["supplier"], "supplier_on_time_delivery_percent"),
                    "budget_variance": _value(report["modules"]["financial"], "expense_budget_variance_amount"),
                    "charts": _build_charts("executive_reporting", report),
                })
            except Exception as exc:  # keep a local demo from exposing a traceback in the browser
                self._json(500, {"error": f"Could not run the local demo analysis: {type(exc).__name__}"})
            return
        export_match = re.fullmatch(r"/api/export/(demo|customer)/(csv|xlsx|html)", self.path)
        if export_match:
            session = self._session()
            if session is None:
                self._json(401, {"error": "This tab's in-memory session expired. Reload the preview before exporting."})
                return
            mode, file_format = export_match.groups()
            with session.lock:
                demo_report = deepcopy(session.report)
                customer_analysis = deepcopy(session.customer_analysis)
            if mode == "demo":
                if demo_report.get("demo_mode") is not True:
                    self._json(404, {"error": "The synthetic demo report is unavailable in this tab."})
                    return
                bundle = {
                    "report": demo_report,
                    "dashboard": {"charts": _build_charts("executive_reporting", demo_report)},
                }
            else:
                if not isinstance(customer_analysis, dict):
                    self._json(404, {"error": "No separate customer-data report is available in this tab yet."})
                    return
                bundle = customer_analysis
            try:
                body, content_type, filename = render_report_export(bundle, mode, file_format)
            except ExportError as exc:
                self._json(503, {"error": str(exc)})
                return
            except Exception as exc:  # never return export data or a traceback in an error response
                self._json(500, {"error": f"Local report export failed: {type(exc).__name__}. Check the preview server log."})
                return
            self._send(200, body, content_type, {
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-EKBI-Export-Mode": mode,
                "X-EKBI-Export-Format": file_format,
            })
            return
        self._send(404, b"Not found", "text/plain; charset=utf-8")

    def do_POST(self) -> None:  # noqa: N802
        if self.path == "/api/ai/settings":
            self._handle_customer_ai_settings_form()
            return
        if self.path in {"/api/ai/settings/test", "/api/ai/settings/remove"}:
            action = "test" if self.path.endswith("/test") else "remove"
            self._handle_customer_ai_settings_action(action)
            return
        if self.path in {"/api/customer/ask", "/api/customer/conversation/new"}:
            self._handle_customer_chat()
            return

        upload_paths = {
            "/api/upload/inspect", "/api/upload/clarifications", "/api/upload/clear", "/api/upload/analyze",
        }
        if self.path in upload_paths:
            session = self._session()
            if session is None:
                self._json(401, {"error": "This tab's in-memory session expired. Reload the preview before using file inspection."})
                return

            if self.path == "/api/upload/clear":
                session = SESSION_STORE.clear_inspection(session.token)
                if session is None:
                    self._json(401, {"error": "This tab's in-memory session expired. Reload the preview before clearing its inspection."})
                    return
                payload = _conversation_payload(session)
                payload["inspection_notice"] = "This tab's inspection and clarification notes were cleared. Uploaded bytes had already been deleted after inspection."
                self._json(200, payload, {SESSION_HEADER: session.token})
                return

            if self.path == "/api/upload/clarifications":
                data, body_error = self._read_json_body(MAX_CLARIFICATION_BODY_BYTES)
                if body_error:
                    self._json(413 if "too large" in body_error else 400, {"error": body_error})
                    return
                if data is None:
                    self._json(400, {"error": "Send a JSON object containing only an answers object."})
                    return
                if set(data) != {"answers"} or not isinstance(data.get("answers"), dict):
                    self._json(400, {"error": "Send a JSON object containing only an answers object."})
                    return
                validation_error: tuple[int, str] | None = None
                session_after_save = None
                with session.lock:
                    preflight = session.preflight
                    questions = preflight.get("inspection", {}).get("clarification_questions", []) if preflight else []
                    allowed_keys = {
                        item.get("answer_key") for item in questions
                        if isinstance(item, dict) and isinstance(item.get("answer_key"), str)
                    }
                    answers = data["answers"]
                    if preflight is None:
                        validation_error = (409, "Inspect files in this tab before saving clarification notes.")
                    elif len(answers) > MAX_CLARIFICATION_QUESTIONS:
                        validation_error = (400, f"Save no more than {MAX_CLARIFICATION_QUESTIONS} clarification answers at once.")
                    else:
                        normalized_answers: dict[str, str] = {}
                        for key, value in answers.items():
                            if not isinstance(key, str) or key not in allowed_keys:
                                validation_error = (400, "An answer does not match a clarification in this tab's current inspection.")
                                break
                            if not isinstance(value, str) or len(value) > MAX_CLARIFICATION_CHARS:
                                validation_error = (400, f"Each clarification response must be text of at most {MAX_CLARIFICATION_CHARS} characters.")
                                break
                            if value.strip():
                                normalized_answers[key] = value.strip()
                        if validation_error is None:
                            session_after_save = SESSION_STORE.save_clarification_answers(session.token, normalized_answers)
                if validation_error:
                    self._json(validation_error[0], {"error": validation_error[1]})
                    return
                session = session_after_save
                if session is None:
                    self._json(401, {"error": "This tab's in-memory session expired before clarification notes could be saved."})
                    return
                payload = _conversation_payload(session)
                payload["inspection_notice"] = "Clarification notes saved to this tab's in-memory inspection only. They were not applied to the synthetic report or used to calculate KPIs."
                self._json(200, payload, {SESSION_HEADER: session.token})
                return

            if not UPLOAD_SLOTS.acquire(blocking=False):
                self._json(
                    429,
                    {"error": "The preview is processing its maximum number of file requests. Retry shortly."},
                    {"Retry-After": "1"},
                )
                return
            files: list[dict[str, Any]] | None = None
            try:
                files, config, upload_error = self._read_upload_body()
                if upload_error:
                    status = 413 if any(word in upload_error.casefold() for word in ("limit", "too large", "exceeds")) else 400
                    self._json(status, {"error": upload_error})
                    return
                if files is None or config is None:
                    self._json(400, {"error": "Upload request did not contain valid files and configuration."})
                    return
                if self.path == "/api/upload/analyze":
                    with session.analysis_lock:
                        with session.lock:
                            preflight = deepcopy(session.preflight)
                        if preflight is None:
                            self._json(409, {"error": "Inspect files in this tab and confirm their roles, mappings, and definitions before starting analysis."})
                            return
                        inspection_id = preflight.get("inspection_id")
                        inspection = preflight.get("inspection")
                        if not isinstance(inspection_id, str) or not isinstance(inspection, dict):
                            self._json(409, {"error": "This tab's inspection is incomplete. Inspect the files again before analysis."})
                            return
                        if not SESSION_STORE.upload_matches_current_inspection(session.token, files):
                            self._json(409, {"error": "The reselected file names or contents differ from the files inspected in this tab. Inspect the files again, then reconfirm roles, mappings, and business definitions."})
                            return
                        with processing_time_limit(MAX_UPLOAD_PROCESSING_SECONDS):
                            customer_analysis = _analyze_upload(files, config, inspection)
                        session = SESSION_STORE.store_customer_analysis(
                            session.token, customer_analysis, inspection_id,
                        )
                        if session is None:
                            self._json(409, {"error": "The inspection changed or this tab's session expired during analysis. Inspect and confirm the current files again."})
                            return
                    payload = _conversation_payload(session)
                    payload["analysis_notice"] = (
                        "Customer-data analysis is complete. The report is stored only in this tab's in-memory session; "
                        "uploaded bytes were deleted at the end of this request. The synthetic report, dashboard, and chat were not changed."
                    )
                    self._json(200, payload, {SESSION_HEADER: session.token})
                else:
                    with processing_time_limit(MAX_UPLOAD_PROCESSING_SECONDS):
                        inspection = _inspect_upload(files, config)
                    session = SESSION_STORE.store_inspection(session.token, inspection, uploaded_files=files)
                    if session is None:
                        self._json(401, {"error": "This tab's in-memory session expired during inspection. Reload and select the files again."})
                        return
                    payload = _conversation_payload(session)
                    payload["inspection_notice"] = "Inspection complete. Uploaded bytes were deleted when this request finished; only aggregate metadata and clarification notes are held in this tab's session. The synthetic demo report and conversation are unchanged."
                    payload["upload_limits"] = {
                        "max_files": MAX_UPLOAD_FILES,
                        "max_file_bytes": MAX_UPLOAD_FILE_BYTES,
                        "max_total_file_bytes": MAX_UPLOAD_TOTAL_BYTES,
                        "max_tables": MAX_PREVIEW_TABLES,
                        "max_clarifications": MAX_CLARIFICATION_QUESTIONS,
                        "max_processing_seconds": MAX_UPLOAD_PROCESSING_SECONDS,
                        "formats": sorted(SUPPORTED_UPLOAD_EXTENSIONS),
                    }
                    self._json(200, payload, {SESSION_HEADER: session.token})
            except InputError as exc:
                self._json(400, {"error": str(exc)})
            except Exception as exc:
                action = "analysis" if self.path == "/api/upload/analyze" else "inspection"
                self._json(500, {"error": f"Local file {action} failed: {type(exc).__name__}. Check the preview server log."})
            finally:
                if files is not None:
                    for item in files:
                        item["content"] = b""
                    files.clear()
                UPLOAD_SLOTS.release()
            return

        if self.path not in {"/api/ask", "/api/conversation/new", "/api/conversation/select"}:
            self._send(404, b"Not found", "text/plain; charset=utf-8")
            return
        data, body_error = self._read_json_body()
        if body_error:
            self._json(413 if "too large" in body_error else 400, {"error": body_error})
            return
        if data is None:
            self._json(400, {"error": "Request body must be a JSON object."})
            return

        if self.path == "/api/conversation/new":
            session = self._session()
            if session is None:
                self._json(401, {"error": "This tab's in-memory session expired. Reload the preview to start a fresh session."})
                return
            session = SESSION_STORE.new_conversation(session.token)
            if session is None:
                self._json(401, {"error": "This tab's in-memory session expired. Reload the preview to start a fresh session."})
                return
            self._json(200, _conversation_payload(session), {SESSION_HEADER: session.token})
            return

        if self.path == "/api/conversation/select":
            conversation_id = data.get("conversation_id")
            if not isinstance(conversation_id, str) or len(conversation_id) > 64:
                self._json(400, {"error": "Select a valid conversation from this tab's history."})
                return
            session = self._session()
            if session is None:
                self._json(401, {"error": "This tab's in-memory session expired. Reload the preview to start a fresh session."})
                return
            session = SESSION_STORE.select_conversation(session.token, conversation_id)
            if session is None:
                self._json(404, {"error": "That conversation is no longer in this tab's history."})
                return
            self._json(200, _conversation_payload(session), {SESSION_HEADER: session.token})
            return

        question_value = data.get("question")
        if not isinstance(question_value, str):
            self._json(400, {"error": "Send a JSON object with a text question."})
            return
        if set(data) - {"question", "use_ai"}:
            self._json(400, {"error": "The question request may contain only question and use_ai fields."})
            return
        use_ai = data.get("use_ai", False)
        if not isinstance(use_ai, bool):
            self._json(400, {"error": "use_ai must be a boolean opt-in."})
            return
        question = question_value.strip()
        if not question or len(question) > MAX_QUESTION_CHARS:
            self._json(400, {"error": f"Question must contain 1–{MAX_QUESTION_CHARS} characters."})
            return
        try:
            requested_token = self.headers.get(SESSION_HEADER)
            session, created = SESSION_STORE.get_or_create(requested_token)
            with session.lock:
                conversation = session.active_conversation()
                if _classify(question) == "unsupported":
                    result = {
                        "status": "not_available",
                        "answer_text": "",
                        "evidence": {},
                        "limitations": [],
                        "route": {
                            "status": "unsupported", "module": None, "module_label": None,
                            "modules": [], "target_kind": "unsupported", "target_id": None,
                            "metric_id": None, "period": None, "value_field": None,
                            "follow_up": False,
                            "reason": "This standalone preview does not forecast or establish causal drivers; review actions are limited to actions already emitted by the calculated report.",
                            "clarification": None,
                        },
                    }
                else:
                    result = conversation.question_session.ask(question)
                answer = _answer(question, session.report)
                answer = _apply_question_result(answer, result, question)
                classified_key = _classify(question)
                route_module = result.get("route", {}).get("module")
                module_key = classified_key if classified_key not in {"unknown", "unsupported"} else route_module
                if module_key in {None, "unknown", "unsupported"}:
                    module_key = "executive_reporting"
                answer["suggestions"] = _suggestions_for(str(module_key), session.report, question)
                answer["question_status"] = result.get("status", "not_available")
                answer["route"] = result.get("route", {})
                answer["verified_response"] = str(answer.get("response", ""))
                answer["ai_status"] = "not_requested"
                if use_ai:
                    if (
                        result.get("status") != "answered"
                        or session.report.get("demo_mode") is not True
                        or result.get("route", {}).get("follow_up") is True
                    ):
                        answer["ai_status"] = "not_applicable"
                    else:
                        try:
                            ai_context = generative_ai.build_report_context(
                                session.report,
                                question=question,
                                verified_answer=answer["verified_response"],
                                route=result.get("route", {}),
                                routed_result=result,
                                module_hint=str(module_key),
                                report_actions=answer.get("report_actions", []),
                                recommendation_requested=_asks_recommendations(question),
                            )
                            if generative_ai.contains_sensitive_input(ai_context):
                                answer["ai_status"] = "skipped_sensitive_input"
                            else:
                                ai_status, interpretation = _generate_session_interpretation(
                                    session, ai_context, allow_operator_fallback=True,
                                )
                                answer["ai_status"] = ai_status
                                if interpretation is not None:
                                    answer["ai_interpretation"] = interpretation
                        except Exception:
                            # The deterministic answer remains valid if optional AI handling fails.
                            answer["ai_status"] = "unavailable"
                now = time.monotonic()
                timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
                stored_answer = deepcopy(answer)
                conversation.messages.extend((
                    {"role": "user", "content": question, "created_at": timestamp},
                    {"role": "assistant", "content": answer.get("response", ""), "payload": stored_answer, "created_at": timestamp},
                ))
                max_messages = SESSION_STORE.max_turns_per_conversation * 2
                if len(conversation.messages) > max_messages:
                    del conversation.messages[:len(conversation.messages) - max_messages]
                if conversation.title == "New conversation":
                    conversation.title = question[:48] + ("…" if len(question) > 48 else "")
                conversation.updated_at = timestamp
                conversation.last_active_monotonic = now
                session.last_activity = now
                answer["conversation"] = _conversation_payload(session, include_report=False)
                if created and requested_token:
                    answer["session_notice"] = (
                        "This tab's in-memory session had expired or the preview restarted; a fresh session was started. "
                        "Expired inspection metadata and clarification notes were discarded; upload bytes had already been deleted."
                    )
            self._json(200, answer, {SESSION_HEADER: session.token})
        except Exception as exc:  # do not leak source rows or stack traces into this preview
            self._json(500, {"error": f"Local analysis failed: {type(exc).__name__}. Check the preview server log."})

    def log_message(self, format: str, *args: Any) -> None:
        # Never log raw request lines, queries, headers, bodies, or arbitrary paths.
        route = getattr(self, "path", "").partition("?")[0]
        known_routes = {
            "/", "/index.html", "/api/session", "/api/health", "/api/summary", "/api/ask",
            "/api/ai/settings", "/api/ai/settings/test", "/api/ai/settings/remove",
            "/api/conversation/new", "/api/conversation/select", "/api/customer/ask",
            "/api/customer/conversation/new", "/api/upload/inspect", "/api/upload/clarifications",
            "/api/upload/clear", "/api/upload/analyze",
        }
        known_routes.update({
            f"/api/export/{mode}/{file_format}"
            for mode in ("demo", "customer") for file_format in ("csv", "xlsx", "html")
        })
        if route not in known_routes:
            route = "/<unmatched>"
        method = self.command if self.command in {"GET", "POST", "HEAD", "OPTIONS"} else "OTHER"
        raw_status = str(args[1]) if len(args) > 1 else "-"
        status = raw_status if re.fullmatch(r"[0-9]{3}|-", raw_status) else "-"
        sys.stderr.write(f"{self.log_date_time_string()} {method} {route} {status}\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the standalone EKBI preview with optional server-side OpenAI interpretation of the synthetic report.")
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind locally by default; use 0.0.0.0 only behind a trusted preview proxy.",
    )
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    server = PreviewHTTPServer((args.host, args.port), PreviewHandler)
    print(f"EKBI interactive local preview listening on http://{args.host}:{args.port}")
    print("Synthetic demo chat and customer-report Q&A are separate. Optional OpenAI use is off unless configured and explicitly opted in; customer-report requests send only the current question and filtered calculation metadata, never report values or source rows. Upload bytes are request-scoped; aggregate reports export as CSV, XLSX, or self-contained HTML.")
    print(f"Synthetic-chat OpenAI operator key configured: {generative_ai.provider_configuration()['configured']}; customer-managed session keys enabled: {credential_vault.configuration_status() == 'ready'} (explicit one-question opt-in required).")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
