# Security and privacy review — EKBI standalone BI preview v0.10.0

**Assessment date:** 2026-12-12 (Africa/Johannesburg)  
**Application:** isolated `ekbi-standalone-bi-customer-keys-dev-2026-12-12` development copy · build label 0.10.0  
**Scope:** app source, encrypted per-tab key flow, declared runtime dependencies, API/unit tests, mocked Chromium acceptance, and app-only release preparation. The separate analysis engine remains read-only and is not bundled.  
**Data/credentials:** synthetic business fixtures and explicitly labeled nonfunctional test strings only. No real API key was available or used; no OpenAI request, customer data, public service, upload, or production endpoint was used.

## Executive assessment

**Outcome: local-preview controls implemented and mocked tests passing; NOT CLEARED for shared/public/production use.** This review confirms a server-side encrypted key path and request/consent boundaries in the code and tests. It is not an independent penetration test, cryptographic review, vulnerability scan, provider-retention review, or proof that the application is free of defects.

The service remains an unauthenticated Python `ThreadingHTTPServer`. The existing per-tab session token is a bearer value, not a customer identity. Encryption and session scoping do **not** establish cross-customer authorization or multi-tenant isolation. Use only on loopback/trusted local preview. Do not deploy as a shared service or claim production readiness.

## Verified root cause and assumptions

The original preview read `OPENAI_API_KEY` and `OPENAI_MODEL` only from its server-process environment. `OPENAI_API_KEY` was absent in the inspected process; `OPENAI_MODEL` was also absent; no `.env` file was found in the inspected workspace scope. This is the verified cause of that process's “not configured” status. It does not prove there is no key in another secret manager/environment/account. No OpenAI login, project entitlement, billing, model access or live connection was checked.

Assumptions/limits:

- OpenAI keys are opaque bounded printable-ASCII strings (16–512 chars); no fixed key prefix is assumed. The server rejects controls and does not send a key on save.
- The AES-256-GCM master key is exactly 32 random bytes represented as canonical URL-safe base64 and injected as `EKBI_CREDENTIAL_ENCRYPTION_KEY`. Missing/invalid configuration prevents key storage. Master-key loss/rotation makes already encrypted values undecryptable; a process restart clears all sessions/keys.
- Key bytes/ciphertext are held in Python process memory only. Python cannot promise secure zeroization, and this application does not control swap, crash dumps, host memory inspection, or the operator's secret manager.
- The default customer key is per existing tab session only. This is **not** identity, account ownership, tenant authorization, or shared-service isolation. Anyone with the bearer session token can act within that session's current capabilities.
- The model list is a code allowlist based on official public documentation reviewed for `gpt-6-luna`, `gpt-6.2-sol` and `gpt-6.3-astra`; the allowlist is not evidence that a given OpenAI project is entitled to use any of them.

## Customer-managed key design and controls

1. **Entry path:** the browser uses an HTML `type=password` native same-origin form targeted at a restricted hidden iframe. App page JavaScript does not read or serialize the key value; the server responds with a fixed status code only, then the page clears the input. The key is not placed in Web Storage, URL, markup after submit, API response, report/chat payload, GitHub, or ZIP. This does not control browser extensions/password managers or process-level inspection.
2. **Encryption:** `credential_vault.py` uses AES-GCM from the pinned `cryptography` package, a fresh 96-bit nonce, and authenticated associated data containing a versioned purpose string plus the per-tab bearer token. The ciphertext is stored in a `PreviewSession` field marked `repr=False`; the clear key is not stored in session data. Decryption occurs transiently only when explicitly testing a model lookup or after an eligible one-question AI opt-in. No database/file persistence is present.
3. **Lifecycle:** per-session ciphertext/model is discarded by TTL expiry, session eviction, session-store clear, or process restart. Test coverage verifies per-session separation, correct-token decryption, wrong-token/tamper failure, expiry and new-store absence.
4. **Settings API:** `/api/ai/settings` returns only booleans, encryption status, selected model and the allowed model IDs. It never returns key/ciphertext. Key save/replace uses the form endpoint; remove clears the encrypted field. Responses and request logs are tested not to contain the test credential.
5. **Connection test:** the explicit button performs a fixed-host HTTPS `GET /v1/models/{model}` lookup, refuses redirects, caps response/time, and returns sanitized status codes. It sends no BI question/report; it is not a text-generation request. **No real connection test was run.**
6. **Provider routing:** customer-report AI exclusively uses this tab's saved customer key and model. It never falls back to `OPENAI_API_KEY`. If a tab key is present, it takes precedence for synthetic-demo AI; without one, the existing optional server-environment fallback is synthetic-demo-only. Both chats require a fresh, one-question opt-in. Customer-report provider context remains filtered to the current question and calculation metadata; report numbers, rows, headers, filenames, previous chat and report actions remain excluded. Deterministic answers remain authoritative.
7. **Logging:** request body, form values and headers are not logged. `log_message` uses a route allowlist and omits queries/bodies. Provider error bodies/exceptions are not returned to browser or logged. API error messages expose only bounded statuses/types.
8. **Default-off:** no key was present in inspected environment. Missing encryption/key configuration leaves deterministic BI available and AI off. Saving a key makes no provider call; the user must explicitly press Test or opt in for a question.

`store: false` is sent for Responses requests but is not a provider-retention guarantee. Provider processing/retention, service terms, account access and permitted data handling remain unverified.

## Other controls observed

