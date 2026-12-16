#!/usr/bin/env python3
"""Optional Chromium regression acceptance using synthetic business data only.

Requires Playwright and its Chromium browser. The test creates an ephemeral
loopback server on an OS-selected port; it does not replace the user's preview.
Run from any directory with the compatible analysis engine available through
EKBI_ENGINE_ROOT (the workspace sibling is used by default).
"""
from __future__ import annotations

import base64
import csv
import io
import json
import os
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ENGINE_ROOT = ROOT.parent / "ekbi-intelligence-agent"
os.environ.setdefault("EKBI_ENGINE_ROOT", str(DEFAULT_ENGINE_ROOT))
sys.path.insert(0, str(ROOT))

import server  # noqa: E402

# Exercise settings and consent using synthetic credentials; no provider transport is allowed.
MOCK_API_KEY = "unit-test-key-for-mock-only"
os.environ["OPENAI_API_KEY"] = MOCK_API_KEY
os.environ["OPENAI_MODEL"] = "gpt-6-luna"
os.environ["EKBI_CREDENTIAL_ENCRYPTION_KEY"] = base64.urlsafe_b64encode(bytes(range(32))).decode("ascii")
CUSTOMER_PROVIDER_CONTEXTS: list[dict] = []
CUSTOMER_PROVIDER_KEYS: list[tuple[str, str]] = []
CONNECTION_LOOKUPS: list[tuple[str, str]] = []

def _mock_interpretation(context: dict, *, api_key: str | None = None, model: str | None = None):
    CUSTOMER_PROVIDER_CONTEXTS.append(context)
    if api_key is not None:
        CUSTOMER_PROVIDER_KEYS.append((api_key, str(model)))
    return "available", {
        "explanation": "This interpretation follows the confirmed metric definition and scope.",
        "selected_actions": [],
        "label": "Mocked provider explanation; not a calculation.",
    }

server.generative_ai.generate_interpretation = _mock_interpretation

def _mock_connection(api_key: str, model: str) -> str:
    CONNECTION_LOOKUPS.append((api_key, model))
    return "available"

server.generative_ai.test_customer_connection = _mock_connection


def _last_answer(page, expected: str, timeout_ms: int = 20_000) -> str:
    page.wait_for_function(
        """expected => {
          const nodes = [...document.querySelectorAll('.message.assistant .response')];
          return (nodes.at(-1)?.innerText || '').toLocaleLowerCase().includes(expected.toLocaleLowerCase());
        }""",
        arg=expected,
        timeout=timeout_ms,
    )
    return page.locator(".message.assistant .response").last.inner_text()


def _ask(page, question: str, marker: str) -> str:
    page.locator("#questionInput").fill(question)
    page.locator("#sendButton").click()
    return _last_answer(page, marker)


