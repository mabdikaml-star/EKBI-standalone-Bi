from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

from app.analysis import SalesOptions, analyze_sales
from app.analysis.parsing import parse_date, parse_decimal


def sales_options(**overrides):
    values = dict(
        included_statuses=("posted",),
        row_grain_confirmed="one_sales_line",
        amount_source="line_sales",
        confirmed_currency="ZAR",
        discount_mode="line",
        sales_line_id_unique_confirmed=True,
    )
    values.update(overrides)
    return SalesOptions(**values)


def test_positive_sales_reconciles_full_precision_and_source_lineage(fixture_loader, pseudonymizer):
    table = fixture_loader("sales_lines_positive.csv", role="sales")
    results = analyze_sales(
        table,
        sales_options(cogs_source="line_cogs", cogs_alignment_confirmed=True),
        pseudonymizer=pseudonymizer,
    )
    assert Decimal(results["sales.source_basis_sales_total"].value) == Decimal("330")
    assert results["sales.source_basis_sales_total"].details["source_basis_label"] == "ex-VAT source basis"
    assert Decimal(results["sales.net_sales_ex_vat"].value) == Decimal("330")
    assert results["sales.distinct_order_count"].value == 2
    assert {k: Decimal(v) for k, v in results["sales.monthly_net_sales"].details["monthly_values"].items()} == {"2026-10": Decimal("280"), "2026-11": Decimal("50")}
    assert Decimal(results["sales.gross_profit"].value) == Decimal("110")
    assert results["sales.gross_margin_percent"].value.startswith("33.333333")
    assert results["sales.gross_margin_percent"].display_value == "33.33%"
    assert results["sales.possible_duplicate_line_count"].value == 0
    assert results["sales.net_sales_ex_vat"].definition_version == "1.0.0"


def test_return_and_discount_adjustments_are_not_double_applied(fixture_loader):
    adjustment = analyze_sales(fixture_loader("sales_return_adjustment.csv"), sales_options())
    assert Decimal(adjustment["sales.net_sales_ex_vat"].value) == Decimal("175")
    assert adjustment["sales.gross_profit"].status == "unavailable"

    included = analyze_sales(fixture_loader("sales_return_already_in_line_value.csv"), sales_options())
    assert Decimal(included["sales.net_sales_ex_vat"].value) == Decimal("75")


def test_status_only_return_is_unavailable_not_a_zero_adjustment(fixture_loader):
    table = fixture_loader("sales_status_only_return.csv")
    result = analyze_sales(table, sales_options(included_statuses=("returned",)))
    assert result["sales.source_basis_sales_total"].status == "unavailable"
    assert result["sales.net_sales_ex_vat"].status == "unavailable"
    assert result["sales.net_sales_ex_vat"].exceptions["unresolved_status_only_return"] == 1


def test_vat_requires_same_row_amount_and_post_adjustment_confirmation(fixture_loader):
    explicit = analyze_sales(fixture_loader("sales_vat_explicit_tax.csv"), sales_options())
    assert Decimal(explicit["sales.source_basis_sales_total"].value) == Decimal("115")
    assert Decimal(explicit["sales.net_sales_ex_vat"].value) == Decimal("100")

    unknown = analyze_sales(fixture_loader("sales_vat_unknown_tax.csv"), sales_options())
    source = unknown["sales.source_basis_sales_total"]
    assert Decimal(source.value) == Decimal("115")
    assert source.details["source_basis_label"] == "VAT-inclusive source basis"
    assert unknown["sales.net_sales_ex_vat"].status == "unavailable"


def test_confirmed_duplicate_line_ids_block_until_explicit_resolution(fixture_loader, pseudonymizer):
    table = fixture_loader("sales_duplicate_lines.csv")
    unresolved = analyze_sales(table, sales_options(), pseudonymizer=pseudonymizer)
    assert unresolved["sales.possible_duplicate_line_count"].value == 1
    assert unresolved["sales.source_basis_sales_total"].status == "unavailable"
    assert unresolved["sales.distinct_order_count"].status == "unavailable"
    serialized = str(unresolved["sales.possible_duplicate_line_count"].to_dict())
    assert "DUP-001" not in serialized
    assert "SKU-D" not in serialized

    resolved = analyze_sales(
        table,
        sales_options(row_resolutions={2: True, 3: False}),
        pseudonymizer=pseudonymizer,
    )
    assert Decimal(resolved["sales.source_basis_sales_total"].value) == Decimal("100")
    assert resolved["sales.possible_duplicate_line_count"].value == 1
    decisions = resolved["sales.source_basis_sales_total"].details["duplicate_resolution_decisions"]
    assert len(decisions) == 2
    assert {item["included"] for item in decisions} == {True, False}
    assert all("DUP-001" not in item["masked_reference"] for item in decisions)


def test_exact_signature_without_unique_id_is_warning_only(fixture_loader, pseudonymizer):
    table = fixture_loader("sales_duplicate_no_id.csv")
    result = analyze_sales(
        table,
        sales_options(sales_line_id_unique_confirmed=False),
        pseudonymizer=pseudonymizer,
    )
    assert result["sales.possible_duplicate_line_count"].value == 1
    assert Decimal(result["sales.source_basis_sales_total"].value) == Decimal("80")
    assert result["sales.distinct_order_count"].value == 1
    assert result["sales.source_basis_sales_total"].status == "complete"
    assert "SKU-X" not in str(result["sales.net_sales_by_product"].to_dict())


