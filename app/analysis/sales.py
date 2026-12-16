from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from .common import (
    RowRef,
    SelectionResult,
    bool_value,
    currency_for_rows,
    date_value,
    decimal_value,
    raw_text,
    selected_rows,
    sum_decimal,
    table_lineage,
    unavailable_for_selection,
)
from .parsing import parse_bool
from .privacy import Pseudonymizer
from .precision import decimal_precision
from .types import MetricResult, TableInput, count_metric, decimal_metric, unavailable


@dataclass(frozen=True)
class SalesOptions:
    included_statuses: tuple[str, ...] = ()
    all_rows_eligible_confirmed: bool = False
    row_grain_confirmed: str | None = None  # one_sales_line | one_complete_order_header
    amount_source: Literal["line_sales", "quantity_x_unit_price"] | None = None
    confirmed_currency: str | None = None
    discount_mode: Literal["line", "per_unit", "percent", "fraction", "none"] | None = None
    discount_absence_means_zero: bool = False
    return_absence_means_zero: bool = False
    return_convention: Literal["signed_adjustment", "positive_subtract"] | None = None
    return_status_values: tuple[str, ...] = ("returned", "refunded")
    sales_line_id_unique_confirmed: bool = False
    row_resolutions: dict[int, bool] = field(default_factory=dict)  # physical row number -> include/exclude
    cogs_source: Literal["line_cogs", "unit_cogs"] | None = None
    cogs_alignment_confirmed: bool = False
    selected_date_periods: tuple[str, ...] = ()


@dataclass
class _SaleRow:
    ref: RowRef
    adjusted_source: Decimal | None
    source_error: str | None
    exceptions: dict[str, int] = field(default_factory=dict)
    ex_vat: Decimal | None = None
    vat_error: str | None = None
    cogs: Decimal | None = None
    cogs_error: str | None = None


def _add_error(target: dict[str, int], name: str) -> None:
    target[name] = target.get(name, 0) + 1


def _source_decimal(table: TableInput, row: dict[str, Any], field: str, missing_key: str, invalid_key: str, errors: dict[str, int]) -> Decimal | None:
    value, state = decimal_value(table, row, field)
    if state == "missing":
        _add_error(errors, missing_key)
    elif state == "invalid":
        _add_error(errors, invalid_key)
    return value


