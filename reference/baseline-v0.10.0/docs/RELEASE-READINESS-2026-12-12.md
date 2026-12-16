# Release readiness — EKBI standalone BI preview v0.10.0 candidate

**Authoritative task date:** 2026-12-12 (Africa/Johannesburg)  
**Candidate:** `0.10.0-development-candidate` · **required engine:** separate EKBI Intelligence Agent `0.4.1`  
**Development copy:** `ekbi-standalone-bi-customer-keys-dev-2026-12-12/`  
**Decision:** **HOLD — trusted local preview/source handoff only; no production or public release**

## Decision and scope

The isolated v0.10.0 copy adds customer-managed OpenAI keys for a browser tab: native password-form save/replace/remove, allowlisted model selection, explicit model-availability lookup, server-side AES-256-GCM encryption and per-tab in-memory ciphertext. The operator supplies a 32-byte encryption master key through trusted server configuration. Settings responses never return plaintext key/ciphertext. Keys are cleared on session expiry/eviction or server restart. The explicit test performs only `GET /v1/models/{model}` and sends no BI question/report data.

Both chat paths remain optional and off by default, with one-question consent. Customer-report AI uses only the current tab's saved customer key and filtered metadata; it never falls back to the shared operator key. A tab key takes precedence for the synthetic demo; if none is saved, the pre-existing environment-key fallback remains synthetic-demo-only. Deterministic calculations and evidence remain authoritative.

Per-tab scoping is a convenience/security control within the existing bearer session, **not** authenticated identity, a production customer authorization model or tenant-isolation boundary. This unauthenticated HTTP preview remains suitable only for trusted local use. Do not expose it publicly, to an untrusted LAN, or to a shared/multi-tenant service.

No real key, live provider request, customer dataset, public service, upload, submission, publication, sale or distribution was used. The separate v0.4.1 analysis engine was not changed and is intentionally not included in the app-only source archive.

## Verification summary

| Area | Result | Evidence / boundary |
|---|---:|---|
| App-local API/unit suite | **PASS · 14 tests** | `tests/`: customer report, encrypted vault, TTL/restart, per-session state, settings secrecy, save/replace/remove, missing-master-key fail-closed, connection lookup and no operator-key fallback. Synthetic fixtures and mocked provider only. |
| Chromium acceptance | **PASS · 11 checks** | Synthetic report upload/Q&A/export and mocked key/model flow. Zero page errors; zero external browser requests. |
| Customer-key cryptography/state | **PASS · mocked/local** | AES-GCM integrity/session AAD checks, no plaintext in API response/log/session repr, lifecycle clearing and encryption-disabled behavior. Not an independent cryptographic review. |
| Syntax/dependencies | **PASS** | Python/inline JavaScript parse checks; pinned/hash-checked dependency environment and `pip check` (“No broken requirements found”). `pip check` is not an advisory scan. |
| Source ZIP | **See release-directory evidence** | Versioned app-only ZIP with exact member allowlist, CRC/content/path checks, hashes, extracted requirements install and smoke/tests recorded in the release directory's `VERIFICATION-REPORT.md`. Separate engine excluded. |
| Production readiness | **NOT ESTABLISHED** | Needs independent security/privacy review and substantial authentication, tenant isolation, operational, provider/data-flow and authorization gates. |

Exact logs are in the parent development workspace `verification/openai-customer-keys-dev-app-tests.log` and `verification/openai-customer-keys-dev-browser.log`. The authoritative task date is 2026-12-12; current verification output carried a sandbox date of 2026-12-16. The clock discrepancy was not reconciled; results are not backdated. See `TEST-REPORT-2026-12-12.md` for detail.

## Customer-key behavior

- `EKBI_CREDENTIAL_ENCRYPTION_KEY` is a process-level, operator-managed 32-byte URL-safe-base64 encryption key. No setting or placeholder file stores the actual master key.
- A customer key is encrypted with AES-256-GCM and associated data containing the per-tab bearer token. Only ciphertext/model metadata reside in process-memory session state; the password field is cleared after submit. No key is returned to page JavaScript or browser storage.
- A valid-key connection test invokes a fixed-host HTTPS `GET /v1/models/{model}` model lookup. It sends no report/question and does not exercise text generation, billing or retention. It is explicit; save/model change alone makes no provider request.
- Supported model IDs: `gpt-6-luna`, `gpt-6.2-sol`, `gpt-6.3-astra`. The allowlist is not proof of the current account's access.
- Key/model are tab-scoped and ephemeral. TTL expiry, session eviction, session clearing or process restart removes session references. Python does not guarantee memory zeroization; key loss/rotation prevents decryption of existing session ciphertext.
- Customer-report AI cannot use `OPENAI_API_KEY`; only a saved tab key can authorize its provider path. The operator environment fallback is retained for synthetic demo chat only. Explicit one-question opt-in is required in either chat.
- `store: false` is a request parameter, not an OpenAI retention promise. No real provider behavior/terms were tested.

## Artifact paths and boundary

- Source, tests and documentation: `ekbi-standalone-bi-customer-keys-dev-2026-12-12/`.
- Versioned app-only ZIP and its checksums, manifest, file list, release notes and verification report: separate release directory `release-v0.10.0-customer-keys-2026-12-12/` under the development workspace.
- Original candidate ZIP remains unchanged at `worktree/ekbi-agent-live-preview/artifacts/ekbi-standalone-bi-source-2026-12-12.zip`; its recorded SHA-256 is `cddeb27d3be4264a85b443892351dbb0a9398a45c3de2f0bbaaa7cf63dc99f1a` (139,409 bytes).
- Separate engine remains at `dependencies/ekbi-intelligence-agent-v0.4.1-readonly/`; it is neither edited nor bundled.

The ZIP is a source handoff, not an authorization or license grant. It requires the separate engine and is not independently runnable in an otherwise empty environment. Its existence does not authorize public sharing.

## Gates before any future shared-service/production proposal

1. Written authorization; independently verified source and separate-engine provenance.
2. Current dependency advisory scan and independent cryptographic, application security and privacy review.
3. Authenticated customer identity, authorization, verified tenant/customer key isolation, TLS and reviewed proxy/Host/Origin/CSRF design.
4. External KMS/secret lifecycle, process/container isolation, CPU/memory/storage/egress limits, monitoring, incident response, retention and recovery.
5. Authorized representative customer data, reconciliation, adversarial workbook, performance/concurrency and recovery testing on the target host.
6. OpenAI terms/provider data-flow review and explicit organizational/customer approval before any real provider use.
7. Separate written release/deployment/distribution approval.

Until these gates are separately satisfied and authorized, the candidate remains on **HOLD** for production or public release.
