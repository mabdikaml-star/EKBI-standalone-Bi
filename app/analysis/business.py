from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .common import RowRef, date_value, decimal_value, is_iso_period, raw_text, selected_rows, sum_decimal
from .parsing import parse_date
from .precision import decimal_precision
from .privacy import Pseudonymizer
from .types import MetricResult, TableInput, decimal_metric, unavailable


@dataclass(frozen=True)
class ComparisonOptions:
    sales_period: str | None
    inventory_snapshot_date: str | None
    quantity_unit: str | None
    key_correspondence_confirmed: bool = False
    sales_returns_unit_treatment_confirmed: bool = False
    sales_included_statuses: tuple[str, ...] = ()
    inventory_included_statuses: tuple[str, ...] = ()
    sales_all_rows_eligible_confirmed: bool = False
    inventory_all_rows_eligible_confirmed: bool = False
    sales_row_grain_confirmed: bool = False
    inventory_row_grain: str | None = None  # sku | sku_location
    inventory_duplicate_aggregation_confirmed: bool = False
    inventory_duplicate_aggregation_rule: str | None = None
    inventory_location_rollup_confirmed: bool = False


def _unavailable(metric_id: str, reason: str, sales: TableInput, inventory: TableInput, **kwargs: Any) -> MetricResult:
    return unavailable(metric_id, reason, source_tables=[sales.table_id, inventory.table_id], **kwargs)


def _selected_snapshot(table: TableInput, refs: list[RowRef], date_text: str) -> tuple[list[RowRef], int, str | None]:
    target = parse_date(date_text)
    if target is None or target.isoformat() != date_text:
        return [], 0, "Inventory snapshot date must be an explicit ISO date."
    selected: list[RowRef] = []
    unknown = 0
    for ref in refs:
        value, state = date_value(table, ref.row, "snapshot_date")
        if state != "valid" or value is None:
            unknown += 1
        elif value == target:
            selected.append(ref)
    return selected, unknown, None


