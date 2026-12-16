from __future__ import annotations

from decimal import Decimal

from app.analysis import AlignedComponent, simplified_operating_result


def components(row):
    population = "population-1" if row["population_aligned"] == "true" else "sales-cogs-population"
    expense_population = population if row["population_aligned"] == "true" else "expense-population"
    return (
        AlignedComponent("sales.net_sales_ex_vat", Decimal(row["net_sales_ex_vat"]), "complete", row["period"], row["currency"], population, "net_sales_ex_vat"),
        AlignedComponent("sales.aligned_cogs", Decimal(row["aligned_cogs_ex_vat"]), "complete", row["period"], row["currency"], population, "aligned_cogs_ex_vat"),
        AlignedComponent("finance.expense_actual_total", Decimal(row["confirmed_operating_expenses_ex_vat"]), "complete", row["period"], row["currency"], expense_population, "operating_expenses_ex_vat"),
    )


def test_operating_result_uses_approved_wording_and_signed_value(fixture_loader):
    table = fixture_loader("operating_result_inputs.csv")
    positive = simplified_operating_result(*components(table.rows[0]))
    assert positive.value == "150.00"
    assert positive.details["label"] == "Simplified operating result before non-operating items and tax."
    assert "Not net income, EBITDA, audited profit, or a complete P&L." in positive.caveats

    negative = simplified_operating_result(*components(table.rows[1]))
    assert negative.value == "-100.00"


def test_operating_result_withholds_misaligned_population(fixture_loader):
    row = fixture_loader("operating_result_inputs.csv").rows[2]
    result = simplified_operating_result(*components(row))
    assert result.status == "unavailable"
