from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from .common import (
    RowRef,
    bool_value,
    date_value,
    decimal_value,
    raw_text,
    selected_rows,
    sum_decimal,
)
from .parsing import parse_date
from .precision import decimal_precision
from .privacy import Pseudonymizer
from .types import MetricResult, TableInput, count_metric, decimal_metric, unavailable


@dataclass(frozen=True)
class InventoryOptions:
    snapshot_date: str | None
    quantity_field: Literal["quantity_on_hand", "quantity_available"] | None
    quantity_unit: str | None
    row_grain: Literal["sku", "sku_location"] | None
    confirmed_currency: str | None = None
    supplied_cost_meaning_confirmed: bool = False
    partial_cost_estimate_requested: bool = False
    duplicate_aggregation_confirmed: bool = False
    duplicate_aggregation_rule: Literal["sum"] | None = None
    included_statuses: tuple[str, ...] = ()
    all_rows_eligible_confirmed: bool = False


def _unavailable(metric_id: str, reason: str, table: TableInput, fields: list[str], **kwargs: Any) -> MetricResult:
    return MetricResult(
        metric_id=metric_id, status="unavailable", caveats=[reason] + kwargs.pop("caveats", []),
        source_tables=[table.table_id], source_fields=sorted({table.mapping.get(f, f) for f in fields if table.has(f)}),
        **kwargs,
    )


def _snapshot_rows(table: TableInput, rows: list[RowRef], snapshot_date: str | None) -> tuple[list[RowRef], int, int, str | None]:
    if not table.has("snapshot_date"):
        return [], 0, 0, "An explicitly mapped snapshot_date is required."
    selected_date = parse_date(snapshot_date) if snapshot_date else None
    if selected_date is None or selected_date.isoformat() != snapshot_date:
        return [], 0, 0, "Select an explicit ISO snapshot date (YYYY-MM-DD)."
    selected: list[RowRef] = []
    unknown = 0
    other = 0
    for ref in rows:
        value, state = date_value(table, ref.row, "snapshot_date")
        if state != "valid" or value is None:
            unknown += 1
        elif value == selected_date:
            selected.append(ref)
        else:
            other += 1
    return selected, unknown, other, None


def _inventory_key(table: TableInput, ref: RowRef, grain: str) -> tuple[str, ...] | None:
    sku = raw_text(table.source_value(ref.row, "sku")) if table.has("sku") else None
    if sku is None:
        return None
    if grain == "sku":
        return (sku,)
    location = raw_text(table.source_value(ref.row, "location_id")) if table.has("location_id") else None
    if location is None:
        return None
    return sku, location


def _duplicate_key_count(table: TableInput, rows: list[RowRef], grain: str) -> tuple[int, set[int]]:
    grouped: dict[tuple[str, ...], list[int]] = defaultdict(list)
    for ref in rows:
        key = _inventory_key(table, ref, grain)
        if key is not None:
            grouped[key].append(ref.index)
    duplicates = [indices for indices in grouped.values() if len(indices) > 1]
    return sum(len(indices) - 1 for indices in duplicates), {i for group in duplicates for i in group}