@decimal_precision
def compare_sales_to_inventory(
    sales_table: TableInput,
    inventory_table: TableInput,
    options: ComparisonOptions,
    *,
    pseudonymizer: Pseudonymizer | None,
) -> MetricResult:
    metric_id = "business.sales_vs_inventory_snapshot"
    if not options.key_correspondence_confirmed:
        return _unavailable(metric_id, "Confirm that the explicitly mapped sales and inventory product keys share the same product master; no general join is inferred.", sales_table, inventory_table)
    if not options.sales_returns_unit_treatment_confirmed:
        return _unavailable(metric_id, "Confirm the approved sales return-unit treatment before comparing sales quantity with a stock snapshot.", sales_table, inventory_table)
    if not options.sales_row_grain_confirmed:
        return _unavailable(metric_id, "Confirm one sales line or one complete order/header grain.", sales_table, inventory_table)
    if options.inventory_row_grain not in {"sku", "sku_location"}:
        return _unavailable(metric_id, "Confirm inventory row grain as SKU or SKU+location.", sales_table, inventory_table)
    if not options.sales_period or not is_iso_period(options.sales_period):
        return _unavailable(metric_id, "Select the exact sales period in YYYY-MM format.", sales_table, inventory_table)
    if not options.inventory_snapshot_date:
        return _unavailable(metric_id, "Select an explicit inventory snapshot date.", sales_table, inventory_table)
    if not options.quantity_unit:
        return _unavailable(metric_id, "Select a compatible quantity unit.", sales_table, inventory_table)
    if pseudonymizer is None:
        return _unavailable(metric_id, "A per-account pseudonymizer is required; raw item IDs are never emitted.", sales_table, inventory_table)
    for field, table in (("sku", sales_table), ("sku", inventory_table), ("period", sales_table), ("quantity", sales_table), ("snapshot_date", inventory_table), ("selected_quantity", inventory_table)):
        if not table.has(field):
            return _unavailable(metric_id, f"Required mapped field {field} is missing.", sales_table, inventory_table)
    if options.inventory_row_grain == "sku_location" and not inventory_table.has("location_id"):
        return _unavailable(metric_id, "SKU+location inventory grain requires a mapped location_id.", sales_table, inventory_table)
    if options.inventory_row_grain == "sku_location" and not options.inventory_location_rollup_confirmed:
        return _unavailable(metric_id, "Confirm an upstream inventory roll-up across locations before comparing SKU-level sales with inventory.", sales_table, inventory_table)

    sales_selection = selected_rows(sales_table, statuses=options.sales_included_statuses, all_rows_eligible_confirmed=options.sales_all_rows_eligible_confirmed)
    inventory_selection = selected_rows(inventory_table, statuses=options.inventory_included_statuses, all_rows_eligible_confirmed=options.inventory_all_rows_eligible_confirmed)
    if sales_selection.error or inventory_selection.error:
        return _unavailable(metric_id, sales_selection.error or inventory_selection.error or "Status selection unavailable.", sales_table, inventory_table)

    sales_by_key: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
    missing_sales_key = missing_sales_quantity = invalid_sales_quantity = 0
    sales_unit_errors = 0
    for ref in sales_selection.rows:
        period = raw_text(sales_table.source_value(ref.row, "period"))
        if period != options.sales_period:
            continue
        key = raw_text(sales_table.source_value(ref.row, "sku"))
        if key is None:
            missing_sales_key += 1
            continue
        quantity, state = decimal_value(sales_table, ref.row, "quantity")
        if state == "missing":
            missing_sales_quantity += 1
            continue
        if state == "invalid" or quantity is None:
            invalid_sales_quantity += 1
            continue
        if sales_table.has("quantity_unit") and raw_text(sales_table.source_value(ref.row, "quantity_unit")) != options.quantity_unit:
            sales_unit_errors += 1
            continue
        sales_by_key[key] += quantity

    inventory_refs, unknown_snapshot, snapshot_error = _selected_snapshot(inventory_table, inventory_selection.rows, options.inventory_snapshot_date)
    if snapshot_error:
        return _unavailable(metric_id, snapshot_error, sales_table, inventory_table)
    inventory_by_key: dict[tuple[str, ...], Decimal] = defaultdict(lambda: Decimal(0))
    missing_inventory_key = missing_inventory_quantity = invalid_inventory_quantity = 0
    inventory_unit_errors = 0
    duplicate_groups: dict[tuple[str, ...], int] = defaultdict(int)
    for ref in inventory_refs:
        sku = raw_text(inventory_table.source_value(ref.row, "sku"))
        location = raw_text(inventory_table.source_value(ref.row, "location_id")) if options.inventory_row_grain == "sku_location" and inventory_table.has("location_id") else None
        key = (sku,) if sku is not None and options.inventory_row_grain == "sku" else ((sku, location) if sku is not None and location is not None else None)
        if key is None:
            missing_inventory_key += 1
            continue
        duplicate_groups[key] += 1
        quantity, state = decimal_value(inventory_table, ref.row, "selected_quantity")
        if state == "missing":
            missing_inventory_quantity += 1
            continue
        if state == "invalid" or quantity is None:
            invalid_inventory_quantity += 1
            continue
        if inventory_table.has("quantity_unit") and raw_text(inventory_table.source_value(ref.row, "quantity_unit")) != options.quantity_unit:
            inventory_unit_errors += 1
            continue
        inventory_by_key[key] += quantity
    duplicate_count = sum(count - 1 for count in duplicate_groups.values() if count > 1)
    if duplicate_count and not (options.inventory_duplicate_aggregation_confirmed and options.inventory_duplicate_aggregation_rule == "sum"):
        return _unavailable(metric_id, "Duplicate inventory keys block the side-by-side comparison until an explicit aggregation rule is confirmed.", sales_table, inventory_table, exceptions={"duplicate_inventory_keys": duplicate_count})
    if sales_unit_errors or inventory_unit_errors:
        return _unavailable(metric_id, "Sales and inventory quantity units do not match the explicitly selected unit.", sales_table, inventory_table, exceptions={"sales_quantity_unit_mismatch": sales_unit_errors, "inventory_quantity_unit_mismatch": inventory_unit_errors})
    if not sales_by_key and not inventory_by_key:
        return _unavailable(metric_id, "No valid product quantities are available for the selected period and snapshot.", sales_table, inventory_table)

    # SKU+location rows roll up only after the user confirms the mapping; totals
    # by product key are presented beside sales quantity, not as a ratio.
    inventory_product_totals: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
    for key, amount in inventory_by_key.items():
        inventory_product_totals[key[0]] += amount
    all_keys = set(sales_by_key) | set(inventory_product_totals)
    group_rows: list[dict[str, Any]] = []
    for key in sorted(all_keys):
        label = pseudonymizer.label("product", key)
        group_rows.append({
            "product": label,
            "sales_quantity": format(sales_by_key[key], "f") if key in sales_by_key else None,
            "inventory_snapshot_quantity": format(inventory_product_totals[key], "f") if key in inventory_product_totals else None,
        })
    missing_values = missing_sales_key + missing_sales_quantity + invalid_sales_quantity + missing_inventory_key + missing_inventory_quantity + invalid_inventory_quantity + unknown_snapshot
    status = "partial" if missing_values else "complete"
    return MetricResult(
        metric_id=metric_id, status=status, value=len(group_rows), unit="masked product comparisons", display_value=str(len(group_rows)),
        formula="Side-by-side sales quantity for an explicitly selected period and signed quantity at an explicitly selected inventory snapshot; no ratio or causal inference.",
        source_tables=[sales_table.table_id, inventory_table.table_id],
        source_fields=sorted({sales_table.mapping.get(f, f) for f in ["period", "sku", "quantity", "quantity_unit"] if sales_table.has(f)} | {inventory_table.mapping.get(f, f) for f in ["snapshot_date", "sku", "location_id", "selected_quantity", "quantity_unit"] if inventory_table.has(f)}),
        grain=f"sales {options.sales_period}; inventory {options.inventory_snapshot_date}",
        filters=[f"period={options.sales_period}", f"snapshot_date={options.inventory_snapshot_date}", f"unit={options.quantity_unit}"],
        exceptions={
            "missing_sales_product_key": missing_sales_key,
            "missing_sales_quantity": missing_sales_quantity,
            "invalid_sales_quantity": invalid_sales_quantity,
            "missing_inventory_product_key": missing_inventory_key,
            "missing_inventory_quantity": missing_inventory_quantity,
            "invalid_inventory_quantity": invalid_inventory_quantity,
            "unknown_snapshot_date": unknown_snapshot,
            "duplicate_inventory_keys": duplicate_count,
        },
        caveats=["Inventory IDs are per-account pseudonyms.", "No stock-cover, stockout, reorder, or causal claim is produced."],
        details={"groups": group_rows, "missing_or_invalid_count": missing_values},
    )


