# Local deployment and credential-configuration guide

**Scope:** trusted local preview only. This guide does not authorize public or production deployment. No service was publicly deployed.

## 1. Prerequisites and application boundary

- The audited runtime is Python **3.13.18**. Other Python versions/platforms are not independently acceptance-tested.
- Install the extracted app source in a trusted directory. Its runtime packages are pinned and SHA-256 hashed in `requirements.txt`; use a virtual environment:

  ```bash
  python -m venv .venv-ekbi-preview
  . .venv-ekbi-preview/bin/activate
  python -m pip install --require-hashes -r <app-directory>/requirements.txt
  ```

- The app requires the separately maintained EKBI deterministic engine **v0.4.1**, at a directory containing `scripts/ekbi_core/`. It is intentionally not copied into or packaged with this app. Set `EKBI_ENGINE_ROOT` to a separately authorized, provenance-verified engine checkout. Startup fails closed if it is missing or the version differs.
- Test-only packages (`pytest`, Playwright and Chromium) are not app runtime dependencies. Do not install them on a runtime host without a separate need.
- `.env.example` contains blank variable names only. The app does **not** auto-load `.env`; a blank/example file does not configure a service. Do not place secrets in this repository or archive.

The app-only source ZIP does not include the separate engine and cannot run by itself in an otherwise empty environment. Do not install an arbitrary engine or package from an unreviewed index.

## 2. Configure per-tab credential encryption

Customer-managed keys require a process-level `EKBI_CREDENTIAL_ENCRYPTION_KEY`: canonical URL-safe base64 of exactly 32 random bytes. It is the server's AES-256-GCM master key, not an OpenAI credential. Generate it locally and keep it in a trusted secret manager/environment setting. Example for a trusted Bash terminal:

```bash
export EKBI_CREDENTIAL_ENCRYPTION_KEY="$(python -c 'import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())')"
```

The generated value is assigned to the environment rather than echoed. Do not copy it into source, a browser, a chat, a command argument, a screenshot, or a ZIP. For a persistent local service, use an OS secret store or a file owned by the service account with restrictive permissions (for example, mode `0600`) and configure the service manager to inject it. Do not commit that file. The application does not read an `.env` file automatically.

On Windows PowerShell, the same pattern is:

```powershell
$env:EKBI_CREDENTIAL_ENCRYPTION_KEY = (python -c "import base64,secrets;print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())")
```

Keep the same master key while the process is running. If it is lost/changed, previously encrypted values cannot be decrypted. Restarting the process clears all per-tab keys and sessions regardless, so users must re-enter their OpenAI keys after restart. Python object removal is not secure memory zeroization.

If encryption is unconfigured or invalid, the server still supports deterministic BI, but the UI disables saving customer-managed API keys. The key is never written to a file/database; only AES-256-GCM ciphertext is retained in the active in-process `PreviewSession`, associated with that tab's token as authenticated data. The session idle TTL is 30 minutes; session eviction, expiry or server restart discards it.

## 3. Start on loopback

```bash
export EKBI_ENGINE_ROOT=/absolute/path/to/ekbi-intelligence-agent-v0.4.1
python <app-directory>/server.py --host 127.0.0.1 --port 8080
```

Open `http://127.0.0.1:8080/`. Stop with Ctrl-C. Health output at `/api/health` reports versions and capability metadata; it does not prove an OpenAI key is valid or a provider is reachable. Per-tab state at `/api/ai/settings` reports only key-presence/decryptability, model choices, and encryption readiness; it never returns the key or ciphertext.

The Arena preview proxy uses a trusted host and requires the server to bind to `0.0.0.0` within that preview environment. That is not a general deployment recipe. The application has no login, TLS termination, customer identity, account management, or cross-customer authorization. Do not expose it to a public network, untrusted LAN, or shared service. The existing `X-EKBI-Session` value is a bearer token that scopes one browser tab only.

## 4. Enter, replace, test, and remove an OpenAI key

1. Start the local preview with `EKBI_CREDENTIAL_ENCRYPTION_KEY` set.
2. In the app's **Optional · add an OpenAI API key for this tab** panel, choose one of the built-in supported models and enter the key in the password field.
3. Select **Save or replace key & model**. This uses a same-origin native password form; app JavaScript does not read the key field, and the server's HTML status response includes only a fixed result code. The field is cleared after the server responds. Saving is local-only and makes no OpenAI call.
4. Select **Test connection** only if you explicitly want a live provider lookup. It performs `GET https://api.openai.com/v1/models/{model}` using the saved key, and checks that the returned model ID matches. It sends no customer question, report, or BI data. Success means that OpenAI recognized the key/model lookup; it does **not** test a text-generation/Responses request, account billing, terms, or retention.
5. To change models without replacing the key, leave the key field blank, select a model, and save. To replace the key, enter the new key and save; the old ciphertext is overwritten only after the new key passes local format/encryption checks. To remove it, select **Remove saved key**. No key is shown or returned.

