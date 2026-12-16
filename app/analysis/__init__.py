"""Independent deterministic analysis engine, governed by metric spec 1.0.0."""

from .business import ComparisonOptions, compare_sales_to_inventory, evidence_summary
from .finance import FinanceOptions, analyze_finance
from .inventory import InventoryOptions, analyze_inventory
from .operating import AlignedComponent, simplified_operating_result
from .privacy import Pseudonymizer
from .sales import SalesOptions, analyze_sales
from .supplier import SupplierOptions, analyze_supplier
from .types import MetricResult, TableInput

__all__ = [
    "AlignedComponent",
    "ComparisonOptions",
    "FinanceOptions",
    "InventoryOptions",
    "MetricResult",
    "Pseudonymizer",
    "SalesOptions",
    "SupplierOptions",
    "TableInput",
    "analyze_finance",
    "analyze_inventory",
    "analyze_sales",
    "analyze_supplier",
    "compare_sales_to_inventory",
    "evidence_summary",
    "simplified_operating_result",
]