def _compute_adjusted_source(table: TableInput, ref: RowRef, options: SalesOptions) -> _SaleRow:
    errors: dict[str, int] = {}
    row = ref.row
    quantity: Decimal | None = None
    if options.amount_source == "line_sales":
        gross = _source_decimal(table, row, "line_sales", "missing_amount", "invalid_amount", errors)
    elif options.amount_source == "quantity_x_unit_price":
        quantity = _source_decimal(table, row, "quantity", "missing_quantity", "invalid_quantity", errors)
        unit_price = _source_decimal(table, row, "unit_price", "missing_unit_price", "invalid_unit_price", errors)
        gross = quantity * unit_price if quantity is not None and unit_price is not None else None
    else:
        return _SaleRow(ref, None, "unconfirmed_amount_source", {"unconfirmed_amount_source": 1})

    if gross is None:
        return _SaleRow(ref, None, "invalid_or_missing_amount", errors)

    includes_discount, flag_state = bool_value(table, row, "line_sales_includes_discount")
    if not table.has("line_sales_includes_discount"):
        includes_discount = None
        flag_state = "missing"
    if flag_state != "valid":
        _add_error(errors, "missing_discount_inclusion_flag" if flag_state == "missing" else "invalid_discount_inclusion_flag")
        return _SaleRow(ref, None, "unresolved_discount_inclusion", errors)

    adjusted = gross
    if not includes_discount:
        discount_raw = table.source_value(row, "discount_amount") if table.has("discount_amount") else None
        discount_present = discount_raw is not None and not (isinstance(discount_raw, str) and discount_raw.strip() == "")
        if not discount_present:
            if options.discount_absence_means_zero:
                discount = Decimal(0)
            else:
                _add_error(errors, "missing_discount")
                return _SaleRow(ref, None, "missing_discount", errors)
        else:
            discount, state = decimal_value(table, row, "discount_amount")
            if state != "valid" or discount is None:
                _add_error(errors, "invalid_discount")
                return _SaleRow(ref, None, "invalid_discount", errors)
        mode = options.discount_mode
        if mode in (None, "none"):
            if discount != 0:
                _add_error(errors, "unconfirmed_discount_mode")
                return _SaleRow(ref, None, "unconfirmed_discount_mode", errors)
        elif mode == "line":
            if discount < 0:
                _add_error(errors, "invalid_negative_discount")
                return _SaleRow(ref, None, "invalid_discount", errors)
            adjusted -= discount
        elif mode == "per_unit":
            if discount < 0:
                _add_error(errors, "invalid_negative_discount")
                return _SaleRow(ref, None, "invalid_discount", errors)
            if quantity is None:
                quantity = _source_decimal(table, row, "quantity", "missing_quantity", "invalid_quantity", errors)
            if quantity is None:
                return _SaleRow(ref, None, "invalid_or_missing_quantity", errors)
            adjusted -= discount * quantity
        elif mode == "percent":
            if discount < 0 or discount > 100:
                _add_error(errors, "invalid_discount_percent")
                return _SaleRow(ref, None, "invalid_discount_percent", errors)
            adjusted -= gross * discount / Decimal(100)
        elif mode == "fraction":
            if discount < 0 or discount > 1:
                _add_error(errors, "invalid_discount_fraction")
                return _SaleRow(ref, None, "invalid_discount_fraction", errors)
            adjusted -= gross * discount
        else:
            _add_error(errors, "unconfirmed_discount_mode")
            return _SaleRow(ref, None, "unconfirmed_discount_mode", errors)

    includes_returns, flag_state = bool_value(table, row, "line_sales_includes_returns")
    if not table.has("line_sales_includes_returns"):
        includes_returns = None
        flag_state = "missing"
    if flag_state != "valid":
        _add_error(errors, "missing_return_inclusion_flag" if flag_state == "missing" else "invalid_return_inclusion_flag")
        return _SaleRow(ref, None, "unresolved_return_inclusion", errors)
    if includes_returns:
        return _SaleRow(ref, adjusted, None, errors)

    row_status = raw_text(table.source_value(row, "status")) if table.has("status") else None
    is_status_only_return = row_status in set(options.return_status_values)
    return_raw = table.source_value(row, "return_amount") if table.has("return_amount") else None
    return_present = return_raw is not None and not (isinstance(return_raw, str) and return_raw.strip() == "")
    if not return_present:
        if is_status_only_return:
            _add_error(errors, "unresolved_status_only_return")
            return _SaleRow(ref, None, "unresolved_status_only_return", errors)
        if options.return_absence_means_zero:
            return_amount = Decimal(0)
        else:
            _add_error(errors, "missing_return_adjustment")
            return _SaleRow(ref, None, "missing_return_adjustment", errors)
    else:
        return_amount, state = decimal_value(table, row, "return_amount")
        if state != "valid" or return_amount is None:
            _add_error(errors, "invalid_return_adjustment")
            return _SaleRow(ref, None, "invalid_return_adjustment", errors)

    convention: str | None = options.return_convention
    if convention is None and table.has("return_convention"):
        convention = raw_text(table.source_value(row, "return_convention"))
    if return_amount == 0 and convention in (None, "", "none"):
        return _SaleRow(ref, adjusted, None, errors)
    if convention == "signed_adjustment":
        adjusted += return_amount
    elif convention == "positive_subtract":
        if return_amount < 0:
            _add_error(errors, "invalid_negative_positive_subtract_return")
            return _SaleRow(ref, None, "invalid_return_convention_amount", errors)
        adjusted -= return_amount
    elif convention in (None, "", "unknown", "none"):
        _add_error(errors, "unconfirmed_return_convention")
        return _SaleRow(ref, None, "unconfirmed_return_convention", errors)
    else:
        _add_error(errors, "invalid_return_convention")
        return _SaleRow(ref, None, "invalid_return_convention", errors)
    return _SaleRow(ref, adjusted, None, errors)


