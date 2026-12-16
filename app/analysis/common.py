from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, localcontext
from functools import wraps
from typing import Any, Iterable

from .parsing import parse_bool, parse_date, parse_decimal
from .types import MetricResult, TableInput, decimal_metric, unavailable


@dataclass(frozen=True)
class RowRef:
    index: int
    number: int
    row: dict[str, Any]


@dataclass
class SelectionResult:
    rows: list[RowRef]
    exceptions: dict[str, int] = field(default_factory=dict)
    excluded_count: int = 0
    error: str | None = None


def raw_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return None if text.strip() == "" else text


def selected_rows(
    table: TableInput,
    *,
    statuses: Iterable[str] | None = None,
    all_rows_eligible_confirmed: bool = False,
    status_field: str = "status",
) -> SelectionResult:
    status_values = tuple(statuses or ())
    selected: list[RowRef] = []
    exceptions: dict[str, int] = {"missing_status": 0}
    excluded = 0
    if table.has(status_field):
        if not status_values:
            return SelectionResult([], {}, 0, "Exact eligible status values must be explicitly selected.")
        allowed = set(status_values)
        for index, row in enumerate(table.rows):
            status = raw_text(table.source_value(row, status_field))
            if status is None:
                exceptions["missing_status"] += 1
                excluded += 1
                continue
            if status in allowed:
                selected.append(RowRef(index, row_number(table, index), row))
            else:
                excluded += 1
    else:
        if not all_rows_eligible_confirmed:
            return SelectionResult([], {}, 0, "Confirm that all rows are eligible when no status field is mapped.")
        selected = [RowRef(index, row_number(table, index), row) for index, row in enumerate(table.rows)]
    if not exceptions["missing_status"]:
        exceptions.pop("missing_status")
    return SelectionResult(selected, exceptions, excluded)


def row_number(table: TableInput, index: int) -> int:
    if table.row_numbers and index < len(table.row_numbers):
        return table.row_numbers[index]
    return index + 1


def required_text(table: TableInput, row: dict[str, Any], field_name: str) -> str | None:
    return raw_text(table.source_value(row, field_name))


def is_iso_period(value: str | None) -> bool:
    if value is None or len(value) != 7 or value[4] != "-":
        return False
    if not (value[:4].isdigit() and value[5:].isdigit()):
        return False
    month = int(value[5:])
    return 1 <= month <= 12


def currency_for_rows(
    table: TableInput,
    rows: list[RowRef],
    *,
    confirmed_currency: str | None,
) -> tuple[str | None, int, str | None]:
    if not confirmed_currency or raw_text(confirmed_currency) is None:
        return None, 0, "A currency must be explicitly confirmed."
    invalid = 0
    if table.has("currency"):
        for ref in rows:
            value = required_text(table, ref.row, "currency")
            if value is None or value != confirmed_currency:
                invalid += 1
        if invalid:
            return confirmed_currency, invalid, "Missing or mixed currency in the selected population."
    return confirmed_currency, invalid, None


def tax_basis_for_rows(
    table: TableInput,
    rows: list[RowRef],
    *,
    confirmed_tax_basis: str | None,
) -> tuple[str | None, int, str | None]:
    if not confirmed_tax_basis or raw_text(confirmed_tax_basis) is None:
        return None, 0, "A tax basis must be explicitly confirmed."
    invalid = 0
    if table.has("tax_basis"):
        for ref in rows:
            value = required_text(table, ref.row, "tax_basis")
            if value is None or value != confirmed_tax_basis:
                invalid += 1
        if invalid:
            return confirmed_tax_basis, invalid, "Missing or mixed tax basis in the selected population."
    return confirmed_tax_basis, invalid, None


def decimal_value(table: TableInput, row: dict[str, Any], field_name: str) -> tuple[Decimal | None, str]:
    raw = table.source_value(row, field_name)
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        return None, "missing"
    result = parse_decimal(raw)
    if result is None:
        return None, "invalid"
    return result, "valid"


def date_value(table: TableInput, row: dict[str, Any], field_name: str) -> tuple[date | None, str]:
    raw = table.source_value(row, field_name)
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        return None, "missing"
    result = parse_date(raw)
    if result is None:
        return None, "invalid"
    return result, "valid"


def bool_value(table: TableInput, row: dict[str, Any], field_name: str) -> tuple[bool | None, str]:
    raw = table.source_value(row, field_name)
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        return None, "missing"
    result = parse_bool(raw)
    if result is None:
        return None, "invalid"
    return result, "valid"


def sum_decimal(values: Iterable[Decimal]) -> Decimal:
    total = Decimal(0)
    for value in values:
        total += value
    return total


def table_lineage(table: TableInput, fields: Iterable[str]) -> dict[str, Any]:
    return {
        "source_tables": [table.table_id],
        "source_fields": sorted({field for field in fields if table.has(field)}),
    }


def unavailable_for_selection(metric_id: str, table: TableInput, selection: SelectionResult, fields: Iterable[str], unit: str = "") -> MetricResult | None:
    if selection.error:
        return unavailable(metric_id, selection.error, unit=unit, source_tables=[table.table_id], source_fields=list(fields))
    return None


def metric_total(
    metric_id: str,
    value: Decimal | None,
    *,
    table: TableInput,
    fields: Iterable[str],
    currency: str,
    status: str = "complete",
    exceptions: dict[str, int] | None = None,
    caveats: list[str] | None = None,
    details: dict[str, Any] | None = None,
    formula: str = "",
    grain: str = "",
    filters: list[str] | None = None,
) -> MetricResult:
    return decimal_metric(
        metric_id,
        value,
        status=status,  # type: ignore[arg-type]
        unit=currency,
        display_kind="money",
        formula=formula,
        source_tables=[table.table_id],
        source_fields=sorted({f for f in fields if table.has(f)}),
        grain=grain,
        filters=filters or [],
        exceptions=exceptions or {},
        caveats=caveats or [],
        details=details or {},
    )
