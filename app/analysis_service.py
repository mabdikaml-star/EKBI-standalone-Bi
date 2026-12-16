from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import uuid
from typing import Any

from .analysis import (
    AlignedComponent,
    ComparisonOptions,
    FinanceOptions,
    InventoryOptions,
    Pseudonymizer,
    SalesOptions,
    SupplierOptions,
    analyze_finance,
    analyze_inventory,
    analyze_sales,
    analyze_supplier,
    compare_sales_to_inventory,
    evidence_summary,
    simplified_operating_result,
)
from .analysis.types import MetricResult, TableInput, unavailable
from .extensions import db
from .models import AnalysisRun, User, Upload, utcnow
from .storage import decrypt_bytes, load_upload_tables


def _unavailable_metrics(ids: list[str], reason: str) -> dict[str, MetricResult]:
    return {metric_id: unavailable(metric_id, reason) for metric_id in ids}


def _decimal_value(metric: MetricResult) -> Decimal | None:
    if metric.status != "complete" or metric.value is None or isinstance(metric.value, dict):
        return None
    try:
        return Decimal(str(metric.value))
    except (InvalidOperation, ValueError):
        return None


def _clean_list(value: Any, *, limit: int = 50) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    result = []
    for item in value[:limit]:
        if isinstance(item, str) and item.strip():
            result.append(item)
    return tuple(result)


def _as_bool(value: Any) -> bool:
    return value is True


def _table_context(user_id: str, selected: dict[str, dict[str, Any]]) -> tuple[dict[str, TableInput], dict[str, Upload]]:
    uploads_by_id: dict[str, Upload] = {}
    tables_by_role: dict[str, TableInput] = {}
    seen: set[str] = set()
    for role, item in selected.items():
        upload = item["upload"]
        table_key = item["table_key"]
        table_identity = f"{upload.id}:{table_key}"
        if table_identity in seen:
            raise ValueError("The same source table cannot be assigned to multiple roles in one run.")
        seen.add(table_identity)
        if upload.owner_id != user_id:
            raise LookupError("Selected source table was not found.")
        tables = load_upload_tables(upload)
        table = next((candidate for candidate in tables if candidate.table_id == table_key), None)
        if table is None or table.role != role:
            raise LookupError("Selected source table was not found or its role has changed.")
        if not table.mapping:
            raise ValueError(f"Map and confirm fields for the {role} table before analysis.")
        tables_by_role[role] = table
        uploads_by_id[upload.id] = upload
    return tables_by_role, uploads_by_id


def _safe_rows_resolution(value: Any) -> dict[int, bool]:
    if not isinstance(value, dict):
        return {}
    output: dict[int, bool] = {}
    for key, include in list(value.items())[:1000]:
        try:
            row_number = int(key)
        except (TypeError, ValueError):
            continue
        if row_number > 0 and isinstance(include, bool):
            output[row_number] = include
    return output


