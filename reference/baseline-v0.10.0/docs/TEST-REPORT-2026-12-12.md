# Test and verification report — EKBI standalone BI preview v0.10.0

**Authoritative task date:** 2026-12-12 (Africa/Johannesburg)  
**Candidate:** `0.10.0-development-candidate` · **required engine:** EKBI Intelligence Agent `0.4.1` (separate, read-only copy)  
**Development copy:** `ekbi-standalone-bi-customer-keys-dev-2026-12-12/`  
**Test data:** synthetic business fixtures and nonfunctional, clearly labeled mock credentials only. No real customer records, live provider request, or production endpoint was used.  
**Clock caveat:** verification commands in this continuation emitted `2026-12-16` timestamps; historical baseline logs contain earlier timestamps. The sandbox clock discrepancy was not reconciled. Outcomes are reported as actually observed and are not backdated to the authoritative task date.

## Results

| Verification | Result | Scope and evidence |
|---|---:|---|
| App-local unit/API suite | **14 passed** in 4.29 s | Development copy `tests/`; uses the separate engine v0.4.1 and synthetic report fixture. Covers customer-report chat, credential encryption/session lifecycle, settings save/test/remove, encryption-not-configured fail-closed behavior, model selection, model lookup, and no operator-key fallback for customer reports. Mocked provider transport only. Log: `verification/openai-customer-keys-dev-app-tests.log`. |
| Chromium browser acceptance | **PASS · 11 checks** | `tests/browser_acceptance.py`, synthetic uploads and mocked provider behavior. Includes per-tab key save/mock model lookup, 320px layouts, 1440×700 composer, chart/report Q&A, confirmation/reconciliation, report separation, one-question mocked AI context, thread restoration/reset, retry and aggregate CSV export. Zero browser page errors and zero external browser requests. Log: `verification/openai-customer-keys-dev-browser.log`. |
| AES-GCM/key boundary | **PASS · mocked/local tests** | 256-bit key configuration validation, random-nonce authenticated encryption, session-token associated data, wrong-session/tamper failure, no plaintext in session repr/settings/form response/log, TTL/restart clearing, key replacement/removal, selected-model state and encryption-off fail-closed behavior. No real credential used. |
| Provider-routing and model lookup | **PASS · mocked only** | `GET /v1/models/{model}` fixed-host request shape and sanitized failures are asserted with a stub transport; no BI payload is submitted. Customer-report provider path has no operator-key fallback; a saved tab key/model is used transiently. Synthetic demo's existing environment fallback remains synthetic-only. No live OpenAI request. |
| Python/JavaScript syntax | **PASS** | App sources and ZIP builder parse/compile; extracted inline browser JavaScript passes `node --check`. |
| Runtime dependency consistency | **PASS** | Pinned/hash-checked runtime environment: `pip check` reported “No broken requirements found.” This is not a vulnerability/advisory scan. Versions observed: openpyxl 3.1.5, et-xmlfile 2.0.0, defusedxml 0.7.1, cryptography 51.0.1, cffi 2.0.0, pycparser 2.23. |
| Source ZIP | **App-only archive verification required in external release evidence** | Versioned ZIP, file allowlist, CRC/content/path/secret-pattern checks and extracted clean-install smoke test are recorded in the separate release directory's `VERIFICATION-REPORT.md` and manifest. ZIP excludes the separate engine. Distribution was not performed. |

## Browser acceptance checks

All 11 reported checks were true:

1. Per-tab customer key is saved encrypted and explicit mocked connection test succeeds.
2. Chat actions fit a 320 px viewport.
3. “Ask” CTA reveals the composer at 1440×700.
4. Monthly chart has no unrequested category mix.
5. Inventory masking limits are disclosed.
6. Failed question can be retried without duplication.
7. Confirmed customer report is separate and reconciles.
8. Customer-report Q&A uses filtered, mocked AI context.
9. Customer conversation restores and New thread starts fresh context.
10. Customer-report assistant fits a 320 px viewport.
11. Customer CSV export reconciles and omits source identifiers.

The acceptance run used only local synthetic input. Browser network instrumentation recorded `external_requests: []`; page errors were `[]`.

## Reproduction

From the app development copy, using the already configured local verification environment:

```bash
BASE=/path/to/verification-environment-with-pytest-and-playwright
env -u OPENAI_API_KEY -u OPENAI_MODEL -u EKBI_CREDENTIAL_ENCRYPTION_KEY \
  EKBI_ENGINE_ROOT=/path/to/ekbi-intelligence-agent-v0.4.1-readonly \
  PYTHONDONTWRITEBYTECODE=1 "$BASE/.venv/bin/python" -m pytest \
  -p no:cacheprovider -o addopts='' -q tests

env -u OPENAI_API_KEY -u OPENAI_MODEL -u EKBI_CREDENTIAL_ENCRYPTION_KEY \
  EKBI_ENGINE_ROOT=/path/to/ekbi-intelligence-agent-v0.4.1-readonly \
  PYTHONDONTWRITEBYTECODE=1 "$BASE/.venv/bin/python" tests/browser_acceptance.py
```

The verification environment includes test-only `pytest` and Playwright/Chromium tooling in addition to the shipped runtime dependencies. The test environment is separate from the app-only runtime manifest. Mock provider transports are replaced before requests; tests make no live OpenAI calls.

## Not run / not established

- Live OpenAI connectivity, real customer/operator credentials, account model entitlement, billing, provider processing/retention, or legal/terms review.
- Independent cryptographic/penetration/privacy assessment, a current CVE/advisory scan, or any zero-vulnerabilities claim.
- Production authentication, TLS, general reverse-proxy configuration, multitenant controls, host/container resource isolation, or public deployment.
- Real customer data, maximum-size/adversarial workbook testing, hard memory/CPU guarantees, or production concurrency/capacity.
- Provenance approval for the separate engine. The preview fails closed unless engine v0.4.1 is supplied; the app-only ZIP requires that separate runtime component.

A passing suite is development evidence, not production clearance, deployment approval, or distribution authorization. The overall release decision remains **HOLD**.
