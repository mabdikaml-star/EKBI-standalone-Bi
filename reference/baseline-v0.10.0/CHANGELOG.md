# Changelog

## 0.10.0 — customer-managed keys development candidate (2026-12-12)

- Added a per-tab OpenAI key settings panel with native password-form submission, supported model selection, explicit connection lookup, replacement and removal. The saved key is never returned to page JavaScript and is not written to browser storage.
- Added AES-256-GCM authenticated encryption for the key, bound through associated data to the existing per-tab bearer session. Ciphertext and the selected model are held only in process memory; state is cleared by session expiry, eviction, or process restart. A server-side `EKBI_CREDENTIAL_ENCRYPTION_KEY` is required to save customer keys.
- Added a safe `GET /api/ai/settings` response containing only key-presence/decryptability, model choices and encryption readiness. `POST /api/ai/settings/test` performs only the explicit user-initiated `GET /v1/models/{model}` lookup; it sends no BI question or report context. Save and model selection do not perform provider requests.
- Customer-report AI now uses only the key saved for the current tab; it does not silently fall back to the shared `OPENAI_API_KEY`. A saved per-tab key takes precedence for optional synthetic-demo AI; if no tab key exists, synthetic-demo chat retains the prior operator-environment fallback.
- Changed both chat opt-ins to one-question consent. Model choices are a small allowlist (`gpt-6-luna`, `gpt-6.2-sol`, `gpt-6.3-astra`) documented from official model pages; account entitlement is not pre-verified.
- Added authenticated-encryption dependency pins/hashes, `.env.example`, secure local configuration instructions, key lifecycle/disclosure warnings, settings/API/session-isolation tests, and a mocked browser settings + model-lookup flow.
- Versioned as 0.10.0. This is still an unauthenticated local preview; per-tab bearer-token scope is not account authentication or a production multi-tenant authorization boundary. No real key was used, no live API request was made, and no public deployment/distribution was performed.

## 0.9.0 — development candidate (2026-12-12)

- Added a dedicated customer-report assistant that becomes available only after a confirmed, non-demo report is analyzed in the current tab.
- Bound customer questions to the existing deterministic report router and its calculation evidence. Suggestions and optional charts use only existing report segments; missing detail is not fabricated.
- Added an in-memory transcript capped at 20 question/answer turns, refresh restoration within the same server process, and a New thread control that resets customer-report follow-up context without changing the report.
- Kept customer Q&A separate from the synthetic demo chat, its conversations and its optional provider context. Analysis, inspection, clear and report replacement reset the appropriate customer-report conversation state.
- Added a separate explicitly opted-in customer-report AI path. Provider context is limited to the current question and filtered calculation metadata; KPI values, detail/source rows, headers, filenames, report actions and prior chat are excluded. Deterministic answers remain authoritative. No live provider request was made.
- Updated `/api/health` to expose customer-chat and customer-provider support/configuration/data-scope metadata without probing or connecting to the provider.
- Added keyboard-accessible customer-chat UI, suggestions, copyable evidence, report charts/detail tables, optional-AI disclosure, responsive controls and transcript restoration tests.
- Added focused API/provider privacy tests and extended Chromium acceptance for report Q&A, refresh restoration and fresh-thread reset.
- Retained the v0.8.0 app-only packaging boundary and the required separate engine v0.4.1. This is a development candidate only; no public release, upload, submission, distribution or production deployment was performed.

## 0.8.0 — prior preview baseline

- Existing standalone BI preview with bundled synthetic report, confirmation-gated separate customer-data report, aggregate CSV/XLSX/HTML exports and optional explicitly opted-in OpenAI interpretation of the synthetic report.
- Historical Phase 3–9 acceptance claims are documented in the prior workspace records. For this development candidate, see the updated test report for fresh, scoped results.
