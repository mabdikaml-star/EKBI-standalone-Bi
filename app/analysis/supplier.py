from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from .common import RowRef, date_value, decimal_value, raw_text, selected_rows, sum_decimal
from .precision import decimal_precision
from .privacy import Pseudonymizer
from .types import MetricResult, TableInput, count_metric, decimal_metric, unavailable

PO_STATES = {"fully_received", "partially_received", "cancelled", "incomplete"}
VALUE_FIELDS = {
    "supplier.original_po_value_total": "original_po_value",
    "supplier.received_value_total": "received_value",
    "supplier.invoice_value_total": "invoice_value",
}


@dataclass(frozen=True)
class SupplierOptions:
    included_statuses: tuple[str, ...] = ()
    all_rows_eligible_confirmed: bool = False
    state_mapping: dict[str, str] = field(default_factory=dict)
    one_row_per_po_confirmed: bool = False
    confirmed_currency: str | None = None
    confirmed_tax_basis: str | None = None
    value_selected_states: tuple[str, ...] = ()
    adjustment_class_field: str = "adjustment_class"
    adjustment_approval_field: str = "adjustment_approval_confirmed"
    value_adjustment_classes_by_metric: dict[str, tuple[str, ...]] = field(default_factory=dict)
    row_resolutions: dict[int, bool] = field(default_factory=dict)  # physical row number -> include/exclude


@dataclass
class _PORecord:
    ref: RowRef
    state: str | None
    adjustment_classes: set[str]
    approved_adjustment: bool


def _unavailable(metric_id: str, reason: str, table: TableInput, fields: list[str], **kwargs: Any) -> MetricResult:
    return MetricResult(
        metric_id=metric_id, status="unavailable", caveats=[reason] + kwargs.pop("caveats", []),
        source_tables=[table.table_id], source_fields=sorted({table.mapping.get(f, f) for f in fields if table.has(f)}),
        **kwargs,
    )


def _canonical_state(table: TableInput, ref: RowRef, options: SupplierOptions) -> tuple[str | None, str | None]:
    raw_state = raw_text(table.source_value(ref.row, "po_state")) if table.has("po_state") else None
    if raw_state is None:
        return None, "missing"
    mapped = options.state_mapping.get(raw_state)
    if mapped not in PO_STATES:
        return None, "unmapped"
    return mapped, None


def _approved_adjustment_classes(table: TableInput, row: dict[str, Any], options: SupplierOptions) -> tuple[set[str], bool]:
    if not table.has(options.adjustment_class_field):
        return set(), False
    value = raw_text(table.source_value(row, options.adjustment_class_field))
    if value is None:
        return set(), False
    classes = {item for values in options.value_adjustment_classes_by_metric.values() for item in values}
    if value not in classes:
        return {value}, False
    if not table.has(options.adjustment_approval_field):
        return {value}, False
    approval = raw_text(table.source_value(row, options.adjustment_approval_field))
    return {value}, approval == "true" or (approval is not None and approval.casefold() == "true")


def _find_duplicates(table: TableInput, rows: list[RowRef]) -> tuple[int, set[int]]:
    groups: dict[str, list[int]] = defaultdict(list)
    for index, row in enumerate(table.rows):
        key = raw_text(table.source_value(row, "po_id")) if table.has("po_id") else None
        if key is not None:
            groups[key].append(index)
    duplicate_groups = [indices for indices in groups.values() if len(indices) > 1]
    return sum(len(indices) - 1 for indices in duplicate_groups), {index for group in duplicate_groups for index in group}


def _resolve_po_duplicates(
    table: TableInput,
    rows: list[RowRef],
    duplicate_indices: set[int],
    row_resolutions: dict[int, bool],
) -> tuple[list[RowRef], bool, list[dict[str, Any]]]:
    selected = {ref.index for ref in rows}
    affected = duplicate_indices & selected
    if not affected:
        return rows, False, []
    by_id: dict[str, list[int]] = defaultdict(list)
    for index in duplicate_indices:
        po_id = raw_text(table.source_value(table.rows[index], "po_id"))
        if po_id is not None:
            by_id[po_id].append(index)
    output = [ref for ref in rows if ref.index not in affected]
    unresolved = False
    decisions: list[dict[str, Any]] = []
    for po_id, indexes in by_id.items():
        if not (set(indexes) & selected):
            continue
        row_numbers = [table.row_numbers[i] if i < len(table.row_numbers) else i + 1 for i in indexes]
        if any(number not in row_resolutions for number in row_numbers):
            unresolved = True
            continue
        for index, number in zip(indexes, row_numbers, strict=True):
            include = bool(row_resolutions[number])
            decisions.append({"row_number": number, "included": include})
            if include and index in selected:
                output.append(RowRef(index, number, table.rows[index]))
    return sorted(output, key=lambda ref: ref.index), unresolved, decisions


