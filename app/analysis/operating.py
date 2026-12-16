from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from .common import is_iso_period
from .precision import decimal_precision
from .types import MetricResult, decimal_metric, unavailable


@dataclass(frozen=True)
class AlignedComponent:
    metric_id: str
    value: Decimal | None
    status: Literal["complete", "partial", "unavailable"]
    period: str | None
    currency: str | None
    population_id: str | None
    component_type: Literal["net_sales_ex_vat", "aligned_cogs_ex_vat", "operating_expenses_ex_vat"]


@decimal_precision
def simplified_operating_result(
    net_sales: AlignedComponent,
    aligned_cogs: AlignedComponent,
    operating_expenses: AlignedComponent,
) -> MetricResult:
    components = (net_sales, aligned_cogs, operating_expenses)
    required_types = ("net_sales_ex_vat", "aligned_cogs_ex_vat", "operating_expenses_ex_vat")
    if tuple(component.component_type for component in components) != required_types:
        return unavailable(
            "finance.simplified_operating_result",
            "Supply approved net-sales, aligned COGS, and confirmed operating-expense components in the required order.",
            caveats=["Required label: Simplified operating result before non-operating items and tax."],
        )
    if any(component.status != "complete" or component.value is None for component in components):
        return unavailable(
            "finance.simplified_operating_result",
            "All three approved component metrics must be complete; partial or unavailable inputs cannot produce an operating result.",
            source_tables=[], source_fields=[],
            caveats=["Simplified operating result before non-operating items and tax."],
            details={"component_metric_ids": [component.metric_id for component in components], "component_statuses": [component.status for component in components]},
        )
    periods = {component.period for component in components}
    currencies = {component.currency for component in components}
    populations = {component.population_id for component in components}
    if len(periods) != 1 or None in periods or not all(is_iso_period(period) for period in periods if period is not None):
        return unavailable(
            "finance.simplified_operating_result",
            "Sales, COGS, and operating expenses must cover the same explicitly confirmed YYYY-MM period.",
            caveats=["Simplified operating result before non-operating items and tax."],
            details={"component_periods": [component.period for component in components]},
        )
    if len(currencies) != 1 or None in currencies:
        return unavailable(
            "finance.simplified_operating_result",
            "Sales, COGS, and operating expenses must use the same explicitly confirmed currency.",
            caveats=["Simplified operating result before non-operating items and tax."],
            details={"component_currencies": [component.currency for component in components]},
        )
    if len(populations) != 1 or None in populations:
        return unavailable(
            "finance.simplified_operating_result",
            "Sales, COGS, and operating expenses must cover the same confirmed population; alignment cannot be inferred.",
            caveats=["Simplified operating result before non-operating items and tax."],
            details={"population_alignment_confirmed": False},
        )
    value = net_sales.value - aligned_cogs.value - operating_expenses.value  # type: ignore[operator]
    period = next(iter(periods))
    currency = next(iter(currencies))
    population = next(iter(populations))
    return decimal_metric(
        "finance.simplified_operating_result", value, unit=currency or "", display_kind="money",
        formula="Approved net sales ex-VAT − aligned COGS − confirmed operating expenses over the same period, currency, and population.",
        source_tables=[], source_fields=[], grain="aligned aggregate components",
        filters=[f"period={period}", f"currency={currency}"],
        caveats=["Simplified operating result before non-operating items and tax.", "Not net income, EBITDA, audited profit, or a complete P&L."],
        details={"label": "Simplified operating result before non-operating items and tax.", "component_metric_ids": [component.metric_id for component in components], "population_alignment_confirmed": True},
    )