def _detect_duplicates(table: TableInput, options: SalesOptions, pseudonymizer: Pseudonymizer | None) -> tuple[int, int, list[dict[str, Any]], set[int]]:
    """Return repeated-entry count, possible count, safe groups, and conflicted indices."""
    groups: dict[Any, list[int]] = defaultdict(list)
    confirmed = options.sales_line_id_unique_confirmed and table.has("sales_line_id")
    if confirmed:
        for index, row in enumerate(table.rows):
            value = raw_text(table.source_value(row, "sales_line_id"))
            if value is not None:
                groups[("id", value)].append(index)
    else:
        mapped_fields = tuple(sorted(table.mapping))
        if not mapped_fields:
            return 0, 0, [], set()
        for index, row in enumerate(table.rows):
            signature = tuple((field, table.source_value(row, field)) for field in mapped_fields)
            groups[("signature", signature)].append(index)
    duplicate_groups = [(key, indexes) for key, indexes in groups.items() if len(indexes) > 1]
    repeated_count = sum(len(indexes) - 1 for _, indexes in duplicate_groups)
    possible_count = 0 if confirmed else repeated_count
    safe_groups: list[dict[str, Any]] = []
    conflicted: set[int] = set()
    for key, indexes in duplicate_groups:
        if confirmed:
            conflicted.update(indexes)
        masked_refs: list[str] = []
        if pseudonymizer:
            for index in indexes:
                row_no = table.row_numbers[index] if index < len(table.row_numbers) else index + 1
                if confirmed:
                    source_id = str(key[1])
                    masked = pseudonymizer.label("sales-line", f"{table.table_id}:{source_id}:row:{row_no}")
                else:
                    masked = pseudonymizer.label("sales-line", f"{table.table_id}:row:{row_no}")
                if masked not in masked_refs:
                    masked_refs.append(masked)
        safe_groups.append({
            "kind": "confirmed_unique_id_conflict" if confirmed else "possible_exact_signature",
            "repeated_entries": len(indexes) - 1,
            "masked_references": masked_refs,
        })
    return repeated_count if confirmed else 0, possible_count, safe_groups, conflicted


def _resolve_duplicate_rows(
    table: TableInput,
    options: SalesOptions,
    conflicted_indices: set[int],
    selection: SelectionResult,
) -> tuple[list[RowRef], bool, list[dict[str, Any]]]:
    selected_indices = {ref.index for ref in selection.rows}
    affected = conflicted_indices & selected_indices
    if not affected:
        return list(selection.rows), False, []
    by_id: dict[str, list[int]] = defaultdict(list)
    for index in conflicted_indices:
        value = raw_text(table.source_value(table.rows[index], "sales_line_id"))
        if value is not None:
            by_id[value].append(index)
    unresolved = False
    decisions: list[dict[str, Any]] = []
    kept: list[RowRef] = []
    for ref in selection.rows:
        if ref.index not in affected:
            kept.append(ref)
    for source_id, indices in by_id.items():
        if not (set(indices) & selected_indices):
            continue
        row_numbers = [table.row_numbers[i] if i < len(table.row_numbers) else i + 1 for i in indices]
        if any(number not in options.row_resolutions for number in row_numbers):
            unresolved = True
            continue
        for index, number in zip(indices, row_numbers, strict=True):
            include = bool(options.row_resolutions[number])
            if include and index in selected_indices:
                kept.append(RowRef(index, number, table.rows[index]))
            decisions.append({"masked_reference": f"resolved sales line {number}", "included": include})
    # Keep decision detail generic here; callers replace the provisional row reference with HMACs.
    return sorted(kept, key=lambda ref: ref.index), unresolved, decisions


def _row_resolution_details(
    table: TableInput,
    options: SalesOptions,
    pseudonymizer: Pseudonymizer | None,
    conflicted_indices: set[int],
) -> list[dict[str, Any]]:
    if not options.row_resolutions:
        return []
    result: list[dict[str, Any]] = []
    for index in sorted(conflicted_indices):
        number = table.row_numbers[index] if index < len(table.row_numbers) else index + 1
        if number not in options.row_resolutions:
            continue
        source_id = raw_text(table.source_value(table.rows[index], "sales_line_id"))
        token = f"{table.table_id}:{source_id}:row:{number}" if source_id else f"{table.table_id}:row:{number}"
        label = pseudonymizer.label("sales-line", token) if pseudonymizer else "Resolved row"
        result.append({"masked_reference": label, "included": bool(options.row_resolutions[number])})
    return result


def _prepare_ex_vat(table: TableInput, sale: _SaleRow) -> None:
    if sale.adjusted_source is None:
        sale.vat_error = "source_amount_unavailable"
        return
    if not table.has("vat_basis"):
        sale.vat_error = "missing_vat_basis"
        _add_error(sale.exceptions, "missing_vat_basis")
        return
    basis = raw_text(table.source_value(sale.ref.row, "vat_basis"))
    if basis == "ex_vat":
        sale.ex_vat = sale.adjusted_source
        return
    if basis != "vat_inclusive":
        sale.vat_error = "unknown_vat_basis"
        _add_error(sale.exceptions, "unknown_vat_basis")
        return
    if not table.has("vat_amount"):
        sale.vat_error = "missing_vat_amount"
        _add_error(sale.exceptions, "missing_vat_amount")
        return
    vat, state = decimal_value(table, sale.ref.row, "vat_amount")
    if state != "valid" or vat is None:
        sale.vat_error = "missing_vat_amount" if state == "missing" else "invalid_vat_amount"
        _add_error(sale.exceptions, sale.vat_error)
        return
    aligned, flag_state = bool_value(table, sale.ref.row, "vat_after_adjustments_confirmed")
    if flag_state != "valid" or aligned is not True:
        sale.vat_error = "vat_alignment_unconfirmed"
        _add_error(sale.exceptions, "vat_alignment_unconfirmed")
        return
    sale.ex_vat = sale.adjusted_source - vat