def evidence_summary(metrics: dict[str, MetricResult]) -> MetricResult:
    """Build a qualitative evidence index; never score, forecast, or infer causality."""
    ordered = [metrics[key] for key in sorted(metrics)]
    if not ordered:
        return unavailable("executive.evidence_summary", "No approved metric results are available.")
    statuses = [metric.status for metric in ordered]
    overall = "complete" if all(status == "complete" for status in statuses) else "partial"
    items = []
    for metric in ordered:
        items.append({
            "metric_id": metric.metric_id,
            "definition_version": metric.definition_version,
            "status": metric.status,
            "value": metric.value,
            "unit": metric.unit,
            "source_tables": metric.source_tables,
            "source_fields": metric.source_fields,
            "grain": metric.grain,
            "filters": metric.filters,
            "assumptions": metric.assumptions,
            "exclusions": metric.caveats,
            "exceptions": metric.exceptions,
            "safe_aggregate_details": metric.details,
        })
    return MetricResult(
        metric_id="executive.evidence_summary", status=overall, value=len(items), unit="approved metrics", display_value=str(len(items)),
        formula="Evidence index of approved metric statuses, version, lineage, coverage, exceptions, assumptions, and limitations.",
        source_tables=sorted({table for metric in ordered for table in metric.source_tables}),
        source_fields=sorted({field for metric in ordered for field in metric.source_fields}),
        caveats=["No weighted health score, causal claim, forecast, or invented recommendation."],
        details={"metrics": items, "overall_status": overall, "prohibited_output": ["weighted health score", "causal claim", "forecast"]},
    )
