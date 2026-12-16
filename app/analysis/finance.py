from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .common import RowRef, is_iso_period, raw_text, selected_rows, sum_decimal
from .parsing import parse_bool, parse_decimal
from .precision import decimal_precision
from .types import MetricResult, TableInput, decimal_metric, unavailable


FinanceKey = tuple[str, str, str, str, str]  # period, category, department, currency, tax_basis
BaseBudgetKey = tuple[str, str, str, str]  # budget uniqueness key; tax basis is a comparability check


@dataclass(frozen=True)
class FinanceOptions:
    expense_included_statuses: tuple[str, ...] = ()
    budget_included_statuses: tuple[str, ...] = ()
    expense_all_rows_eligible_confirmed: bool = False
    budget_all_rows_eligible_confirmed: bool = False
    expense_row_grain_confirmed: bool = False
    budget_row_grain_confirmed: bool = False
    selected_periods: tuple[str, ...] = ()
    all_periods_confirmed: bool = False
    confirmed_currencies: tuple[str, ...] = ()
    confirmed_tax_bases: tuple[str, ...] = ()
    expense_adjustment_class_field: str = "adjustment_class"
    expense_adjustment_approval_field: str = "adjustment_approval_confirmed"
    approved_expense_adjustment_classes: tuple[str, ...] = ()
    approved_negative_expense_statuses: tuple[str, ...] = ()
    budget_adjustment_class_field: str = "adjustment_class"
    budget_adjustment_approval_field: str = "adjustment_approval_confirmed"
    approved_budget_adjustment_classes: tuple[str, ...] = ()
    budget_row_resolutions: dict[int, bool] = field(default_factory=dict)  # physical row number -> include/exclude
    budget_duplicate_aggregation_confirmed: bool = False
    budget_duplicate_aggregation_rule: str | None = None


@dataclass
class _Record:
    ref: RowRef
    key: FinanceKey | None
    base_key: BaseBudgetKey | None
    amount: Decimal | None
    error: str | None = None
    approved_adjustment: bool = False


def _unavailable(metric_id: str, reason: str, *, table: TableInput | None = None, fields: list[str] | None = None, **kwargs: Any) -> MetricResult:
    source_tables = kwargs.pop("source_tables", [table.table_id] if table else [])
    source_fields = kwargs.pop("source_fields", sorted({table.mapping.get(f, f) for f in fields or [] if table and table.has(f)}))
    return MetricResult(
        metric_id=metric_id,
        status="unavailable",
        caveats=[reason] + kwargs.pop("caveats", []),
        source_tables=source_tables,
        source_fields=source_fields,
        **kwargs,
    )


def _period_scope_ok(options: FinanceOptions) -> bool:
    if options.selected_periods:
        return all(is_iso_period(period) for period in options.selected_periods)
    return options.all_periods_confirmed


def _text_amount(row: dict[str, Any], table: TableInput, field: str) -> tuple[Decimal | None, str]:
    if not table.has(field):
        return None, "missing"
    raw = table.source_value(row, field)
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        return None, "missing"
    value = parse_decimal(raw)
    return (value, "valid") if value is not None else (None, "invalid")


def _class_approved(table: TableInput, row: dict[str, Any], class_field: str, approval_field: str, allowed: tuple[str, ...]) -> tuple[bool, str | None]:
    if not allowed or not table.has(class_field) or not table.has(approval_field):
        return False, None
    value = raw_text(table.source_value(row, class_field))
    approval = parse_bool(table.source_value(row, approval_field))
    return bool(value in set(allowed) and approval is True), value


def _currency_basis(table: TableInput, row: dict[str, Any], options: FinanceOptions) -> tuple[str | None, str | None, str | None]:
    if table.has("currency"):
        currency = raw_text(table.source_value(row, "currency"))
    else:
        currency = options.confirmed_currencies[0] if len(options.confirmed_currencies) == 1 else None
    if table.has("tax_basis"):
        tax_basis = raw_text(table.source_value(row, "tax_basis"))
    else:
        tax_basis = options.confirmed_tax_bases[0] if len(options.confirmed_tax_bases) == 1 else None
    if currency is None:
        return None, tax_basis, "missing_currency"
    if tax_basis is None:
        return currency, None, "missing_tax_basis"
    if currency not in set(options.confirmed_currencies):
        return currency, tax_basis, "unconfirmed_currency"
    if tax_basis not in set(options.confirmed_tax_bases):
        return currency, tax_basis, "unconfirmed_tax_basis"
    return currency, tax_basis, None


