from __future__ import annotations

import json

import pytest

from app import openai_client


class _FakeResponse:
    def __init__(self, body: bytes, status: int = 200):
        self.body = body
        self.status = status

    def read(self, _limit):
        return self.body


class _FakeConnection:
    def __init__(self, host: str, timeout: int, response: _FakeResponse, captured: dict):
        self.response = response
        self.captured = captured
        captured["host"] = host
        captured["timeout"] = timeout

    def request(self, method: str, path: str, body: bytes, headers: dict[str, str]):
        self.captured.update(method=method, path=path, body=body, headers=headers)

    def getresponse(self):
        return self.response

    def close(self):
        self.captured["closed"] = True


def _patch_connection(monkeypatch, response: _FakeResponse, captured: dict) -> None:
    def make_connection(host: str, timeout: int):
        return _FakeConnection(host, timeout, response, captured)

    monkeypatch.setattr(openai_client, "HTTPSConnection", make_connection)


def test_openai_payload_is_aggregate_only_non_persistent_and_uses_customer_key(monkeypatch):
    captured = {}
    _patch_connection(
        monkeypatch,
        _FakeResponse(json.dumps({
            "output": [{"content": [{"type": "output_text", "text": "Use the complete metric with its caveat."}]}]
        }).encode()),
        captured,
    )
    metrics = {
        "sales.net_sales_ex_vat": {
            "definition_version": "1.0.0",
            "status": "complete",
            "value": "125.00",
            "unit": "ZAR",
            "display_value": "125.00",
            "caveats": ["Ex-VAT basis confirmed."],
            "exceptions": {"invalid_amount": 0},
            "details": {"groups": [{"label": "Customer RAW-CUSTOMER-99", "value": "125"}]},
            "source_tables": ["raw-filename-secret.csv"],
            "source_fields": ["customer_email", "order_id"],
            "row_data": [{"customer_email": "person@example.com", "order_id": "RAW-ORDER-42"}],
        }
    }
    answer = openai_client.ask_openai(
        "sk-proj-fake-customer-owned-key-0123456789",
        "Summarize the total without inferring a cause.",
        metrics,
    )
    payload = json.loads(captured["body"])
    body = captured["body"].decode("utf-8")
    assert answer == "Use the complete metric with its caveat."
    assert captured["timeout"] == 20
    assert captured["host"] == "api.openai.com"
    assert captured["method"] == "POST"
    assert captured["path"] == "/v1/responses"
    assert captured["headers"]["Authorization"] == "Bearer sk-proj-fake-customer-owned-key-0123456789"
    assert captured["headers"]["Content-Type"] == "application/json"
    assert captured["closed"] is True
    assert payload["store"] is False
    assert payload["model"] == "gpt-4.1-mini"
    for forbidden in ("RAW-CUSTOMER-99", "raw-filename-secret.csv", "customer_email", "person@example.com", "RAW-ORDER-42"):
        assert forbidden not in body
    assert "125.00" in body and "Ex-VAT basis confirmed." in body


def test_openai_key_and_question_validation_happens_before_network(monkeypatch):
    def should_not_call(*_args, **_kwargs):
        raise AssertionError("Network must not be called for invalid input")

    monkeypatch.setattr(openai_client, "HTTPSConnection", should_not_call)
    with pytest.raises(ValueError):
        openai_client.ask_openai("bad-key", "question", {})
    with pytest.raises(ValueError):
        openai_client.ask_openai("sk-" + "x" * 32, "   ", {})
    with pytest.raises(ValueError):
        openai_client.ask_openai("sk-" + "x" * 32, "q" * 1001, {})


def test_openai_http_error_message_does_not_echo_provider_body(monkeypatch):
    captured = {}
    _patch_connection(monkeypatch, _FakeResponse(b"token=private", status=401), captured)
    with pytest.raises(RuntimeError, match="rejected the supplied API key") as error:
        openai_client.ask_openai("sk-" + "x" * 32, "question", {})
    assert "token=private" not in str(error.value)
    assert captured["closed"] is True


def test_openai_rate_limit_is_reported_without_provider_body(monkeypatch):
    _patch_connection(monkeypatch, _FakeResponse(b"private provider message", status=429), {})
    with pytest.raises(RuntimeError, match="rate limit or account quota") as error:
        openai_client.ask_openai("sk-" + "x" * 32, "question", {})
    assert "private provider message" not in str(error.value)
