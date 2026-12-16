from __future__ import annotations

from app.analysis import SupplierOptions, analyze_supplier


STATES = {
    "fully_received": "fully_received",
    "partially_received": "partially_received",
    "partially_received": "partially_received",
    "cancelled": "cancelled",
    "incomplete": "incomplete",
}
ALL_STATES = ("fully_received", "partially_received", "cancelled", "incomplete")


def supplier_options(**overrides):
    values = dict(
        included_statuses=ALL_STATES,
        state_mapping=STATES,
        one_row_per_po_confirmed=True,
        confirmed_currency="ZAR",
        confirmed_tax_basis="ex_vat",
        value_selected_states=("fully_received",),
    )
    values.update(overrides)
    return SupplierOptions(**values)


def test_supplier_state_denominator_and_source_values_reconcile(fixture_loader, pseudonymizer):
    results = analyze_supplier(
        fixture_loader("purchase_orders_states.csv"), supplier_options(), pseudonymizer=pseudonymizer
    )
    assert results["supplier.po_state_counts"].details["counts"] == {
        "cancelled": 1, "fully_received": 2, "incomplete": 1, "partially_received": 1
    }
    assert results["supplier.on_time_delivery_rate"].value.startswith("50")
    assert results["supplier.on_time_delivery_rate"].display_value == "50.00%"
    assert results["supplier.average_calendar_day_lead_time"].value == "20"
    assert results["supplier.original_po_value_total"].value == "3000.00"
    assert results["supplier.received_value_total"].value == "2700.00"
    assert results["supplier.invoice_value_total"].value == "2800.00"
    scorecard = str(results["supplier.delivery_scorecard_by_masked_supplier"].to_dict())
    assert "SUP-A" not in scorecard and "SUP-B" not in scorecard


def test_all_late_rate_is_zero_but_valid(fixture_loader):
    results = analyze_supplier(
        fixture_loader("purchase_orders_all_late.csv"), supplier_options(included_statuses=("fully_received",))
    )
    rate = results["supplier.on_time_delivery_rate"]
    assert rate.status == "complete"
    assert rate.value == "0"
    assert rate.display_value == "0.00%"
    assert rate.details["eligible_denominator"] == 2


def test_invalid_chronology_is_not_on_time_or_lead_time(fixture_loader):
    results = analyze_supplier(
        fixture_loader("purchase_orders_invalid_dates.csv"), supplier_options(included_statuses=("fully_received",))
    )
    assert results["supplier.on_time_delivery_rate"].status == "unavailable"
    assert results["supplier.on_time_delivery_rate"].exceptions["invalid_chronology"] == 1
    assert results["supplier.average_calendar_day_lead_time"].status == "unavailable"


def test_duplicate_po_ids_block_until_decisions(fixture_loader):
    table = fixture_loader("purchase_orders_duplicate_ids.csv")
    options = supplier_options(included_statuses=("fully_received",))
    blocked = analyze_supplier(table, options)
    assert blocked["supplier.po_state_counts"].status == "unavailable"
    assert blocked["supplier.invoice_value_total"].status == "unavailable"

    resolved = analyze_supplier(table, supplier_options(included_statuses=("fully_received",), row_resolutions={2: True, 3: False}))
    assert resolved["supplier.po_state_counts"].value == 1
    assert resolved["supplier.invoice_value_total"].value == "95.00"


def test_negative_po_values_are_not_relabelled_as_credit_notes(fixture_loader):
    results = analyze_supplier(
        fixture_loader("purchase_orders_negative_amount.csv"),
        supplier_options(included_statuses=("fully_received",)),
    )
    for metric_id in ("supplier.original_po_value_total", "supplier.received_value_total", "supplier.invoice_value_total"):
        assert results[metric_id].status == "unavailable"
        assert results[metric_id].exceptions["unapproved_negative_value"] == 1


def test_approved_credit_note_is_only_added_to_selected_value_metric(fixture_loader):
    table = fixture_loader("purchase_orders_approved_credit_note.csv")
    options = supplier_options(
        included_statuses=("credit_note",),
        adjustment_class_field="value_class",
        adjustment_approval_field="credit_note_confirmed",
        value_adjustment_classes_by_metric={"invoice_value": ("approved_credit_note",)},
    )
    results = analyze_supplier(table, options)
    assert results["supplier.invoice_value_total"].value == "-50.00"
    assert results["supplier.invoice_value_total"].details["approved_adjustment_value"] == "-50.00"
    assert results["supplier.original_po_value_total"].status == "unavailable"
    assert results["supplier.received_value_total"].status == "unavailable"
