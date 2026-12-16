# Approved v1.0.0 Synthetic Reconciliation — Expected Results

**Status:** reconciliation oracle for `METRIC-SPECIFICATION-v1.0.0.md`. All fixtures are synthetic. Expected values are manually calculated from the v1.0.0 fixture files with the approved formulas; they are not copied from the old external engine. The current engine tests in `tests/` assert the major reconciliation values, edge cases, and privacy boundaries; this document remains the review reference for the full fixture catalogue.

## Sales

### `sales_lines_positive.csv`

Assumptions: all rows eligible, confirmed one-row-per-sales-line grain, `line_sales` ex-VAT, line values already include discounts, no returns, one currency ZAR, and aligned COGS.

| Metric | Arithmetic | Expected |
|---|---|---:|
| `sales.source_basis_sales_total` | 180 + 100 + 50 | ZAR 330.00 (ex-VAT source basis) |
| `sales.net_sales_ex_vat` | Same; no second deduction of row L001's 20 discount | ZAR 330.00 |
| `sales.distinct_order_count` | distinct `{O-100, O-200}` | 2 orders (3 lines) |
| `sales.monthly_net_sales` | Oct: 180+100; Nov: 50 | Oct ZAR 280.00; Nov ZAR 50.00 |
| `sales.gross_profit` | 330−(120+70+30) | ZAR 110.00 |
| `sales.gross_margin_percent` | 110÷330×100 | 33.333…%; display 33.33% |
| `sales.possible_duplicate_line_count` | no repeated confirmed line ID/signature | 0 |

If row L001's already-included 20 discount were deducted again, the erroneous total would be ZAR 310.00; v1.0.0 must return ZAR 330.00.

### Sales edge/negative/duplicate cases

| Fixture | Expected result under v1.0.0 |
|---|---|
| `sales_return_adjustment.csv` | `200−25=175` ex-VAT if the positive-subtract convention and status population are confirmed. Gross profit unavailable because aligned return COGS is absent. |
| `sales_return_already_in_line_value.csv` | line value 75 already includes the 25 return; result ZAR 75, not ZAR 50. |
| `sales_status_only_return.csv` | unavailable; no monetary return adjustment, so do not treat 200 as net sales. |
| `sales_negative_total.csv` | `0−25=−25` ex-VAT when the return adjustment is confirmed. Negative net sales is retained, not clamped. |
| `sales_vat_explicit_tax.csv` | Source-basis total ZAR 115 VAT-inclusive. Explicit same-row VAT 15 is confirmed aligned after adjustments, so ex-VAT net sales is ZAR 100. |
| `sales_vat_unknown_tax.csv` | Source-basis total ZAR 115 VAT-inclusive remains available; ex-VAT net sales unavailable because no aligned VAT amount exists. No rate inference. |
| `sales_duplicate_lines.csv` | repeated confirmed `sales_line_id` count 1; affected complete sales totals blocked until explicit row-resolution decision is recorded. No automatic row removal. |
| `sales_duplicate_no_id.csv` | exact mapped-field signature count 1 **possible** duplicate; neither confirmed nor removed. Include both submitted rows, source-basis/net total ZAR 80 and distinct order count 1, with a possible-duplicate warning in lineage. |
| `sales_negative_gross_profit.csv` | net sales 100; COGS 120; gross profit −20; margin −20%. |
| `sales_zero_sales.csv` | net sales 0 and COGS 0; gross profit 0; margin unavailable because denominator is not positive. |
| `sales_invalid_amount.csv` | invalid amount count 1; complete source-basis/net total unavailable, not zero. |
| `sales_order_missing_id.csv` | order count unavailable for the complete population; do not substitute line count 1. |
| `sales_dimension_breakdowns.csv` | Category Parts: 100+50=150; Services: 80−100=−20. Customer CUST-1: 150; CUST-2: −20. Product groups: SKU-A 100, SKU-B 50, SKU-C −20. Output uses stable masked labels only. |

### Sales grouping and privacy

For an account-specific pseudonym function, expected numeric aggregates above are unchanged. The fixture's `SKU-*` and `CUST-*` source values must not appear in report/Q&A/export output. The pseudonym for a given account remains stable across its reports; a second account receives a different pseudonym namespace.

## Inventory

| Fixture | Expected result |
|---|---|
| `inventory_quantity_positive.csv` | selected quantity 4+3 = 7 each; masked item groups 4 and 3. |
| `inventory_quantity_negative.csv` | selected signed quantity −2 each; negative-row count 1. Do not clamp to zero. |
| `inventory_snapshot_exceptions.csv` | on-hand valid observed subtotal 5−2+3=6 each, but complete subtotal unavailable because one quantity is missing. Negative count 1; missing count 1; invalid count 0. Full supplied-cost estimate unavailable because a selected cost is missing and a quantity is missing. No partial estimate unless explicitly requested. |
| `inventory_invalid_quantity.csv` | invalid quantity count 1; not missing; complete quantity subtotal unavailable. |
| `inventory_duplicate_keys.csv` | duplicate selected `(snapshot_date, sku, location_id)` key blocks aggregate until user confirms the proper grain/roll-up. Do not silently sum 2+3. |
| `inventory_cost_complete.csv` | 5×20 + 2×10 = ZAR 120.00, labeled **supplied-cost estimate**. |
| `inventory_negative_cost.csv` | (−2)×10 = −ZAR 20.00 supplied-cost estimate, with negative-quantity count 1 and explicit disclosure. |
| `inventory_partial_cost_requested.csv`, `partial_cost_estimate_requested=true` | valid row estimate 5×20=ZAR 100.00, status `partial`, with one missing-cost row and coverage displayed. |
| Same fixture, `partial_cost_estimate_requested=false` | complete estimate unavailable; do not show 100 as a full estimate. |

