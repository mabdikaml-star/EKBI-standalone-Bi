# Approved v1.0.0 synthetic fixtures

These files are synthetic-only inputs for the approved metric specification. They contain no real customer, supplier, employee, or transaction data. They are data fixtures, not product calculation code. See `../RECONCILIATION-EXPECTED-RESULTS-v1.0.0.md` for the independent manual expected results.

- Blank CSV fields represent missing values.
- `not_a_number` and `NaN` intentionally represent invalid numeric fields.
- `sales_line_id` is a confirmed-unique field in the repeated-ID fixture; the no-ID duplicate fixture intentionally omits it.
- A partial-cost estimate fixture is only partial when the caller explicitly supplies `partial_cost_estimate_requested=true`.
- `adjustment_class` and `*_confirmed` fields are explicit fixture controls, not inferred product defaults.
- These fixtures have only been structurally checked for file existence, CSV field counts, and JSON syntax. They have not been run through the independent engine yet.
