# Verification record

## Local acceptance run

- `python -m compileall -q app tests migrations` — passed.
- `python -m pytest tests -q` — **71 passed** across 12 test modules.
- `python -m pip check` — no broken requirements found.
- `pip-audit -r requirements-prod.txt` and `pip-audit -r requirements.txt` — no known vulnerabilities reported for the pinned production and development dependencies at review time.
- Bandit application scan at medium/high severity (`bandit -q -r app -ll`) — no findings.
- Security review hardened CSV/XLSX export cells against formula prefixes after leading whitespace/control characters, and constrained the optional OpenAI request to a fixed HTTPS host/path with bounded response reads and non-echoing provider errors.
- Fresh SQLite migration smoke — `flask db upgrade`, `flask db current` (revision `01e7be588bd1`, head), and `flask db check` (“No new upgrade operations detected”) all passed with production-mode schema creation disabled.
- Flask/Gunicorn startup and `/health` database probe — passed locally.
- Pytest end-to-end route tests cover owner-scoped report access plus CSV, XLSX, and HTML exports.
- Headless Chromium workflow — passed account registration, CSV upload, browser-generated mapping controls, synthetic demo load, multi-source analysis, report rendering, metric search/status filtering, and dashboard rendering. No JavaScript or console errors remained after adding the local SVG favicon.
- Render Blueprint YAML — parsed successfully; contains the web service, private Postgres database, shared secret group, and daily cleanup cron service.
- Screenshots captured with synthetic data at `screenshots/ekbi-standalone-bi-demo-report.png` and `screenshots/ekbi-standalone-bi-demo-workspace.png`.

## Scope and non-claims

- Tests run locally in the repository's pinned Python 3.13 environment. They are not a substitute for the GitHub Actions run after pushing to a user's repository.
- The automated metric suite asserts major approved reconciliation outcomes and edge cases; the full expected-results document remains the human review oracle for the versioned fixture catalogue.
- No external OpenAI request is made by tests; the HTTP client is stubbed. A valid customer API key and API quota are required to test the optional provider call end to end.
- No Render account was connected and no public production deployment was provisioned from this workspace. The Render YAML was structurally parsed and migration/CLI commands were exercised locally, but actual Render Blueprint validation/provisioning, managed PostgreSQL networking, HTTPS, billing, backups, and production smoke testing remain deployment steps.
- Migration smoke used SQLite, not the managed Render PostgreSQL service.
- Screenshots are captured from local synthetic demo data, not customer data or a production service.