@decimal_precision
def analyze_inventory(
    table: TableInput,
    options: InventoryOptions,
    *,
    pseudonymizer: Pseudonymizer | None = None,
) -> dict[str, MetricResult]:
    metrics: dict[str, MetricResult] = {}
    source_fields = ["snapshot_date", "sku", "location_id", options.quantity_field or "quantity_on_hand", "quantity_unit", "unit_cost", "currency", "status"]
    selected = selected_rows(table, statuses=options.included_statuses, all_rows_eligible_confirmed=options.all_rows_eligible_confirmed)
    if selected.error:
        for metric_id in (
            "inventory.selected_quantity_subtotal", "inventory.negative_quantity_row_count",
            "inventory.missing_quantity_row_count", "inventory.invalid_quantity_row_count",
            "inventory.supplied_cost_estimate", "inventory.quantity_by_masked_item",
        ):
            metrics[metric_id] = _unavailable(metric_id, selected.error, table, source_fields)
        return metrics
    snapshot_rows, unknown_snapshot, other_snapshot, snapshot_error = _snapshot_rows(table, selected.rows, options.snapshot_date)
    if snapshot_error:
        for metric_id in (
            "inventory.selected_quantity_subtotal", "inventory.negative_quantity_row_count",
            "inventory.missing_quantity_row_count", "inventory.invalid_quantity_row_count",
            "inventory.supplied_cost_estimate", "inventory.quantity_by_masked_item",
        ):
            metrics[metric_id] = _unavailable(metric_id, snapshot_error, table, source_fields)
        return metrics
    assert options.snapshot_date
    if options.quantity_field not in {"quantity_on_hand", "quantity_available"} or not table.has(options.quantity_field):
        reason = "Select and map exactly one approved quantity basis: quantity_on_hand or quantity_available."
        for metric_id in (
            "inventory.selected_quantity_subtotal", "inventory.negative_quantity_row_count",
            "inventory.missing_quantity_row_count", "inventory.invalid_quantity_row_count",
            "inventory.supplied_cost_estimate", "inventory.quantity_by_masked_item",
        ):
            metrics[metric_id] = _unavailable(metric_id, reason, table, source_fields)
        return metrics
    if options.row_grain not in {"sku", "sku_location"}:
        reason = "Confirm inventory row grain as SKU or SKU+location."
        for metric_id in (
            "inventory.selected_quantity_subtotal", "inventory.negative_quantity_row_count",
            "inventory.missing_quantity_row_count", "inventory.invalid_quantity_row_count",
            "inventory.supplied_cost_estimate", "inventory.quantity_by_masked_item",
        ):
            metrics[metric_id] = _unavailable(metric_id, reason, table, source_fields)
        return metrics
    if not table.has("sku") or (options.row_grain == "sku_location" and not table.has("location_id")):
        reason = "The selected inventory grain requires mapped SKU and, when applicable, location_id keys."
        for metric_id in (
            "inventory.selected_quantity_subtotal", "inventory.negative_quantity_row_count",
            "inventory.missing_quantity_row_count", "inventory.invalid_quantity_row_count",
            "inventory.supplied_cost_estimate", "inventory.quantity_by_masked_item",
        ):
            metrics[metric_id] = _unavailable(metric_id, reason, table, source_fields)
        return metrics
    if not options.quantity_unit:
        reason = "Select and confirm the quantity unit."
        for metric_id in (
            "inventory.selected_quantity_subtotal", "inventory.negative_quantity_row_count",
            "inventory.missing_quantity_row_count", "inventory.invalid_quantity_row_count",
            "inventory.supplied_cost_estimate", "inventory.quantity_by_masked_item",
        ):
            metrics[metric_id] = _unavailable(metric_id, reason, table, source_fields)
        return metrics

    unit_errors = 0
    if table.has("quantity_unit"):
        for ref in snapshot_rows:
            value = raw_text(table.source_value(ref.row, "quantity_unit"))
            if value != options.quantity_unit:
                unit_errors += 1
    if unit_errors:
        reason_unit = "Missing or mixed quantity units in the selected snapshot; confirm one compatible unit."
    else:
        reason_unit = None

    duplicate_count, duplicate_indices = _duplicate_key_count(table, snapshot_rows, options.row_grain)
    duplicate_block = duplicate_count > 0 and not (options.duplicate_aggregation_confirmed and options.duplicate_aggregation_rule == "sum")
    exceptions: dict[str, int] = {
        "duplicate_inventory_keys": duplicate_count,
        "unknown_snapshot_rows": unknown_snapshot,
        "other_snapshot_rows_excluded": other_snapshot,
        "status_rows_excluded": selected.excluded_count,
        **selected.exceptions,
    }
    if unit_errors:
        exceptions["missing_or_mixed_quantity_unit"] = unit_errors
    if options.row_grain == "sku_location":
        missing_key_count = sum(1 for ref in snapshot_rows if _inventory_key(table, ref, options.row_grain) is None)
    else:
        missing_key_count = sum(1 for ref in snapshot_rows if _inventory_key(table, ref, options.row_grain) is None)
    if missing_key_count:
        exceptions["missing_inventory_key"] = missing_key_count

    quantities: dict[int, Decimal | None] = {}
    missing_quantity = invalid_quantity = negative_quantity = 0
    quantity_valid_rows: list[tuple[RowRef, Decimal]] = []
    for ref in snapshot_rows:
        value, state = decimal_value(table, ref.row, options.quantity_field)
        quantities[ref.index] = value
        if state == "missing":
            missing_quantity += 1
        elif state == "invalid":
            invalid_quantity += 1
        elif value is not None:
            quantity_valid_rows.append((ref, value))
            if value < 0:
                negative_quantity += 1
    exceptions.update({
        "missing_quantity": missing_quantity,
        "invalid_quantity": invalid_quantity,
        "negative_quantity": negative_quantity,
    })
    if not missing_quantity:
        exceptions.pop("missing_quantity")
    if not invalid_quantity:
        exceptions.pop("invalid_quantity")
    if not negative_quantity:
        exceptions.pop("negative_quantity")

    common_filters = [f"snapshot_date={options.snapshot_date}", f"quantity_basis={options.quantity_field}", f"quantity_unit={options.quantity_unit}"]
    if table.has("status"):
        common_filters.append(f"included statuses: {', '.join(options.included_statuses)}")
    else:
        common_filters.append("all rows explicitly confirmed eligible")
    common_grain = "SKU+location" if options.row_grain == "sku_location" else "SKU"
    lineage_fields = sorted({table.mapping.get(f, f) for f in source_fields if table.has(f)})

    # Exception counts remain observable even if an aggregate is withheld.
    count_status = "partial" if unknown_snapshot else "complete"
    metrics["inventory.negative_quantity_row_count"] = count_metric(
        "inventory.negative_quantity_row_count", negative_quantity if not unknown_snapshot else None,
        status=count_status if not unknown_snapshot else "unavailable",
        source_tables=[table.table_id], source_fields=[table.mapping.get(options.quantity_field, options.quantity_field)],
        grain=common_grain, filters=common_filters, exceptions=exceptions,
        caveats=["Rows with missing/invalid snapshot dates cannot be assigned to the selected snapshot."] if unknown_snapshot else [],
        details={"snapshot_date": options.snapshot_date},
    )
    metrics["inventory.missing_quantity_row_count"] = count_metric(
        "inventory.missing_quantity_row_count", missing_quantity if not unknown_snapshot else None,
        status="unavailable" if unknown_snapshot else "complete",
        source_tables=[table.table_id], source_fields=[table.mapping.get(options.quantity_field, options.quantity_field)],
        grain=common_grain, filters=common_filters, exceptions=exceptions,
        caveats=["Rows with missing/invalid snapshot dates cannot be assigned to the selected snapshot."] if unknown_snapshot else [],
        details={"snapshot_date": options.snapshot_date},
    )
    metrics["inventory.invalid_quantity_row_count"] = count_metric(
        "inventory.invalid_quantity_row_count", invalid_quantity if not unknown_snapshot else None,
        status="unavailable" if unknown_snapshot else "complete",
        source_tables=[table.table_id], source_fields=[table.mapping.get(options.quantity_field, options.quantity_field)],
        grain=common_grain, filters=common_filters, exceptions=exceptions,
        caveats=["Rows with missing/invalid snapshot dates cannot be assigned to the selected snapshot."] if unknown_snapshot else [],
        details={"snapshot_date": options.snapshot_date},
    )

    quantity_id = "inventory.selected_quantity_subtotal"
    quantity_caveats: list[str] = []
    if duplicate_block:
        quantity_reason = "Duplicate selected inventory keys block the complete subtotal until an explicit sum aggregation rule is confirmed."
    elif reason_unit:
        quantity_reason = reason_unit
    elif missing_quantity or invalid_quantity:
        if quantity_valid_rows:
            quantity_value = sum(value for _, value in quantity_valid_rows)
            metrics[quantity_id] = decimal_metric(
                quantity_id, quantity_value, status="partial", unit=options.quantity_unit, display_kind="plain",
                formula="Signed sum of valid selected quantities; negative values remain signed.",
                source_tables=[table.table_id], source_fields=[table.mapping.get(options.quantity_field, options.quantity_field)],
                grain=common_grain, filters=common_filters, exceptions=exceptions,
                caveats=["Observed valid-row subtotal only; selected rows with missing/invalid quantity prevent a complete total."],
                details={"valid_quantity_rows": len(quantity_valid_rows), "selected_snapshot_rows": len(snapshot_rows), "duplicate_aggregation_confirmed": options.duplicate_aggregation_confirmed},
            )
        else:
            metrics[quantity_id] = _unavailable(quantity_id, "No valid selected quantity values are available for a partial observed subtotal.", table, source_fields, unit=options.quantity_unit, exceptions=exceptions, grain=common_grain, filters=common_filters)
        quantity_reason = None
    else:
        quantity_reason = None
    if quantity_reason:
        metrics[quantity_id] = _unavailable(quantity_id, quantity_reason, table, source_fields, unit=options.quantity_unit, exceptions=exceptions, grain=common_grain, filters=common_filters)
    elif quantity_id not in metrics:
        subtotal = sum(value for _, value in quantity_valid_rows)
        status = "partial" if unknown_snapshot else "complete"
        if unknown_snapshot:
            quantity_caveats.append("Rows with missing/invalid snapshot dates cannot be assigned; this is a partial observed subtotal.")
        metrics[quantity_id] = decimal_metric(
            quantity_id, subtotal, status=status, unit=options.quantity_unit, display_kind="plain",
            formula="Signed sum of selected snapshot quantities; negative values are included without clamping.",
            source_tables=[table.table_id], source_fields=[table.mapping.get(options.quantity_field, options.quantity_field)],
            grain=common_grain, filters=common_filters, exceptions=exceptions,
            caveats=quantity_caveats,
            details={"selected_snapshot_rows": len(snapshot_rows), "negative_quantity_rows": negative_quantity, "duplicate_aggregation_confirmed": options.duplicate_aggregation_confirmed},
        )

    # Supplied-cost estimate, never represented as an accounting valuation.
    cost_id = "inventory.supplied_cost_estimate"
    if not options.supplied_cost_meaning_confirmed:
        metrics[cost_id] = _unavailable(cost_id, "Confirm the meaning of supplied unit cost before estimating inventory value.", table, ["unit_cost", options.quantity_field], exceptions=exceptions, grain=common_grain, filters=common_filters)
    elif not table.has("unit_cost"):
        metrics[cost_id] = _unavailable(cost_id, "A mapped supplied unit_cost is required.", table, ["unit_cost"], exceptions=exceptions, grain=common_grain, filters=common_filters)
    elif not options.confirmed_currency:
        metrics[cost_id] = _unavailable(cost_id, "Confirm a single currency for the supplied-cost estimate.", table, ["currency", "unit_cost"], exceptions=exceptions, grain=common_grain, filters=common_filters)
    elif reason_unit:
        metrics[cost_id] = _unavailable(cost_id, reason_unit, table, ["quantity_unit", "unit_cost"], unit=options.confirmed_currency, exceptions=exceptions, grain=common_grain, filters=common_filters)
    elif duplicate_block:
        metrics[cost_id] = _unavailable(cost_id, "Duplicate selected inventory keys block the cost estimate until aggregation is explicitly confirmed.", table, ["unit_cost", options.quantity_field], unit=options.confirmed_currency, exceptions=exceptions, grain=common_grain, filters=common_filters)
    else:
        cost_missing = cost_invalid = currency_invalid = 0
        cost_rows: list[Decimal] = []
        for ref in snapshot_rows:
            q = quantities[ref.index]
            unit_cost, state = decimal_value(table, ref.row, "unit_cost")
            if q is None:
                continue
            if state == "missing":
                cost_missing += 1
            elif state == "invalid":
                cost_invalid += 1
            else:
                if table.has("currency") and raw_text(table.source_value(ref.row, "currency")) != options.confirmed_currency:
                    currency_invalid += 1
                else:
                    cost_rows.append(q * unit_cost)
        cost_exceptions = dict(exceptions)
        if cost_missing:
            cost_exceptions["missing_unit_cost"] = cost_missing
        if cost_invalid:
            cost_exceptions["invalid_unit_cost"] = cost_invalid
        if currency_invalid:
            cost_exceptions["cost_currency_mismatch"] = currency_invalid
        missing_required = bool(missing_quantity or invalid_quantity or cost_missing or cost_invalid or currency_invalid or unknown_snapshot)
        if duplicate_block:
            missing_required = True
        if not missing_required:
            cost_value = sum_decimal(cost_rows)
            cost_status = "complete"
            cost_caveats = ["Supplied-cost estimate; not an accounting or market valuation."]
        elif options.partial_cost_estimate_requested and cost_rows:
            cost_value = sum_decimal(cost_rows)
            cost_status = "partial"
            cost_caveats = ["Partial supplied-cost estimate explicitly requested; omitted rows are not represented.", "Supplied-cost estimate; not an accounting or market valuation."]
        else:
            cost_value = None
            cost_status = "unavailable"
            cost_caveats = ["A complete estimate requires valid quantity, supplied unit cost, currency, and snapshot coverage for every selected row."]
        if cost_value is None:
            metrics[cost_id] = _unavailable(cost_id, cost_caveats[0], table, ["unit_cost", options.quantity_field, "currency"], unit=options.confirmed_currency, exceptions=cost_exceptions, grain=common_grain, filters=common_filters, caveats=cost_caveats[1:])
        else:
            metrics[cost_id] = decimal_metric(
                cost_id, cost_value, status=cost_status, unit=options.confirmed_currency, display_kind="money",
                formula="Σ(selected signed quantity × supplied unit cost); no valuation-method inference.",
                source_tables=[table.table_id], source_fields=sorted({table.mapping.get(f, f) for f in ["unit_cost", options.quantity_field, "currency", "quantity_unit"] if table.has(f)}),
                grain=common_grain, filters=common_filters, exceptions=cost_exceptions, caveats=cost_caveats,
                details={"covered_cost_rows": len(cost_rows), "selected_snapshot_rows": len(snapshot_rows), "negative_quantity_rows": negative_quantity, "partial_requested": options.partial_cost_estimate_requested},
            )

    # Masked item grouping; missing keys are separate, never folded into an "other" label.
    group_id = "inventory.quantity_by_masked_item"
    if pseudonymizer is None:
        metrics[group_id] = _unavailable(group_id, "A protected per-account pseudonymizer is required; raw SKU/location identifiers are never emitted.", table, ["sku", "location_id", options.quantity_field], unit=options.quantity_unit, exceptions=exceptions, grain=common_grain, filters=common_filters)
    elif duplicate_block:
        metrics[group_id] = _unavailable(group_id, "Duplicate selected inventory keys block item aggregation until an explicit aggregation rule is confirmed.", table, ["sku", "location_id", options.quantity_field], unit=options.quantity_unit, exceptions=exceptions, grain=common_grain, filters=common_filters)
    elif reason_unit:
        metrics[group_id] = _unavailable(group_id, reason_unit, table, ["quantity_unit", options.quantity_field], unit=options.quantity_unit, exceptions=exceptions, grain=common_grain, filters=common_filters)
    else:
        grouped: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
        missing_group_keys = 0
        invalid_group_quantity = 0
        for ref in snapshot_rows:
            value = quantities[ref.index]
            key = _inventory_key(table, ref, options.row_grain)
            if key is None:
                missing_group_keys += 1
                continue
            if value is None:
                invalid_group_quantity += 1
                continue
            product_label = pseudonymizer.label("product", key[0])
            label = product_label
            if options.row_grain == "sku_location":
                location_label = pseudonymizer.label("location", key[1])
                label = f"{product_label} · {location_label}"
            grouped[label] += value
        group_status = "partial" if (missing_group_keys or missing_quantity or invalid_quantity or unknown_snapshot) else "complete"
        metrics[group_id] = decimal_metric(
            group_id, sum_decimal(grouped.values()), status=group_status, unit=options.quantity_unit, display_kind="plain",
            formula="Group signed selected quantity by exact mapped SKU or SKU+location key; display per-account pseudonyms only.",
            source_tables=[table.table_id], source_fields=sorted({table.mapping.get(f, f) for f in ["sku", "location_id", options.quantity_field] if table.has(f)}),
            grain=common_grain, filters=common_filters, exceptions={**exceptions, "missing_group_key": missing_group_keys} if missing_group_keys else exceptions,
            caveats=["Missing keys/quantities or unknown snapshot rows are omitted and disclosed; this grouped view is partial."] if group_status == "partial" else [],
            details={"groups": [{"label": label, "value": format(value, "f")} for label, value in sorted(grouped.items())], "missing_group_key_count": missing_group_keys, "missing_or_invalid_quantity_count": invalid_group_quantity + unknown_snapshot},
        )
    return metrics
