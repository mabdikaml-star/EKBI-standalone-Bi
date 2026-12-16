from __future__ import annotations

import pytest

from app.routes import _escape_spreadsheet, _export_rows


@pytest.mark.parametrize(
    "value",
    [
        "=1+1",
        "+1+1",
        "-1+1",
        "@SUM(1,1)",
        " =HYPERLINK(\"https://example.invalid\")",
        "\t=1+1",
        "\n=1+1",
        "\ufeff=1+1",
    ],
)
def test_spreadsheet_formula_leaders_are_neutralized(value):
    assert _escape_spreadsheet(value) == "'" + value


def test_every_exported_metric_and_group_cell_is_formula_safe():
    metrics = {
        "=metric-id": {
            "definition_version": "=version",
            "status": "=status",
            "value": "=value",
            "display_value": " =display",
            "unit": "=unit",
            "formula": "=formula",
            "source_tables": ["=table"],
            "source_fields": ["=field"],
            "grain": "=grain",
            "filters": ["=filter"],
            "assumptions": ["=assumption"],
            "caveats": ["=caveat"],
            "exceptions": {"=exception": 1},
            "details": {"groups": [{"label": "=group", "value": "=group-value"}]},
        }
    }

    rows = _export_rows(metrics)

    assert len(rows) == 2
    formula_fields = ("metric_id", "definition_version", "status", "unit", "formula", "grain")
    for field in formula_fields:
        assert rows[0][field].startswith("'")
        assert rows[1][field].startswith("'")
    assert rows[0]["value"] == "'=value"
    assert rows[0]["display_value"] == "' =display"
    assert rows[0]["assumptions"].startswith("[")
    assert rows[0]["source_tables"].startswith("[")
    assert rows[0]["exceptions"].startswith("{")
    assert rows[1]["group_or_breakdown"] == "'=group"
    assert rows[1]["group_value"] == "'=group-value"