The allowlisted model IDs are `gpt-6-luna`, `gpt-6.2-sol`, and `gpt-6.3-astra`. The first and latter model pages, and the OpenAI model retrieval reference, identify these as API models for Responses / model lookup; the latest model documentation is linked below. The model list does **not** guarantee entitlement or availability for a particular OpenAI project/account. The connection lookup is the only in-product availability test and is user-initiated. No live key or request was used during development or test runs.

- [GPT-6 Luna model documentation](https://developers.openai.com/api/docs/models/gpt-6-luna)
- [GPT-6.2 Sol model documentation](https://developers.openai.com/api/docs/models/gpt-6.2-sol)
- [GPT-6.3 Astra model documentation](https://developers.openai.com/api/docs/models/gpt-6.3-astra)
- [Retrieve model API reference](https://developers.openai.com/api/reference/resources/models/methods/retrieve/)

`OPENAI_API_KEY` and optional `OPENAI_MODEL` environment variables remain an operator-provided fallback for the synthetic demo chat only. Customer-report AI **never** falls back to that shared environment key. A saved per-tab key takes precedence for synthetic-demo AI; if no key is saved for the tab, the pre-existing server fallback remains synthetic-demo-only.

OpenAI use remains off until the user checks a fresh **next question only** opt-in. In the synthetic demo, that question and bounded synthetic-report context may be sent. In customer-report Q&A, only that question and filtered calculation metadata may be sent; KPI values, rows, headers, filenames, prior chat and report actions are excluded by the current app code. Sensitive-input filtering is heuristic, not a privacy guarantee. `store: false` is a request parameter, not a provider-retention guarantee. Review OpenAI terms and authorize any real data flow before use. Do not send an actual key in public chat or a support request.

## 5. Root cause, assumptions, and facts not established

The inspected original preview read `OPENAI_API_KEY` and `OPENAI_MODEL` only from the server process environment. `OPENAI_API_KEY` was absent from the inspected process; `OPENAI_MODEL` was absent and no `.env` file was found within the inspected workspace scope. This is the verified cause of that process's unconfigured status. It does **not** prove that a credential is absent from another secret manager, environment, or OpenAI account. No account access, billing check, project entitlement, real credential, live network call, or provider retention check was performed.

Implementation assumptions and limits:

- OpenAI keys are treated as opaque bounded printable-ASCII tokens; code does not require a particular `sk-` prefix.
- Encryption configuration is a canonical URL-safe-base64 encoding of 32 random bytes. A wrong/missing master key prevents decryption; the server fails closed for that saved key.
- The pre-existing per-tab token is a high-entropy bearer value. It is not authenticated customer identity or a safe shared-service authorization boundary.
- Python immutable strings/bytes, process memory, swap, crash dumps, OS temporary storage, and operator-level environment management cannot be guaranteed to be securely erased by this app.
- One process owns session memory. Multi-process/load-balanced deployment, cross-tab key sharing, persistence, password-manager behavior, and production operations are not supported/verified.

## 6. Input, resource, and data handling

The preview accepts CSV, TSV and `.xlsx` only. It applies bounded file/body/workbook/row/output caps, a 32-handler cap, one concurrent file-processing request and a cooperative 60-second row-processing deadline. These are application guards, not hard OS CPU/memory quotas or tested capacity guarantees.

Uploads are staged in request-scoped temporary directories and removed after processing. Per-tab inspection metadata, clarification answers, aggregate customer report, transcript, encrypted API key and selected model are process-memory-only. Session keys clear on 30-minute idle expiry/eviction or process restart; Python cleanup does not guarantee secure erasure. The app is not a general uploaded-data chatbot and offers no PDF or source-file export.

## 7. No production/public deployment

**Production readiness is not established. Do not publish or expose this service publicly.** A production proposal would require separate explicit authorization, engine/dependency provenance, authentication, TLS and proxy review, customer/tenant authorization, CSRF/Origin policy, OS/container CPU/memory/storage/egress controls, monitoring/incident response/retention/recovery procedures, current advisory scanning, independent security/privacy review, authorized customer-data testing, and formal release approval.