def _prepare_cogs(table: TableInput, sale: _SaleRow, options: SalesOptions) -> None:
    if options.cogs_source == "line_cogs":
        cogs, state = decimal_value(table, sale.ref.row, "line_cogs")
        if state != "valid" or cogs is None:
            sale.cogs_error = "missing_cogs" if state == "missing" else "invalid_cogs"
            _add_error(sale.exceptions, sale.cogs_error)
            return
        sale.cogs = cogs
    elif options.cogs_source == "unit_cogs":
        unit_cogs, state = decimal_value(table, sale.ref.row, "unit_cogs")
        if state != "valid" or unit_cogs is None:
            sale.cogs_error = "missing_unit_cogs" if state == "missing" else "invalid_unit_cogs"
            _add_error(sale.exceptions, sale.cogs_error)
            return
        quantity, qstate = decimal_value(table, sale.ref.row, "quantity")
        if qstate != "valid" or quantity is None:
            sale.cogs_error = "missing_quantity" if qstate == "missing" else "invalid_quantity"
            _add_error(sale.exceptions, sale.cogs_error)
            return
        sale.cogs = quantity * unit_cogs
    else:
        sale.cogs_error = "unconfirmed_cogs_source"
        _add_error(sale.exceptions, "unconfirmed_cogs_source")


def _unavailable_metric(
    metric_id: str,
    reason: str,
    table: TableInput,
    fields: list[str],
    *,
    unit: str = "",
    exceptions: dict[str, int] | None = None,
    caveats: list[str] | None = None,
    details: dict[str, Any] | None = None,
    grain: str = "",
    filters: list[str] | None = None,
) -> MetricResult:
    return MetricResult(
        metric_id=metric_id,
        status="unavailable",
        unit=unit,
        caveats=[reason] + (caveats or []),
        source_tables=[table.table_id],
        source_fields=sorted({field for field in fields if table.has(field)}),
        grain=grain,
        filters=filters or [],
        exceptions=exceptions or {},
        details=details or {},
    )


