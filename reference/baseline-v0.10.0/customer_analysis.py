"""Confirmation-gated customer-data analysis helpers for the standalone preview.

The engine configuration is built only from explicit table-role and field choices.
This module contains no file storage; callers must provide request-scoped paths and
must discard uploaded bytes when the request completes.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

from ekbi_core.input import InputError
from ekbi_core.schema import ROLE_ALIASES, ROLES

ACKNOWLEDGEMENT_KEYS = {"roles", "mappings", "business_definitions", "same_files"}
REQUEST_KEYS = {
    "header_row", "table_roles", "field_choices", "confirmations",
    "preview_definitions", "acknowledgements",
}

_BOOLEAN_CONFIRMATIONS = {
    "field_mappings_confirmed", "combine_same_role_tables", "include_hidden_tables",
    "sales_duplicate_rows_confirmed", "expense_duplicate_rows_confirmed",
    "line_sales_includes_discount", "inventory_reservations_confirmed",
    "inventory_available_quantity_methods_aligned", "include_all_purchase_orders_received",
    "include_all_sales_rows", "include_all_expense_rows", "budget_actual_alignment_confirmed",
    "budget_grain_confirmed", "expense_scope_confirmed", "financial_period_alignment_confirmed",
    "business_performance_product_link_confirmed", "business_performance_quantity_units_aligned",
    "business_performance_sales_units_net_of_returns",
}
_STRING_CONFIRMATIONS = {
    "currency", "sales_row_grain", "sales_value_source", "sales_discount_mode", "sales_returns_mode",
    "sales_cost_basis", "sales_cogs_source", "sales_return_cogs_treatment", "sales_tax_basis",
    "sales_quantity_unit", "inventory_quantity_basis", "inventory_grain", "inventory_snapshot_date",
    "inventory_cost_basis", "inventory_quantity_unit", "purchase_order_grain", "po_value_basis",
    "expense_tax_basis", "budget_tax_basis", "business_performance_stock_sales_period",
}
_LIST_CONFIRMATIONS = {"sales_statuses", "expense_statuses", "po_received_statuses"}
_VALID_DISCOUNT_MODES = {
    "line_amount", "per_unit_amount", "percentage_0_to_100", "percentage_0_to_1",
}
_VALID_RETURN_MODES = {"signed_amount", "subtract_positive_amount", "status_only_exclude"}
_MONEY_FIELDS: dict[str, set[str]] = {
    "sales_lines": {"line_sales", "unit_price", "discount", "returns", "unit_cogs", "line_cogs"},
    "inventory_snapshot": {"unit_cost"},
    "purchase_orders": {"po_value"},
    "operating_expenses": {"amount"},
    "budgets": {"budget_amount"},
}


def _fail(message: str) -> None:
    raise InputError(message)


def _as_nonempty_string(confirmations: Mapping[str, Any], key: str) -> str | None:
    value = confirmations.get(key)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _as_statuses(confirmations: Mapping[str, Any], key: str) -> list[str] | None:
    value = confirmations.get(key)
    if not isinstance(value, (list, tuple)):
        return None
    result = [item.strip() for item in value if isinstance(item, str) and item.strip()]
    return result or None


def _as_bool(confirmations: Mapping[str, Any], key: str) -> bool | None:
    value = confirmations.get(key)
    return value if isinstance(value, bool) else None


def _check_confirmation_shapes(confirmations: Any) -> dict[str, Any]:
    if not isinstance(confirmations, Mapping):
        _fail("Business definitions must be a JSON object.")
    values = dict(confirmations)
    known = _BOOLEAN_CONFIRMATIONS | _STRING_CONFIRMATIONS | _LIST_CONFIRMATIONS | {
        "po_open_statuses", "sales_adjustment_absent_means_zero",
    }
    unknown = set(values) - known
    if unknown:
        _fail("Unsupported business definition(s): " + ", ".join(sorted(str(item) for item in unknown)) + ".")
    for key in _BOOLEAN_CONFIRMATIONS:
        if key in values and not isinstance(values[key], bool):
            _fail(f"confirmations.{key} must be a true/false choice.")
    for key in _STRING_CONFIRMATIONS:
        if key in values:
            value = values[key]
            if not isinstance(value, str) or not value.strip() or len(value.strip()) > 120:
                _fail(f"confirmations.{key} must be non-empty text of at most 120 characters.")
            values[key] = value.strip()
    for key in _LIST_CONFIRMATIONS:
        if key in values:
            value = values[key]
            if not isinstance(value, (list, tuple)) or not value or len(value) > 100:
                _fail(f"confirmations.{key} must be a non-empty list of status values.")
            if not all(isinstance(item, str) and item.strip() and len(item.strip()) <= 100 for item in value):
                _fail(f"confirmations.{key} must contain non-empty status text of at most 100 characters.")
            values[key] = [item.strip() for item in value]
    if "po_open_statuses" in values:
        value = values["po_open_statuses"]
        if value is not None and (
            not isinstance(value, (list, tuple))
            or len(value) > 100
            or not all(isinstance(item, str) and item.strip() and len(item.strip()) <= 100 for item in value)
        ):
            _fail("confirmations.po_open_statuses must be a list of non-empty status values or null.")
        if value is not None:
            values["po_open_statuses"] = [item.strip() for item in value]
    if "sales_adjustment_absent_means_zero" in values:
        adjustment = values["sales_adjustment_absent_means_zero"]
        if not isinstance(adjustment, Mapping) or set(adjustment) - {"discount", "returns"}:
            _fail("confirmations.sales_adjustment_absent_means_zero must map discount/returns to exact table-ID lists.")
        normalized: dict[str, list[str]] = {}
        for key, table_ids in adjustment.items():
            if not isinstance(table_ids, (list, tuple)) or not all(
                isinstance(item, str) and item.strip() for item in table_ids
            ):
                _fail(f"confirmations.sales_adjustment_absent_means_zero.{key} must be a list of table IDs.")
            normalized[key] = [item.strip() for item in table_ids]
        values["sales_adjustment_absent_means_zero"] = normalized
    return values


def _validate_preview_definitions(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        _fail("Additional business definitions must be a JSON object.")
    definitions = dict(value)
    unknown = set(definitions) - {"purchase_order_tax_basis", "supplier_delivery_dates_confirmed"}
    if unknown:
        _fail("Unsupported additional business definition(s): " + ", ".join(sorted(unknown)) + ".")
    if "purchase_order_tax_basis" in definitions and definitions["purchase_order_tax_basis"] not in {"ex_vat", "vat_inclusive"}:
        _fail("Confirm purchase-order values as ex-VAT or VAT-inclusive.")
    if "supplier_delivery_dates_confirmed" in definitions and not isinstance(definitions["supplier_delivery_dates_confirmed"], bool):
        _fail("Confirm whether the mapped promised and actual receipt dates have those business meanings.")
    return definitions


def _validate_acknowledgements(value: Any) -> None:
    if not isinstance(value, Mapping) or set(value) != ACKNOWLEDGEMENT_KEYS:
        _fail("Confirm roles, field mappings, business definitions, and that the reselected files are the inspected files.")
    missing = sorted(key for key in ACKNOWLEDGEMENT_KEYS if value.get(key) is not True)
    if missing:
        labels = {
            "roles": "table roles",
            "mappings": "field mappings",
            "business_definitions": "business definitions",
            "same_files": "the reselected source files",
        }
        _fail("Before calculation, explicitly confirm " + ", ".join(labels[key] for key in missing) + ".")


def _tables_by_id(inspection: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    tables = inspection.get("tables")
    if not isinstance(tables, list):
        _fail("Inspect files in this tab before starting customer-data analysis.")
    by_id: dict[str, dict[str, Any]] = {}
    for item in tables:
        if not isinstance(item, dict) or not isinstance(item.get("table_id"), str):
            _fail("The current inspection does not contain valid table metadata.")
        table_id = item["table_id"]
        if table_id in by_id:
            _fail("The current inspection contains duplicate table IDs; inspect the files again.")
        by_id[table_id] = item
    return by_id


def _normalise_table_choices(
    inspection: Mapping[str, Any], request: Mapping[str, Any],
) -> tuple[dict[str, str | None], dict[str, dict[str, int | None]], dict[str, list[str]], dict[str, list[dict[str, Any]]]]:
    inspected = _tables_by_id(inspection)
    raw_roles = request.get("table_roles")
    if not isinstance(raw_roles, Mapping) or set(raw_roles) != set(inspected):
        _fail("Choose or explicitly exclude a role for every table in this inspection, then confirm the role selections.")
    roles: dict[str, str | None] = {}
    selected_by_role: dict[str, list[str]] = {role: [] for role in ROLES}
    for table_id, value in raw_roles.items():
        if value is not None and value not in ROLES:
            _fail(f"Unsupported business role for {table_id}.")
        roles[table_id] = value
        if value is not None:
            selected_by_role[value].append(table_id)
    if not any(selected_by_role.values()):
        _fail("Select at least one supported business table role before analysis.")

    raw_choices = request.get("field_choices")
    selected_ids = {table_id for table_id, role in roles.items() if role is not None}
    if not isinstance(raw_choices, Mapping) or set(raw_choices) != selected_ids:
        _fail("Confirm an explicit map-or-do-not-map choice for every supported field in each selected table.")
    choices: dict[str, dict[str, int | None]] = {}
    overrides: dict[str, dict[str, int]] = {}
    exclusions: dict[str, list[str]] = {}
    for table_id in sorted(selected_ids):
        role = roles[table_id]
        if role is None:
            _fail(f"{table_id}: excluded tables cannot have field-mapping choices.")
        fields = set(ROLE_ALIASES[role])
        raw_table_choices = raw_choices.get(table_id)
        if not isinstance(raw_table_choices, Mapping) or set(raw_table_choices) != fields:
            _fail(f"{table_id}: explicitly map a source column or choose 'not mapped' for every {role.replace('_', ' ')} field.")
        headers = inspected[table_id].get("headers", [])
        if not isinstance(headers, list):
            _fail(f"{table_id}: source headers are unavailable; inspect the files again.")
        normalized: dict[str, int | None] = {}
        field_overrides: dict[str, int] = {}
        field_exclusions: list[str] = []
        for field_name in ROLE_ALIASES[role]:
            position = raw_table_choices[field_name]
            if position is None:
                field_exclusions.append(field_name)
                normalized[field_name] = None
                continue
            if isinstance(position, bool) or not isinstance(position, int) or not 1 <= position <= len(headers):
                _fail(f"{table_id}: invalid source-column selection for {field_name}.")
            field_overrides[field_name] = position
            normalized[field_name] = position
        choices[table_id] = normalized
        overrides[table_id] = field_overrides
        exclusions[table_id] = field_exclusions
    return roles, choices, selected_by_role, {"field_overrides": overrides, "field_exclusions": exclusions}


def _fields_for_tables(
    role: str, table_ids: Sequence[str], choices: Mapping[str, Mapping[str, int | None]],
) -> dict[str, set[str]]:
    return {
        table_id: {field for field, position in choices[table_id].items() if position is not None}
        for table_id in table_ids
    }


def _require_currency(confirmations: Mapping[str, Any], roles: Mapping[str, str | None], fields: Mapping[str, Mapping[str, int | None]]) -> None:
    if not any(
        role is not None and any(position is not None for field, position in fields[table_id].items() if field in _MONEY_FIELDS[role])
        for table_id, role in roles.items()
    ):
        return
    currency = _as_nonempty_string(confirmations, "currency")
    if currency is None or len(currency) > 12:
        _fail("Confirm one currency code/label for all selected monetary source columns. Currency conversion and mixed-currency totals are not supported.")


def _require_adjustment_absence(
    confirmations: Mapping[str, Any], field_name: str, table_ids: Sequence[str], field_map: Mapping[str, set[str]],
) -> None:
    present = {table_id for table_id in table_ids if field_name in field_map[table_id]}
    missing = set(table_ids) - present
    if not present or not missing:
        return
    raw = confirmations.get("sales_adjustment_absent_means_zero", {})
    confirmed = set(raw.get(field_name, [])) if isinstance(raw, Mapping) else set()
    if confirmed != missing:
        _fail(
            f"Selected sales tables do not all map {field_name}. Explicitly confirm that absence means zero for each missing table, or analyze those sources separately."
        )


def _validate_business_definitions(
    selected_by_role: Mapping[str, Sequence[str]],
    roles: Mapping[str, str | None],
    choices: Mapping[str, Mapping[str, int | None]],
    confirmations: Mapping[str, Any],
    preview_definitions: Mapping[str, Any],
) -> None:
    mapped = {
        role: _fields_for_tables(role, table_ids, choices)
        for role, table_ids in selected_by_role.items() if table_ids
    }
    _require_currency(confirmations, roles, choices)

    sales_ids = selected_by_role["sales_lines"]
    if sales_ids:
        per_table = mapped["sales_lines"]
        sales_grain = confirmations.get("sales_row_grain")
        if sales_grain not in {"sales_line", "sales_order_header"}:
            _fail("Confirm whether each sales row is a sales line or a complete order/header.")
        if sales_grain == "sales_order_header" and any("order_id" not in per_table[item] for item in sales_ids):
            _fail("Order-header grain requires an explicit order-ID field mapping in every selected sales table.")

        line_available = all("line_sales" in per_table[item] for item in sales_ids)
        unit_available = all({"quantity", "unit_price"} <= per_table[item] for item in sales_ids)
        value_source = confirmations.get("sales_value_source")
        if value_source == "line_sales" and not line_available:
            _fail("The line-sales formula is not mapped in every selected sales table; align the field mappings or choose another available formula.")
        if value_source == "unit_price_times_quantity" and not unit_available:
            _fail("The quantity × unit-price formula is not mapped in every selected sales table.")
        if value_source not in {"line_sales", "unit_price_times_quantity"}:
            _fail("Explicitly choose the sales-value formula: line sales or quantity × unit price.")
        if confirmations.get("sales_tax_basis") not in {"ex_vat", "vat_inclusive"}:
            _fail("Confirm whether the selected sales amounts are ex-VAT or VAT-inclusive.")

        has_status = any("status" in per_table[item] for item in sales_ids)
        missing_status = any("status" not in per_table[item] for item in sales_ids)
        if has_status and not _as_statuses(confirmations, "sales_statuses"):
            _fail("List the sales status values included in the KPI population.")
        if missing_status and _as_bool(confirmations, "include_all_sales_rows") is not True:
            _fail("At least one sales table has no mapped status; explicitly confirm that all of its rows are eligible, or map a status field.")
        if any("quantity" in per_table[item] for item in sales_ids) and not _as_nonempty_string(confirmations, "sales_quantity_unit"):
            _fail("Define the sales quantity unit (for example, each or case).")

        has_discount = any("discount" in per_table[item] for item in sales_ids)
        discount_active = False
        if has_discount and value_source == "line_sales":
            included = _as_bool(confirmations, "line_sales_includes_discount")
            if included is None:
                _fail("Confirm whether the selected line-sales amount already includes the discount.")
            discount_active = not included
        elif has_discount:
            discount_active = True
        if discount_active:
            if confirmations.get("sales_discount_mode") not in _VALID_DISCOUNT_MODES:
                _fail("Define whether the discount is a line amount, per-unit amount, or percentage and choose its percentage scale.")
            _require_adjustment_absence(confirmations, "discount", sales_ids, per_table)

        has_returns = any("returns" in per_table[item] for item in sales_ids)
        return_mode = confirmations.get("sales_returns_mode")
        if has_returns and return_mode not in _VALID_RETURN_MODES:
            _fail("Define whether return values are signed, positive amounts to subtract, or represented only by status.")
        if has_returns and return_mode in {"signed_amount", "subtract_positive_amount"}:
            _require_adjustment_absence(confirmations, "returns", sales_ids, per_table)

        has_cogs = any(({"unit_cogs", "line_cogs"} & per_table[item]) for item in sales_ids)
        if has_cogs:
            line_cogs_all = all("line_cogs" in per_table[item] for item in sales_ids)
            unit_cogs_all = all({"unit_cogs", "quantity"} <= per_table[item] for item in sales_ids)
            if line_cogs_all or unit_cogs_all:
                if confirmations.get("sales_cost_basis") not in {"transaction_time", "current_cost_proxy"}:
                    _fail("Confirm whether the selected cost represents transaction-time COGS or a current-cost proxy.")
                if confirmations.get("sales_cogs_source") not in {"line_cogs", "unit_cogs"}:
                    _fail("Choose the COGS source explicitly: line COGS or quantity × unit COGS.")
                if confirmations["sales_cogs_source"] == "line_cogs" and not line_cogs_all:
                    _fail("Line COGS is not mapped in every selected sales table.")
                if confirmations["sales_cogs_source"] == "unit_cogs" and not unit_cogs_all:
                    _fail("Unit COGS and quantity are not mapped in every selected sales table.")
            if has_returns and return_mode in {"signed_amount", "subtract_positive_amount"} and confirmations.get("sales_return_cogs_treatment") not in {
                "cogs_already_adjusted", "no_cost_reversal_required",
            }:
                _fail("Define how COGS treats numeric sales returns before gross profit is calculated.")

    inventory_ids = selected_by_role["inventory_snapshot"]
    if inventory_ids:
        per_table = mapped["inventory_snapshot"]
        basis = confirmations.get("inventory_quantity_basis")
        if basis not in {"on_hand", "available"}:
            _fail("Choose whether inventory KPIs use physical on-hand or available quantity.")
        if confirmations.get("inventory_grain") not in {"sku", "sku_location"}:
            _fail("Confirm whether each inventory row is one SKU or one SKU at one location.")
        if not _as_nonempty_string(confirmations, "inventory_quantity_unit"):
            _fail("Define the inventory quantity unit (for example, each or case).")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(confirmations.get("inventory_snapshot_date", ""))):
            _fail("Choose the exact inventory snapshot date in YYYY-MM-DD format.")
        try:
            date.fromisoformat(str(confirmations["inventory_snapshot_date"]))
        except ValueError:
            _fail("The inventory snapshot date is not a valid calendar date.")
        direct: list[str] = []
        derived: list[str] = []
        for table_id in inventory_ids:
            fields = per_table[table_id]
            if "sku" not in fields or "snapshot_date" not in fields:
                _fail(f"{table_id}: map SKU and snapshot date before calculating inventory KPIs.")
            if basis == "on_hand" and "quantity_on_hand" not in fields:
                _fail(f"{table_id}: physical on-hand quantity is not mapped.")
            if basis == "available":
                if "quantity_available" in fields:
                    direct.append(table_id)
                elif {"quantity_on_hand", "quantity_reserved"} <= fields:
                    derived.append(table_id)
                else:
                    _fail(f"{table_id}: available quantity needs a direct available field or on-hand and reserved fields.")
                if table_id in derived and _as_bool(confirmations, "inventory_reservations_confirmed") is not True:
                    _fail("Confirm that reservations should be subtracted from gross on-hand quantity to derive available stock.")
            if confirmations.get("inventory_grain") == "sku_location" and "location_id" not in fields:
                _fail(f"{table_id}: SKU-location grain requires an explicit location mapping.")
            if "unit_cost" in fields and not _as_nonempty_string(confirmations, "inventory_cost_basis"):
                _fail("Define the valuation method represented by inventory unit cost.")
        if direct and derived and _as_bool(confirmations, "inventory_available_quantity_methods_aligned") is not True:
            _fail("Confirm that direct and derived available-quantity methods share a compatible definition and unit, or analyze them separately.")

    po_ids = selected_by_role["purchase_orders"]
    if po_ids:
        per_table = mapped["purchase_orders"]
        if confirmations.get("purchase_order_grain") not in {"one_row_per_po", "po_line"}:
            _fail("Confirm the purchase-order row grain.")
        if confirmations.get("purchase_order_grain") == "one_row_per_po" and any(
            not {"po_id", "supplier_id"} <= per_table[table_id] for table_id in po_ids
        ):
            _fail("One-row-per-PO analysis requires explicit PO-ID and supplier-ID mappings in every selected PO table.")
        has_status = any("status" in per_table[item] for item in po_ids)
        missing_status = any("status" not in per_table[item] for item in po_ids)
        if has_status and not _as_statuses(confirmations, "po_received_statuses"):
            _fail("List the purchase-order status values that mean a PO was received.")
        if missing_status and _as_bool(confirmations, "include_all_purchase_orders_received") is not True:
            _fail("At least one PO table has no status field; confirm that every row is a received PO or map a status column.")
        has_value = any("po_value" in per_table[item] for item in po_ids)
        if has_value:
            if confirmations.get("po_value_basis") not in {"invoice_value", "received_value", "order_value_proxy"}:
                _fail("Define whether the PO amount is invoice value, received value, or an order-value proxy.")
            if preview_definitions.get("purchase_order_tax_basis") not in {"ex_vat", "vat_inclusive"}:
                _fail("Confirm whether purchase-order amounts are ex-VAT or VAT-inclusive.")
        has_delivery_dates = all(
            {"promised_date", "actual_receipt_date"} <= per_table[table_id] for table_id in po_ids
        )
        if has_delivery_dates and preview_definitions.get("supplier_delivery_dates_confirmed") is not True:
            _fail("Confirm that the mapped dates mean promised delivery and actual receipt before calculating supplier on-time measures.")

    expense_ids = selected_by_role["operating_expenses"]
    if expense_ids:
        per_table = mapped["operating_expenses"]
        if any("amount" not in per_table[table_id] for table_id in expense_ids):
            _fail("Every selected expense table needs an explicit expense-amount field mapping.")
        has_status = any("status" in per_table[item] for item in expense_ids)
        missing_status = any("status" not in per_table[item] for item in expense_ids)
        if has_status and not _as_statuses(confirmations, "expense_statuses"):
            _fail("List the expense status values included in actuals.")
        if missing_status and _as_bool(confirmations, "include_all_expense_rows") is not True:
            _fail("At least one expense table has no status field; explicitly confirm that all of its rows are eligible, or map a status field.")
        if confirmations.get("expense_tax_basis") not in {"ex_vat", "vat_inclusive"}:
            _fail("Confirm whether expense actuals are ex-VAT or VAT-inclusive.")
        if selected_by_role["sales_lines"]:
            if _as_bool(confirmations, "expense_scope_confirmed") is None:
                _fail("Explicitly confirm whether these expenses are the intended operating-expense scope (yes/no).")
            if _as_bool(confirmations, "financial_period_alignment_confirmed") is None:
                _fail("Explicitly confirm whether the selected sales and expense sources cover aligned reporting periods (yes/no).")

    budget_ids = selected_by_role["budgets"]
    if budget_ids:
        per_table = mapped["budgets"]
        if any("budget_amount" not in per_table[table_id] for table_id in budget_ids):
            _fail("Every selected budget table needs an explicit budget-amount field mapping.")
        if confirmations.get("budget_tax_basis") not in {"ex_vat", "vat_inclusive"}:
            _fail("Confirm whether budget amounts are ex-VAT or VAT-inclusive.")
        if expense_ids:
            if _as_bool(confirmations, "budget_actual_alignment_confirmed") is None:
                _fail("Explicitly confirm whether actuals and budgets align by periods, categories, department, currency, and tax basis (yes/no).")
            if _as_bool(confirmations, "budget_grain_confirmed") is None:
                _fail("Explicitly confirm the budget grain and treatment of duplicate budget keys (yes/no).")

    if sales_ids and inventory_ids:
        product_link = _as_bool(confirmations, "business_performance_product_link_confirmed")
        if product_link is None:
            _fail("Explicitly confirm whether the sales and inventory product identifiers share one product master (yes/no). No join is performed by default.")
        if product_link:
            if confirmations.get("sales_row_grain") != "sales_line":
                _fail("Product-level stock/sales comparison requires confirmed sales-line row grain.")
            if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", str(confirmations.get("business_performance_stock_sales_period", ""))):
                _fail("Choose a stock/sales comparison month in YYYY-MM format.")
            if _as_bool(confirmations, "business_performance_quantity_units_aligned") is None:
                _fail("Explicitly confirm whether sales and inventory quantities use compatible units (yes/no).")
            if any("sku" not in mapped["sales_lines"][table_id] for table_id in sales_ids) or any(
                "sku" not in mapped["inventory_snapshot"][table_id] for table_id in inventory_ids
            ):
                _fail("Product-level comparison requires explicit SKU/product mappings in all selected sales and inventory tables.")
            sales_has_returns = any("returns" in mapped["sales_lines"][table_id] for table_id in sales_ids)
            if sales_has_returns and _as_bool(confirmations, "business_performance_sales_units_net_of_returns") is None:
                _fail("Explicitly confirm whether the selected sales quantities are net of returns or returned units were excluded.")


def prepare_analysis_config(
    inspection: Mapping[str, Any], request: Any, *, upload_limits: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate explicit selections and build a conservative engine config + review record."""
    if not isinstance(request, Mapping) or set(request) != REQUEST_KEYS:
        _fail("Analysis request must contain header row, roles, field choices, definitions, additional definitions, and acknowledgements only.")
    _validate_acknowledgements(request.get("acknowledgements"))
    confirmations = _check_confirmation_shapes(request.get("confirmations"))
    preview_definitions = _validate_preview_definitions(request.get("preview_definitions"))
    roles, choices, selected_by_role, mappings = _normalise_table_choices(inspection, request)

    header_row = request.get("header_row")
    if isinstance(header_row, bool) or not isinstance(header_row, int) or not 1 <= header_row <= 10_000:
        _fail("Header row must be a whole number from 1 to 10,000.")
    inspection_tables = _tables_by_id(inspection)
    if any(item.get("header_row_1_based") != header_row for item in inspection_tables.values()):
        _fail("The selected header row differs from the current inspection. Inspect the files again.")

    counts_by_role = {role: len(items) for role, items in selected_by_role.items()}
    if any(count > 1 for count in counts_by_role.values()) and confirmations.get("combine_same_role_tables") is not True:
        _fail("You selected multiple tables for the same role. Confirm they are non-overlapping and should be combined, or select one table.")
    selected_hidden = [
        table_id for table_id, role in roles.items()
        if role is not None and inspection_tables[table_id].get("visibility") != "visible"
    ]
    if selected_hidden and confirmations.get("include_hidden_tables") is not True:
        _fail("A selected worksheet is hidden. Explicitly confirm that hidden tables should be included.")

    _validate_business_definitions(selected_by_role, roles, choices, confirmations, preview_definitions)

    # The engine's global mapping confirmation is set only after this endpoint has
    # validated a complete user choice (mapped column or explicit no-mapping) for
    # every canonical field in every selected table.
    confirmations["field_mappings_confirmed"] = True
    confirmations["combine_same_role_tables"] = any(count > 1 for count in counts_by_role.values()) or confirmations.get("combine_same_role_tables") is True
    confirmations["include_hidden_tables"] = bool(selected_hidden)
    tables_config = {
        role: list(selected_by_role[role])
        for role in ROLES
    }
    engine_config = {
        "header_row": header_row,
        "tables": tables_config,
        "field_overrides": mappings["field_overrides"],
        "field_exclusions": mappings["field_exclusions"],
        "confirmations": confirmations,
        "limits": dict(upload_limits),
    }

    review_roles = [
        {
            "table_id": table_id,
            "display_name": str(inspection_tables[table_id].get("display_name", table_id)),
            "role": role,
        }
        for table_id, role in roles.items()
    ]
    review_mappings = []
    for table_id, role in roles.items():
        if role is None:
            continue
        headers = inspection_tables[table_id].get("headers", [])
        review_mappings.append({
            "table_id": table_id,
            "display_name": str(inspection_tables[table_id].get("display_name", table_id)),
            "role": role,
            "fields": [
                {
                    "field": field,
                    "header": headers[position - 1] if position is not None else None,
                    "position_1_based": position,
                }
                for field, position in choices[table_id].items()
            ],
        })
    review = {
        "confirmed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "table_roles": review_roles,
        "field_mappings": review_mappings,
        "business_definitions": {
            **confirmations,
            **preview_definitions,
        },
        "limitations": [
            "Only explicitly selected table roles and explicit per-field mapping choices were passed to the engine; omitted fields were excluded rather than auto-mapped.",
            "Only one currency is supported per calculation; no foreign-exchange conversion or currency grouping is performed.",
            "No general table joins are performed. Product-level sales/stock comparison runs only if the shared-key definition is explicitly confirmed.",
        ],
    }
    return engine_config, review