def test_signed_negative_sales_and_negative_gross_profit_are_preserved(fixture_loader):
    negative_sales = analyze_sales(fixture_loader("sales_negative_total.csv"), sales_options())
    assert Decimal(negative_sales["sales.net_sales_ex_vat"].value) == Decimal("-25")

    negative_gp = analyze_sales(
        fixture_loader("sales_negative_gross_profit.csv"),
        sales_options(cogs_source="line_cogs", cogs_alignment_confirmed=True),
    )
    assert Decimal(negative_gp["sales.gross_profit"].value) == Decimal("-20")
    assert Decimal(negative_gp["sales.gross_margin_percent"].value) == Decimal("-20")
    assert negative_gp["sales.gross_margin_percent"].display_value == "-20.00%"


def test_zero_sales_margin_is_unavailable_not_zero(fixture_loader):
    results = analyze_sales(
        fixture_loader("sales_zero_sales.csv"),
        sales_options(cogs_source="line_cogs", cogs_alignment_confirmed=True),
    )
    assert Decimal(results["sales.net_sales_ex_vat"].value) == Decimal("0")
    assert Decimal(results["sales.gross_profit"].value) == Decimal("0")
    assert results["sales.gross_margin_percent"].status == "unavailable"


def test_invalid_amount_and_missing_order_key_are_distinct(fixture_loader):
    invalid = analyze_sales(fixture_loader("sales_invalid_amount.csv"), sales_options())
    assert invalid["sales.source_basis_sales_total"].status == "unavailable"
    assert invalid["sales.source_basis_sales_total"].exceptions["invalid_amount"] == 1

    missing_order = analyze_sales(fixture_loader("sales_order_missing_id.csv"), sales_options())
    assert Decimal(missing_order["sales.source_basis_sales_total"].value) == Decimal("100")
    assert missing_order["sales.distinct_order_count"].status == "unavailable"


def test_dimension_aggregates_mask_ids_per_account(fixture_loader, pseudonymizer):
    results = analyze_sales(
        fixture_loader("sales_dimension_breakdowns.csv"),
        sales_options(sales_line_id_unique_confirmed=True),
        pseudonymizer=pseudonymizer,
    )
    categories = results["sales.net_sales_by_category"].details["groups"]
    assert {item["label"]: Decimal(item["value"]) for item in categories} == {"Parts": Decimal("150"), "Services": Decimal("-20")}
    product_output = str(results["sales.net_sales_by_product"].to_dict())
    customer_output = str(results["sales.net_sales_by_customer"].to_dict())
    for source_id in ("SKU-A", "SKU-B", "SKU-C", "CUST-1", "CUST-2"):
        assert source_id not in product_output + customer_output
    second_account = analyze_sales(
        fixture_loader("sales_dimension_breakdowns.csv"),
        sales_options(),
        pseudonymizer=type(pseudonymizer)(b"\x72" * 32),
    )
    labels_one = {row["label"] for row in results["sales.net_sales_by_product"].details["groups"]}
    labels_two = {row["label"] for row in second_account["sales.net_sales_by_product"].details["groups"]}
    assert labels_one.isdisjoint(labels_two)


def test_discount_modes_and_source_arithmetic_are_explicit(fixture_loader):
    base = fixture_loader("sales_lines_positive.csv")
    row = dict(base.rows[0])
    row["line_sales_includes_discount"] = "false"
    row["discount_amount"] = "10"
    base = replace(base, rows=[row], row_numbers=[2])
    line = analyze_sales(base, sales_options(discount_mode="line"))
    assert Decimal(line["sales.source_basis_sales_total"].value) == Decimal("170")
    per_unit = analyze_sales(base, sales_options(discount_mode="per_unit"))
    assert Decimal(per_unit["sales.source_basis_sales_total"].value) == Decimal("160")
    percent = analyze_sales(base, sales_options(discount_mode="percent"))
    assert Decimal(percent["sales.source_basis_sales_total"].value) == Decimal("162")
    fraction_row = dict(row)
    fraction_row["discount_amount"] = "0.10"
    base = replace(base, rows=[fraction_row], row_numbers=[2])
    fraction = analyze_sales(base, sales_options(discount_mode="fraction"))
    assert Decimal(fraction["sales.source_basis_sales_total"].value) == Decimal("162")

    base = replace(base, rows=[row], row_numbers=[2])
    quantity_price = analyze_sales(
        base,
        sales_options(amount_source="quantity_x_unit_price", discount_mode="line"),
    )
    assert Decimal(quantity_price["sales.source_basis_sales_total"].value) == Decimal("190")


def test_sales_period_filter_uses_explicit_sales_date_and_exact_months(fixture_loader):
    table = fixture_loader("sales_lines_positive.csv", role="sales")
    result = analyze_sales(
        table,
        sales_options(selected_date_periods=("2026-11",), cogs_source="line_cogs", cogs_alignment_confirmed=True),
    )
    assert Decimal(result["sales.net_sales_ex_vat"].value) == Decimal("50")
    assert {key: Decimal(value) for key, value in result["sales.monthly_net_sales"].details["monthly_values"].items()} == {"2026-11": Decimal("50")}
    assert "sales_periods=2026-11" in result["sales.net_sales_ex_vat"].filters
    invalid = analyze_sales(table, sales_options(selected_date_periods=("2026-13",)))
    assert invalid["sales.net_sales_ex_vat"].status == "unavailable"


def test_decimal_and_date_parsers_do_not_guess_locale():
    assert parse_decimal("1.250") == Decimal("1.250")
    assert parse_decimal("NaN") is None
    assert parse_decimal("1,25") is None
    assert parse_decimal("R115.00") is None
    assert parse_date("2026-11-30").isoformat() == "2026-11-30"
    assert parse_date("11/30/2026") is None
    assert parse_date("2026-02-30") is None
