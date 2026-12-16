# EKBI Standalone BI Preview

**Preview build:** v0.10.0 (customer-managed keys development candidate)  
**Assessment date:** 2026-12-12 (Africa/Johannesburg)  
**Release disposition:** **HOLD** — local/source-preparation candidate only; production readiness and public distribution are not authorized or established.

This is a standalone local BI preview. It is not the EKBI Enterprise Platform, Agensi Skill / EKBI Intelligence Agent, separately provisioned analysis engine, or portfolio website. Those boundaries remain unchanged. All application edits for this work are confined to a separate development copy.

## Scope and verification status

- The v0.10.0 copy adds optional, per-tab OpenAI key entry, server-side AES-256-GCM encryption, supported-model selection, explicit connection lookup, replacement, and removal.
- The encrypted credential is held only in process memory and associated with the existing per-tab bearer session. It is cleared when the session expires/evicts or the process restarts. A supplied operator-held encryption key is required to save credentials.
- The saved API key is never returned to the browser, exposed to application page JavaScript, placed in Web Storage, logged, committed, or included in a source ZIP. The browser submits it through a native password form; the input is cleared after the server responds. This is not a guarantee of secure memory erasure.
- AI remains optional and off by default. Both chat opt-ins apply to one next question only. Customer-report AI uses only that tab's saved key and filtered metadata; it never falls back to the shared server environment key. A tab key takes precedence for optional synthetic-demo AI; otherwise the old operator-environment fallback remains synthetic-demo-only.
- The key test is an explicit `GET /v1/models/{model}` lookup. It sends no question/report data and does not test text generation. No live credential or real provider request was used in this development work.
- Current new-copy tests: **14 app tests passed** and **11 Chromium acceptance checks passed**, using synthetic fixtures and mocked provider behavior only. Independent app-only ZIP integrity, extraction, clean dependency installation and extracted-source tests are recorded in the separate release directory's `VERIFICATION-REPORT.md`. No live provider request or public service was used.

The cause verified for the original preview process's “OpenAI not configured” status was that `OPENAI_API_KEY` was absent from the inspected process environment; `OPENAI_MODEL` was also unset and no `.env` file was found in the inspected workspace scope. This establishes only that process's configuration, not the absence of a key in another secret store/account, and no account, billing, entitlement or live-connectivity check was performed.

## Product and engine boundary

The app imports the deterministic analysis engine from the separate EKBI Intelligence Agent source tree. The required engine version is **0.4.1** at a directory containing `scripts/ekbi_core/`. The engine is deliberately not copied into or bundled with this app. Set `EKBI_ENGINE_ROOT` to an authorized separately provisioned engine checkout, or provide the documented sibling path. Startup fails closed when the path/version does not match. Therefore, the app-only ZIP is not runnable in an otherwise empty environment.

## Local setup

The audited runtime is Python 3.13.18. Other Python/OS/browser combinations were not independently proven. CSV/TSV use the standard library; XLSX processing/export and authenticated credential encryption require the pinned, hashed runtime packages.

1. Put the app and separately provisioned engine in trusted local directories. Do not use an unreviewed engine.
2. Create a virtual environment and install the package set from the app manifest:

   ```bash
   python -m venv .venv
   . .venv/bin/activate
   python -m pip install --require-hashes -r /path/to/ekbi-standalone-bi/requirements.txt
   ```

3. For customer-managed keys, generate a **new** 32-byte encryption master key in a trusted terminal/secret manager and supply its URL-safe-base64 representation to the server process. This command assigns the generated output directly to the environment; do not print or commit the resulting value:

   ```bash
   export EKBI_CREDENTIAL_ENCRYPTION_KEY="$(python -c 'import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())')"
   ```

   Keep the master key outside the source tree, restrict access, and retain the same value while a server process is running. If it is unset/invalid, key entry is disabled and deterministic BI continues. If it is lost or rotated, previously encrypted tab keys cannot be opened; remove/re-enter them or restart and reconfigure. A process restart clears every tab key regardless.

4. Configure the separate engine and start on loopback:

   ```bash
   export EKBI_ENGINE_ROOT=/absolute/path/to/ekbi-intelligence-agent-v0.4.1
   python /path/to/ekbi-standalone-bi/server.py --host 127.0.0.1 --port 8080
   ```

   Open `http://127.0.0.1:8080/`. The optional `OPENAI_API_KEY`/`OPENAI_MODEL` environment fallback is for the synthetic demo chat only; customer-report AI will not use it. Do not paste an actual key into chat or a shell command line. If a real key is configured later, enter it only into the local app's password field after confirming the encryption setting; it will be sent directly to the server and not returned.

The Arena trusted preview proxy needs `0.0.0.0`; that binding is not a general deployment recipe. This HTTP server has no user authentication, TLS termination, account identity, or cross-customer authorization. Do not expose it to an untrusted LAN, public network, or shared service. See `docs/DEPLOYMENT.md` and `docs/SECURITY-AUDIT-2026-12-12.md`.

## What it does

- Provides a synthetic wholesale/distribution dashboard and report-grounded Q&A.
- Inspects CSV, TSV and XLSX files, then requires explicit table roles, field mappings, business definitions, same-file reselection and four acknowledgements before calculating a separate customer-data report.
- Answers customer-report questions from the deterministic engine and the current confirmed report; optional charts come only from report segments. This is not a general uploaded-data chatbot.
- Exports aggregate CSV, XLSX and self-contained HTML reports. Raw uploaded rows and source files are not exported; PDF is unsupported.
- Optionally requests AI prose after a one-question opt-in. Deterministic BI calculations and report evidence remain authoritative. Provider terms apply; `store: false` is not a provider-retention guarantee.

## Credential lifecycle and limits

The credential-encryption key is server-side; customer API keys are encrypted with AES-256-GCM and associated data tied to the tab token before storage. Only ciphertext is stored in the `PreviewSession`. The server decrypts a key transiently only for an explicit model lookup or opted-in provider request. The settings API exposes key presence/decryptability and model, never the key or ciphertext. The submitted form body is not logged; the request logger allowlists routes and omits bodies.

These controls do **not** create authenticated customer identity or account-level isolation. The session token remains a bearer token. Keys/ciphertext are process-memory-only and Python does not guarantee secure zeroization. Do not use this design for shared/multi-tenant hosting or claim production readiness.

Other preview limits include 20 files/request, 25 MiB/file, 40 MiB combined file bytes, bounded workbook/row/output sizes, one concurrent file-processing request, and a cooperative 60-second processing deadline. These are not hard OS CPU/memory limits.

## Documentation and tests

- `docs/DEPLOYMENT.md` — secure configuration and local-only operation.
- `docs/SECURITY-AUDIT-2026-12-12.md` — root cause, threat boundary, residual risks and production gates.
- `docs/FEATURES-AND-LIMITATIONS-2026-12-12.md` — supported behaviors and scope.
- `docs/TEST-REPORT-2026-12-12.md` — exact test outcomes, mocked/live distinction and verification procedure.
- `docs/RELEASE-READINESS-2026-12-12.md` — separate source-release and service-readiness decisions.

Run app-local tests with `pytest`; browser acceptance requires Playwright/Chromium. Tests use only synthetic fixtures and mock credentials/provider transport. No live API call is performed by the test suite.

No license grant or permission to publish, upload, deploy, push to GitHub, distribute, sell or submit this project is implied. The separate engine remains excluded unless separately authorized.