def _make_key(table: TableInput, row: dict[str, Any], options: FinanceOptions) -> tuple[FinanceKey | None, BaseBudgetKey | None, str | None]:
    period = raw_text(table.source_value(row, "period")) if table.has("period") else None
    category = raw_text(table.source_value(row, "category")) if table.has("category") else None
    department = raw_text(table.source_value(row, "department")) if table.has("department") else None
    if not is_iso_period(period):
        return None, None, "missing_or_invalid_period"
    if category is None or department is None:
        return None, None, "missing_category_or_department"
    currency, tax_basis, basis_error = _currency_basis(table, row, options)
    if basis_error:
        return None, None, basis_error
    assert currency is not None and tax_basis is not None and period is not None
    return (period, category, department, currency, tax_basis), (period, category, department, currency), None


def _apply_period_selection(refs: list[RowRef], table: TableInput, periods: tuple[str, ...]) -> tuple[list[RowRef], int, int]:
    if not periods:
        return list(refs), 0, 0
    selected: list[RowRef] = []
    invalid = excluded = 0
    for ref in refs:
        period = raw_text(table.source_value(ref.row, "period")) if table.has("period") else None
        if not is_iso_period(period):
            invalid += 1
        elif period in set(periods):
            selected.append(ref)
        else:
            excluded += 1
    return selected, invalid, excluded


def _make_actual_records(table: TableInput, refs: list[RowRef], options: FinanceOptions) -> tuple[list[_Record], Counter[str], int]:
    records: list[_Record] = []
    exceptions: Counter[str] = Counter()
    excluded_period = 0
    scoped_refs, period_invalid, excluded_period = _apply_period_selection(refs, table, options.selected_periods)
    if period_invalid:
        exceptions["invalid_period"] += period_invalid
    for ref in scoped_refs:
        expense_id = raw_text(table.source_value(ref.row, "expense_id")) if table.has("expense_id") else None
        if expense_id is None:
            exceptions["missing_expense_id"] += 1
        key, base, key_error = _make_key(table, ref.row, options)
        amount, amount_state = _text_amount(ref.row, table, "amount")
        if key_error:
            exceptions[key_error] += 1
        if amount_state == "missing":
            exceptions["missing_actual_amount"] += 1
        elif amount_state == "invalid":
            exceptions["invalid_actual_amount"] += 1
        approved, _class_value = _class_approved(
            table, ref.row, options.expense_adjustment_class_field,
            options.expense_adjustment_approval_field, options.approved_expense_adjustment_classes,
        )
        status = raw_text(table.source_value(ref.row, "status")) if table.has("status") else None
        negative_ok = approved or (status is not None and status in set(options.approved_negative_expense_statuses))
        error = key_error
        if amount_state != "valid":
            error = f"{amount_state}_amount"
        if expense_id is None:
            error = "missing_expense_id"
        if amount is not None and amount < 0 and not negative_ok:
            exceptions["unapproved_negative_actual"] += 1
            error = "unapproved_negative_actual"
        records.append(_Record(ref, key, base, amount, error, approved or (status is not None and status in set(options.approved_negative_expense_statuses))))
    if excluded_period:
        exceptions["period_rows_excluded"] = excluded_period
    return records, exceptions, excluded_period