def main() -> int:
    server.SESSION_STORE.clear()
    httpd = server.PreviewHTTPServer(("127.0.0.1", 0), server.PreviewHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{httpd.server_port}"
    javascript_errors: list[str] = []
    external_requests: list[str] = []
    browser = None
    results: dict[str, object] = {"scope": "synthetic fixtures only", "checks": {}}
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(
                viewport={"width": 1440, "height": 900},
                accept_downloads=True,
                reduced_motion="reduce",
            )
            page = context.new_page()
            origin = urlsplit(base_url).netloc
            page.on("pageerror", lambda error: javascript_errors.append(str(error)))
            page.on(
                "request",
                lambda request: external_requests.append(request.url)
                if urlsplit(request.url).scheme in {"http", "https"}
                and urlsplit(request.url).netloc != origin
                else None,
            )
            page.goto(base_url, wait_until="domcontentloaded")
            page.locator("#sendButton:not([disabled])").wait_for(timeout=15_000)
            assert page.locator("#datasetBadge").inner_text() == "SYNTHETIC DEMO"
            health_response = page.request.get(base_url + "/api/health")
            health = health_response.json()
            assert health_response.status == 200 and health["ok"] is True
            assert health["analysis_engine_version"] == "0.4.1"
            assert health["customer_report_chat"] is True
            assert health["customer_report_ai_supported"] is True
            assert health["customer_report_ai_configured"] is False  # no shared server key for customer reports
            assert health["customer_report_ai_key_source"] == "per-tab-customer-managed-key-only"
            assert health["customer_managed_api_keys_supported"] is True
            assert health["customer_managed_api_key_encryption_ready"] is True
            assert health["customer_report_ai_requires_explicit_opt_in"] is True

            # Customer-managed keys are submitted with a native password form, encrypted per tab,
            # and connection-tested with a mocked model lookup only.
            page.locator("#customerAIKeySettings > summary").click()
            page.locator("#customerAISaveButton:not([disabled])").wait_for(timeout=10_000)
            page.locator("#customerAIKeyInput").fill(MOCK_API_KEY)
            page.locator("#customerAIModelSelect").select_option("gpt-6.2-sol")
            page.locator("#customerAISaveButton").click()
            page.get_by_text("Settings saved. No OpenAI request was made.", exact=False).wait_for(timeout=10_000)
            assert page.locator("#customerAIKeyInput").input_value() == ""
            assert not page.locator("#customerAiOptIn").is_enabled()  # no customer report yet
            assert CONNECTION_LOOKUPS == []  # saving never performs a provider request
            page.locator("#customerAITestButton:not([disabled])").wait_for(timeout=10_000)
            page.locator("#customerAITestButton").click()
            page.get_by_text("OpenAI recognized this key and model", exact=False).wait_for(timeout=10_000)
            assert CONNECTION_LOOKUPS == [(MOCK_API_KEY, "gpt-6.2-sol")]
            assert page.evaluate("() => [...Object.values(sessionStorage), ...Object.values(localStorage)].join(' ').includes('unit-test-key-for-mock-only')") is False
            assert page.evaluate("() => [...document.scripts].some(script => script.textContent.includes('unit-test-key-for-mock-only'))") is False
            results["checks"]["customer_key_saved_encrypted_and_mock_connection_tested"] = True

            # Regression M-01: New and History remain inside the chat header at 320px.
            page.set_viewport_size({"width": 320, "height": 740})
            page.wait_for_timeout(100)
            header = page.locator(".chat-top").bounding_box()
            assert header is not None
            for selector in ("#newConversationButton", "#historyButton"):
                box = page.locator(selector).bounding_box()
                assert box is not None and box["x"] >= header["x"] - 1
                assert box["x"] + box["width"] <= header["x"] + header["width"] + 1, (selector, box, header)
            results["checks"]["320px_chat_actions_fit"] = True

            # Regression D-01: Ask EKBI exposes the complete composer on a short desktop.
            page.set_viewport_size({"width": 1440, "height": 700})
            page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
            page.locator("#askFab").click()
            page.wait_for_timeout(150)
            composer = page.locator("#questionComposer").bounding_box()
            assert composer is not None
            assert composer["y"] >= -1 and composer["y"] + composer["height"] <= 701, composer
            assert page.locator("#questionInput").evaluate("element => document.activeElement === element")
            results["checks"]["ask_cta_reveals_composer_at_1440x700"] = True

            # Regression C-02: preserve the business meaning of a signed variance.
            budget_answer = _ask(page, "What was the budget variance?", "over budget")
            assert "R 30,00" in budget_answer
            results["budget_answer"] = budget_answer

            # Regression C-01: monthly net sales is the only chart for that request.
            page.locator("#questionInput").fill("Graph monthly net sales.")
            page.locator("#sendButton").click()
            page.locator(".message.assistant .chart-card h4").last.wait_for(
                state="visible", timeout=20_000,
            )
            charts = page.locator(".message.assistant").last.locator(".chart-card h4").all_inner_texts()
            assert charts == ["Monthly net sales"], charts
            results["checks"]["monthly_chart_has_no_unrequested_mix"] = True

            # Regression L-01: the masked inventory labels are explicitly not source IDs.
            inventory_answer = _ask(
                page, "Which stock items need a reorder check?", "source SKU or location identifiers",
            )
            assert "masked record" in inventory_answer.casefold()
            assert "SKU 2:" not in inventory_answer
            results["checks"]["inventory_masking_limit_disclosed"] = True

            # Regression E-02: preserve a failed question and retry without a duplicate turn.
            failing_question = "Explain gross margin in plain language."
            user_turns_before = page.locator(".message.user").count()
            fail_once = {"remaining": 1}

            def inject_one_failure(route) -> None:
                if fail_once["remaining"]:
                    fail_once["remaining"] -= 1
                    route.fulfill(
                        status=503,
                        content_type="application/json",
                        body=json.dumps({"error": "private injected detail"}),
                    )
                else:
                    route.continue_()

            page.route("**/api/ask", inject_one_failure)
            page.locator("#questionInput").fill(failing_question)
            page.locator("#sendButton").click()
            _last_answer(page, "check the preview connection and try again")
            assert page.locator("#questionInput").input_value() == failing_question
            assert page.locator(".message.user").count() == user_turns_before + 1
            assert "private injected detail" not in page.locator("#stream").inner_text()
            page.locator("#sendButton").click()
            _last_answer(page, "gross margin", timeout_ms=20_000)
            assert page.locator(".message.user").count() == user_turns_before + 1
            assert page.locator("#questionInput").input_value() == ""
            page.unroute("**/api/ask", inject_one_failure)
            results["checks"]["failed_question_retried_without_duplicate"] = True

            demo_dashboard_before = page.locator(".dashboard").inner_text()
            demo_status_before = page.locator("#reportStatus").inner_text()
            synthetic_csv = (
                "Order ID,Order Date,Status,Net Sales ex VAT\n"
                "SYNTH-ORDER-001,2026-11-01,Completed,35.00\n"
                "SYNTH-ORDER-002,2026-11-02,Completed,50.00\n"
            ).encode("utf-8")
            page.locator("#datasetFiles").set_input_files({
                "name": "synthetic-release-sales.csv",
                "mimeType": "text/csv",
                "buffer": synthetic_csv,
            })
            page.locator("#inspectFilesButton").click()
            page.get_by_text("Inspection complete", exact=False).wait_for(timeout=20_000)
            page.locator('select[data-role-table-id]').select_option("sales_lines")
            for field, position in {"order_id": 1, "date": 2, "status": 3, "line_sales": 4}.items():
                page.locator(f'select[data-map-field="{field}"]').select_option(str(position))
            definitions = {
                "currency": "ZAR",
                "sales_row_grain": "sales_line",
                "sales_value_source": "line_sales",
                "sales_tax_basis": "ex_vat",
                "sales_statuses": "Completed",
            }
            for key, value in definitions.items():
                control = page.locator(f'[data-definition-key="{key}"]')
                if control.evaluate("element => element.tagName.toLowerCase()") == "input":
                    control.fill(value)
                else:
                    control.select_option(value)
            page.locator("#datasetFiles").set_input_files({
                "name": "synthetic-release-sales.csv",
                "mimeType": "text/csv",
                "buffer": synthetic_csv,
            })
            for checkbox_id in ("ackRoles", "ackMappings", "ackDefinitions", "ackSameFiles"):
                page.locator(f"#{checkbox_id}").check()
            assert page.locator("#analyzeCustomerButton").is_enabled()
            page.locator("#analyzeCustomerButton").click()
            page.get_by_text("Customer-data analysis complete", exact=False).wait_for(timeout=30_000)
            page.locator("#customerResults").wait_for(state="visible", timeout=10_000)
            customer_text = page.locator("#customerResults").inner_text().replace(chr(160), " ")
            assert "R 85,00" in customer_text, customer_text
            assert "SYNTH-ORDER-001" not in customer_text
            assert page.locator("#datasetBadge").inner_text() == "SYNTHETIC DEMO"
            assert page.locator("#reportStatus").inner_text() == demo_status_before
            assert page.locator(".dashboard").inner_text() == demo_dashboard_before
            results["checks"]["confirmed_customer_report_is_separate_and_reconciles"] = True

            # The customer-report assistant has its own thread; provider use is mocked and one-shot opted in.
            assert page.locator("#customerQuestionInput").is_enabled()
            page.locator("#customerAiOptIn:enabled").wait_for(timeout=10_000)
            assert not page.locator("#customerAiOptIn").is_checked()
            page.locator("#customerAiOptIn").check()
            page.locator("#customerQuestionInput").fill("What were net sales?")
            page.locator("#customerAskButton").click()
            assert not page.locator("#customerAiOptIn").is_checked()  # opt-in clears after this question
            customer_answer = page.locator("#customerChatStream .customer-chat-message.assistant > .response").last
            customer_answer.wait_for(state="visible", timeout=20_000)
            customer_answer_text = customer_answer.inner_text()
            assert "85.00" in customer_answer_text or "85,00" in customer_answer_text, customer_answer_text
            assert "SYNTH-ORDER-001" not in page.locator("#customerChatStream").inner_text()
            assert page.locator("#customerChatStream .verified-label").count() == 1
            page.get_by_text("AI-generated explanation · not a calculation", exact=True).wait_for(timeout=10_000)
            assert page.locator(".dashboard").inner_text() == demo_dashboard_before
            assert len(CUSTOMER_PROVIDER_CONTEXTS) == 1
            assert CUSTOMER_PROVIDER_KEYS == [(MOCK_API_KEY, "gpt-6.2-sol")]
            customer_context = CUSTOMER_PROVIDER_CONTEXTS[0]
            encoded_customer_context = json.dumps(customer_context, ensure_ascii=False)
            assert customer_context["customer_report_values_included"] is False
            assert customer_context["uploaded_files_or_source_rows_included"] is False
            assert customer_context["source_headers_or_filenames_included"] is False
            assert customer_context["prior_chat_history_included"] is False
            assert customer_context["report_actions"] == []
            assert "85.00" not in encoded_customer_context
            assert "SYNTH-ORDER-001" not in encoded_customer_context
            results["checks"]["customer_report_qa_uses_filtered_mocked_ai_context"] = True

            # Refresh restores the in-memory report thread, while New thread clears only its transcript/context.
            page.reload(wait_until="domcontentloaded")
            page.locator("#customerChatStream .customer-chat-message.assistant .response").last.wait_for(timeout=20_000)
            assert page.locator("#customerChatStream .customer-chat-message.user").count() == 1
            assert page.locator("#customerQuestionInput").is_enabled()
            page.locator("#customerNewConversationButton").click()
            page.get_by_text("New thread · bound to the same confirmed customer report.", exact=True).wait_for(timeout=10_000)
            assert page.locator("#customerChatStream .customer-chat-message").count() == 0
            assert page.locator("#customerResults").is_visible()
            results["checks"]["customer_chat_restores_and_starts_fresh_thread"] = True

            # The separate customer assistant remains usable without horizontal overflow on a narrow phone.
            page.set_viewport_size({"width": 320, "height": 740})
            page.locator("#customerQuestionInput").scroll_into_view_if_needed()
            assistant_box = page.locator(".customer-assistant").bounding_box()
            ask_box = page.locator("#customerAskButton").bounding_box()
            assert assistant_box and ask_box
            assert ask_box["x"] >= assistant_box["x"] - 1
            assert ask_box["x"] + ask_box["width"] <= assistant_box["x"] + assistant_box["width"] + 1
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            results["checks"]["customer_report_assistant_fits_320px"] = True
            page.set_viewport_size({"width": 1440, "height": 900})

            # A report export contains aggregates, not the synthetic source-row sentinel.
            page.locator("#customerExportFormat").select_option("csv")
            with page.expect_download(timeout=20_000) as download_info:
                page.locator("#customerExportButton").click()
            download = download_info.value
            payload = Path(download.path()).read_bytes()
            assert b"SYNTH-ORDER-001" not in payload
            records = list(csv.DictReader(io.StringIO(payload.decode("utf-8-sig"))))
            metric = next(
                row for row in records
                if row["record_type"] == "metric" and row["item_id"] == "net_sales_ex_vat"
            )
            assert metric["value"] == "85.00", metric
            results["checks"]["customer_csv_export_reconciles_without_source_id"] = True

            assert not javascript_errors, javascript_errors
            assert not external_requests, external_requests
            results["browser_page_errors"] = javascript_errors
            results["external_requests"] = external_requests
            results["result"] = "PASS"
            context.close()
            browser.close()
            browser = None
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                # sync_playwright closes remaining browser processes when its
                # context exits after a failed assertion.
                pass
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
        server.SESSION_STORE.clear()
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
