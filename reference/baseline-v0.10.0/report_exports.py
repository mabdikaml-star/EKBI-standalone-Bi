"""Safe in-memory exports for the standalone preview's aggregate reports.

Only the report payload already held in the current preview session is exported.
The module never opens, copies, or writes an uploaded source file.
"""
from __future__ import annotations

import csv
import html
import importlib.util
import io
import json
import math
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

MAX_REPORT_EXPORT_BYTES = 16 * 1024 * 1024
MAX_XLSX_CELL_CHARS = 32_767

EXPORT_MIME_TYPES = {
    "csv": "text/csv; charset=utf-8",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "html": "text/html; charset=utf-8",
}

CSV_FIELDS = (
    "record_type", "report_mode", "report_title", "report_status", "generated_at",
    "module", "module_status", "item_id", "label", "value", "unit", "available",
    "numerator", "denominator", "formula", "reason", "source_tables", "source_fields",
    "filters", "aggregation_grain", "limitations", "group_name", "row_index", "series", "details",
)

MODULE_NOTE_FIELDS = (
    ("assumption", "assumptions"),
    ("interpretation", "interpretations"),
    ("limitation", "limitations"),
    ("action", "actions"),
    ("clarification", "clarification_questions"),
)


def available_export_formats() -> list[str]:
    """Return formats supported by this runtime; PDF is intentionally not advertised."""
    formats = ["csv"]
    if importlib.util.find_spec("openpyxl") is not None:
        formats.append("xlsx")
    formats.append("html")
    return formats


class ExportError(ValueError):
    """An expected export validation or runtime-capability error."""