- **Input/request parsing:** Host forms are allowlisted; ambiguous framing is rejected; request line/header/body deadlines and length caps apply. Multipart parts/header sizes, path basenames, extensions, file totals, workbook expansion, rows/tables/columns and output rows are bounded. Upload work is serialized and handler threads capped.
- **Upload handling:** only CSV/TSV/XLSX; request-scoped temporary files; request references cleared in `finally`. A keyed HMAC fingerprint supports file reselection without retaining source bytes. This is not secure erasure or OS-level sandboxing.
- **Session separation:** random bearer token, in-memory state with idle TTL and bounded conversation/session counts. It isolates tabs, not people. Session data can disappear on expiry, eviction, process restart or clear.
- **Browser responses:** `Cache-Control: no-store`, `nosniff`, no-referrer, restrictive Permissions Policy, same-origin CSP with inline scripts retained for the current self-contained UI. Browser acceptance recorded no third-party browser requests and zero page errors.
- **Exports:** handlers read the session's aggregate report only; no source upload is reopened. CSV formula-like text is neutralized unless finite numeric, XLSX text is written as text, and HTML output escapes data and uses a restrictive embedded policy. Business names/headers/aggregates may still be sensitive.
- **Dependency boundary:** app requires external engine version 0.4.1 and fails closed on mismatch. The engine is not bundled. Runtime dependencies are pinned/hash-checked; pinning is not vulnerability clearance.

## Findings and residual risks

| ID | Severity / status | Finding and required handling |
|---|---|---|
| SEC-01 | **High if network-exposed · open by design** | No login, user identity, TLS termination or customer/tenant authorization is provided. Tab tokens are bearer capabilities. Keep to loopback/trusted preview only. Shared/public service is not suitable. Before any new hosting proposal, implement and independently review authentication/TLS/authorization and isolation. |
| SEC-02 | **High · not a production credential-isolation boundary** | Customer keys are AES-GCM encrypted and scoped to a bearer tab token in one process, but any party able to use that token can request opted-in AI actions. There is no authenticated customer principal or cross-tenant boundary; do not represent tabs as customers or keys as isolated between authenticated customers. |
| SEC-03 | **Medium · external processing unverified** | One-question AI opt-in can send the question plus permitted synthetic/report context to OpenAI. The customer data filter is application-side, not a provider guarantee. No live request, terms/legal review, provider retention test, or real key verification occurred. Keep opt-in off unless the operator separately authorizes external processing. |
| SEC-04 | **Medium · scan not run** | The install has pinned/hash-checked runtime dependencies and `pip check` is run during release verification. A current advisory database scan (`pip-audit`/equivalent) was not run. CVE/advisory status is **unknown**, not “clean.” |
| SEC-05 | **Medium · residual resource risk** | App size/row/concurrency limits are not hard OS CPU/memory quotas; cooperative deadlines cannot force-stop every parser operation. No untrusted/adversarial shared workload. |
| SEC-06 | **Medium · master-key lifecycle** | The operator-held `EKBI_CREDENTIAL_ENCRYPTION_KEY` must be protected and stable for the running process. Loss/rotation invalidates stored ciphertext; changing process settings while sessions persist can make keys unusable. No external KMS or rotation protocol is provided. |
| SEC-07 | **Low/Medium · residual browser/host boundary** | Same-origin CSP/Host behavior and a session token protect the intended local workflow; no general production proxy, user-login, cookie session, CSRF/Origin framework or remote network threat model exists. Reassess if host/proxy/embed/auth changes. |
| SEC-08 | **Low · memory erasure/retention** | Expiry/restart removes references but is not secure zeroization; temporary storage, swap, crash dumps and backups are host concerns. Avoid regulated/secure-erasure use without additional host controls. |
| SEC-09 | **Medium · engine/source provenance** | The app ZIP excludes the separately maintained v0.4.1 engine. Provision that component separately and verify its provenance. The ZIP alone cannot run. |

No reproduced critical/high code defect was confirmed in the tested paths; that is not a vulnerability-free claim. No public security scan, penetration test, red-team exercise, authenticated deployment test, or live provider test is claimed.

## Verification performed

- App-local API/unit suite: **14 passed**. This includes settings API secrecy, save/replace/remove, per-session isolation, TTL, authenticated encryption/tamper/AAD checks, fail-closed behavior without the master key, mocked model lookup, per-tab-key precedence, no shared-key fallback for customer reports, and the existing customer-report deterministic/privacy tests.
- Chromium synthetic acceptance: **11 checks passed**, with zero page errors and zero external browser requests. It exercises the password-form UI, a mocked model lookup, one-question opt-in, mocked filtered customer provider context, report separation, refresh/fresh-thread behavior, layout, retry and aggregate CSV export.
- Mocked credentials are fixed nonfunctional test strings with no external transport. The connection-test and Responses transports are monkeypatched; no API key or external request is used.
- Runtime packages are installed from pinned, hashed `requirements.txt`. `pip check` is recorded in the release verification report; it is not an advisory scan.
- Independent ZIP extraction/install/startup and deterministic/mocked workflows are reported separately in `docs/TEST-REPORT-2026-12-12.md` after final archive verification.

The runner/server emitted a date of **2026-12-16** in current logs even though the authoritative task date is **2026-12-12**. This clock discrepancy is unresolved; results are reported as observed, not backdated.

## Required gates before any future shared-service/production proposal

1. Written authorization; separately verified engine and source/dependency provenance.
2. Current advisory scan and independent application, cryptography, security and privacy review.
3. Authenticated customer identity, strong authorization and verified customer/tenant key isolation; supported TLS/proxy/Host/Origin/CSRF design.
4. KMS/secret-management and key lifecycle/rotation design, process/container isolation, CPU/memory/file-system/egress controls, retention/recovery, monitoring and incident response.
5. Authorized representative customer tests, workbook/adversarial inputs, reconciliation, concurrency and recovery tests on the target host.
6. Provider terms/data-flow review and explicit customer/organizational approval for any real API usage.
7. Separate written release/distribution approval. This review performed no publication, upload or deployment.
