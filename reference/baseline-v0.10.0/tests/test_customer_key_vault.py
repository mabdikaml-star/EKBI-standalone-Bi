from __future__ import annotations

import base64
import io
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlencode

import pytest

ROOT = Path(__file__).resolve().parents[1]
PREVIEW = ROOT / "ekbi-agent-live-preview"
if not PREVIEW.is_dir():  # Also run as an app-local acceptance test.
    PREVIEW = ROOT
sys.path.insert(0, str(PREVIEW))
import credential_vault  # noqa: E402
import generative_ai  # noqa: E402
import server as preview_server  # noqa: E402
from session_store import EphemeralSessionStore  # noqa: E402

TEST_MASTER_KEY = base64.urlsafe_b64encode(bytes(range(32))).decode("ascii")
TEST_API_KEY = "unit-test-customer-key-for-mock-only"
REPLACEMENT_API_KEY = "unit-test-replacement-key-for-mock-only"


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
            body = response.read().decode("utf-8")
            payload_out = json.loads(body) if response.headers.get("Content-Type", "").startswith("application/json") else body
            return response.status, payload_out, response.headers
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8")
        payload_out = json.loads(body) if error.headers.get("Content-Type", "").startswith("application/json") else body
        return error.code, payload_out, error.headers


def _save_form(base: str, *, token: str, api_key: str, model: str) -> tuple[int, str]:
    data = urlencode({"session_token": token, "api_key": api_key, "model": model}).encode("utf-8")
    request = urllib.request.Request(
        base + "/api/ai/settings",
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.status, response.read().decode("utf-8")


def _new_session(base: str) -> str:
    status, _payload, headers = _request_json(base, "/api/session")
    assert status == 200
    return headers[preview_server.SESSION_HEADER]


class _Response:
    def __init__(self, payload: dict, *, status: int = 200):
        self.body = json.dumps(payload).encode("utf-8")
        self.status = status
        self.headers = {"Content-Length": str(len(self.body))}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size: int = -1) -> bytes:
        return self.body if size < 0 else self.body[:size]


class _Opener:
    def __init__(self, callback):
        self.callback = callback

    def open(self, request, timeout):
        return self.callback(request, timeout)


def test_aes_gcm_is_authenticated_session_bound_and_secret_free(monkeypatch):
    monkeypatch.setenv(credential_vault.ENVIRONMENT_KEY, TEST_MASTER_KEY)
    token_a = "A" * 43
    token_b = "B" * 43
    ciphertext = credential_vault.encrypt_api_key(token_a, TEST_API_KEY)

    assert ciphertext.startswith(b"EKBI-AESGCM-v1:")
    assert TEST_API_KEY.encode() not in ciphertext
    assert credential_vault.decrypt_api_key(token_a, ciphertext) == TEST_API_KEY
    with pytest.raises(credential_vault.CredentialStoreError) as wrong_session:
        credential_vault.decrypt_api_key(token_b, ciphertext)
    assert wrong_session.value.code == "encrypted_key_unavailable"

    tampered = ciphertext[:-1] + bytes([ciphertext[-1] ^ 1])
    with pytest.raises(credential_vault.CredentialStoreError):
        credential_vault.decrypt_api_key(token_a, tampered)

    monkeypatch.setenv(credential_vault.ENVIRONMENT_KEY, "not-a-valid-master-key")
    assert credential_vault.configuration_status() == "encryption_configuration_invalid"
    with pytest.raises(credential_vault.CredentialStoreError) as invalid_config:
        credential_vault.encrypt_api_key(token_a, TEST_API_KEY)
    assert invalid_config.value.code == "encryption_configuration_invalid"


def test_customer_key_state_is_per_session_and_removed_by_ttl(monkeypatch):
    monkeypatch.setenv(credential_vault.ENVIRONMENT_KEY, TEST_MASTER_KEY)
    store = EphemeralSessionStore(lambda: {"demo_mode": True, "modules": {}}, ttl_seconds=30)
    first, _ = store.get_or_create()
    second, _ = store.get_or_create()
    encrypted = credential_vault.encrypt_api_key(first.token, TEST_API_KEY)

    assert store.store_customer_openai_settings(first.token, model="gpt-6.2-sol", encrypted_key=encrypted) is first
    assert store.customer_openai_settings(first.token) == (True, "gpt-6.2-sol")
    assert store.customer_openai_settings(second.token) == (False, "gpt-6.2-sol")
    assert store.customer_openai_ciphertext(second.token)[0] is None
    assert credential_vault.decrypt_api_key(first.token, store.customer_openai_ciphertext(first.token)[0]) == TEST_API_KEY
    assert TEST_API_KEY not in repr(first)

    first.last_activity = time.monotonic() - 60
    assert store.get(first.token) is None
    assert store.customer_openai_ciphertext(first.token) is None
    restarted_store = EphemeralSessionStore(lambda: {"demo_mode": True})
    assert restarted_store.get(first.token) is None


