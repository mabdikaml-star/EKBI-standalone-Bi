# Changelog

## 1.0.0 — 2026-12-12

- Added account registration/sign-in, encrypted server-side sessions, per-account pseudonyms, CSRF protection, response headers, rate limits, and owner-scoped routes.
- Added encrypted CSV/TSV/XLSX uploads, hostile-input caps, explicit table-role/field/grain/status mapping, source selection, deterministic reports, and CSV/XLSX/HTML exports.
- Added customer-owned OpenAI API key settings, encrypted session-only key storage, per-question consent, and aggregate-only request payloads.
- Added 90-day inactivity retention controls and cleanup command, plus a Render daily cron blueprint.
- Added the approved v1.0.0 deterministic metric engines, specification, fixtures, expected reconciliation, tests, CI workflow, and deployment/security documentation.
- Added static responsive UI assets and an end-to-end local workflow.
- Security hardening: constrained customer-keyed OpenAI transport to a fixed HTTPS endpoint; hardened every scalar CSV/XLSX export cell against formula injection; made XLSX parsing ignore unreliable worksheet dimensions rather than silently dropping source cells; added dedicated security regression tests and release security-review notes.
- Release verification: 71 automated tests pass; pinned production and development dependencies report no known vulnerabilities in the point-in-time pip-audit check; Bandit medium/high application scan is clean. Production startup now rejects missing or short encryption secrets.
