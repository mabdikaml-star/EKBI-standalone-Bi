from __future__ import annotations

from app.analysis import FinanceOptions, analyze_finance


def finance_options(**overrides):
    values = dict(
        expense_included_statuses=("posted",),
        budget_included_statuses=("approved",),
        expense_row_grain_confirmed=True,
        budget_row_grain_confirmed=True,
        all_periods_confirmed=True,
        confirmed_currencies=("ZAR",),
        confirmed_tax_bases=("ex_vat",),
    )
    values.update(overrides)
    return FinanceOptions(**values)


def test_positive_exact_budget_matching_and_unmatched_totals(fixture_loader):
    results = analyze_finance(
        fixture_loader("expense_actuals_positive.csv", role="expense_actuals"),
        fixture_loader("budget_lines_positive.csv", role="budget"),
        finance_options(),
    )
    assert results["finance.expense_actual_total"].value == "1030.00"
    assert results["finance.matched_budget_variance_amount"].value == "150.00"
    assert results["finance.matched_budget_variance_percent"].value.startswith("17.647058")
    assert results["finance.matched_budget_variance_percent"].display_value == "17.65%"
    assert results["finance.unmatched_actual_total"].value == "30.00"
    assert results["finance.unmatched_budget_total"].value == "70.00"


def test_negative_variance_and_denominator_are_computed_from_totals(fixture_loader):
    negative = analyze_finance(
        fixture_loader("expense_actuals_negative_case.csv"),
        fixture_loader("budget_lines_negative_case.csv"),
        finance_options(),
    )
    assert negative["finance.matched_budget_variance_amount"].value == "-150.00"
    assert negative["finance.matched_budget_variance_percent"].display_value == "-16.67%"

    zero = analyze_finance(
        fixture_loader("budget_zero_denominator_actuals.csv"),
        fixture_loader("budget_zero_denominator.csv"),
        finance_options(),
    )
    assert zero["finance.matched_budget_variance_amount"].value == "100.00"
    assert zero["finance.matched_budget_variance_percent"].status == "unavailable"


def test_currency_mismatch_is_unmatched_not_fx_converted(fixture_loader):
    results = analyze_finance(
        fixture_loader("expense_actuals_currency_mismatch.csv"),
        fixture_loader("budget_currency_mismatch.csv"),
        finance_options(confirmed_currencies=("ZAR", "USD")),
    )
    assert results["finance.matched_budget_variance_amount"].status == "unavailable"
    assert results["finance.unmatched_actual_total"].value == "100.00"
    assert results["finance.unmatched_actual_total"].unit == "ZAR"
    assert results["finance.unmatched_budget_total"].value == "100.00"
    assert results["finance.unmatched_budget_total"].unit == "USD"


def test_duplicate_budget_key_blocks_variance_until_user_resolution(fixture_loader):
    actual = fixture_loader("expense_actuals_for_approved_adjustment.csv")
    actual.rows[0]["period"] = "2027-03"
    actual.rows[0]["amount"] = "500.00"
    budget = fixture_loader("budget_duplicate_key.csv")
    blocked = analyze_finance(actual, budget, finance_options())
    assert blocked["finance.matched_budget_variance_amount"].status == "unavailable"
    assert blocked["finance.matched_budget_variance_amount"].exceptions["budget_duplicate_budget_keys"] == 1

    resolved = analyze_finance(actual, budget, finance_options(budget_row_resolutions={2: True, 3: False}))
    assert resolved["finance.matched_budget_variance_amount"].value == "300.00"
    from decimal import Decimal
    assert Decimal(resolved["finance.matched_budget_variance_percent"].value) == Decimal("150")


def test_approved_budget_adjustment_is_signed_and_negative_denominator_withholds_percent(fixture_loader):
    results = analyze_finance(
        fixture_loader("expense_actuals_for_approved_adjustment.csv"),
        fixture_loader("budget_approved_adjustment.csv"),
        finance_options(
            approved_budget_adjustment_classes=("credit_adjustment",),
        ),
    )
    assert results["finance.matched_budget_variance_amount"].value == "150.00"
    assert results["finance.matched_budget_variance_percent"].status == "unavailable"


def test_unapproved_negative_budget_is_excluded_and_disclosed(fixture_loader):
    results = analyze_finance(
        fixture_loader("expense_actuals_for_approved_adjustment.csv"),
        fixture_loader("budget_negative_amount.csv"),
        finance_options(),
    )
    assert results["finance.matched_budget_variance_amount"].status == "unavailable"
    assert results["finance.unmatched_actual_total"].value == "50.00"
    assert results["finance.matched_budget_variance_amount"].exceptions["budget_unapproved_negative_budget_excluded"] == 1


def test_missing_budget_key_is_not_a_match_or_unmatched_budget(fixture_loader):
    results = analyze_finance(
        fixture_loader("expense_actuals_for_approved_adjustment.csv"),
        fixture_loader("budget_missing_key.csv"),
        finance_options(),
    )
    assert results["finance.matched_budget_variance_amount"].status == "unavailable"
    assert results["finance.unmatched_budget_total"].status == "unavailable"
    assert results["finance.unmatched_budget_total"].exceptions["budget_missing_category_or_department"] == 1


def test_invalid_actual_decimal_is_not_zero(fixture_loader):
    results = analyze_finance(
        fixture_loader("expense_actuals_invalid.csv"),
        fixture_loader("budget_lines_positive.csv"),
        finance_options(),
    )
    assert results["finance.expense_actual_total"].status == "unavailable"
    assert results["finance.expense_actual_total"].exceptions["invalid_actual_amount"] == 1
    assert results["finance.matched_budget_variance_amount"].status == "unavailable"


def test_approved_expense_credit_note_requires_explicit_selection_and_confirmation(fixture_loader):
    actual = fixture_loader("expense_credit_note.csv")
    budget = fixture_loader("budget_lines_positive.csv")
    not_selected = analyze_finance(actual, budget, finance_options())
    assert not_selected["finance.expense_actual_total"].status == "unavailable"

    approved = analyze_finance(
        actual,
        budget,
        finance_options(
            expense_included_statuses=("credit_note",),
            approved_negative_expense_statuses=("credit_note",),
        ),
    )
    assert approved["finance.expense_actual_total"].value == "-50.00"
