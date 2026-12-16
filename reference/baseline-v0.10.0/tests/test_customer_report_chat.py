from __future__ import annotations

import base64
import json
import sys
import threading
import urllib.error
import urllib.request
from urllib.parse import urlencode
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PREVIEW = ROOT / "ekbi-agent-live-preview"
if not PREVIEW.is_dir():  # Also run as an app-local acceptance test.
    PREVIEW = ROOT
sys.path.insert(0, str(PREVIEW))
import generative_ai  # noqa: E402
import server as preview_server  # noqa: E402


@pytest.fixture
def preview_http():
    preview_server.SESSION_STORE.clear()
    httpd = preview_server.PreviewHTTPServer(("127.0.0.1", 0), preview_server.PreviewHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=2)
    preview_server.SESSION_STORE.clear()


def _request_json(base: str, path: str, *, token: str | None = None, payload: dict | None = None):
    headers = {}
    if token is not None:
        headers[preview_server.SESSION_HEADER] = token
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(base + path, data=data, headers=headers, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8")), response.headers
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read().decode("utf-8")), error.headers


TEST_ENCRYPTION_KEY = base64.urlsafe_b64encode(bytes(range(32))).decode("ascii")
TEST_CUSTOMER_KEY = "unit-test-customer-key-for-mock-only"


def _request_customer_key_form(base: str, *, token: str, api_key: str, model: str) -> tuple[int, str, object]:
    data = urlencode({"session_token": token, "api_key": api_key, "model": model}).encode("utf-8")
    request = urllib.request.Request(
        base + "/api/ai/settings",
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read().decode("utf-8"), response.headers
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8"), error.headers


def _request_multipart(base: str, path: str, files: list[tuple[str, bytes]], *, token: str, config: dict):
    boundary = "----ekbi-customer-chat-test-boundary"
    parts: list[bytes] = []
    for filename, contents in files:
        parts.extend((
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="files"; filename="{filename}"\r\n'.encode(),
            b"Content-Type: text/csv\r\n\r\n", contents, b"\r\n",
        ))
    parts.extend((
        f"--{boundary}\r\n".encode(),
        b'Content-Disposition: form-data; name="config"\r\n',
        b"Content-Type: application/json\r\n\r\n", json.dumps(config).encode(), b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ))
    headers = {
        preview_server.SESSION_HEADER: token,
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    }
    request = urllib.request.Request(base + path, data=b"".join(parts), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, json.loads(response.read().decode("utf-8")), response.headers
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read().decode("utf-8")), error.headers


def _customer_source() -> bytes:
    return (
        "Order ID,Order Date,Status,Net Sales ex VAT\n"
        "PRIVATE-ORDER-099,2026-10-31,Completed,10.00\n"
        "PRIVATE-ORDER-100,2026-11-01,Completed,35.00\n"
        "PRIVATE-ORDER-101,2026-11-02,Completed,20.00\n"
        "PRIVATE-ORDER-102,2026-11-03,Completed,30.00\n"
    ).encode("utf-8")


def _confirmed_config(inspection: dict) -> dict:
    table = inspection["tables"][0]
    role = "sales_lines"
    choices = {field: None for field in table["mapping_catalog"][role]["fields"]}
    for field, header in {
        "order_id": "Order ID",
        "date": "Order Date",
        "status": "Status",
        "line_sales": "Net Sales ex VAT",
    }.items():
        choices[field] = table["headers"].index(header) + 1
    return {
        "header_row": 1,
        "table_roles": {table["table_id"]: role},
        "field_choices": {table["table_id"]: choices},
        "confirmations": {
            "currency": "ZAR",
            "sales_row_grain": "sales_line",
            "sales_value_source": "line_sales",
            "sales_tax_basis": "ex_vat",
            "sales_statuses": ["Completed"],
        },
        "preview_definitions": {},
        "acknowledgements": {
            "roles": True,
            "mappings": True,
            "business_definitions": True,
            "same_files": True,
        },
    }


def _analyzed_customer_report(base: str) -> tuple[str, dict, bytes]:
    status, initial, headers = _request_json(base, "/api/session")
    assert status == 200
    token = headers[preview_server.SESSION_HEADER]
    source = _customer_source()
    status, inspected, _ = _request_multipart(
        base, "/api/upload/inspect", [("sales.csv", source)], token=token,
        config={"header_row": 1},
    )
    assert status == 200, inspected
    config = _confirmed_config(inspected["preflight"]["inspection"])
    status, analyzed, _ = _request_multipart(
        base, "/api/upload/analyze", [("sales.csv", source)], token=token,
        config=config,
    )
    assert status == 200, analyzed
    return token, analyzed, source


class _FakeResponse:
    def __init__(self, body: bytes):
        self.body = body
        self.status = 200
        self.headers = {"Content-Length": str(len(body))}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size: int = -1) -> bytes:
        return self.body if size < 0 else self.body[:size]