def _metric(module: Mapping[str, Any], metric_id: str) -> dict[str, Any] | None:
    for item in module.get("metrics", []):
        if isinstance(item, dict) and item.get("id") == metric_id and item.get("value") is not None:
            return item
    return None


def _bar(title: str, labels: Sequence[Any], series: Sequence[tuple[str, Sequence[Any]]], unit: str, caption: str) -> dict[str, Any]:
    def number(value: Any) -> float:
        try:
            result = Decimal(str(value))
            return float(result) if result.is_finite() else 0.0
        except (InvalidOperation, TypeError, ValueError, OverflowError):
            return 0.0
    return {
        "kind": "bar", "title": title, "labels": [str(value) for value in labels],
        "series": [{"name": name, "values": [number(value) for value in values]} for name, values in series],
        "unit": unit, "caption": caption,
    }


def customer_dashboard(report: Mapping[str, Any]) -> dict[str, Any]:
    """Create a dashboard view from customer-report metrics only."""
    modules = report.get("modules", {})
    if not isinstance(modules, Mapping):
        modules = {}
    specs = [
        ("sales", "net_sales_ex_vat", "sales_value", "Net sales"),
        ("sales", "gross_profit", "gross_profit_proxy", "Gross profit"),
        ("sales", "gross_margin_percent", "gross_margin_proxy_percent", "Gross margin"),
        ("inventory", "stock_value_at_cost", None, "Stock value at cost"),
        ("inventory", "quantity_on_hand", "available_units", "Stock quantity"),
        ("supplier", "supplier_on_time_delivery_percent", None, "Supplier on-time"),
        ("supplier", "received_po_value_proxy", "received_po_value", "Received PO value"),
        ("financial", "mapped_expense_actuals_ex_vat", "mapped_expense_actuals_vat_inclusive", "Expense actuals"),
        ("financial", "expense_budget_variance_amount", None, "Budget variance"),
        ("financial", "operating_result_before_nonoperating_and_tax", None, "Simplified operating result"),
    ]
    stats: list[dict[str, Any]] = []
    for module_name, primary_id, alternate_id, label in specs:
        module = modules.get(module_name, {})
        if not isinstance(module, Mapping):
            continue
        item = _metric(module, primary_id) or (_metric(module, alternate_id) if alternate_id else None)
        if item:
            stats.append({
                "label": label,
                "value": item.get("value"),
                "unit": item.get("unit", ""),
                "formula": item.get("formula", ""),
                "source_fields": item.get("source_fields", []),
                "source_tables": item.get("source_tables", []),
                "limitations": item.get("limitations", []),
            })

    charts: list[dict[str, Any]] = []
    sales = modules.get("sales", {}) if isinstance(modules.get("sales", {}), Mapping) else {}
    sales_rows = sales.get("segments", {}).get("sales_by_month", [])
    if isinstance(sales_rows, list) and sales_rows:
        metric = _metric(sales, "net_sales_ex_vat") or _metric(sales, "sales_value")
        unit = str(metric.get("unit", "source currency")) if metric else "source currency"
        charts.append(_bar(
            "Customer-data monthly sales", [row.get("month", "Unknown") for row in sales_rows],
            [("Sales value", [row.get("sales_value", 0) for row in sales_rows])], unit,
            "Observed values from the separately confirmed customer-data report; not a forecast.",
        ))

    inventory = modules.get("inventory", {}) if isinstance(modules.get("inventory", {}), Mapping) else {}
    stock_rows = inventory.get("segments", {}).get("stock_status", [])
    if isinstance(stock_rows, list) and stock_rows:
        metric = _metric(inventory, "quantity_on_hand") or _metric(inventory, "available_units")
        unit = str(metric.get("unit", "source units")) if metric else "source units"
        charts.append(_bar(
            "Customer-data inventory quantities", [row.get("label", "SKU") for row in stock_rows],
            [("Quantity", [row.get("quantity", row.get("quantity_on_hand", 0)) for row in stock_rows])], unit,
            "Masked SKU/location labels; the selected snapshot and quantity basis are shown in the report detail.",
        ))

    supplier = modules.get("supplier", {}) if isinstance(modules.get("supplier", {}), Mapping) else {}
    supplier_rows = supplier.get("segments", {}).get("supplier_delivery_scorecard", [])
    if isinstance(supplier_rows, list) and supplier_rows:
        charts.append(_bar(
            "Supplier on-time rate", [row.get("label", "Supplier") for row in supplier_rows],
            [("On-time rate", [row.get("on_time_rate_percent", 0) for row in supplier_rows])], "percent",
            "Masked supplier labels; per-supplier denominators are documented in the module report.",
        ))

    financial = modules.get("financial", {}) if isinstance(modules.get("financial", {}), Mapping) else {}
    budget_rows = financial.get("segments", {}).get("budget_variance_by_period_category", [])
    if isinstance(budget_rows, list) and budget_rows:
        actual_metric = _metric(financial, "mapped_expense_actuals_ex_vat") or _metric(financial, "mapped_expense_actuals_vat_inclusive")
        unit = str(actual_metric.get("unit", "source currency")) if actual_metric else "source currency"
        labels = [f"{row.get('period', 'Unknown')} · {row.get('category', 'Category')}" for row in budget_rows]
        charts.append(_bar(
            "Expense actuals vs budget", labels,
            [("Actual", [row.get("actual", 0) for row in budget_rows]), ("Budget", [row.get("budget", 0) for row in budget_rows])],
            unit, "Only matched budget keys are shown; unmatched periods/categories are not treated as zero.",
        ))

    return {
        "overall_status": report.get("status", "unknown"),
        "stats": stats,
        "charts": charts,
    }


def customer_analysis_payload(
    report: dict[str, Any], review: dict[str, Any], *, display_names: Mapping[str, str],
) -> dict[str, Any]:
    """Package a customer report and its dashboard without touching the demo report."""
    for item in report.get("source_manifest", []):
        if isinstance(item, dict):
            stored_name = str(item.get("table_id", "")).split("::", 1)[0]
            item["display_name"] = display_names.get(stored_name, item.get("table_id", stored_name))
    return {
        "report": report,
        "dashboard": customer_dashboard(report),
        "review": review,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "display_names": dict(display_names),
    }