def _currency_basis_ok(table: TableInput, refs: list[RowRef], currency: str | None, tax_basis: str | None) -> tuple[bool, int, int, str | None]:
    if not currency:
        return False, 0, 0, "A selected currency must be explicitly confirmed."
    if not tax_basis:
        return False, 0, 0, "A selected tax basis must be explicitly confirmed."
    currency_errors = 0
    tax_errors = 0
    if table.has("currency"):
        for ref in refs:
            if raw_text(table.source_value(ref.row, "currency")) != currency:
                currency_errors += 1
    if table.has("tax_basis"):
        for ref in refs:
            if raw_text(table.source_value(ref.row, "tax_basis")) != tax_basis:
                tax_errors += 1
    if currency_errors:
        return False, currency_errors, tax_errors, "Missing or mixed currency in the selected PO value population."
    if tax_errors:
        return False, currency_errors, tax_errors, "Missing or mixed tax basis in the selected PO value population."
    return True, 0, 0, None


@decimal_precision
def analyze_supplier(
    table: TableInput,
    options: SupplierOptions,
    *,
    pseudonymizer: Pseudonymizer | None = None,
) -> dict[str, MetricResult]:
    metrics: dict[str, MetricResult] = {}
    metric_ids = [
        "supplier.on_time_delivery_rate", "supplier.average_calendar_day_lead_time", "supplier.po_state_counts",
        *VALUE_FIELDS, "supplier.delivery_scorecard_by_masked_supplier",
    ]
    standard_fields = ["po_id", "supplier_id", "po_state", "order_date", "promised_date", "final_receipt_date", "currency", "tax_basis", "original_po_value", "received_value", "invoice_value"]
    selection = selected_rows(
        table,
        statuses=options.included_statuses,
        all_rows_eligible_confirmed=options.all_rows_eligible_confirmed,
        status_field="po_state",
    )
    if selection.error:
        for metric_id in metric_ids:
            metrics[metric_id] = _unavailable(metric_id, selection.error, table, standard_fields)
        return metrics
    if not table.has("po_state"):
        for metric_id in metric_ids:
            metrics[metric_id] = _unavailable(metric_id, "An explicitly mapped PO state field and exact state mapping are required.", table, standard_fields)
        return metrics
    if not options.state_mapping or any(value not in PO_STATES for value in options.state_mapping.values()):
        for metric_id in metric_ids:
            metrics[metric_id] = _unavailable(metric_id, "Map exact source PO states to the four approved canonical PO states; do not infer status mapping.", table, standard_fields)
        return metrics
    if not options.one_row_per_po_confirmed:
        for metric_id in metric_ids:
            metrics[metric_id] = _unavailable(metric_id, "Confirm canonical one-row-per-PO grain or an approved upstream roll-up before calculating PO metrics.", table, standard_fields)
        return metrics
    if not table.has("po_id"):
        for metric_id in metric_ids:
            metrics[metric_id] = _unavailable(metric_id, "A mapped unique PO ID is required for canonical PO grain.", table, standard_fields)
        return metrics

    duplicate_count, duplicate_indices = _find_duplicates(table, selection.rows)
    rows, duplicate_unresolved, duplicate_decisions = _resolve_po_duplicates(table, selection.rows, duplicate_indices, options.row_resolutions)
    missing_po_id = sum(1 for ref in rows if raw_text(table.source_value(ref.row, "po_id")) is None)
    duplicate_block = duplicate_unresolved or missing_po_id > 0
    # Keep source identifiers out of result payloads; report only counts and decisions.
    exceptions: dict[str, int] = {
        "duplicate_po_keys": duplicate_count,
        "missing_po_id": missing_po_id,
        "status_rows_excluded": selection.excluded_count,
        **selection.exceptions,
    }
    if not duplicate_count:
        exceptions.pop("duplicate_po_keys")
    if not missing_po_id:
        exceptions.pop("missing_po_id")
    if duplicate_decisions:
        exceptions["duplicate_rows_resolved"] = len(duplicate_decisions)
    filters = [f"included source PO states: {', '.join(options.included_statuses)}"] if table.has("po_state") else ["all rows explicitly confirmed eligible"]
    common_details = {"duplicate_resolution_decision_count": len(duplicate_decisions), "one_row_per_po_confirmed": True}
    grain = "one canonical row per PO"

    records: list[_PORecord] = []
    state_counts: Counter[str] = Counter()
    state_exceptions: Counter[str] = Counter()
    for ref in rows:
        state, state_error = _canonical_state(table, ref, options)
        adjustment_classes, approved_adjustment = _approved_adjustment_classes(table, ref.row, options)
        # Approved value-adjustment records are not counted as PO lifecycle states.
        is_adjustment_record = approved_adjustment and bool(adjustment_classes)
        if state is None and not is_adjustment_record:
            state = "incomplete"
            state_exceptions[state_error or "unmapped"] += 1
        if state is not None:
            state_counts[state] += 1
        records.append(_PORecord(ref, state, adjustment_classes, approved_adjustment))
    for state in PO_STATES:
        state_counts.setdefault(state, 0)
    if state_exceptions:
        exceptions["missing_or_unmapped_po_state"] = sum(state_exceptions.values())

    if duplicate_block:
        state_metric = _unavailable(
            "supplier.po_state_counts", "Duplicate/missing PO IDs block complete PO state counts until canonical rows are resolved.",
            table, standard_fields, exceptions=exceptions, grain=grain, filters=filters,
            details={**common_details, "state_counts_observed": dict(state_counts)},
        )
    else:
        state_metric = count_metric(
            "supplier.po_state_counts", sum(state_counts.values()), source_tables=[table.table_id],
            source_fields=sorted({table.mapping.get(f, f) for f in ["po_id", "po_state"] if table.has(f)}),
            grain=grain, filters=filters, exceptions=exceptions, details={**common_details, "counts": {state: state_counts[state] for state in sorted(PO_STATES)}},
            caveats=["Missing/unmapped lifecycle states are categorized as incomplete and counted separately."] if state_exceptions else [],
        )
    metrics["supplier.po_state_counts"] = state_metric

    # P-01: only fully received POs with valid promised and final-receipt dates
    # enter the denominator, after optional chronology validation.
    fully_received = [record for record in records if record.state == "fully_received"]
    p01_counts: Counter[str] = Counter()
    p01_eligible: list[_PORecord] = []
    on_time = 0
    for record in fully_received:
        promise, promise_state = date_value(table, record.ref.row, "promised_date")
        receipt, receipt_state = date_value(table, record.ref.row, "final_receipt_date")
        if promise_state != "valid" or promise is None:
            p01_counts["missing_promised_date" if promise_state == "missing" else "invalid_promised_date"] += 1
            continue
        if receipt_state != "valid" or receipt is None:
            p01_counts["missing_final_receipt_date" if receipt_state == "missing" else "invalid_final_receipt_date"] += 1
            continue
        if table.has("order_date"):
            order_date, order_state = date_value(table, record.ref.row, "order_date")
            if order_state == "valid" and order_date is not None and (promise < order_date or receipt < order_date):
                p01_counts["invalid_chronology"] += 1
                continue
            if order_state == "invalid":
                p01_counts["invalid_order_date_for_chronology"] += 1
            elif order_state == "missing":
                p01_counts["missing_order_date_for_chronology"] += 1
        p01_eligible.append(record)
        if receipt <= promise:
            on_time += 1
    p01_complete = not duplicate_block and bool(table.has("promised_date") and table.has("final_receipt_date"))
    if not table.has("promised_date") or not table.has("final_receipt_date"):
        p01_reason = "Mapped promised_date and final_receipt_date fields are required."
    elif duplicate_block:
        p01_reason = "Duplicate/missing PO IDs block complete on-time delivery results until resolved."
    elif not p01_eligible:
        p01_reason = "No fully received PO has both valid promised and final receipt dates and a valid chronology; rate is unavailable, not 0%."
    else:
        p01_reason = ""
    p01_exceptions = {**exceptions, **p01_counts}
    if not p01_reason:
        p01_rate = Decimal(on_time) / Decimal(len(p01_eligible)) * Decimal(100)
        metrics["supplier.on_time_delivery_rate"] = decimal_metric(
            "supplier.on_time_delivery_rate", p01_rate, unit="percent", display_kind="percent",
            formula="On-time fully received POs ÷ fully received POs with valid promised/final receipt dates × 100.",
            source_tables=[table.table_id], source_fields=sorted({table.mapping.get(f, f) for f in ["po_id", "po_state", "promised_date", "final_receipt_date", "order_date"] if table.has(f)}),
            grain=grain, filters=filters, exceptions=p01_exceptions,
            details={**common_details, "on_time_count": on_time, "eligible_denominator": len(p01_eligible), "excluded_states": {s: state_counts[s] for s in ["partially_received", "cancelled", "incomplete"]}},
        )
    else:
        metrics["supplier.on_time_delivery_rate"] = _unavailable(
            "supplier.on_time_delivery_rate", p01_reason, table, ["po_id", "po_state", "promised_date", "final_receipt_date", "order_date"],
            unit="percent", exceptions=p01_exceptions, grain=grain, filters=filters,
            details={**common_details, "on_time_count_observed": on_time, "eligible_denominator_observed": len(p01_eligible)},
        )

    # P-02: arithmetic mean of calendar days from order to final receipt.
    lead_times: list[int] = []
    p02_counts: Counter[str] = Counter()
    for record in fully_received:
        order_date, order_state = date_value(table, record.ref.row, "order_date")
        receipt, receipt_state = date_value(table, record.ref.row, "final_receipt_date")
        if order_state != "valid" or order_date is None:
            p02_counts["missing_order_date" if order_state == "missing" else "invalid_order_date"] += 1
            continue
        if receipt_state != "valid" or receipt is None:
            p02_counts["missing_final_receipt_date" if receipt_state == "missing" else "invalid_final_receipt_date"] += 1
            continue
        if table.has("promised_date"):
            promise, promise_state = date_value(table, record.ref.row, "promised_date")
            if promise_state == "valid" and promise is not None and promise < order_date:
                p02_counts["invalid_chronology"] += 1
                continue
        if receipt < order_date:
            p02_counts["invalid_chronology"] += 1
            continue
        lead_times.append((receipt - order_date).days)
    if not table.has("order_date") or not table.has("final_receipt_date"):
        p02_reason = "Mapped order_date and final_receipt_date fields are required for calendar-day lead time."
    elif duplicate_block:
        p02_reason = "Duplicate/missing PO IDs block complete lead-time results until resolved."
    elif not lead_times:
        p02_reason = "No fully received PO has valid order and final receipt dates and chronology; lead time is unavailable."
    else:
        p02_reason = ""
    if not p02_reason:
        lead_mean = sum(Decimal(days) for days in lead_times) / Decimal(len(lead_times))
        metrics["supplier.average_calendar_day_lead_time"] = decimal_metric(
            "supplier.average_calendar_day_lead_time", lead_mean, unit="calendar days", display_kind="plain",
            formula="Arithmetic mean of final_receipt_date − order_date in calendar days for valid fully received POs.",
            source_tables=[table.table_id], source_fields=sorted({table.mapping.get(f, f) for f in ["po_id", "po_state", "order_date", "final_receipt_date", "promised_date"] if table.has(f)}),
            grain=grain, filters=filters, exceptions={**exceptions, **p02_counts}, details={**common_details, "eligible_po_count": len(lead_times)},
        )
    else:
        metrics["supplier.average_calendar_day_lead_time"] = _unavailable(
            "supplier.average_calendar_day_lead_time", p02_reason, table, ["po_id", "po_state", "order_date", "final_receipt_date"],
            unit="calendar days", exceptions={**exceptions, **p02_counts}, grain=grain, filters=filters,
            details={**common_details, "eligible_po_count_observed": len(lead_times)},
        )

    # Original, received and invoice amounts are strictly source-supplied and
    # remain independent metrics. Explicitly mapped credit-note rows are added
    # only to the metric(s) selected by the user.
    for metric_id, amount_field in VALUE_FIELDS.items():
        if amount_field not in table.mapping:
            metrics[metric_id] = _unavailable(metric_id, f"Source-supplied {amount_field} is required; no PO amount is derived from another value.", table, [amount_field], grain=grain, filters=filters)
            continue
        if not options.value_selected_states or any(state not in PO_STATES for state in options.value_selected_states):
            metrics[metric_id] = _unavailable(metric_id, "Select the exact canonical PO states included in this value metric.", table, ["po_state", amount_field], grain=grain, filters=filters)
            continue
        value_records = [record for record in records if record.state in set(options.value_selected_states)]
        adjustment_classes = set(options.value_adjustment_classes_by_metric.get(amount_field, ())) | set(options.value_adjustment_classes_by_metric.get(metric_id, ()))
        adjustment_records = [record for record in records if record.approved_adjustment and record.adjustment_classes & adjustment_classes]
        value_by_index = {record.ref.index: record for record in value_records + adjustment_records}
        selected_for_values = list(value_by_index.values())
        if duplicate_block:
            metrics[metric_id] = _unavailable(metric_id, "Duplicate/missing PO IDs block complete PO value totals until resolved.", table, ["po_id", "po_state", amount_field], unit=options.confirmed_currency or "", exceptions=exceptions, grain=grain, filters=filters)
            continue
        if not selected_for_values:
            metrics[metric_id] = _unavailable(metric_id, "No records in the explicitly selected PO-state/value-adjustment population.", table, ["po_state", amount_field], unit=options.confirmed_currency or "", grain=grain, filters=filters)
            continue
        basis_ok, currency_errors, tax_errors, basis_reason = _currency_basis_ok(
            table, [record.ref for record in selected_for_values], options.confirmed_currency, options.confirmed_tax_basis,
        )
        if not basis_ok:
            metrics[metric_id] = _unavailable(metric_id, basis_reason or "Currency/tax basis is unconfirmed.", table, ["currency", "tax_basis", amount_field], unit=options.confirmed_currency or "", exceptions={**exceptions, "currency_mismatch": currency_errors, "tax_basis_mismatch": tax_errors}, grain=grain, filters=filters)
            continue
        missing = invalid = unapproved_negative = 0
        values: list[Decimal] = []
        approved_adjustment_value = Decimal(0)
        for record in selected_for_values:
            amount, state = decimal_value(table, record.ref.row, amount_field)
            if state == "missing":
                missing += 1
                continue
            if state == "invalid" or amount is None:
                invalid += 1
                continue
            is_adjustment = record in adjustment_records
            if amount < 0 and not is_adjustment:
                # Negative PO values are not interpreted as credit notes unless
                # the row is explicitly classified and approved for this metric.
                row_classes, approved = _approved_adjustment_classes(table, record.ref.row, options)
                if not approved or not (row_classes & adjustment_classes):
                    unapproved_negative += 1
                    continue
                is_adjustment = True
            values.append(amount)
            if is_adjustment:
                approved_adjustment_value += amount
        value_exceptions = dict(exceptions)
        if missing:
            value_exceptions["missing_value"] = missing
        if invalid:
            value_exceptions["invalid_value"] = invalid
        if unapproved_negative:
            value_exceptions["unapproved_negative_value"] = unapproved_negative
        if missing or invalid or unapproved_negative:
            reason = "Missing/invalid values or unapproved negative amounts prevent a complete PO value total."
            metrics[metric_id] = _unavailable(metric_id, reason, table, ["po_id", "po_state", amount_field], unit=options.confirmed_currency or "", exceptions=value_exceptions, grain=grain, filters=filters, details={**common_details, "selected_po_states": list(options.value_selected_states), "approved_adjustment_count": len(adjustment_records)})
        else:
            metrics[metric_id] = decimal_metric(
                metric_id, sum_decimal(values), unit=options.confirmed_currency or "", display_kind="money",
                formula=f"Sum source-supplied {amount_field} for explicitly selected canonical PO states plus explicitly classified/approved adjustments, if selected.",
                source_tables=[table.table_id], source_fields=sorted({table.mapping.get(f, f) for f in ["po_id", "po_state", amount_field, "currency", "tax_basis", options.adjustment_class_field, options.adjustment_approval_field] if table.has(f)}),
                grain=grain, filters=filters, exceptions=value_exceptions,
                caveats=["Approved credit-note/adjustment value is included and disclosed separately."] if approved_adjustment_value else [],
                details={**common_details, "selected_po_states": list(options.value_selected_states), "approved_adjustment_count": len(adjustment_records), "approved_adjustment_value": format(approved_adjustment_value, "f"), "selected_record_count": len(selected_for_values)},
            )

    # Supplier scorecard reuses the P-01/P-02 row-level population and adds no
    # denominator. All supplier identifiers are masked before returning.
    scorecard_id = "supplier.delivery_scorecard_by_masked_supplier"
    if pseudonymizer is None:
        metrics[scorecard_id] = _unavailable(scorecard_id, "A protected per-account pseudonymizer is required; raw supplier IDs are never emitted.", table, ["supplier_id", "po_state", "promised_date", "final_receipt_date", "order_date"], grain=grain, filters=filters)
    elif duplicate_block:
        metrics[scorecard_id] = _unavailable(scorecard_id, "Duplicate/missing PO IDs block complete supplier scorecards until resolved.", table, ["supplier_id", "po_id", "po_state"], exceptions=exceptions, grain=grain, filters=filters)
    elif not table.has("supplier_id"):
        metrics[scorecard_id] = _unavailable(scorecard_id, "A mapped supplier key is required for a masked scorecard.", table, ["supplier_id"], grain=grain, filters=filters)
    else:
        by_supplier: dict[str, dict[str, Any]] = {}
        missing_supplier = 0
        for record in records:
            supplier_id = raw_text(table.source_value(record.ref.row, "supplier_id"))
            if supplier_id is None:
                missing_supplier += 1
                continue
            label = pseudonymizer.label("supplier", supplier_id)
            item = by_supplier.setdefault(label, {"po_states": Counter(), "on_time": 0, "denominator": 0, "lead_days": []})
            if record.state in PO_STATES:
                item["po_states"][record.state] += 1
            if record.state != "fully_received":
                continue
            promise, promise_state = date_value(table, record.ref.row, "promised_date")
            receipt, receipt_state = date_value(table, record.ref.row, "final_receipt_date")
            order, order_state = date_value(table, record.ref.row, "order_date") if table.has("order_date") else (None, "missing")
            invalid_chron = order is not None and ((promise is not None and promise < order) or (receipt is not None and receipt < order))
            if promise_state == "valid" and receipt_state == "valid" and promise is not None and receipt is not None and not invalid_chron:
                item["denominator"] += 1
                if receipt <= promise:
                    item["on_time"] += 1
            if order_state == "valid" and receipt_state == "valid" and order is not None and receipt is not None and receipt >= order and not invalid_chron:
                item["lead_days"].append((receipt - order).days)
        score_groups = []
        for label, item in sorted(by_supplier.items()):
            denominator = item["denominator"]
            rate = Decimal(item["on_time"]) / Decimal(denominator) * Decimal(100) if denominator else None
            lead = sum(Decimal(d) for d in item["lead_days"]) / Decimal(len(item["lead_days"])) if item["lead_days"] else None
            score_groups.append({
                "supplier": label,
                "on_time_rate_percent": format(rate, "f") if rate is not None else None,
                "on_time_numerator": item["on_time"],
                "on_time_denominator": denominator,
                "average_lead_time_calendar_days": format(lead, "f") if lead is not None else None,
                "po_state_counts": {state: item["po_states"].get(state, 0) for state in sorted(PO_STATES)},
            })
        metrics[scorecard_id] = MetricResult(
            metric_id=scorecard_id, status="partial" if missing_supplier else "complete", value=len(score_groups), unit="supplier groups", display_value=str(len(score_groups)),
            formula="Group approved P-01/P-02 numerators, denominators, lead time, and PO-state counts by confirmed supplier key; no new denominator.",
            source_tables=[table.table_id], source_fields=sorted({table.mapping.get(f, f) for f in ["supplier_id", "po_state", "promised_date", "final_receipt_date", "order_date"] if table.has(f)}),
            grain=grain, filters=filters, exceptions={**exceptions, "missing_supplier_key": missing_supplier} if missing_supplier else exceptions,
            caveats=["Supplier identifiers are stable per-account pseudonyms; suppliers without an eligible denominator have unavailable rates."] + (["Rows with missing supplier key are reported separately."] if missing_supplier else []),
            details={**common_details, "groups": score_groups, "missing_supplier_key_count": missing_supplier},
        )
    return metrics
