from __future__ import annotations

from app.analysis import ComparisonOptions, MetricResult, compare_sales_to_inventory, evidence_summary


def test_sales_inventory_comparison_is_masked_and_non_causal(fixture_loader, pseudonymizer):
    result = compare_sales_to_inventory(
        fixture_loader("comparison_sales.csv"),
        fixture_loader("comparison_inventory.csv"),
        ComparisonOptions(
            sales_period="2026-11",
            inventory_snapshot_date="2026-11-30",
            quantity_unit="each",
            key_correspondence_confirmed=True,
            sales_returns_unit_treatment_confirmed=True,
            sales_all_rows_eligible_confirmed=True,
            inventory_all_rows_eligible_confirmed=True,
            sales_row_grain_confirmed=True,
            inventory_row_grain="sku",
        ),
        pseudonymizer=pseudonymizer,
    )
    assert result.status == "complete"
    groups = result.details["groups"]
    assert len(groups) == 2
    assert {g["sales_quantity"]: g["inventory_snapshot_quantity"] for g in groups} == {"3": "1", "2": "5"}
    serialized = str(result.to_dict())
    assert "SKU-PA" not in serialized and "SKU-PB" not in serialized
    assert "stockout" in " ".join(result.caveats).lower()
    assert "ratio" not in result.details


def test_comparison_requires_confirmation_of_location_rollup(fixture_loader, pseudonymizer):
    result = compare_sales_to_inventory(
        fixture_loader("comparison_sales.csv"),
        fixture_loader("comparison_inventory.csv"),
        ComparisonOptions(
            sales_period="2026-11", inventory_snapshot_date="2026-11-30", quantity_unit="each",
            key_correspondence_confirmed=True, sales_returns_unit_treatment_confirmed=True,
            sales_all_rows_eligible_confirmed=True, inventory_all_rows_eligible_confirmed=True,
            sales_row_grain_confirmed=True, inventory_row_grain="sku_location",
        ),
        pseudonymizer=pseudonymizer,
    )
    assert result.status == "unavailable"


def test_evidence_summary_keeps_statuses_lineage_and_no_score():
    metrics = {
        "sales.net_sales_ex_vat": MetricResult(
            "sales.net_sales_ex_vat", "complete", value="330.00", unit="ZAR", source_tables=["table-opaque"],
            source_fields=["line_sales"], details={"groups": [{"label": "Product ABCDEF1234", "value": "330.00"}]},
        ),
        "finance.matched_budget_variance_amount": MetricResult(
            "finance.matched_budget_variance_amount", "unavailable", unit="ZAR", caveats=["Unmatched budget key."],
        ),
    }
    result = evidence_summary(metrics)
    assert result.status == "partial"
    assert result.details["overall_status"] == "partial"
    serialized = str(result.to_dict())
    assert "line_sales" in serialized
    assert "Unmatched budget key." in serialized
    assert "Product ABCDEF1234" in serialized
    assert "weighted health score" in serialized
