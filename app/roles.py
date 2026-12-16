from __future__ import annotations

ROLE_FIELDS: dict[str, tuple[str, ...]] = {
    "sales": (
        "sales_line_id", "order_id", "sales_date", "sku", "customer_id", "category", "quantity", "unit_price",
        "line_sales", "discount_amount", "line_sales_includes_discount", "line_sales_includes_returns", "return_amount",
        "return_convention", "vat_basis", "vat_amount", "vat_after_adjustments_confirmed", "line_cogs", "unit_cogs", "status", "currency",
    ),
    "inventory": (
        "snapshot_date", "sku", "location_id", "quantity_on_hand", "quantity_available", "quantity_unit", "unit_cost", "currency", "status",
    ),
    "supplier": (
        "po_id", "supplier_id", "order_date", "promised_date", "final_receipt_date", "po_state", "currency", "tax_basis",
        "original_po_value", "received_value", "invoice_value", "adjustment_class", "adjustment_approval_confirmed",
        "value_class", "credit_note_confirmed",
    ),
    "expense_actuals": (
        "expense_id", "period", "category", "department", "currency", "amount", "tax_basis", "status",
        "adjustment_class", "adjustment_approval_confirmed",
    ),
    "budget": (
        "budget_id", "period", "category", "department", "currency", "amount", "tax_basis", "status",
        "adjustment_class", "adjustment_approval_confirmed",
    ),
    "comparison_sales": ("period", "sku", "quantity", "quantity_unit", "status"),
    "comparison_inventory": ("snapshot_date", "sku", "location_id", "selected_quantity", "quantity_unit", "status"),
}

ROLE_LABELS = {
    "unassigned": "Not assigned",
    "sales": "Sales lines",
    "inventory": "Inventory snapshot",
    "supplier": "Supplier purchase orders",
    "expense_actuals": "Expense actuals",
    "budget": "Budget lines",
    "comparison_sales": "Sales quantities (comparison)",
    "comparison_inventory": "Inventory snapshot (comparison)",
}

ROLE_GRAINS = {
    "sales": ("one_sales_line", "one_complete_order_header"),
    "inventory": ("sku", "sku_location"),
    "supplier": ("one_row_per_po",),
    "expense_actuals": ("one_row_per_expense",),
    "budget": ("one_row_per_budget_line",),
    "comparison_sales": ("one_sales_line", "one_complete_order_header"),
    "comparison_inventory": ("sku", "sku_location"),
}

STATUS_CANONICAL_FIELD = {
    "sales": "status",
    "inventory": "status",
    "supplier": "po_state",
    "expense_actuals": "status",
    "budget": "status",
    "comparison_sales": "status",
    "comparison_inventory": "status",
}