def test_settings_api_never_returns_key_supports_replace_remove_and_isolates_tabs(preview_http, monkeypatch, capsys):
    monkeypatch.setenv(credential_vault.ENVIRONMENT_KEY, TEST_MASTER_KEY)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    first_token = _new_session(preview_http)

    status, initial, _ = _request_json(preview_http, "/api/ai/settings", token=first_token)
    assert status == 200
    assert initial["key_saved"] is False
    assert initial["key_usable"] is False
    assert initial["encryption_ready"] is True
    assert initial["credential_returned_to_browser"] is False
    assert initial["model"] == "gpt-6.2-sol"
    assert {item["id"] for item in initial["supported_models"]} == {
        "gpt-6-luna", "gpt-6.2-sol", "gpt-6.3-astra",
    }
    assert "api_key" not in initial and TEST_API_KEY not in json.dumps(initial)

    status, saved_html = _save_form(
        preview_http, token=first_token, api_key=TEST_API_KEY, model="gpt-6.2-sol",
    )
    assert status == 200 and '"code": "saved"' in saved_html
    assert TEST_API_KEY not in saved_html
    stored = preview_server.SESSION_STORE.customer_openai_ciphertext(first_token)
    assert stored is not None and stored[0] is not None
    first_ciphertext = stored[0]
    assert TEST_API_KEY.encode() not in first_ciphertext

    status, saved_settings, _ = _request_json(preview_http, "/api/ai/settings", token=first_token)
    assert status == 200
    assert saved_settings["key_saved"] is True and saved_settings["key_usable"] is True
    assert saved_settings["model"] == "gpt-6.2-sol"
    assert TEST_API_KEY not in json.dumps(saved_settings)
    assert "ciphertext" not in saved_settings

    second_token = _new_session(preview_http)
    status, second_settings, _ = _request_json(preview_http, "/api/ai/settings", token=second_token)
    assert status == 200 and second_settings["key_saved"] is False

    provider_calls: list[tuple[str, str]] = []

    def fake_test(api_key: str, model: str) -> str:
        provider_calls.append((api_key, model))
        return "available"

    monkeypatch.setattr(generative_ai, "test_customer_connection", fake_test)
    status, test_result, _ = _request_json(
        preview_http, "/api/ai/settings/test", token=first_token, payload={},
    )
    assert status == 200 and test_result["status"] == "available"
    assert provider_calls == [(TEST_API_KEY, "gpt-6.2-sol")]
    assert TEST_API_KEY not in json.dumps(test_result)

    # A blank key changes only the selected model and retains the encrypted key.
    status, model_html = _save_form(
        preview_http, token=first_token, api_key="", model="gpt-6.3-astra",
    )
    assert status == 200 and '"code": "saved"' in model_html
    after_model_change = preview_server.SESSION_STORE.customer_openai_ciphertext(first_token)
    assert after_model_change[0] == first_ciphertext and after_model_change[1] == "gpt-6.3-astra"

    # Replacing the key generates new authenticated ciphertext and never returns either value.
    status, replaced_html = _save_form(
        preview_http, token=first_token, api_key=REPLACEMENT_API_KEY, model="gpt-6.3-astra",
    )
    assert status == 200 and '"code": "saved"' in replaced_html
    assert TEST_API_KEY not in replaced_html and REPLACEMENT_API_KEY not in replaced_html
    replacement = preview_server.SESSION_STORE.customer_openai_ciphertext(first_token)
    assert replacement[0] != first_ciphertext
    assert credential_vault.decrypt_api_key(first_token, replacement[0]) == REPLACEMENT_API_KEY

    status, removed, _ = _request_json(
        preview_http, "/api/ai/settings/remove", token=first_token, payload={},
    )
    assert status == 200 and removed["key_saved"] is False
    assert TEST_API_KEY not in json.dumps(removed) and REPLACEMENT_API_KEY not in json.dumps(removed)
    assert preview_server.SESSION_STORE.customer_openai_ciphertext(first_token)[0] is None
    status, no_key, _ = _request_json(
        preview_http, "/api/ai/settings/test", token=first_token, payload={},
    )
    assert status == 409 and no_key["status"] == "not_configured"
    assert len(provider_calls) == 1

    status, other_tab_test, _ = _request_json(
        preview_http, "/api/ai/settings/test", token=second_token, payload={},
    )
    assert status == 409 and other_tab_test["status"] == "not_configured"
    output = capsys.readouterr()
    assert TEST_API_KEY not in output.out and TEST_API_KEY not in output.err
    assert REPLACEMENT_API_KEY not in output.out and REPLACEMENT_API_KEY not in output.err