@decimal_precision
def analyze_sales(
    table: TableInput,
    options: SalesOptions,
    *,
    pseudonymizer: Pseudonymizer | None = None,
) -> dict[str, MetricResult]:
    metrics: dict[str, MetricResult] = {}
    filters = [f"included statuses: {', '.join(options.included_statuses)}"] if table.has("status") else ["all rows explicitly confirmed eligible"]
    selection = selected_rows(
        table,
        statuses=options.included_statuses,
        all_rows_eligible_confirmed=options.all_rows_eligible_confirmed,
    )
    if options.selected_date_periods and not selection.error:
        if any(len(period) != 7 or period[4:5] != "-" or not period[:4].isdigit() or not period[5:].isdigit() or not 1 <= int(period[5:]) <= 12 for period in options.selected_date_periods):
            selection.error = "Selected sales periods must use exact YYYY-MM keys."
        elif not table.has("sales_date"):
            selection.error = "An explicitly mapped sales_date is required when filtering sales periods."
        else:
            scoped_rows: list[RowRef] = []
            excluded_period_rows = 0
            invalid_period_rows = 0
            allowed_periods = set(options.selected_date_periods)
            for ref in selection.rows:
                sales_date, state = date_value(table, ref.row, "sales_date")
                if state != "valid" or sales_date is None:
                    invalid_period_rows += 1
                elif sales_date.strftime("%Y-%m") in allowed_periods:
                    scoped_rows.append(ref)
                else:
                    excluded_period_rows += 1
            if invalid_period_rows:
                selection.error = "One or more sales dates are missing/invalid, so period-filtered population membership is unresolved."
                selection.exceptions["invalid_sales_date_for_period_scope"] = invalid_period_rows
            else:
                selection.rows = scoped_rows
                if excluded_period_rows:
                    selection.exceptions["sales_rows_outside_selected_periods"] = excluded_period_rows
    repeated_id_count, possible_count, duplicate_groups, conflicted_indices = _detect_duplicates(table, options, pseudonymizer)
    base_details: dict[str, Any] = {
        "confirmed_duplicate_id_conflicts": repeated_id_count,
        "possible_duplicate_signatures": possible_count,
        "duplicate_groups": duplicate_groups,
    }
    duplicate_metric = count_metric(
        "sales.possible_duplicate_line_count",
        repeated_id_count if options.sales_line_id_unique_confirmed and table.has("sales_line_id") else possible_count,
        source_tables=[table.table_id],
        source_fields=[table.mapping.get("sales_line_id", "sales_line_id")] if options.sales_line_id_unique_confirmed and table.has("sales_line_id") else sorted(table.mapping.values()),
        grain=options.row_grain_confirmed or "unconfirmed",
        filters=filters,
        caveats=["Repeated unique IDs are confirmed conflicts; signature matches without a confirmed unique ID are possible duplicates only."] if duplicate_groups else [],
        exceptions={"confirmed_duplicate_id_conflicts": repeated_id_count, "possible_duplicate_signatures": possible_count},
        details=base_details,
    )
    metrics[duplicate_metric.metric_id] = duplicate_metric

    if selection.error:
        reason = selection.error
        for metric_id in (
            "sales.source_basis_sales_total", "sales.net_sales_ex_vat", "sales.distinct_order_count",
            "sales.gross_profit", "sales.gross_margin_percent", "sales.monthly_net_sales",
            "sales.net_sales_by_category", "sales.net_sales_by_product", "sales.net_sales_by_customer",
        ):
            metrics[metric_id] = _unavailable_metric(metric_id, reason, table, list(table.mapping), filters=filters)
        return metrics

    if options.row_grain_confirmed not in {"one_sales_line", "one_complete_order_header"}:
        reason = "Confirm the sales row grain as one sales line or one complete order/header."
        for metric_id in (
            "sales.source_basis_sales_total", "sales.net_sales_ex_vat", "sales.distinct_order_count",
            "sales.gross_profit", "sales.gross_margin_percent", "sales.monthly_net_sales",
            "sales.net_sales_by_category", "sales.net_sales_by_product", "sales.net_sales_by_customer",
        ):
            metrics[metric_id] = _unavailable_metric(metric_id, reason, table, list(table.mapping), filters=filters)
        return metrics

    rows, duplicate_unresolved, _decisions = _resolve_duplicate_rows(table, options, conflicted_indices, selection)
    resolution_details = _row_resolution_details(table, options, pseudonymizer, conflicted_indices)
    duplicate_block = bool(conflicted_indices & {ref.index for ref in selection.rows}) and duplicate_unresolved
    if options.sales_line_id_unique_confirmed and not table.has("sales_line_id"):
        duplicate_block = False
        base_details["duplicate_detector_warning"] = "Unique sales-line ID was marked confirmed but no ID field is mapped; signature matches are advisory only."
    currency, currency_errors, currency_error = currency_for_rows(table, rows, confirmed_currency=options.confirmed_currency)

    sale_rows = [_compute_adjusted_source(table, ref, options) for ref in rows]
    for sale in sale_rows:
        _prepare_ex_vat(table, sale)
        if options.cogs_source:
            _prepare_cogs(table, sale, options)

    combined_exceptions: dict[str, int] = {}
    for sale in sale_rows:
        for key, value in sale.exceptions.items():
            combined_exceptions[key] = combined_exceptions.get(key, 0) + value
    combined_exceptions.update(selection.exceptions)
    if currency_errors:
        combined_exceptions["currency_mismatch_or_missing"] = currency_errors
    if selection.excluded_count:
        combined_exceptions["excluded_status_rows"] = selection.excluded_count
    if resolution_details:
        base_details["duplicate_resolution_decisions"] = resolution_details

    selection_fields = [table.mapping.get("status", "status")] if table.has("status") else []
    common_filters = filters + ([f"currency={currency}"] if currency else []) + ([f"sales_periods={','.join(options.selected_date_periods)}"] if options.selected_date_periods else [])
    common_grain = options.row_grain_confirmed

    def total_ready(require_exvat: bool = False) -> tuple[bool, str | None]:
        if not options.amount_source:
            return False, "Select exactly one confirmed sales amount source."
        if options.amount_source == "line_sales" and not table.has("line_sales"):
            return False, "The selected line_sales amount field is not mapped."
        if options.amount_source == "quantity_x_unit_price" and not (table.has("quantity") and table.has("unit_price")):
            return False, "The selected quantity and unit_price fields must both be mapped."
        if not currency:
            return False, currency_error or "A confirmed currency is required."
        if duplicate_block:
            return False, "Repeated confirmed unique sales-line IDs are unresolved; affected complete sales metrics are withheld."
        if any(sale.adjusted_source is None for sale in sale_rows):
            return False, "One or more selected sales rows have missing/invalid amount or unresolved adjustment rules."
        if require_exvat and any(sale.ex_vat is None for sale in sale_rows):
            return False, "Ex-VAT sales cannot be calculated for every selected row from confirmed VAT basis and aligned same-row VAT."
        return True, None

    source_ready, source_reason = total_ready()
    source_fields = ["line_sales", "quantity", "unit_price", "discount_amount", "line_sales_includes_discount", "line_sales_includes_returns", "return_amount", "return_convention", "currency", "vat_basis"]
    if source_ready:
        source_total = sum_decimal(sale.adjusted_source for sale in sale_rows if sale.adjusted_source is not None)
        vat_bases = [raw_text(table.source_value(sale.ref.row, "vat_basis")) if table.has("vat_basis") else None for sale in sale_rows]
        known_bases = {basis for basis in vat_bases if basis in {"ex_vat", "vat_inclusive"}}
        if len(known_bases) == 1 and all(basis in known_bases for basis in vat_bases):
            basis = next(iter(known_bases))
            label = "ex-VAT source basis" if basis == "ex_vat" else "VAT-inclusive source basis"
        else:
            label = "source basis; tax treatment unconfirmed"
        metrics["sales.source_basis_sales_total"] = decimal_metric(
            "sales.source_basis_sales_total", source_total, unit=currency or "", display_kind="money",
            formula="Sum adjusted sales amount under the selected source amount basis; discounts/returns applied only as explicitly confirmed.",
            source_tables=[table.table_id], source_fields=sorted({table.mapping.get(f, f) for f in source_fields if table.has(f)}),
            grain=common_grain, filters=common_filters, exceptions=combined_exceptions,
            caveats=[label] + (["One or more selected rows were explicitly excluded by status."] if selection.excluded_count else []),
            details={**base_details, "source_basis_label": label, "included_rows": len(sale_rows)},
        )
    else:
        metrics["sales.source_basis_sales_total"] = _unavailable_metric(
            "sales.source_basis_sales_total", source_reason or "Sales source-basis total is unavailable.", table, source_fields,
            unit=currency or "", exceptions=combined_exceptions, details=base_details, grain=common_grain, filters=common_filters,
        )

    exvat_ready, exvat_reason = total_ready(require_exvat=True)
    if exvat_ready:
        net_sales = sum_decimal(sale.ex_vat for sale in sale_rows if sale.ex_vat is not None)
        metrics["sales.net_sales_ex_vat"] = decimal_metric(
            "sales.net_sales_ex_vat", net_sales, unit=currency or "", display_kind="money",
            formula="Sum adjusted ex-VAT sales; VAT is subtracted only from same-row VAT-inclusive amounts with post-adjustment alignment confirmed.",
            source_tables=[table.table_id], source_fields=sorted({table.mapping.get(f, f) for f in source_fields + ["vat_amount", "vat_after_adjustments_confirmed"] if table.has(f)}),
            grain=common_grain, filters=common_filters, exceptions=combined_exceptions,
            details={**base_details, "included_rows": len(sale_rows)},
        )
    else:
        metrics["sales.net_sales_ex_vat"] = _unavailable_metric(
            "sales.net_sales_ex_vat", exvat_reason or "Ex-VAT net sales is unavailable.", table,
            source_fields + ["vat_amount", "vat_after_adjustments_confirmed"], unit=currency or "",
            exceptions=combined_exceptions, details=base_details, grain=common_grain, filters=common_filters,
        )

    # Distinct order count is independent of value parsing but still requires a
    # confirmed grain, explicit population and unique-ID conflict resolution.
    order_errors = 0
    order_values: set[str] = set()
    if not table.has("order_id"):
        order_error_reason = "A confirmed order_id field is required; sales lines are not counted as orders."
    elif duplicate_block:
        order_error_reason = "Repeated confirmed unique sales-line IDs are unresolved; distinct order count is withheld pending row resolution."
    else:
        order_error_reason = ""
        for ref in rows:
            order_id = raw_text(table.source_value(ref.row, "order_id"))
            if order_id is None:
                order_errors += 1
            else:
                order_values.add(order_id)
        if order_errors:
            order_error_reason = "One or more eligible rows have missing/blank order IDs; a complete distinct-order count is unavailable."
    if order_error_reason:
        metrics["sales.distinct_order_count"] = _unavailable_metric(
            "sales.distinct_order_count", order_error_reason, table, ["order_id", "status"],
            exceptions={**selection.exceptions, "missing_order_id": order_errors} if order_errors else selection.exceptions,
            details=base_details, grain=common_grain, filters=filters,
        )
    else:
        metrics["sales.distinct_order_count"] = count_metric(
            "sales.distinct_order_count", len(order_values), source_tables=[table.table_id],
            source_fields=sorted({table.mapping.get(f, f) for f in ["order_id", "status"] if table.has(f)}),
            grain=common_grain, filters=filters, exceptions=selection.exceptions, details={**base_details, "line_count": len(rows)},
        )

    # Gross profit uses row-aligned COGS and the same selected sales population.
    cogs_errors: dict[str, int] = {}
    for sale in sale_rows:
        if sale.cogs_error:
            _add_error(cogs_errors, sale.cogs_error)
    if not options.cogs_source or not options.cogs_alignment_confirmed:
        gp_reason = "Aligned COGS source and same-period/currency/population/return-treatment confirmation are required."
    elif not exvat_ready:
        gp_reason = exvat_reason or "Aligned ex-VAT sales are unavailable."
    elif cogs_errors or any(sale.cogs is None for sale in sale_rows):
        gp_reason = "Aligned COGS is missing or invalid for one or more selected rows."
    else:
        gp_reason = ""
    if gp_reason:
        gp = None
        metrics["sales.gross_profit"] = _unavailable_metric(
            "sales.gross_profit", gp_reason, table, ["line_cogs", "unit_cogs", "quantity", "vat_basis", "vat_amount"],
            unit=currency or "", exceptions={**combined_exceptions, **cogs_errors}, details=base_details,
            grain=common_grain, filters=common_filters,
        )
        metrics["sales.gross_margin_percent"] = _unavailable_metric(
            "sales.gross_margin_percent", "Gross profit is unavailable because the required aligned inputs are unavailable.",
            table, ["line_cogs", "unit_cogs", "quantity"], unit="percent", exceptions=cogs_errors, details=base_details,
            grain=common_grain, filters=common_filters,
        )
    else:
        assert exvat_ready
        gp = sum_decimal(sale.ex_vat - sale.cogs for sale in sale_rows if sale.ex_vat is not None and sale.cogs is not None)
        metrics["sales.gross_profit"] = decimal_metric(
            "sales.gross_profit", gp, unit=currency or "", display_kind="money",
            formula="Net sales ex-VAT minus aligned same-row COGS over the same population.",
            source_tables=[table.table_id], source_fields=sorted({table.mapping.get(f, f) for f in ["line_cogs", "unit_cogs", "quantity", "line_sales", "vat_basis", "vat_amount"] if table.has(f)}),
            grain=common_grain, filters=common_filters, exceptions=combined_exceptions,
            details={**base_details, "cogs_source": options.cogs_source, "cogs_alignment_confirmed": True},
        )
        net_total = sum_decimal(sale.ex_vat for sale in sale_rows if sale.ex_vat is not None)
        if net_total <= 0:
            metrics["sales.gross_margin_percent"] = _unavailable_metric(
                "sales.gross_margin_percent", "Net sales denominator must be positive; zero/negative denominator is unavailable, not 0%.",
                table, ["line_cogs", "unit_cogs", "quantity", "line_sales", "vat_basis", "vat_amount"],
                unit="percent", exceptions=combined_exceptions, details=base_details, grain=common_grain, filters=common_filters,
            )
        else:
            margin = gp / net_total * Decimal(100)
            metrics["sales.gross_margin_percent"] = decimal_metric(
                "sales.gross_margin_percent", margin, unit="percent", display_kind="percent",
                formula="Gross profit ÷ net sales ex-VAT × 100; final display only rounded ROUND_HALF_UP.",
                source_tables=[table.table_id], source_fields=sorted({table.mapping.get(f, f) for f in ["line_cogs", "unit_cogs", "quantity", "line_sales", "vat_basis", "vat_amount"] if table.has(f)}),
                grain=common_grain, filters=common_filters, exceptions=combined_exceptions,
                details={**base_details, "cogs_alignment_confirmed": True},
            )

    # Monthly net sales. The optional selected periods are exact YYYY-MM values.
    monthly_id = "sales.monthly_net_sales"
    if not exvat_ready:
        metrics[monthly_id] = _unavailable_metric(monthly_id, exvat_reason or "Ex-VAT sales unavailable.", table, ["sales_date", "vat_basis", "vat_amount"], unit=currency or "", exceptions=combined_exceptions, details=base_details, grain=common_grain, filters=common_filters)
    elif not table.has("sales_date"):
        metrics[monthly_id] = _unavailable_metric(monthly_id, "An explicitly mapped ISO sales_date is required.", table, ["sales_date"], unit=currency or "", details=base_details, grain=common_grain, filters=common_filters)
    else:
        monthly: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
        invalid_dates = 0
        for sale in sale_rows:
            parsed, state = date_value(table, sale.ref.row, "sales_date")
            if state != "valid" or parsed is None:
                invalid_dates += 1
                continue
            month = parsed.strftime("%Y-%m")
            if options.selected_date_periods and month not in options.selected_date_periods:
                continue
            assert sale.ex_vat is not None
            monthly[month] += sale.ex_vat
        if invalid_dates:
            metrics[monthly_id] = _unavailable_metric(monthly_id, "One or more selected sales dates are missing/invalid ISO dates; complete monthly grouping is withheld.", table, ["sales_date"], unit=currency or "", exceptions={"missing_or_invalid_sales_date": invalid_dates}, details=base_details, grain=common_grain, filters=common_filters)
        else:
            metrics[monthly_id] = decimal_metric(
                monthly_id, sum_decimal(monthly.values()), unit=currency or "", display_kind="money",
                formula="Group net sales ex-VAT by exact source calendar month YYYY-MM.",
                source_tables=[table.table_id], source_fields=sorted({table.mapping.get(f, f) for f in ["sales_date", "line_sales", "vat_basis", "vat_amount"] if table.has(f)}),
                grain=common_grain, filters=common_filters, exceptions=combined_exceptions,
                details={**base_details, "monthly_values": {k: format(v, "f") for k, v in sorted(monthly.items())}},
            )

    def grouping_metric(metric_id: str, dimension: str, entity_type: str | None = None) -> MetricResult:
        if not exvat_ready:
            return _unavailable_metric(metric_id, exvat_reason or "Ex-VAT sales unavailable.", table, [dimension, "vat_basis", "vat_amount"], unit=currency or "", exceptions=combined_exceptions, details=base_details, grain=common_grain, filters=common_filters)
        if not table.has(dimension):
            return _unavailable_metric(metric_id, f"An explicitly mapped {dimension} field is required.", table, [dimension], unit=currency or "", details=base_details, grain=common_grain, filters=common_filters)
        if entity_type and pseudonymizer is None:
            return _unavailable_metric(metric_id, "A protected per-account pseudonymizer is required; raw identifiers are never emitted.", table, [dimension], unit=currency or "", details=base_details, grain=common_grain, filters=common_filters)
        grouped: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
        missing_keys = 0
        for sale in sale_rows:
            key = raw_text(table.source_value(sale.ref.row, dimension))
            if key is None:
                missing_keys += 1
                continue
            label = pseudonymizer.label(entity_type, key) if entity_type and pseudonymizer else key
            assert sale.ex_vat is not None
            grouped[label] += sale.ex_vat
        status = "partial" if missing_keys else "complete"
        return decimal_metric(
            metric_id, sum_decimal(grouped.values()), status=status, unit=currency or "", display_kind="money",
            formula=f"Group net sales ex-VAT by exact mapped {dimension} value; no fuzzy joins.",
            source_tables=[table.table_id], source_fields=sorted({table.mapping.get(f, f) for f in [dimension, "line_sales", "vat_basis", "vat_amount"] if table.has(f)}),
            grain=common_grain, filters=common_filters, exceptions={**combined_exceptions, "missing_dimension_key": missing_keys} if missing_keys else combined_exceptions,
            caveats=["Rows with missing dimension keys are reported separately and omitted from groups."] if missing_keys else [],
            details={**base_details, "groups": [{"label": k, "value": format(v, "f")} for k, v in sorted(grouped.items())], "missing_dimension_key_count": missing_keys},
        )

    metrics["sales.net_sales_by_category"] = grouping_metric("sales.net_sales_by_category", "category")
    metrics["sales.net_sales_by_product"] = grouping_metric("sales.net_sales_by_product", "sku", "product")
    metrics["sales.net_sales_by_customer"] = grouping_metric("sales.net_sales_by_customer", "customer_id", "customer")
    return metrics