class _FakeProviderOpener:
    def __init__(self, callback):
        self.callback = callback

    def open(self, request, timeout):
        return self.callback(request, timeout)


def _provider_body(explanation: str) -> bytes:
    structured = json.dumps({"explanation": explanation, "selected_actions": []})
    return json.dumps({
        "status": "completed",
        "output": [{"type": "message", "content": [{"type": "output_text", "text": structured}]}],
    }).encode("utf-8")


def test_customer_questions_are_report_scoped_persisted_and_separate_from_demo_chat(preview_http, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    token, analyzed, source = _analyzed_customer_report(preview_http)
    report_id = analyzed["customer_chat"]["report_id"]

    assert analyzed["customer_chat"]["messages"] == []
    assert analyzed["customer_chat"]["suggestions"]
    assert "report" not in analyzed["customer_chat"]
    assert "customer_analysis" not in analyzed["customer_chat"]

    status, answer, _ = _request_json(
        preview_http, "/api/customer/ask", token=token,
        payload={"question": "What were net sales?"},
    )
    assert status == 200
    assert answer["answer"]["question_status"] == "answered"
    assert "95.00" in answer["answer"]["response"]
    assert answer["answer"]["cards"]
    assert answer["answer"]["ai_status"] == "not_requested"
    assert answer["customer_chat"]["report_id"] == report_id
    assert [item["role"] for item in answer["customer_chat"]["messages"]] == ["user", "assistant"]
    assert "PRIVATE-ORDER-100" not in json.dumps(answer)
    assert "PRIVATE-ORDER-101" not in json.dumps(answer)
    assert "PRIVATE-ORDER-102" not in json.dumps(answer)

    status, chart_answer, _ = _request_json(
        preview_http, "/api/customer/ask", token=token,
        payload={"question": "Graph sales by month."},
    )
    assert status == 200
    assert chart_answer["answer"]["question_status"] == "answered"
    assert len(chart_answer["answer"]["charts"]) == 1
    assert chart_answer["answer"]["charts"][0]["title"] == "Monthly net sales"
    chart = chart_answer["answer"]["charts"][0]
    assert len(chart["labels"]) == len(chart["series"][0]["values"]) == 2
    assert "PRIVATE-ORDER-" not in json.dumps(chart_answer)

    status, restored, _ = _request_json(preview_http, "/api/session", token=token)
    assert status == 200
    assert restored["customer_chat"]["report_id"] == report_id
    assert restored["customer_chat"]["messages"] == chart_answer["customer_chat"]["messages"]
    assert restored["customer_chat"]["suggestions"]

    status, fresh_thread, _ = _request_json(
        preview_http, "/api/customer/conversation/new", token=token, payload={},
    )
    assert status == 200
    assert fresh_thread["customer_chat"]["report_id"] == report_id
    assert fresh_thread["customer_chat"]["conversation_id"] != chart_answer["customer_chat"]["conversation_id"]
    assert fresh_thread["customer_chat"]["messages"] == []

    # A second tab has no access to the first tab's customer report or Q&A context.
    status, second, second_headers = _request_json(preview_http, "/api/session")
    assert status == 200
    second_token = second_headers[preview_server.SESSION_HEADER]
    assert second_token != token
    assert second["customer_analysis"] is None
    assert second["customer_chat"] is None
    status, denied, _ = _request_json(
        preview_http, "/api/customer/ask", token=second_token,
        payload={"question": "What were net sales?"},
    )
    assert status == 409
    assert "customer-data report" in denied["error"].casefold()

    # The pre-existing demo chat remains synthetic and its response omits uploaded data.
    status, demo_answer, _ = _request_json(
        preview_http, "/api/ask", token=token,
        payload={"question": "What were net sales?"},
    )
    assert status == 200
    assert "85.00" not in json.dumps(demo_answer)
    assert "PRIVATE-ORDER-" not in json.dumps(demo_answer)
    assert "customer_analysis" not in demo_answer["conversation"]
    assert "customer_chat" not in demo_answer["conversation"]
    assert preview_server.SESSION_STORE.get(token).customer_analysis["report"] == analyzed["customer_analysis"]["report"]
    assert source == _customer_source()


def test_optional_customer_ai_sends_only_opted_in_question_and_calculation_metadata(preview_http, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)  # Customer reports never fall back to a shared server key.
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.setenv("EKBI_CREDENTIAL_ENCRYPTION_KEY", TEST_ENCRYPTION_KEY)
    token, analyzed, _ = _analyzed_customer_report(preview_http)
    save_status, save_body, _ = _request_customer_key_form(
        preview_http, token=token, api_key=TEST_CUSTOMER_KEY, model="gpt-6.2-sol",
    )
    assert save_status == 200
    assert '"code": "saved"' in save_body
    assert TEST_CUSTOMER_KEY not in save_body
    captured = {}
    provider_calls = []

    def fake_open(request, timeout):
        provider_calls.append(True)
        captured["payload"] = json.loads(request.data.decode("utf-8"))
        captured["timeout"] = timeout
        return _FakeResponse(_provider_body(
            "This measure follows the confirmed sales definition. Review its time scope and source fields before comparing periods."
        ))

    monkeypatch.setattr(generative_ai, "_provider_opener", lambda: _FakeProviderOpener(fake_open))
    status, answer, _ = _request_json(
        preview_http, "/api/customer/ask", token=token,
        payload={"question": "What were net sales?", "use_ai": True},
    )

    assert status == 200
    assert answer["answer"]["ai_status"] == "available"
    assert answer["answer"]["ai_interpretation"]["explanation"].startswith("This measure")
    assert "95.00" in answer["answer"]["response"]  # verified local answer remains intact
    request = captured["payload"]
    assert request["model"] == "gpt-6.2-sol"
    assert request["store"] is False
    assert captured["timeout"] == generative_ai.PROVIDER_TIMEOUT_SECONDS
    context_text = request["input"][0]["content"][0]["text"]
    context = json.loads(context_text)
    encoded_context = json.dumps(context, ensure_ascii=False)
    assert context["current_question"] == "What were net sales?"
    assert context["customer_report_metadata_included"] is True
    assert context["customer_report_values_included"] is False
    assert context["uploaded_files_or_source_rows_included"] is False
    assert context["source_headers_or_filenames_included"] is False
    assert context["prior_chat_history_included"] is False
    assert context["report_actions"] == []
    assert context["metric_definitions"]
    assert "95.00" not in encoded_context
    assert "PRIVATE-ORDER-" not in encoded_context
    assert "Net Sales ex VAT" not in encoded_context
    assert "sales.csv" not in encoded_context
    assert analyzed["customer_analysis"]["report"]["demo_mode"] is False
    assert len(provider_calls) == 1

    # Recommendations/actions stay deterministic and are never passed to the provider.
    status, recommendations, _ = _request_json(
        preview_http, "/api/customer/ask", token=token,
        payload={"question": "What are the report recommendations?", "use_ai": True},
    )
    assert status == 200
    assert recommendations["answer"]["ai_status"] == "not_applicable"
    assert len(provider_calls) == 1


def test_sensitive_customer_question_stays_local_and_validation_requires_report(preview_http, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "operator-test-key-must-not-be-used-for-customer-reports")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-6-luna")
    monkeypatch.setenv("EKBI_CREDENTIAL_ENCRYPTION_KEY", TEST_ENCRYPTION_KEY)
    token, _, _ = _analyzed_customer_report(preview_http)
    save_status, save_body, _ = _request_customer_key_form(
        preview_http, token=token, api_key=TEST_CUSTOMER_KEY, model="gpt-6.2-sol",
    )
    assert save_status == 200 and TEST_CUSTOMER_KEY not in save_body
    calls = []

    def forbidden_open(*_args, **_kwargs):
        calls.append(True)
        raise AssertionError("Sensitive customer-question text must not reach the provider")

    monkeypatch.setattr(generative_ai, "_provider_opener", lambda: _FakeProviderOpener(forbidden_open))
    status, answer, _ = _request_json(
        preview_http, "/api/customer/ask", token=token,
        payload={"question": "What were net sales? Contact private.person@example.com", "use_ai": True},
    )
    assert status == 200
    assert answer["answer"]["ai_status"] in {"skipped_sensitive_input", "not_applicable"}
    assert calls == []

    status, invalid, _ = _request_json(
        preview_http, "/api/customer/ask", token=token,
        payload={"question": "What were net sales?", "use_ai": "yes"},
    )
    assert status == 400
    assert "boolean" in invalid["error"]
    status, extra, _ = _request_json(
        preview_http, "/api/customer/ask", token=token,
        payload={"question": "What were net sales?", "report_id": "attacker-supplied"},
    )
    assert status == 400
    assert "only question and use_ai" in extra["error"]

    status, no_session, _ = _request_json(
        preview_http, "/api/customer/ask", payload={"question": "What were net sales?"},
    )
    assert status == 401
    status, _, no_report_headers = _request_json(preview_http, "/api/session")
    assert status == 200
    no_report_token = no_report_headers[preview_server.SESSION_HEADER]
    status, no_report_ask, _ = _request_json(
        preview_http, "/api/customer/ask", token=no_report_token,
        payload={"question": "What were net sales?"},
    )
    assert status == 409
    assert "customer-data report" in no_report_ask["error"].casefold()
    status, no_report_thread, _ = _request_json(
        preview_http, "/api/customer/conversation/new", token=no_report_token,
        payload={},
    )
    assert status == 409
    assert "analyze" in no_report_thread["error"].casefold()
    status, nonempty_thread, _ = _request_json(
        preview_http, "/api/customer/conversation/new", token=no_report_token,
        payload={"unexpected": True},
    )
    assert status == 400
    assert "empty json object" in nonempty_thread["error"].casefold()