def _prepare_budget_records(table: TableInput, refs: list[RowRef], options: FinanceOptions) -> tuple[list[_Record], Counter[str], set[int], set[BaseBudgetKey], int]:
    exceptions: Counter[str] = Counter()
    scoped_refs, period_invalid, excluded_period = _apply_period_selection(refs, table, options.selected_periods)
    if period_invalid:
        exceptions["invalid_period"] += period_invalid
    records: list[_Record] = []
    excluded_unapproved_negative_indices: set[int] = set()
    for ref in scoped_refs:
        budget_id = raw_text(table.source_value(ref.row, "budget_id")) if table.has("budget_id") else None
        if budget_id is None:
            exceptions["missing_budget_id"] += 1
        key, base, key_error = _make_key(table, ref.row, options)
        if key_error:
            exceptions[key_error] += 1
        amount, state = _text_amount(ref.row, table, "amount")
        if state == "missing":
            exceptions["missing_budget_amount"] += 1
        elif state == "invalid":
            exceptions["invalid_budget_amount"] += 1
        approved, _class_value = _class_approved(
            table, ref.row, options.budget_adjustment_class_field,
            options.budget_adjustment_approval_field, options.approved_budget_adjustment_classes,
        )
        if amount is not None and amount < 0 and not approved:
            exceptions["unapproved_negative_budget_excluded"] += 1
            excluded_unapproved_negative_indices.add(ref.index)
            continue
        error = key_error
        if state != "valid":
            error = f"{state}_amount"
        if budget_id is None:
            error = "missing_budget_id"
        records.append(_Record(ref, key, base, amount, error, approved))
    if excluded_period:
        exceptions["period_rows_excluded"] = excluded_period
    # Identify duplicate budget keys by the approved four-key uniqueness rule.
    grouped: dict[BaseBudgetKey, list[_Record]] = defaultdict(list)
    for record in records:
        if record.base_key is not None:
            grouped[record.base_key].append(record)
    duplicate_keys = {key for key, group in grouped.items() if len(group) > 1}
    duplicate_count = sum(len(group) - 1 for group in grouped.values() if len(group) > 1)
    if duplicate_count:
        exceptions["duplicate_budget_keys"] = duplicate_count
    return records, exceptions, excluded_unapproved_negative_indices, duplicate_keys, excluded_period


def _resolve_budget_records(
    table: TableInput,
    records: list[_Record],
    duplicate_keys: set[BaseBudgetKey],
    options: FinanceOptions,
) -> tuple[list[_Record], set[BaseBudgetKey], int, bool]:
    grouped: dict[BaseBudgetKey, list[_Record]] = defaultdict(list)
    for record in records:
        if record.base_key is not None and record.base_key in duplicate_keys:
            grouped[record.base_key].append(record)
    resolved: list[_Record] = [r for r in records if r.base_key not in duplicate_keys]
    unresolved: set[BaseBudgetKey] = set()
    resolution_count = 0
    any_resolved = False
    for key, group in grouped.items():
        row_numbers = [r.ref.number for r in group]
        if any(number not in options.budget_row_resolutions for number in row_numbers):
            unresolved.add(key)
            continue
        any_resolved = True
        resolution_count += len(group)
        kept = [r for r in group if options.budget_row_resolutions[r.ref.number]]
        if len(kept) <= 1:
            resolved.extend(kept)
        elif options.budget_duplicate_aggregation_confirmed and options.budget_duplicate_aggregation_rule == "sum":
            resolved.extend(kept)
        else:
            unresolved.add(key)
    resolved.sort(key=lambda record: record.ref.index)
    return resolved, unresolved, resolution_count, any_resolved


def _breakdown_result(
    metric_id: str,
    groups: dict[tuple[str, str], Decimal],
    *,
    source_tables: list[str],
    source_fields: list[str],
    formula: str,
    exceptions: dict[str, int],
    details: dict[str, Any],
    status: str = "complete",
    caveats: list[str] | None = None,
) -> MetricResult:
    ordered = {f"{currency}|{basis}": format(value, "f") for (currency, basis), value in sorted(groups.items())}
    if not groups:
        return unavailable(metric_id, "No valid values are available in the explicitly selected population.", unit="currency/tax-basis breakdown", source_tables=source_tables, source_fields=source_fields, exceptions=exceptions, details={**details, "by_currency_tax_basis": {}})
    if len(groups) == 1:
        (currency, basis), value = next(iter(groups.items()))
        return decimal_metric(
            metric_id, value, status=status, unit=currency, display_kind="money", formula=formula,
            source_tables=source_tables, source_fields=source_fields, exceptions=exceptions,
            caveats=caveats or [], details={**details, "tax_basis": basis, "by_currency_tax_basis": ordered},
        )
    return MetricResult(
        metric_id=metric_id, status=status, value=ordered, unit="currency/tax-basis breakdown", display_value=None,
        formula=formula, source_tables=source_tables, source_fields=source_fields, exceptions=exceptions,
        caveats=caveats or ["Separate currency/tax-basis totals are shown; currencies and tax bases are never combined."],
        details={**details, "by_currency_tax_basis": ordered},
    )