def _json_text(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return str(value)


def _display(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple)):
        return _json_text(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _normalise_bundle(bundle: Any, mode: str) -> dict[str, Any]:
    if mode not in {"demo", "customer"}:
        raise ExportError("Choose a supported report type.")
    if not isinstance(bundle, dict):
        raise ExportError("The requested report is not available in this tab.")

    if mode == "demo":
        report = bundle.get("report") if isinstance(bundle.get("report"), dict) else bundle
        if report.get("demo_mode") is not True:
            raise ExportError("The synthetic demo report is unavailable.")
        dashboard = bundle.get("dashboard") if isinstance(bundle.get("dashboard"), dict) else {}
        review: dict[str, Any] = {}
        generated_at = bundle.get("generated_at")
        mode_label = "Synthetic demo"
        title = "EKBI synthetic demo report"
    else:
        report = bundle.get("report")
        if not isinstance(report, dict) or report.get("demo_mode") is True:
            raise ExportError("A separate customer-data report is not available in this tab.")
        dashboard = bundle.get("dashboard") if isinstance(bundle.get("dashboard"), dict) else {}
        review = bundle.get("review") if isinstance(bundle.get("review"), dict) else {}
        generated_at = bundle.get("generated_at")
        mode_label = "Customer-data analysis"
        title = "EKBI customer-data report"

    if not isinstance(report.get("modules"), dict):
        raise ExportError("The requested report is incomplete and cannot be exported.")
    if not isinstance(generated_at, str) or not generated_at.strip():
        generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return {
        "mode": mode,
        "mode_label": mode_label,
        "title": title,
        "report": report,
        "dashboard": dashboard,
        "review": review,
        "generated_at": generated_at,
        "status": str(report.get("status", "unknown")),
    }


def _metric_rows(context: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    modules = context["report"].get("modules", {})
    if not isinstance(modules, dict):
        return rows
    for module_key, module in modules.items():
        if not isinstance(module, dict):
            continue
        metrics = module.get("metrics", [])
        if isinstance(metrics, dict):
            metric_iterable: Iterable[Any] = [
                ({"id": metric_id, **metric} if isinstance(metric, dict) and "id" not in metric else metric)
                for metric_id, metric in metrics.items()
            ]
        elif isinstance(metrics, list):
            metric_iterable = metrics
        else:
            continue
        for metric in metric_iterable:
            if not isinstance(metric, dict):
                continue
            value = metric.get("value")
            available = metric.get("available")
            if not isinstance(available, bool):
                available = value is not None
            rows.append({
                "module": str(module.get("name") or module_key),
                "module_key": str(module_key),
                "module_status": str(module.get("status", "unknown")),
                "item_id": str(metric.get("id") or ""),
                "label": str(metric.get("label") or metric.get("id") or "Metric"),
                "value": value,
                "unit": metric.get("unit", ""),
                "available": available,
                "numerator": metric.get("numerator"),
                "denominator": metric.get("denominator"),
                "formula": metric.get("formula", ""),
                "reason": metric.get("reason", ""),
                "source_tables": _as_list(metric.get("source_tables")),
                "source_fields": _as_list(metric.get("source_fields")),
                "filters": _as_list(metric.get("filters")),
                "aggregation_grain": metric.get("aggregation_grain", ""),
                "limitations": _as_list(metric.get("limitations")),
            })
    return rows


def _segment_rows(context: dict[str, Any]) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    modules = context["report"].get("modules", {})
    if not isinstance(modules, dict):
        return output
    for module_key, module in modules.items():
        if not isinstance(module, dict):
            continue
        segments = module.get("segments", {})
        if not isinstance(segments, dict):
            continue
        for segment_key, values in segments.items():
            if not isinstance(values, list):
                continue
            for index, row in enumerate(values, start=1):
                if isinstance(row, dict):
                    output.append({
                        "module": str(module.get("name") or module_key),
                        "group_name": str(segment_key),
                        "row_index": index,
                        "details": row,
                    })
    return output


def _quality_rows(context: dict[str, Any]) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    modules = context["report"].get("modules", {})
    if not isinstance(modules, dict):
        return output
    for module_key, module in modules.items():
        if not isinstance(module, dict):
            continue
        quality = module.get("data_quality", {})
        if not isinstance(quality, dict):
            continue
        for key, value in quality.items():
            output.append({"module": str(module.get("name") or module_key), "label": str(key), "value": value})
    return output


def _note_rows(context: dict[str, Any]) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    modules = context["report"].get("modules", {})
    if isinstance(modules, dict):
        for module_key, module in modules.items():
            if not isinstance(module, dict):
                continue
            module_name = str(module.get("name") or module_key)
            for note_type, field in MODULE_NOTE_FIELDS:
                for value in _as_list(module.get(field)):
                    output.append({"module": module_name, "label": note_type, "details": value})
    for value in _as_list(context["report"].get("privacy_notes")):
        output.append({"module": "Report", "label": "privacy note", "details": value})
    for value in _as_list(context["report"].get("clarification_questions")):
        output.append({"module": "Report", "label": "run-level clarification", "details": value})
    return output


def _source_rows(context: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for source in _as_list(context["report"].get("source_manifest")):
        if isinstance(source, dict):
            rows.append({
                "item_id": source.get("table_id", ""),
                "label": source.get("display_name", source.get("table_id", "")),
                "value": source.get("selected_role", ""),
                "available": source.get("selected", False),
                "details": source,
            })
    return rows


def _review_rows(context: dict[str, Any]) -> list[dict[str, Any]]:
    review = context["review"]
    if not isinstance(review, dict):
        return []
    rows: list[dict[str, Any]] = []
    for item in _as_list(review.get("table_roles")):
        if isinstance(item, dict):
            rows.append({
                "item_id": item.get("table_id", ""), "label": item.get("display_name", "Table role"),
                "value": item.get("role") or "explicitly excluded", "details": item,
            })
    for mapping in _as_list(review.get("field_mappings")):
        if not isinstance(mapping, dict):
            continue
        for field in _as_list(mapping.get("fields")):
            if isinstance(field, dict):
                rows.append({
                    "item_id": mapping.get("table_id", ""),
                    "label": f"{mapping.get('display_name') or mapping.get('table_id') or 'Table'} · {field.get('field', 'field')}",
                    "value": field.get("header") or "not mapped",
                    "details": {"role": mapping.get("role"), **field},
                })
    definitions = review.get("business_definitions", {})
    if isinstance(definitions, dict):
        for key, value in definitions.items():
            rows.append({"label": str(key), "value": value, "details": value})
    for limitation in _as_list(review.get("limitations")):
        rows.append({"label": "preview limitation", "details": limitation})
    return rows


def _chart_rows(context: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    charts = _as_list(context["dashboard"].get("charts"))
    for chart in charts:
        if not isinstance(chart, dict):
            continue
        title = str(chart.get("title", "Chart"))
        labels = _as_list(chart.get("labels"))
        unit = chart.get("unit", "")
        if chart.get("kind") == "pie":
            for label, value in zip(labels, _as_list(chart.get("values"))):
                rows.append({"group_name": title, "label": label, "series": "Value", "value": value, "unit": unit, "details": chart.get("caption", "")})
            continue
        for series in _as_list(chart.get("series")):
            if not isinstance(series, dict):
                continue
            for label, value in zip(labels, _as_list(series.get("values"))):
                rows.append({"group_name": title, "label": label, "series": series.get("name", "Series"), "value": value, "unit": unit, "details": chart.get("caption", "")})
    return rows


def _records(context: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    def add(record_type: str, **values: Any) -> None:
        row = {field: "" for field in CSV_FIELDS}
        row.update({"record_type": record_type, "report_mode": context["mode_label"], "report_title": context["title"], "report_status": context["status"], "generated_at": context["generated_at"]})
        row.update(values)
        rows.append(row)

    add("report", label="Report status", value=context["status"], available=True, details={
        "package_version": context["report"].get("package_version"),
        "report_schema_version": context["report"].get("report_schema_version"),
        "demo_notice": context["report"].get("demo_notice"),
        "selected_table_ids": context["report"].get("selected_table_ids", []),
    })
    for item in _metric_rows(context):
        add("metric", **item)
    for item in _segment_rows(context):
        add("aggregate_segment", **item)
    for item in _quality_rows(context):
        add("data_quality", **item)
    for item in _note_rows(context):
        add("note", **item)
    for item in _source_rows(context):
        add("source", **item)
    for item in _review_rows(context):
        add("confirmed_definition", **item)
    for item in _chart_rows(context):
        add("chart_point", **item)
    return rows


def _cell_text(value: Any) -> str:
    return _display(value)


def _csv_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, Decimal)):
        if isinstance(value, float) and not math.isfinite(value):
            return ""
        return str(value)
    text = _cell_text(value)
    # Excel and common spreadsheet clients interpret these prefixes as formulas.
    # Preserve a leading minus on a valid numeric value, but force other formula-like
    # text (including workbook-controlled labels) to remain inert when opened.
    leading = text.lstrip(" \t\r\n")
    if leading.startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")):
        try:
            numeric = Decimal(text.strip())
        except (InvalidOperation, ValueError):
            numeric = None
        if numeric is None or not numeric.is_finite():
            return "'" + text
    return text


def _render_csv(context: dict[str, Any]) -> bytes:
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=CSV_FIELDS, extrasaction="ignore", lineterminator="\r\n")
    writer.writeheader()
    for row in _records(context):
        writer.writerow({key: _csv_cell(value) for key, value in row.items()})
    return ("\ufeff" + output.getvalue()).encode("utf-8")


def _safe_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None
    return result if result.is_finite() else None


def _excel_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value if not isinstance(value, float) or math.isfinite(value) else None
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        if value == value.to_integral_value():
            return int(value)
        return float(value)
    # All strings are written as explicit string cells, even if they start with '='.
    text = _display(value)
    if len(text) > MAX_XLSX_CELL_CHARS:
        raise ExportError("A report field exceeds Excel's per-cell text limit; use CSV or self-contained HTML.")
    return text


def _append_safe_row(ws: Any, values: list[Any]) -> None:
    """Append a row while forcing every text value to an OOXML string cell."""
    ws.append(values)
    for cell in ws[ws.max_row]:
        if isinstance(cell.value, str):
            cell.data_type = "s"


def _style_table(ws: Any, header_row: int = 1) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    header_fill = PatternFill("solid", fgColor="17365D")
    for cell in ws[header_row]:
        cell.fill = header_fill
        cell.font = Font(color="FFFFFF", bold=True)
        cell.alignment = Alignment(vertical="top", wrap_text=True)
    ws.freeze_panes = f"A{header_row + 1}"
    if ws.max_row >= header_row and ws.max_column:
        ws.auto_filter.ref = f"A{header_row}:{get_column_letter(ws.max_column)}{ws.max_row}"
    ws.sheet_view.showGridLines = False
    for column_cells in ws.iter_cols(min_row=1, max_row=min(ws.max_row, 80)):
        letter = get_column_letter(column_cells[0].column)
        values = [len(str(cell.value)) for cell in column_cells if cell.value is not None]
        ws.column_dimensions[letter].width = min(44, max(12, (max(values, default=10) + 2)))
    for row in ws.iter_rows(min_row=header_row + 1):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)


def _append_sheet(wb: Any, title: str, headers: list[str], rows: list[list[Any]], *, number_columns: set[int] | None = None) -> Any:
    ws = wb.create_sheet(title)
    ws.append(headers)
    numeric = number_columns or set()
    for row in rows:
        output: list[Any] = []
        for index, value in enumerate(row, start=1):
            if index in numeric:
                output.append(_excel_value(_safe_decimal(value)))
            else:
                output.append(_excel_value(value))
        _append_safe_row(ws, output)
    _style_table(ws)
    return ws


def _render_xlsx(context: dict[str, Any]) -> bytes:
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
    except ImportError as exc:
        raise ExportError("Excel workbook export is unavailable in this runtime; use CSV or self-contained HTML.") from exc

    wb = Workbook()
    summary = wb.active
    summary.title = "Summary"
    summary.sheet_view.showGridLines = False
    _append_safe_row(summary, ["EKBI local report export", context["title"]])
    _append_safe_row(summary, ["Report type", context["mode_label"]])
    _append_safe_row(summary, ["Status", context["status"].replace("_", " ").upper()])
    _append_safe_row(summary, ["Generated (UTC)", context["generated_at"]])
    _append_safe_row(summary, ["Selected source tables", sum(1 for source in _as_list(context["report"].get("source_manifest")) if isinstance(source, dict) and source.get("selected") is True)])
    _append_safe_row(summary, ["Privacy / scope", "Aggregate report only; source files and raw source rows are not included. Masked aggregate segments may be present."])
    _append_safe_row(summary, [])
    _append_safe_row(summary, ["Module", "Module status", "Metric", "Value", "Unit", "Available"])
    seen_modules: set[str] = set()
    for metric in _metric_rows(context):
        if metric["module_key"] in seen_modules:
            continue
        seen_modules.add(metric["module_key"])
        _append_safe_row(summary, [
            metric["module"], metric["module_status"], metric["label"],
            _excel_value(_safe_decimal(metric["value"])), _display(metric["unit"]),
            "Yes" if metric["available"] else "No",
        ])
    for cell in summary[1]:
        cell.fill = PatternFill("solid", fgColor="10243A")
        cell.font = Font(color="FFFFFF", bold=True, size=14)
    summary.merge_cells(start_row=1, start_column=2, end_row=1, end_column=6)
    for row_index in range(2, 7):
        summary.cell(row_index, 1).font = Font(bold=True, color="17365D")
    for cell in summary[8]:
        cell.fill = PatternFill("solid", fgColor="17365D")
        cell.font = Font(color="FFFFFF", bold=True)
        cell.alignment = Alignment(vertical="top", wrap_text=True)
    summary.freeze_panes = "A9"
    summary.auto_filter.ref = f"A8:F{max(8, summary.max_row)}"
    summary.column_dimensions["A"].width = 27
    summary.column_dimensions["B"].width = 22
    summary.column_dimensions["C"].width = 38
    summary.column_dimensions["D"].width = 18
    summary.column_dimensions["E"].width = 16
    summary.column_dimensions["F"].width = 14
    for row in summary.iter_rows(min_row=2):
        for cell in row:
            if cell.row != 8:
                cell.alignment = Alignment(vertical="top", wrap_text=True)

    metrics = _metric_rows(context)
    metric_headers = [
        "Module", "Module status", "Metric ID", "Metric", "Value", "Unit", "Available",
        "Numerator", "Denominator", "Formula", "Reason / withholding note", "Source tables",
        "Source fields", "Filters", "Aggregation grain", "Limitations",
    ]
    metric_rows = [[
        item["module"], item["module_status"], item["item_id"], item["label"],
        _excel_value(_safe_decimal(item["value"])), _display(item["unit"]),
        "Yes" if item["available"] else "No", _excel_value(_safe_decimal(item["numerator"])),
        _excel_value(_safe_decimal(item["denominator"])), item["formula"], item["reason"],
        item["source_tables"], item["source_fields"], item["filters"], item["aggregation_grain"], item["limitations"],
    ] for item in metrics]
    _append_sheet(wb, "Metrics", metric_headers, metric_rows, number_columns={5, 8, 9})

    segments = _segment_rows(context)
    segment_rows = [[item["module"], item["group_name"], item["row_index"], item["details"]] for item in segments]
    _append_sheet(wb, "Segments", ["Module", "Aggregate segment", "Row", "Aggregate values (JSON)"] , segment_rows, number_columns={3})

    quality = _quality_rows(context)
    quality_rows = [[item["module"], item["label"], item["value"]] for item in quality]
    _append_sheet(wb, "Data Quality", ["Module", "Check / count", "Value"], quality_rows)

    notes = _note_rows(context)
    note_rows = [[item["module"], item["label"], item["details"]] for item in notes]
    _append_sheet(wb, "Notes", ["Module", "Note type", "Detail"], note_rows)

    sources = _source_rows(context)
    source_rows = [[item["item_id"], item["label"], item["value"], item["available"], item["details"]] for item in sources]
    _append_sheet(wb, "Sources", ["Table ID", "Display name", "Selected role", "Selected", "Source metadata (JSON)"], source_rows)

    review = _review_rows(context)
    review_rows = [[item.get("item_id", ""), item.get("label", ""), item.get("value", ""), item.get("details", "")] for item in review]
    _append_sheet(wb, "Confirmed Review", ["Table ID", "Confirmed choice / field", "Value", "Details (JSON)"], review_rows)

    charts = _chart_rows(context)
    chart_rows = [[item["group_name"], item["label"], item["series"], _excel_value(_safe_decimal(item["value"])), item["unit"], item["details"]] for item in charts]
    _append_sheet(wb, "Chart Data", ["Chart", "Category / period", "Series", "Value", "Unit", "Caption"], chart_rows, number_columns={4})

    wb.properties.creator = "EKBI standalone preview"
    wb.properties.title = context["title"]
    wb.properties.subject = "Aggregate report export; source files are not included"
    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()


def _html_text(value: Any) -> str:
    return html.escape(_display(value), quote=True)


def _html_table(headers: list[str], rows: list[list[Any]]) -> str:
    head = "".join(f"<th scope=\"col\">{_html_text(value)}</th>" for value in headers)
    body = "".join("<tr>" + "".join(f"<td>{_html_text(value)}</td>" for value in row) + "</tr>" for row in rows)
    if not body:
        body = f"<tr><td colspan=\"{len(headers)}\" class=\"empty\">No data is available for this section.</td></tr>"
    return f"<div class=\"table-wrap\"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"


def _render_html(context: dict[str, Any]) -> bytes:
    report = context["report"]
    metrics = _metric_rows(context)
    metric_rows = [[
        item["module"], item["module_status"].replace("_", " ").upper(), item["label"],
        item["value"] if item["value"] is not None else "Not available", item["unit"],
        "Yes" if item["available"] else "No", item["formula"], item["source_tables"],
        item["source_fields"], item["filters"], item["aggregation_grain"], item["reason"], item["limitations"],
    ] for item in metrics]
    segments = _segment_rows(context)
    segment_rows = [[item["module"], item["group_name"], item["row_index"], item["details"]] for item in segments]
    quality_rows = [[item["module"], item["label"], item["value"]] for item in _quality_rows(context)]
    note_rows = [[item["module"], item["label"], item["details"]] for item in _note_rows(context)]
    source_rows = [[item["item_id"], item["label"], item["value"], item["available"], item["details"]] for item in _source_rows(context)]
    review_rows = [[item.get("item_id", ""), item.get("label", ""), item.get("value", ""), item.get("details", "")] for item in _review_rows(context)]
    chart_rows = [[item["group_name"], item["label"], item["series"], item["value"], item["unit"], item["details"]] for item in _chart_rows(context)]
    status = context["status"].replace("_", " ").upper()
    banner = report.get("demo_notice") if context["mode"] == "demo" else "Separate customer-data report · aggregate results only · no uploaded source files are included."
    if not banner:
        banner = "Aggregate report only. Source files and raw source rows are not included; masked aggregate segments may be present."
    contents = f"""<!doctype html>
<html lang="en-ZA">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light">
<meta name="robots" content="noindex,nofollow">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'">
<title>{_html_text(context['title'])}</title>
<style>
:root{{color-scheme:light;--ink:#152235;--muted:#586980;--line:#d7e0ea;--paper:#fff;--wash:#f2f6fa;--blue:#1259a6;--amber:#8b5c12}}
*{{box-sizing:border-box}}body{{margin:0;background:#edf2f7;color:var(--ink);font:14px/1.55 system-ui,-apple-system,"Segoe UI",Arial,sans-serif}}main{{max-width:1180px;margin:30px auto;padding:0 18px 48px}}header{{padding:24px;border:1px solid var(--line);border-radius:14px;background:var(--paper);box-shadow:0 5px 20px #1d355014}}.eyebrow{{color:var(--blue);font-size:11px;font-weight:800;letter-spacing:.12em;text-transform:uppercase}}h1{{margin:5px 0;font-size:clamp(24px,4vw,34px);line-height:1.2}}header p{{margin:8px 0 0;color:var(--muted)}}.meta{{display:flex;flex-wrap:wrap;gap:8px;margin-top:15px}}.pill{{padding:5px 10px;border:1px solid var(--line);border-radius:999px;background:var(--wash);font-size:12px;font-weight:750}}.status{{border-color:#d6bd8b;background:#fff7e6;color:var(--amber)}}section{{margin-top:17px;padding:20px;border:1px solid var(--line);border-radius:12px;background:var(--paper)}}h2{{margin:0 0 12px;font-size:18px}}h3{{margin:18px 0 8px;font-size:15px}}.table-wrap{{max-width:100%;overflow:auto;border:1px solid var(--line);border-radius:8px}}table{{width:100%;border-collapse:collapse;font-size:12px}}th,td{{min-width:100px;padding:8px 9px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top;white-space:pre-wrap;overflow-wrap:anywhere}}th{{position:sticky;top:0;background:#eaf1f8;color:#253b57;font-weight:800}}tr:last-child td{{border-bottom:0}}.empty{{color:var(--muted);text-align:center}}details{{margin-top:10px;border:1px solid var(--line);border-radius:8px;padding:10px 12px}}summary{{cursor:pointer;font-weight:800;color:#254a76}}footer{{padding:16px 3px;color:var(--muted);font-size:11px}}@media print{{body{{background:white}}main{{max-width:none;margin:0;padding:0}}header,section{{box-shadow:none;break-inside:avoid}}section{{break-inside:auto}}thead{{display:table-header-group}}tr{{break-inside:avoid}}.table-wrap{{overflow:visible}}}}
</style>
</head>
<body><main>
<header><div class="eyebrow">EKBI local report · {_html_text(context['mode_label'])}</div><h1>{_html_text(context['title'])}</h1><p>{_html_text(banner)}</p><div class="meta"><span class="pill status">Status: {_html_text(status)}</span><span class="pill">Generated (UTC): {_html_text(context['generated_at'])}</span><span class="pill">Schema: {_html_text(report.get('report_schema_version', 'not stated'))}</span></div></header>
<section><h2>Six-module KPIs</h2>{_html_table(['Module','Module status','Metric','Value','Unit','Available','Formula','Source tables','Source fields','Filters','Aggregation grain','Reason / withheld note','Limitations'], metric_rows)}</section>
<section><h2>Aggregate segments</h2><p>These rows are aggregate report segments already present in the report; original uploaded rows are not included.</p>{_html_table(['Module','Segment','Row','Aggregate values'], segment_rows)}</section>
<section><h2>Data quality</h2>{_html_table(['Module','Check','Value'], quality_rows)}</section>
<section><h2>Chart data</h2>{_html_table(['Chart','Category / period','Series','Value','Unit','Caption'], chart_rows)}</section>
<section><h2>Sources</h2>{_html_table(['Table ID','Display name','Selected role','Selected','Metadata'], source_rows)}</section>
<section><h2>Confirmed review</h2>{_html_table(['Table ID','Choice / field','Value','Details'], review_rows)}</section>
<section><h2>Assumptions, interpretations, limitations, and actions</h2>{_html_table(['Module','Note type','Detail'], note_rows)}</section>
<footer>Generated in memory by the standalone EKBI preview. This file contains report aggregates and report metadata only; it does not package uploaded source files. Keep the exported file in an appropriate location.</footer>
</main></body></html>"""
    return contents.encode("utf-8")


def render_report_export(bundle: Any, mode: str, file_format: str) -> tuple[bytes, str, str]:
    """Render an allowlisted report export fully in memory and return bytes/type/name."""
    if file_format not in EXPORT_MIME_TYPES:
        if file_format == "pdf":
            raise ExportError("PDF export is not available in this preview; use the self-contained HTML export for browser printing.")
        raise ExportError("Choose CSV, XLSX, or self-contained HTML export.")
    if file_format not in available_export_formats():
        raise ExportError("Excel workbook export is unavailable in this runtime; use CSV or self-contained HTML.")
    context = _normalise_bundle(bundle, mode)
    if file_format == "csv":
        content = _render_csv(context)
        suffix = "csv"
    elif file_format == "xlsx":
        content = _render_xlsx(context)
        suffix = "xlsx"
    else:
        content = _render_html(context)
        suffix = "html"
    if len(content) > MAX_REPORT_EXPORT_BYTES:
        raise ExportError("This report exceeds the 16 MiB download limit. Reduce the report detail or use another supported format.")
    basename = "ekbi-synthetic-demo-report" if mode == "demo" else "ekbi-customer-data-report"
    return content, EXPORT_MIME_TYPES[file_format], f"{basename}.{suffix}"