No fixture yields reorder/stockout status; no threshold is present. The cross-period comparison below is only a side-by-side observation.

## Supplier / PO

### `purchase_orders_states.csv`

The P-01 denominator is fully received POs with valid promised and final receipt dates; because this fixture also supplies order dates, invalid chronology is checked.

| Metric | Arithmetic | Expected |
|---|---|---:|
| `supplier.po_state_counts` | P001/P002 full; P003 partial; P004 cancelled; P005 incomplete | 2 / 1 / 1 / 1 |
| `supplier.on_time_delivery_rate` | P001 final=promise (on time); P002 final 12-12 > promise 12-10 (late) | 1÷2×100 = 50% |
| `supplier.average_calendar_day_lead_time` | P001: Nov 1→Nov 30 = 29 days; P002: Dec 1→Dec 12 = 11 days; mean (29+11)/2 | 20 calendar days |
| Fully received original PO total | 1,000+2,000 | ZAR 3,000.00 |
| Fully received received-value total | 900+1,800 | ZAR 2,700.00 |
| Fully received invoice-value total | 950+1,850 | ZAR 2,800.00 |

P003 remains partial (values 500/200/200), P004 cancelled (300/0/0), and P005 incomplete (original 700; received/invoice missing). They are separately disclosed and not added to the selected fully received population. Masked supplier scorecard candidates: SUP-A 1/1=100%; SUP-B 0/1=0%; other PO states remain separate.

### Other PO cases

| Fixture | Expected result |
|---|---|
| `purchase_orders_all_late.csv` | 0/2 = 0% on-time; two valid POs are the denominator. |
| `purchase_orders_invalid_dates.csv` | receipt precedes order date by 2 calendar days; invalid-chronology exception, not an on-time result; no eligible P-01/P-02 record, so rate/lead time unavailable. |
| `purchase_orders_duplicate_ids.csv` | duplicate `po_id` blocks complete PO counts/rates/lead time/value totals until explicit canonical-row/roll-up resolution. |
| `purchase_orders_negative_amount.csv` | negative amount with no approved credit-note classification is unavailable and separately reported. |
| `purchase_orders_approved_credit_note.csv` | selected fully received invoice-value population includes the explicitly mapped/confirmed signed credit-note adjustment −ZAR 50.00 in the invoice-value metric and separately labels it as an adjustment. Original and received values remain unavailable because their fields are not supplied. |

## Finance / budget

### Positive case

For `expense_actuals_positive.csv` + `budget_lines_positive.csv`, exact confirmed keys match Office/Admin and Travel/Sales. Marketing/Sales budget has no actual; IT/Admin actual has no budget.

| Metric | Arithmetic | Expected |
|---|---|---:|
| All eligible expense actuals | 600+400+30 | ZAR 1,030.00 |
| Matched actuals | 600+400 | ZAR 1,000.00 |
| Matched budget | 500+350 | ZAR 850.00 |
| `finance.matched_budget_variance_amount` | 1,000−850 | +ZAR 150.00 (over budget) |
| `finance.matched_budget_variance_percent` | 150÷850×100 | 17.647058…%; display 17.65% |
| `finance.unmatched_actual_total` | IT/Admin | ZAR 30.00 |
| `finance.unmatched_budget_total` | Marketing/Sales | ZAR 70.00 |

### Negative and edge cases

| Fixture | Expected result |
|---|---|
| Negative actual/budget pair | Actual 450+300=750; budget 500+400=900; variance −ZAR 150, under budget; percentage −16.6666…% → −16.67%. |
| Zero-denominator pair | Actual 100; budget 0; variance amount +100; percentage unavailable. |
| Currency mismatch | Actual ZAR 100 vs budget USD 100 do not match. Report unmatched values separately; no variance/FX conversion. |
| Duplicate budget key | Duplicate 200/300 on same exact key blocks affected variance until resolved; do not sum to 500 automatically. |
| Missing budget key | Blank department is a missing-key exception; do not treat it as matched or include it in unmatched-budget total. |
| Invalid actual | `NaN` amount is invalid; complete expense total unavailable, not NaN or zero. |
| Unapproved negative budget | −100 without adjustment classification is excluded from matching/variance and separately reported. |
| Approved negative budget adjustment | Actual 50, approved budget adjustment −100: variance `50−(−100)=+150`; aggregate matched budget is −100, so percentage unavailable (denominator must be positive). |
| Approved expense credit note | −50 is included only if its credit-note status and sign are explicitly mapped/confirmed; otherwise unavailable/excluded. |

### Simplified operating result

`operating_result_inputs.csv` assumes component metrics already pass their own approved definitions:

| Case | Arithmetic | Expected |
|---|---|---:|
| Positive | 1,000 net sales − 600 aligned COGS − 250 confirmed operating expense | ZAR 150.00 |
| Negative | 1,000−700−400 | −ZAR 100.00 |
| Misaligned | `population_aligned=false` | Unavailable; do not subtract mismatched periods/populations. |

The exact output label is **Simplified operating result before non-operating items and tax.**

## Business comparison and executive summary

- `comparison_sales.csv` + `comparison_inventory.csv`: masked P-A shows November sales 3 each beside Nov-30 snapshot 1 each; masked P-B shows 2 beside 5. Do not infer a stockout during November, causality, stock cover, or reorder need.
- `executive_summary_fixture.json`: `overall_status=partial`; preserve lineage, statuses, missing/unmatched caveats, and masked labels. No score, forecast, causal claim, or source identifiers.

## Corrections from the v0.1.0 review fixture set

See `CORRECTIONS-AND-RECONCILIATION-CHANGES.md`. This v1.0.0 expected-results file is authoritative for the approved fixture copy. The older review draft remains preserved as the historical review artifact.