def run_analysis(user: User, selected: dict[str, dict[str, Any]], options: dict[str, Any]) -> AnalysisRun:
    tables, uploads = _table_context(user.id, selected)
    pseudonym_secret = decrypt_bytes(user.pseudonym_secret_ciphertext)
    pseudonymizer = Pseudonymizer(pseudonym_secret)
    metrics: dict[str, MetricResult] = {}

    sales = tables.get("sales")
    if sales is not None:
        sales_config = next(item for item in selected["sales"]["upload"].table_configs if item["table_key"] == sales.table_id)
        sales_results = analyze_sales(
            sales,
            SalesOptions(
                included_statuses=_clean_list(sales_config.get("included_statuses")),
                all_rows_eligible_confirmed=_as_bool(sales_config.get("all_rows_eligible_confirmed")),
                row_grain_confirmed=sales_config.get("grain_confirmed"),
                amount_source=options.get("sales_amount_source") if options.get("sales_amount_source") in {"line_sales", "quantity_x_unit_price"} else None,
                confirmed_currency=options.get("sales_currency") or None,
                discount_mode=options.get("sales_discount_mode") if options.get("sales_discount_mode") in {"line", "per_unit", "percent", "fraction", "none"} else None,
                discount_absence_means_zero=_as_bool(options.get("sales_discount_absence_zero")),
                return_absence_means_zero=_as_bool(options.get("sales_return_absence_zero")),
                return_convention=options.get("sales_return_convention") if options.get("sales_return_convention") in {"signed_adjustment", "positive_subtract"} else None,
                return_status_values=_clean_list(options.get("sales_return_status_values")) or ("returned", "refunded"),
                sales_line_id_unique_confirmed=_as_bool(options.get("sales_line_id_unique_confirmed")),
                row_resolutions=_safe_rows_resolution(options.get("sales_row_resolutions")),
                cogs_source=options.get("sales_cogs_source") if options.get("sales_cogs_source") in {"line_cogs", "unit_cogs"} else None,
                cogs_alignment_confirmed=_as_bool(options.get("sales_cogs_alignment_confirmed")),
                selected_date_periods=_clean_list(options.get("sales_periods")),
            ),
            pseudonymizer=pseudonymizer,
        )
        metrics.update(sales_results)
    else:
        metrics.update(_unavailable_metrics([
            "sales.source_basis_sales_total", "sales.net_sales_ex_vat", "sales.distinct_order_count",
            "sales.gross_profit", "sales.gross_margin_percent", "sales.monthly_net_sales",
            "sales.net_sales_by_category", "sales.net_sales_by_product", "sales.net_sales_by_customer",
            "sales.possible_duplicate_line_count",
        ], "No sales table is selected for this analysis."))

    inventory = tables.get("inventory")
    if inventory is not None:
        inventory_config = next(item for item in selected["inventory"]["upload"].table_configs if item["table_key"] == inventory.table_id)
        inventory_results = analyze_inventory(
            inventory,
            InventoryOptions(
                snapshot_date=options.get("inventory_snapshot_date") or None,
                quantity_field=options.get("inventory_quantity_field") if options.get("inventory_quantity_field") in {"quantity_on_hand", "quantity_available"} else None,
                quantity_unit=options.get("inventory_quantity_unit") or None,
                row_grain=inventory_config.get("grain_confirmed") if inventory_config.get("grain_confirmed") in {"sku", "sku_location"} else None,
                confirmed_currency=options.get("inventory_currency") or None,
                supplied_cost_meaning_confirmed=_as_bool(options.get("inventory_cost_meaning_confirmed")),
                partial_cost_estimate_requested=_as_bool(options.get("inventory_partial_cost_requested")),
                duplicate_aggregation_confirmed=_as_bool(options.get("inventory_duplicate_aggregation_confirmed")),
                duplicate_aggregation_rule="sum" if options.get("inventory_duplicate_aggregation_rule") == "sum" else None,
                included_statuses=_clean_list(inventory_config.get("included_statuses")),
                all_rows_eligible_confirmed=_as_bool(inventory_config.get("all_rows_eligible_confirmed")),
            ),
            pseudonymizer=pseudonymizer,
        )
        metrics.update(inventory_results)
    else:
        metrics.update(_unavailable_metrics([
            "inventory.selected_quantity_subtotal", "inventory.negative_quantity_row_count",
            "inventory.missing_quantity_row_count", "inventory.invalid_quantity_row_count",
            "inventory.supplied_cost_estimate", "inventory.quantity_by_masked_item",
        ], "No inventory table is selected for this analysis."))

    supplier = tables.get("supplier")
    if supplier is not None:
        supplier_config = next(item for item in selected["supplier"]["upload"].table_configs if item["table_key"] == supplier.table_id)
        state_mapping = options.get("supplier_state_mapping", {})
        if not isinstance(state_mapping, dict):
            state_mapping = {}
        adjustment_class_field = options.get("supplier_adjustment_class_field") or "adjustment_class"
        approval_field = options.get("supplier_adjustment_approval_field") or "adjustment_approval_confirmed"
        value_metric = options.get("supplier_adjustment_metric") or ""
        adjustment_values = _clean_list(options.get("supplier_adjustment_classes"))
        value_adjustments = {value_metric: adjustment_values} if value_metric and adjustment_values else {}
        supplier_results = analyze_supplier(
            supplier,
            SupplierOptions(
                included_statuses=_clean_list(supplier_config.get("included_statuses")),
                all_rows_eligible_confirmed=_as_bool(supplier_config.get("all_rows_eligible_confirmed")),
                state_mapping={str(key): str(value) for key, value in state_mapping.items() if str(value) in {"fully_received", "partially_received", "cancelled", "incomplete"}},
                one_row_per_po_confirmed=supplier_config.get("grain_confirmed") == "one_row_per_po",
                confirmed_currency=options.get("supplier_currency") or None,
                confirmed_tax_basis=options.get("supplier_tax_basis") or None,
                value_selected_states=_clean_list(options.get("supplier_value_states")),
                adjustment_class_field=adjustment_class_field,
                adjustment_approval_field=approval_field,
                value_adjustment_classes_by_metric=value_adjustments,
                row_resolutions=_safe_rows_resolution(options.get("supplier_row_resolutions")),
            ),
            pseudonymizer=pseudonymizer,
        )
        metrics.update(supplier_results)
    else:
        metrics.update(_unavailable_metrics([
            "supplier.on_time_delivery_rate", "supplier.average_calendar_day_lead_time",
            "supplier.po_state_counts", "supplier.original_po_value_total", "supplier.received_value_total",
            "supplier.invoice_value_total", "supplier.delivery_scorecard_by_masked_supplier",
        ], "No supplier/PO table is selected for this analysis."))

    expense = tables.get("expense_actuals")
    budget = tables.get("budget")
    if expense is not None and budget is not None:
        expense_config = next(item for item in selected["expense_actuals"]["upload"].table_configs if item["table_key"] == expense.table_id)
        budget_config = next(item for item in selected["budget"]["upload"].table_configs if item["table_key"] == budget.table_id)
        finance_results = analyze_finance(
            expense,
            budget,
            FinanceOptions(
                expense_included_statuses=_clean_list(expense_config.get("included_statuses")),
                budget_included_statuses=_clean_list(budget_config.get("included_statuses")),
                expense_all_rows_eligible_confirmed=_as_bool(expense_config.get("all_rows_eligible_confirmed")),
                budget_all_rows_eligible_confirmed=_as_bool(budget_config.get("all_rows_eligible_confirmed")),
                expense_row_grain_confirmed=expense_config.get("grain_confirmed") == "one_row_per_expense",
                budget_row_grain_confirmed=budget_config.get("grain_confirmed") == "one_row_per_budget_line",
                selected_periods=_clean_list(options.get("finance_periods")),
                all_periods_confirmed=_as_bool(options.get("finance_all_periods_confirmed")),
                confirmed_currencies=_clean_list(options.get("finance_currencies")),
                confirmed_tax_bases=_clean_list(options.get("finance_tax_bases")),
                expense_adjustment_class_field=options.get("finance_expense_adjustment_class_field") or "adjustment_class",
                expense_adjustment_approval_field=options.get("finance_expense_adjustment_approval_field") or "adjustment_approval_confirmed",
                approved_expense_adjustment_classes=_clean_list(options.get("finance_expense_adjustment_classes")),
                approved_negative_expense_statuses=_clean_list(options.get("finance_approved_negative_statuses")),
                budget_adjustment_class_field=options.get("finance_budget_adjustment_class_field") or "adjustment_class",
                budget_adjustment_approval_field=options.get("finance_budget_adjustment_approval_field") or "adjustment_approval_confirmed",
                approved_budget_adjustment_classes=_clean_list(options.get("finance_budget_adjustment_classes")),
                budget_row_resolutions=_safe_rows_resolution(options.get("budget_row_resolutions")),
                budget_duplicate_aggregation_confirmed=_as_bool(options.get("budget_duplicate_aggregation_confirmed")),
                budget_duplicate_aggregation_rule="sum" if options.get("budget_duplicate_aggregation_rule") == "sum" else None,
            ),
        )
        metrics.update(finance_results)
    else:
        reason = "Select and map both expense actuals and budget tables to calculate budget comparisons."
        metrics.update(_unavailable_metrics([
            "finance.expense_actual_total", "finance.matched_budget_variance_amount",
            "finance.matched_budget_variance_percent", "finance.unmatched_actual_total", "finance.unmatched_budget_total",
        ], reason))

    comparison_sales = tables.get("comparison_sales")
    comparison_inventory = tables.get("comparison_inventory")
    if comparison_sales is not None and comparison_inventory is not None:
        sales_cfg = next(item for item in selected["comparison_sales"]["upload"].table_configs if item["table_key"] == comparison_sales.table_id)
        inventory_cfg = next(item for item in selected["comparison_inventory"]["upload"].table_configs if item["table_key"] == comparison_inventory.table_id)
        metrics["business.sales_vs_inventory_snapshot"] = compare_sales_to_inventory(
            comparison_sales,
            comparison_inventory,
            ComparisonOptions(
                sales_period=options.get("comparison_sales_period") or None,
                inventory_snapshot_date=options.get("comparison_snapshot_date") or None,
                quantity_unit=options.get("comparison_quantity_unit") or None,
                key_correspondence_confirmed=_as_bool(options.get("comparison_key_correspondence_confirmed")),
                sales_returns_unit_treatment_confirmed=_as_bool(options.get("comparison_return_units_confirmed")),
                sales_included_statuses=_clean_list(sales_cfg.get("included_statuses")),
                inventory_included_statuses=_clean_list(inventory_cfg.get("included_statuses")),
                sales_all_rows_eligible_confirmed=_as_bool(sales_cfg.get("all_rows_eligible_confirmed")),
                inventory_all_rows_eligible_confirmed=_as_bool(inventory_cfg.get("all_rows_eligible_confirmed")),
                sales_row_grain_confirmed=sales_cfg.get("grain_confirmed") in {"one_sales_line", "one_complete_order_header"},
                inventory_row_grain=inventory_cfg.get("grain_confirmed"),
                inventory_duplicate_aggregation_confirmed=_as_bool(options.get("comparison_duplicate_aggregation_confirmed")),
                inventory_duplicate_aggregation_rule="sum" if options.get("comparison_duplicate_aggregation_rule") == "sum" else None,
                inventory_location_rollup_confirmed=_as_bool(options.get("comparison_location_rollup_confirmed")),
            ),
            pseudonymizer=pseudonymizer,
        )
    else:
        metrics["business.sales_vs_inventory_snapshot"] = unavailable(
            "business.sales_vs_inventory_snapshot",
            "Select separate comparison-sales and comparison-inventory tables to calculate the approved side-by-side view.",
        )

    # Operating result is opt-in and withheld unless period, currency and a shared
    # population confirmation can be verified from the selected complete inputs.
    metrics["finance.simplified_operating_result"] = _operating_result(
        metrics, sales, expense, options, analysis_population_id=f"run:{uuid.uuid4().hex}"
    )
    metrics["executive.evidence_summary"] = evidence_summary(metrics)
    serialized = json.dumps({key: value.to_dict() for key, value in metrics.items()}, ensure_ascii=False, separators=(",", ":"))
    if len(serialized.encode("utf-8")) > 2_000_000:
        raise ValueError("The report is too large to save. Reduce the number of selected tables or grouped dimensions.")
    overall_status = "complete" if all(metric.status == "complete" for metric in metrics.values()) else "partial"
    now = utcnow()
    for upload in uploads.values():
        upload.last_accessed_at = now
    run = AnalysisRun(
        owner_id=user.id,
        spec_version="1.0.0",
        source_upload_ids=list(uploads.keys()),
        results_json=serialized,
        config_snapshot_json=json.dumps(options, ensure_ascii=False, separators=(",", ":")),
        overall_status=overall_status,
        created_at=now,
        last_accessed_at=now,
    )
    db.session.add(run)
    db.session.commit()
    return run


