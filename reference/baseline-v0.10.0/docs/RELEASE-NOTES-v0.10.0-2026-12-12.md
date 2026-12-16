# EKBI Standalone BI v0.10.0 — customer-managed keys development candidate

**Assessment date:** 2026-12-12 (Africa/Johannesburg)  
**Disposition:** **HOLD** — local/source-release candidate; not a public release or production service.

## Highlights

- Optional OpenAI API-key entry, replacement and removal for the current browser-tab session.
- Server-side AES-256-GCM encryption using an operator-managed 32-byte `EKBI_CREDENTIAL_ENCRYPTION_KEY`; encrypted key only in process-memory `PreviewSession`, bound to that tab's bearer token as associated data.
- Built-in model choices `gpt-6-luna`, `gpt-6.2-sol`, `gpt-6.3-astra`; account entitlement is not assumed.
- Explicit model-availability test uses `GET /v1/models/{model}` and sends no question/report data. It does not test text generation.
- Saved keys are never returned to frontend code or stored in Web Storage/files/logs/source archives. Session expiry/eviction or server restart discards the key. The key field clears after native-form submission.
- Both chat opt-ins are off by default and apply to one next question only. Customer-report AI requires the tab's own saved key, and never uses a shared `OPENAI_API_KEY` fallback. A saved per-tab key takes precedence for synthetic-demo AI; otherwise its existing operator-key fallback remains synthetic-demo-only.
- Deterministic BI calculations, evidence and report data remain authoritative. AI prose is optional interpretation, never a calculation.

## Verification boundary

The implementation was exercised with synthetic fixtures, nonfunctional mock credential strings and mocked provider transports. No real key, OpenAI account access, live request, customer dataset, public endpoint, publication, upload, GitHub push, sale or distribution was used. A green local test suite does not establish API entitlement, provider retention behavior, cryptographic design approval, production security, authentication or cross-customer isolation.

The app still depends on the separately supplied analysis engine v0.4.1, which is intentionally not in the app-only archive. The per-tab bearer token is not user authentication. This architecture is approved only for trusted local preview, not shared/multi-tenant production use.

See `DEPLOYMENT.md`, `SECURITY-AUDIT-2026-12-12.md`, `TEST-REPORT-2026-12-12.md`, `FEATURES-AND-LIMITATIONS-2026-12-12.md`, and `RELEASE-READINESS-2026-12-12.md` for configuration, test evidence, residual risks, and release gates.
