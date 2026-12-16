from __future__ import annotations

from http.client import HTTPException, HTTPSConnection
import json
from typing import Any


def _safe_metric_context(metrics: dict[str, dict[str, Any]]) -> str:
    safe = []
    for metric_id, item in sorted(metrics.items()):
        safe.append({
            "metric_id": metric_id,
            "definition_version": item.get("definition_version", "1.0.0"),
            "status": item.get("status"),
            "value": item.get("value"),
            "unit": item.get("unit"),
            "display_value": item.get("display_value"),
            "caveats": item.get("caveats", []),
            "exceptions": item.get("exceptions", {}),
        })
    return json.dumps(safe, ensure_ascii=False, separators=(",", ":"))


def ask_openai(api_key: str, question: str, metrics: dict[str, dict[str, Any]], model: str = "gpt-4.1-mini") -> str:
    """Send only aggregate metric values; never source rows, names, IDs, or filenames."""
    if not api_key.startswith("sk-") or len(api_key) < 30:
        raise ValueError("Enter a valid customer-managed OpenAI API key.")
    if not question.strip() or len(question) > 1_000:
        raise ValueError("Ask a question between 1 and 1,000 characters.")
    context = _safe_metric_context(metrics)
    instructions = (
        "You are an optional assistant for EKBI Standalone BI. The deterministic v1.0.0 metrics are authoritative. "
        "Use only the aggregate metric context provided; do not invent missing values, formulas, causes, forecasts, or recommendations. "
        "Respect complete, partial, and unavailable statuses and include caveats. Do not claim net income, EBITDA, audited profit, or a complete P&L. "
        "The context contains no uploaded rows, source IDs, filenames, or row-level values. If a metric is unavailable, say so."
    )
    payload = {
        "model": model,
        "store": False,
        "input": [
            {"role": "system", "content": [{"type": "input_text", "text": instructions}]},
            {"role": "user", "content": [{"type": "input_text", "text": f"Aggregate metrics (JSON): {context}\n\nQuestion: {question.strip()}"}]},
        ],
    }
    body_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    connection = HTTPSConnection("api.openai.com", timeout=20)
    try:
        connection.request(
            "POST",
            "/v1/responses",
            body=body_bytes,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        )
        response = connection.getresponse()
        response_body = response.read(1_000_001)
        if len(response_body) > 1_000_000:
            raise RuntimeError("The AI response exceeded the safe output limit.")
        if response.status in (401, 403):
            raise RuntimeError("OpenAI rejected the supplied API key or account permissions.")
        if response.status == 429:
            raise RuntimeError("OpenAI rate limit or account quota was reached. Check API billing and try again later.")
        if not 200 <= response.status < 300:
            raise RuntimeError("The optional OpenAI request failed. The deterministic report is unchanged.")
    except RuntimeError:
        raise
    except (OSError, TimeoutError, HTTPException):
        raise RuntimeError("OpenAI could not be reached before the request timed out. The deterministic report is unchanged.") from None
    finally:
        connection.close()
    try:
        response_json = json.loads(response_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RuntimeError("OpenAI returned an unreadable response. The deterministic report is unchanged.") from None
    parts: list[str] = []
    for output in response_json.get("output", []):
        for item in output.get("content", []):
            if item.get("type") == "output_text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
    text = "\n".join(part.strip() for part in parts if part.strip())
    if not text:
        raise RuntimeError("OpenAI returned no text. The deterministic report is unchanged.")
    return text[:8_000]
