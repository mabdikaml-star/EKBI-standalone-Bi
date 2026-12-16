from __future__ import annotations

from app.analysis import InventoryOptions, analyze_inventory


def inventory_options(**overrides):
    values = dict(
        snapshot_date="2026-11-30",
        quantity_field="quantity_on_hand",
        quantity_unit="each",
        row_grain="sku_location",
        confirmed_currency="ZAR",
        supplied_cost_meaning_confirmed=True,
        all_rows_eligible_confirmed=True,
    )
    values.update(overrides)
    return InventoryOptions(**values)


def test_positive_and_negative_quantities_preserve_signed_values(fixture_loader, pseudonymizer):
    positive = analyze_inventory(fixture_loader("inventory_quantity_positive.csv"), inventory_options(), pseudonymizer=pseudonymizer)
    assert positive["inventory.selected_quantity_subtotal"].value == "7"
    assert positive["inventory.selected_quantity_subtotal"].status == "complete"
    assert positive["inventory.negative_quantity_row_count"].value == 0

    negative = analyze_inventory(fixture_loader("inventory_quantity_negative.csv"), inventory_options(), pseudonymizer=pseudonymizer)
    assert negative["inventory.selected_quantity_subtotal"].value == "-2"
    assert negative["inventory.negative_quantity_row_count"].value == 1
    negative_cost = analyze_inventory(fixture_loader("inventory_negative_cost.csv"), inventory_options(), pseudonymizer=pseudonymizer)
    assert negative_cost["inventory.supplied_cost_estimate"].value == "-20.00"


def test_missing_and_invalid_quantities_are_separate_and_partial_is_labelled(fixture_loader):
    exceptions = analyze_inventory(fixture_loader("inventory_snapshot_exceptions.csv"), inventory_options())
    subtotal = exceptions["inventory.selected_quantity_subtotal"]
    assert subtotal.value == "6"
    assert subtotal.status == "partial"
    assert exceptions["inventory.negative_quantity_row_count"].value == 1
    assert exceptions["inventory.missing_quantity_row_count"].value == 1
    assert exceptions["inventory.invalid_quantity_row_count"].value == 0
    assert exceptions["inventory.supplied_cost_estimate"].status == "unavailable"

    invalid = analyze_inventory(fixture_loader("inventory_invalid_quantity.csv"), inventory_options())
    assert invalid["inventory.invalid_quantity_row_count"].value == 1
    assert invalid["inventory.missing_quantity_row_count"].value == 0
    assert invalid["inventory.selected_quantity_subtotal"].status == "unavailable"


def test_supplied_cost_is_distinct_and_partial_requires_opt_in(fixture_loader):
    complete = analyze_inventory(fixture_loader("inventory_cost_complete.csv"), inventory_options())
    assert complete["inventory.supplied_cost_estimate"].value == "120.00"
    assert complete["inventory.supplied_cost_estimate"].caveats[0].startswith("Supplied-cost estimate")

    partial_table = fixture_loader("inventory_partial_cost_requested.csv")
    withheld = analyze_inventory(partial_table, inventory_options(partial_cost_estimate_requested=False))
    assert withheld["inventory.supplied_cost_estimate"].status == "unavailable"

    requested = analyze_inventory(partial_table, inventory_options(partial_cost_estimate_requested=True))
    partial = requested["inventory.supplied_cost_estimate"]
    assert partial.value == "100.00"
    assert partial.status == "partial"
    assert partial.exceptions["missing_unit_cost"] == 1


def test_duplicate_inventory_keys_block_without_explicit_sum_rule(fixture_loader):
    table = fixture_loader("inventory_duplicate_keys.csv")
    blocked = analyze_inventory(table, inventory_options())
    assert blocked["inventory.selected_quantity_subtotal"].status == "unavailable"
    assert blocked["inventory.quantity_by_masked_item"].status == "unavailable"

    resolved = analyze_inventory(
        table,
        inventory_options(duplicate_aggregation_confirmed=True, duplicate_aggregation_rule="sum"),
    )
    assert resolved["inventory.selected_quantity_subtotal"].value == "5"
    assert resolved["inventory.selected_quantity_subtotal"].exceptions["duplicate_inventory_keys"] == 1


def test_inventory_items_are_masked_and_account_scoped(fixture_loader, pseudonymizer):
    table = fixture_loader("inventory_cost_complete.csv")
    result = analyze_inventory(table, inventory_options(), pseudonymizer=pseudonymizer)
    serialized = str(result["inventory.quantity_by_masked_item"].to_dict())
    assert "SKU-C1" not in serialized
    assert "LOC-1" not in serialized
    assert "Product " in serialized