def _operating_result(metrics: dict[str, MetricResult], sales: TableInput | None, expense: TableInput | None, options: dict[str, Any], analysis_population_id: str) -> MetricResult:
    required_ids = ["sales.net_sales_ex_vat", "sales.gross_profit", "finance.expense_actual_total"]
    if not _as_bool(options.get("operating_alignment_confirmed")):
        return unavailable(
            "finance.simplified_operating_result",
            "Operating result is opt-in; explicitly confirm period, currency, and population alignment across sales, COGS, and operating expenses.",
            caveats=["Simplified operating result before non-operating items and tax."],
        )
    if any(metric_id not in metrics for metric_id in required_ids) or sales is None or expense is None:
        return unavailable("finance.simplified_operating_result", "Required complete sales, aligned COGS, and operating-expense inputs are not selected.")
    net_sales = metrics["sales.net_sales_ex_vat"]
    gross_profit = metrics["sales.gross_profit"]
    actual_total = metrics["finance.expense_actual_total"]
    selected_sales_periods = _clean_list(options.get("sales_periods"))
    selected_expense_periods = _clean_list(options.get("finance_periods"))
    if len(selected_sales_periods) != 1 or len(selected_expense_periods) != 1 or selected_sales_periods[0] != selected_expense_periods[0]:
        return unavailable(
            "finance.simplified_operating_result",
            "Operating result requires one exact, matching sales and expense period; select the same YYYY-MM in both analyses.",
            caveats=["Simplified operating result before non-operating items and tax."],
        )
    if net_sales.status != "complete" or gross_profit.status != "complete" or actual_total.status != "complete":
        return unavailable(
            "finance.simplified_operating_result",
            "All operating-result components must be complete approved v1.0.0 metrics.",
            caveats=["Simplified operating result before non-operating items and tax."],
        )
    sales_value = _decimal_value(net_sales)
    gross_value = _decimal_value(gross_profit)
    expense_value = _decimal_value(actual_total)
    if sales_value is None or gross_value is None or expense_value is None:
        return unavailable("finance.simplified_operating_result", "Operating-result components are unavailable or not a single currency/tax-basis total.")
    period = selected_sales_periods[0]
    currency = net_sales.unit
    if not currency or currency != actual_total.unit:
        return unavailable("finance.simplified_operating_result", "Sales and expense currencies must match exactly.")
    if actual_total.details.get("tax_basis") != "ex_vat":
        return unavailable("finance.simplified_operating_result", "Operating expenses must be confirmed ex-VAT to align with ex-VAT sales and COGS.")
    if actual_total.details.get("period_scope") != [period]:
        return unavailable("finance.simplified_operating_result", "Expense actuals must be filtered to the same single period as the selected sales population.")
    sales_months = metrics.get("sales.monthly_net_sales", MetricResult("x", "unavailable")).details.get("monthly_values", {})
    if set(sales_months) != {period}:
        return unavailable("finance.simplified_operating_result", "Sales coverage does not match the selected operating-result period.")
    if not sales.mapping.get("sales_date") or not expense.mapping.get("period"):
        return unavailable("finance.simplified_operating_result", "Explicit sales dates and finance period keys are required to verify period alignment.")
    return simplified_operating_result(
        AlignedComponent("sales.net_sales_ex_vat", sales_value, "complete", period, currency, analysis_population_id, "net_sales_ex_vat"),
        AlignedComponent("sales.aligned_cogs", sales_value - gross_value, "complete", period, currency, analysis_population_id, "aligned_cogs_ex_vat"),
        AlignedComponent("finance.expense_actual_total", expense_value, "complete", period, currency, analysis_population_id, "operating_expenses_ex_vat"),
    )