def _total_variance_metric(
    metric_id: str,
    groups: dict[tuple[str, str], Decimal],
    *,
    source_tables: list[str],
    source_fields: list[str],
    exceptions: dict[str, int],
    details: dict[str, Any],
) -> MetricResult:
    return _breakdown_result(
        metric_id, groups, source_tables=source_tables, source_fields=source_fields,
        formula="Sum actual minus source-supplied budget over exact matched period/category/department/currency/tax-basis keys; positive is over budget.",
        exceptions=exceptions, details=details,
    )


@decimal_precision
def analyze_finance(expense_table: TableInput, budget_table: TableInput, options: FinanceOptions) -> dict[str, MetricResult]:
    metric_ids = [
        "finance.expense_actual_total", "finance.matched_budget_variance_amount",
        "finance.matched_budget_variance_percent", "finance.unmatched_actual_total", "finance.unmatched_budget_total",
    ]
    expense_fields = ["expense_id", "amount", "period", "category", "department", "currency", "tax_basis", "status"]
    budget_fields = ["budget_id", "amount", "period", "category", "department", "currency", "tax_basis", "status"]
    if not options.expense_row_grain_confirmed or not options.budget_row_grain_confirmed:
        reason = "Confirm expense row grain and budget row grain before calculation."
        return {metric_id: _unavailable(metric_id, reason, table=expense_table if metric_id == "finance.expense_actual_total" else None, fields=expense_fields if metric_id == "finance.expense_actual_total" else None, source_tables=[expense_table.table_id, budget_table.table_id]) for metric_id in metric_ids}
    if not _period_scope_ok(options):
        reason = "Select exact YYYY-MM periods or explicitly confirm that all eligible periods are in scope."
        return {metric_id: _unavailable(metric_id, reason, source_tables=[expense_table.table_id, budget_table.table_id]) for metric_id in metric_ids}
    if not options.confirmed_currencies or not options.confirmed_tax_bases:
        reason = "Explicitly confirm the currency and tax-basis value(s) in scope."
        return {metric_id: _unavailable(metric_id, reason, source_tables=[expense_table.table_id, budget_table.table_id]) for metric_id in metric_ids}
    if not expense_table.has("expense_id") or not budget_table.has("budget_id"):
        reason = "Mapped expense_id and budget_id fields are required for source lineage."
        return {metric_id: _unavailable(metric_id, reason, source_tables=[expense_table.table_id, budget_table.table_id]) for metric_id in metric_ids}

    expense_selection = selected_rows(
        expense_table, statuses=options.expense_included_statuses,
        all_rows_eligible_confirmed=options.expense_all_rows_eligible_confirmed,
    )
    budget_selection = selected_rows(
        budget_table, statuses=options.budget_included_statuses,
        all_rows_eligible_confirmed=options.budget_all_rows_eligible_confirmed,
    )
    if expense_selection.error or budget_selection.error:
        reason = expense_selection.error or budget_selection.error or "Status selection is unavailable."
        return {metric_id: _unavailable(metric_id, reason, source_tables=[expense_table.table_id, budget_table.table_id]) for metric_id in metric_ids}

    actual_records, actual_exceptions, excluded_actual_periods = _make_actual_records(expense_table, expense_selection.rows, options)
    budget_records, budget_exceptions, excluded_budget_indices, duplicate_budget_keys, excluded_budget_periods = _prepare_budget_records(budget_table, budget_selection.rows, options)
    resolved_budgets, unresolved_budget_keys, budget_resolution_count, any_budget_resolved = _resolve_budget_records(budget_table, budget_records, duplicate_budget_keys, options)
    if any_budget_resolved:
        budget_exceptions["budget_duplicate_rows_resolved"] = budget_resolution_count
    actual_exceptions.update({f"status_{k}": v for k, v in expense_selection.exceptions.items()})
    budget_exceptions.update({f"status_{k}": v for k, v in budget_selection.exceptions.items()})
    if expense_selection.excluded_count:
        actual_exceptions["status_rows_excluded"] = expense_selection.excluded_count
    if budget_selection.excluded_count:
        budget_exceptions["status_rows_excluded"] = budget_selection.excluded_count

    # Actuals may aggregate within an exact key after row-grain and status confirmation.
    actual_by_key: dict[FinanceKey, Decimal] = defaultdict(lambda: Decimal(0))
    actual_scope_groups: dict[tuple[str, str], Decimal] = defaultdict(lambda: Decimal(0))
    actual_errors = Counter(actual_exceptions)
    actual_valid_records: list[_Record] = []
    for record in actual_records:
        if record.error or record.key is None or record.amount is None:
            continue
        actual_valid_records.append(record)
        actual_by_key[record.key] += record.amount
        actual_scope_groups[(record.key[3], record.key[4])] += record.amount
    if not actual_records:
        actual_errors["no_eligible_actual_rows"] += 1
    non_fatal_actual_exceptions = {"period_rows_excluded", "status_rows_excluded"}
    actual_total_error = any(count for key, count in actual_errors.items() if key not in non_fatal_actual_exceptions)
    actual_total_reason = ""
    if actual_total_error:
        actual_total_reason = "Missing/invalid actual keys or amounts, unapproved negative expense, or incomplete row lineage prevents a complete expense actual total."
    if actual_total_error:
        actual_total_metric = _unavailable(
            "finance.expense_actual_total", actual_total_reason, table=expense_table, fields=expense_fields,
            unit="currency/tax-basis breakdown", exceptions=dict(actual_errors),
            filters=[f"periods={','.join(options.selected_periods)}"] if options.selected_periods else ["all eligible periods explicitly confirmed"],
            details={"selected_rows": len(actual_records), "valid_rows": len(actual_valid_records)},
        )
    else:
        actual_total_metric = _breakdown_result(
            "finance.expense_actual_total", dict(actual_scope_groups), source_tables=[expense_table.table_id],
            source_fields=sorted({expense_table.mapping.get(f, f) for f in expense_fields if expense_table.has(f)}),
            formula="Sum valid source-supplied expense amounts for exact confirmed period/category/department/currency/tax-basis scope and selected statuses.",
            exceptions=dict(actual_exceptions), details={"selected_rows": len(actual_records), "valid_rows": len(actual_valid_records), "period_scope": list(options.selected_periods) or "all eligible periods"},
            caveats=["Negative expense adjustments are included only when explicitly classified and approved."] if actual_exceptions.get("unapproved_negative_actual", 0) == 0 else [],
        )
    metrics: dict[str, MetricResult] = {"finance.expense_actual_total": actual_total_metric}

    # Build a budget amount per exact four-key plus tax-basis tuple. A resolved
    # sum aggregation is only permitted after explicit user confirmation.
    budget_by_key: dict[FinanceKey, Decimal] = defaultdict(lambda: Decimal(0))
    budget_scope_groups: dict[tuple[str, str], Decimal] = defaultdict(lambda: Decimal(0))
    budget_errors = Counter(budget_exceptions)
    budget_valid_records: list[_Record] = []
    for record in resolved_budgets:
        if record.error or record.key is None or record.amount is None:
            continue
        budget_valid_records.append(record)
        budget_by_key[record.key] += record.amount
        budget_scope_groups[(record.key[3], record.key[4])] += record.amount
    if unresolved_budget_keys:
        budget_errors["unresolved_duplicate_budget_keys"] = len(unresolved_budget_keys)
    if any(record.error for record in budget_records):
        budget_errors["invalid_or_incomplete_budget_rows"] += sum(1 for record in budget_records if record.error)
    if not budget_records:
        budget_errors["no_eligible_budget_rows"] += 1

    base_tables = [expense_table.table_id, budget_table.table_id]
    variance_fields = sorted({
        expense_table.mapping.get(f, f) for f in expense_fields if expense_table.has(f)
    } | {
        budget_table.mapping.get(f, f) for f in budget_fields if budget_table.has(f)
    })
    common_exceptions: Counter[str] = Counter()
    for key, value in actual_exceptions.items():
        common_exceptions[f"actual_{key}"] += value
    for key, value in budget_exceptions.items():
        common_exceptions[f"budget_{key}"] += value

    # If a budget key is unresolved, it is not treated as unmatched. It blocks
    # the affected matched result only if an actual uses that same four-key.
    actual_base_keys = {key[:4] for key in actual_by_key}
    conflicting_matched_keys = unresolved_budget_keys & actual_base_keys
    # Any malformed actual row means the amount/coverage of matched and unmatched
    # actuals is incomplete. A malformed budget amount with a complete key also
    # prevents claiming a complete population total.
    bad_budget_values = any(record.error for record in budget_records)
    if actual_total_error:
        variance_reason = "The complete eligible actual population is unresolved; matched variance is withheld."
    elif conflicting_matched_keys:
        variance_reason = "Duplicate budget keys affect one or more matched actual keys; resolve them before calculating complete variance."
    elif bad_budget_values:
        variance_reason = "Missing/invalid budget values or budget IDs prevent complete comparable variance."
    elif not actual_by_key or not budget_by_key:
        variance_reason = "There are no valid matched actual/budget keys; variance is unavailable, not zero."
    else:
        variance_reason = ""

    matched_keys = set(actual_by_key) & set(budget_by_key)
    matched_variance_groups: dict[tuple[str, str], Decimal] = defaultdict(lambda: Decimal(0))
    matched_budget_groups: dict[tuple[str, str], Decimal] = defaultdict(lambda: Decimal(0))
    for key in matched_keys:
        group = (key[3], key[4])
        matched_variance_groups[group] += actual_by_key[key] - budget_by_key[key]
        matched_budget_groups[group] += budget_by_key[key]
    if not matched_keys and not variance_reason:
        variance_reason = "No exact comparable key matches; do not zero-fill or infer a match."

    if variance_reason:
        metrics["finance.matched_budget_variance_amount"] = _unavailable(
            "finance.matched_budget_variance_amount", variance_reason, source_tables=base_tables,
            source_fields=variance_fields, unit="currency/tax-basis breakdown", exceptions=dict(common_exceptions),
            details={"matched_key_count_observed": len(matched_keys), "unresolved_duplicate_budget_key_count": len(unresolved_budget_keys)},
        )
    else:
        metrics["finance.matched_budget_variance_amount"] = _total_variance_metric(
            "finance.matched_budget_variance_amount", dict(matched_variance_groups), source_tables=base_tables,
            source_fields=variance_fields, exceptions=dict(common_exceptions),
            details={"matched_key_count": len(matched_keys), "matched_budget_by_currency_tax_basis": {f"{c}|{b}": format(v, "f") for (c, b), v in sorted(matched_budget_groups.items())}, "duplicate_budget_key_count": sum(1 for key in duplicate_budget_keys)},
        )

    # Percentage is computed from total matched variance / total matched budget
    # for each comparable currency/tax-basis population. No averaging of ratios.
    percent_values: dict[tuple[str, str], Decimal] = {}
    percent_unavailable: dict[str, str] = {}
    for group, denominator in matched_budget_groups.items():
        if denominator <= 0:
            percent_unavailable[f"{group[0]}|{group[1]}"] = "aggregate matched budget must be positive"
        else:
            percent_values[group] = matched_variance_groups[group] / denominator * Decimal(100)
    if variance_reason or not matched_keys:
        metrics["finance.matched_budget_variance_percent"] = _unavailable(
            "finance.matched_budget_variance_percent", variance_reason or "No exact matched keys are available for a variance percentage.",
            source_tables=base_tables, source_fields=variance_fields, unit="percent", exceptions=dict(common_exceptions),
            details={"unavailable_currency_tax_basis_groups": percent_unavailable},
        )
    elif len(matched_budget_groups) == 1 and percent_unavailable:
        metrics["finance.matched_budget_variance_percent"] = _unavailable(
            "finance.matched_budget_variance_percent", "Aggregate matched-budget denominator must be positive; zero or negative denominator is unavailable.",
            source_tables=base_tables, source_fields=variance_fields, unit="percent", exceptions=dict(common_exceptions),
            details={"matched_budget_by_currency_tax_basis": {f"{c}|{b}": format(v, "f") for (c, b), v in matched_budget_groups.items()}},
        )
    elif not percent_values:
        metrics["finance.matched_budget_variance_percent"] = _unavailable(
            "finance.matched_budget_variance_percent", "No positive aggregate matched-budget denominator is available.",
            source_tables=base_tables, source_fields=variance_fields, unit="percent", exceptions=dict(common_exceptions),
            details={"unavailable_currency_tax_basis_groups": percent_unavailable},
        )
    elif len(percent_values) == 1 and not percent_unavailable:
        group, percent = next(iter(percent_values.items()))
        metrics["finance.matched_budget_variance_percent"] = decimal_metric(
            "finance.matched_budget_variance_percent", percent, unit="percent", display_kind="percent",
            formula="Σ matched variance ÷ Σ matched budget × 100 for the exact comparable population; never average category percentages.",
            source_tables=base_tables, source_fields=variance_fields, exceptions=dict(common_exceptions),
            details={"currency": group[0], "tax_basis": group[1], "matched_variance": format(matched_variance_groups[group], "f"), "matched_budget": format(matched_budget_groups[group], "f")},
        )
    else:
        percent_map = {f"{c}|{b}": format(v, "f") for (c, b), v in sorted(percent_values.items())}
        status = "partial" if percent_unavailable else "complete"
        metrics["finance.matched_budget_variance_percent"] = MetricResult(
            metric_id="finance.matched_budget_variance_percent", status=status, value=percent_map,
            unit="percent by currency/tax-basis", display_value=None,
            formula="Σ matched variance ÷ Σ matched budget × 100 separately within each exact comparable currency/tax-basis population.",
            source_tables=base_tables, source_fields=variance_fields, exceptions=dict(common_exceptions),
            caveats=["No ratios are averaged across categories."] + (["Some currency/tax-basis groups have non-positive denominators and are unavailable."] if percent_unavailable else []),
            details={"unavailable_currency_tax_basis_groups": percent_unavailable},
        )

    # Unmatched totals use only complete exact keys and remain grouped by currency
    # and tax basis. Missing keys are not classified as unmatched.
    if actual_total_error or unresolved_budget_keys:
        metrics["finance.unmatched_actual_total"] = _unavailable(
            "finance.unmatched_actual_total", "Incomplete actuals or unresolved budget-key duplicates prevent a complete unmatched-actual total.",
            source_tables=base_tables, source_fields=variance_fields, unit="currency/tax-basis breakdown", exceptions=dict(common_exceptions),
        )
    else:
        unmatched_actual_groups: dict[tuple[str, str], Decimal] = defaultdict(lambda: Decimal(0))
        for key, amount in actual_by_key.items():
            if key not in budget_by_key:
                if key[:4] not in unresolved_budget_keys:
                    unmatched_actual_groups[(key[3], key[4])] += amount
        metrics["finance.unmatched_actual_total"] = _breakdown_result(
            "finance.unmatched_actual_total", dict(unmatched_actual_groups), source_tables=base_tables,
            source_fields=variance_fields, formula="Sum actual amounts only for complete exact keys without a comparable budget; missing keys are separate.",
            exceptions=dict(common_exceptions), details={"unmatched_actual_key_count": sum(1 for key in actual_by_key if key not in budget_by_key)},
            status="partial" if actual_exceptions.get("missing_category_or_department", 0) or actual_exceptions.get("missing_or_invalid_period", 0) else "complete",
            caveats=["Missing-key actual rows are reported separately and are not classified as unmatched."],
        )

    budget_error_blocks_unmatched = bool(unresolved_budget_keys or budget_errors.get("invalid_or_incomplete_budget_rows", 0))
    if budget_error_blocks_unmatched:
        metrics["finance.unmatched_budget_total"] = _unavailable(
            "finance.unmatched_budget_total", "Unresolved duplicate keys or incomplete budget rows prevent a complete unmatched-budget total.",
            source_tables=base_tables, source_fields=variance_fields, unit="currency/tax-basis breakdown", exceptions=dict(common_exceptions),
        )
    else:
        unmatched_budget_groups: dict[tuple[str, str], Decimal] = defaultdict(lambda: Decimal(0))
        for key, amount in budget_by_key.items():
            if key not in actual_by_key:
                unmatched_budget_groups[(key[3], key[4])] += amount
        metrics["finance.unmatched_budget_total"] = _breakdown_result(
            "finance.unmatched_budget_total", dict(unmatched_budget_groups), source_tables=base_tables,
            source_fields=variance_fields, formula="Sum budget amounts only for complete exact keys without a comparable actual; missing keys are separate.",
            exceptions=dict(common_exceptions), details={"unmatched_budget_key_count": sum(1 for key in budget_by_key if key not in actual_by_key), "excluded_unapproved_negative_count": budget_exceptions.get("unapproved_negative_budget_excluded", 0)},
            status="partial" if budget_exceptions.get("missing_category_or_department", 0) or budget_exceptions.get("invalid_period", 0) else "complete",
            caveats=["Unapproved negative budgets are excluded and disclosed; missing-key budgets are not classified as unmatched."],
        )
    return metrics
