"""Focused regressions for the standalone preview release audit.

The application uses the separately maintained EKBI analysis engine. Set
EKBI_ENGINE_ROOT if it is not available at the workspace's default sibling path.
"""
from __future__ import annotations

import copy
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ENGINE_ROOT = ROOT.parent / "ekbi-intelligence-agent"
os.environ.setdefault("EKBI_ENGINE_ROOT", str(DEFAULT_ENGINE_ROOT))
sys.path.insert(0, str(ROOT))

import server  # noqa: E402
from ekbi_core.question_answering import QuestionSession  # noqa: E402


@pytest.fixture(scope="module")
def demo_report() -> dict:
    """Use only the app's bundled synthetic business fixture."""
    return server.analyze_demo()


def _routed_answer(question: str, report: dict) -> dict:
    route_result = QuestionSession(report).ask(question)
    return server._apply_question_result(
        server._answer(question, report), route_result, question,
    )


def _set_metric(report: dict, module_key: str, metric_id: str, value: str) -> None:
    metrics = report["modules"][module_key]["metrics"]
    for metric in metrics:
        if metric.get("id") == metric_id:
            metric["value"] = value
            return
    raise AssertionError(f"Missing synthetic metric {module_key}.{metric_id}")


def test_monthly_sales_chart_does_not_add_unrequested_category_mix(demo_report: dict) -> None:
    charts = server._sales_charts(
        demo_report["modules"], "Graph monthly net sales.", context_only=False,
    )
    assert [chart["title"] for chart in charts] == ["Monthly net sales"]
    assert charts[0]["unit"] == "ZAR"
    assert len(charts[0]["labels"]) == len(charts[0]["series"][0]["values"])


def test_direct_budget_variance_answer_explains_positive_direction(demo_report: dict) -> None:
    answer = _routed_answer("What was the budget variance?", demo_report)
    assert "R 30,00" in answer["response"]
    assert "over budget" in answer["response"].casefold()


def test_direct_budget_variance_answer_explains_negative_direction(demo_report: dict) -> None:
    report = copy.deepcopy(demo_report)
    _set_metric(report, "financial", "expense_budget_variance_amount", "-30.00")
    _set_metric(report, "financial", "mapped_expense_actuals_ex_vat", "1270.00")
    _set_metric(report, "financial", "budget_total", "1300.00")
    answer = _routed_answer("What was the budget variance?", report)
    assert "under budget" in answer["response"].casefold()
    assert "over budget" not in answer["response"].casefold()


def test_inventory_answer_discloses_masked_placeholder_scope(demo_report: dict) -> None:
    answer = server._answer(
        "Which stock items need a reorder check?", demo_report,
    )
    response = answer["response"]
    assert "masked record 1" in response.casefold()
    assert "not source sku or location identifiers" in response.casefold()
    assert "does not provide a lookup back to the source ids" in response.casefold()
    assert "SKU 2:" not in response