def test_key_save_fails_closed_when_master_encryption_key_is_missing(preview_http, monkeypatch):
    monkeypatch.delenv(credential_vault.ENVIRONMENT_KEY, raising=False)
    token = _new_session(preview_http)
    status, body = _save_form(
        preview_http, token=token, api_key=TEST_API_KEY, model="gpt-6.2-sol",
    )
    assert status == 200
    assert '"code": "encryption_not_configured"' in body
    assert TEST_API_KEY not in body
    stored = preview_server.SESSION_STORE.customer_openai_ciphertext(token)
    assert stored is not None and stored[0] is None
    settings_status, settings, _ = _request_json(preview_http, "/api/ai/settings", token=token)
    assert settings_status == 200
    assert settings["encryption_ready"] is False and settings["key_saved"] is False


def test_customer_report_never_falls_back_to_operator_key(preview_http, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "operator-test-key-must-not-be-used-for-customer-reports")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-6-luna")
    token = _new_session(preview_http)
    calls: list[bool] = []
    monkeypatch.setattr(generative_ai, "test_customer_connection", lambda *_args: calls.append(True) or "available")

    status, initial, _ = _request_json(preview_http, "/api/ai/settings", token=token)
    assert status == 200 and initial["key_saved"] is False
    status, result, _ = _request_json(
        preview_http, "/api/ai/settings/test", token=token, payload={},
    )
    assert status == 409 and result["status"] == "not_configured"
    assert calls == []


def test_tab_key_precedence_and_synthetic_environment_fallback(preview_http, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "operator-test-key-for-synthetic-demo-only")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-6-luna")
    monkeypatch.setenv(credential_vault.ENVIRONMENT_KEY, TEST_MASTER_KEY)
    session, _ = preview_server.SESSION_STORE.get_or_create()
    calls = []

    def fake_generate(context, **kwargs):
        calls.append((context, kwargs))
        return "available", {"explanation": "mock"}

    monkeypatch.setattr(generative_ai, "generate_interpretation", fake_generate)
    assert preview_server._generate_session_interpretation(
        session, {"scope": "synthetic"}, allow_operator_fallback=True,
    )[0] == "available"
    assert calls[-1][1] == {}  # existing server fallback remains demo-only
    assert preview_server._generate_session_interpretation(
        session, {"scope": "customer"}, allow_operator_fallback=False,
    )[0] == "not_configured"
    assert len(calls) == 1

    encrypted = credential_vault.encrypt_api_key(session.token, TEST_API_KEY)
    preview_server.SESSION_STORE.store_customer_openai_settings(
        session.token, model="gpt-6.3-astra", encrypted_key=encrypted,
    )
    assert preview_server._generate_session_interpretation(
        session, {"scope": "synthetic"}, allow_operator_fallback=True,
    )[0] == "available"
    assert calls[-1][1] == {"api_key": TEST_API_KEY, "model": "gpt-6.3-astra"}


def test_connection_test_uses_allowlisted_model_lookup_and_sanitizes_failures(monkeypatch):
    api_key = TEST_API_KEY
    model = "gpt-6.2-sol"
    captured = {}

    def success(request, timeout):
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        captured["headers"] = dict(request.headers)
        captured["body"] = request.data
        captured["timeout"] = timeout
        return _Response({"id": model, "object": "model"})

    monkeypatch.setattr(generative_ai, "_provider_opener", lambda: _Opener(success))
    assert generative_ai.test_customer_connection(api_key, model) == "available"
    assert captured["url"] == f"https://api.openai.com/v1/models/{model}"
    assert captured["method"] == "GET" and captured["body"] is None
    assert captured["headers"]["Authorization"] == f"Bearer {api_key}"
    assert captured["timeout"] == generative_ai.PROVIDER_TIMEOUT_SECONDS

    def unauthorized(_request, _timeout):
        raise urllib.error.HTTPError(
            f"https://api.openai.com/v1/models/{model}", 401, "Unauthorized", {},
            io.BytesIO(b"provider error with sensitive detail"),
        )

    monkeypatch.setattr(generative_ai, "_provider_opener", lambda: _Opener(unauthorized))
    assert generative_ai.test_customer_connection(api_key, model) == "invalid_api_key"
    assert generative_ai.test_customer_connection(api_key, "not-a-supported-model") == "unsupported_model"
    assert generative_ai.test_customer_connection("short", model) == "invalid_api_key"
