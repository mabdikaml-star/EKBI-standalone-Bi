from __future__ import annotations

from dataclasses import asdict, dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Literal

Status = Literal["complete", "partial", "unavailable"]
SPEC_VERSION = "1.0.0"


def decimal_text(value: Decimal) -> str:
    """Serialize an exact Decimal without using binary floats."""
    return format(value, "f")


def display_decimal(value: Decimal, kind: str) -> str:
    if kind in {"money", "percent"}:
        rounded = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        suffix = "%" if kind == "percent" else ""
        return f"{rounded:f}{suffix}"
    return decimal_text(value)


def json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return decimal_text(value)
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return value


@dataclass(frozen=True)
class TableInput:
    table_id: str
    role: str
    rows: list[dict[str, Any]]
    mapping: dict[str, str]
    display_name: str = "Uploaded table"
    row_numbers: list[int] = field(default_factory=list)
    columns: list[str] = field(default_factory=list)

    def source_value(self, row: dict[str, Any], field_name: str) -> Any:
        source_column = self.mapping.get(field_name)
        if not source_column:
            return None
        return row.get(source_column)

    def has(self, field_name: str) -> bool:
        return bool(self.mapping.get(field_name))


@dataclass
class MetricResult:
    metric_id: str
    status: Status
    value: Any = None
    unit: str = ""
    display_value: str | None = None
    formula: str = ""
    source_tables: list[str] = field(default_factory=list)
    source_fields: list[str] = field(default_factory=list)
    grain: str = ""
    filters: list[str] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    caveats: list[str] = field(default_factory=list)
    exceptions: dict[str, int] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)
    definition_version: str = SPEC_VERSION

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return json_safe(data)


def decimal_metric(
    metric_id: str,
    value: Decimal | None,
    *,
    status: Status = "complete",
    unit: str = "",
    display_kind: str = "plain",
    **kwargs: Any,
) -> MetricResult:
    return MetricResult(
        metric_id=metric_id,
        status=status,
        value=decimal_text(value) if value is not None else None,
        unit=unit,
        display_value=display_decimal(value, display_kind) if value is not None else None,
        **kwargs,
    )


def count_metric(metric_id: str, value: int | None, *, status: Status = "complete", **kwargs: Any) -> MetricResult:
    return MetricResult(metric_id=metric_id, status=status, value=value, unit="count", display_value=str(value) if value is not None else None, **kwargs)


def unavailable(metric_id: str, reason: str, *, unit: str = "", **kwargs: Any) -> MetricResult:
    caveats = kwargs.pop("caveats", [])
    return MetricResult(metric_id=metric_id, status="unavailable", value=None, unit=unit, caveats=[reason] + caveats, **kwargs)
