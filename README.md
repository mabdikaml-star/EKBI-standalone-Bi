Live Application

Try EKBI Standalone BI: https://ekbi-standalone-bi.ethiodeploy.app/
Live demo if the first site doesnt work:https://ekbi-standalone-bi.ethiodeploy.xyz/

Note: The free hosting plan may take up to 30 seconds to wake up after inactivity.
# EKBI Standalone BI — v1.0.0

An independent, upload-driven business intelligence application for customer-provided operational data. The analytical engine is deterministic and versioned; every metric retains a status, calculation basis, lineage, and caveats. Optional AI is a separate, customer-keyed explanation layer and never replaces the deterministic report.

> **Release state:** this project includes an interactive Flask application, a live local preview, a Render Blueprint, database migrations, automated tests, synthetic demo data, and a GitHub Actions test workflow. No GitHub repository has been published and Render has not been provisioned from this workspace; a public production URL therefore does not exist yet. The screenshot under `screenshots/` is from the local application, not a production deployment.

![Synthetic demo report screenshot](screenshots/ekbi-standalone-bi-demo-report.png)

## What it does

- Account registration and sign-in; Argon2 password hashes and opaque, encrypted server-side sessions.
- CSV, TSV, and XLSX uploads (20 MiB default cap), encrypted at the application layer before database storage.
- Multi-table role assignment, exact-header field mapping, row-grain confirmation, and explicit eligible-status selection.
- Deterministic sales, inventory, supplier/PO, expense/budget, side-by-side comparison, and optional simplified operating-result metrics.
- Reports with complete/partial/unavailable states, caveats, exceptions, lineage, masked group labels, metric search/filtering, and CSV/XLSX/HTML exports.
- Synthetic fixture demo; it uses clearly labelled demo uploads and never mixes them silently with a customer's source files.
- Optional OpenAI Responses API questions using the customer's own key. The key is stored only in the encrypted server-side session; the outbound metric context excludes source rows, filenames, source IDs, and row-level values. The user must consent for each question.
- 90-day inactivity retention, a 14-day warning, customer keep/delete controls, and a daily Render cleanup job.
- Render Postgres, web-service, migration, health-check, and cron-job configuration; GitHub Actions test workflow.

## Application Screenshots

### 1. Workspace Overview
![EKBI Workspace Overview](ekbi-01-workspace-overview.png)

### 2. File Uploads
![EKBI File Uploads](ekbi-02-file-uploads.png)

### 3. Analysis Setup
![EKBI Analysis Setup](ekbi-03-analysis-setup.png)

## Quick start

Requirements: CPython 3.13, `pip`, and a browser.

```bash
python3.13 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp .env.example .env
```

Load the development environment and apply migrations:

```bash
set -a
. ./.env
set +a
flask --app wsgi:app db upgrade
```

Start the application:

```bash
flask --app wsgi:app run --host 0.0.0.0 --port 5000
```

Open `http://127.0.0.1:5000`. If running in a hosted workspace, bind to `0.0.0.0` and open the generated preview URL. `.env` is ignored by Git; never commit real keys. By default, local storage uses SQLite under Flask's `instance/` directory. Production uses Render Postgres.

## Tests and checks

```bash
python -m compileall -q app tests migrations
python -m pytest tests -q
```

The **71-test** suite covers metric engines, reconciliation cases, parsers, security boundaries, account/upload ownership, the upload → mapping → analysis → report/export workflow, retention, demo data, OpenAI payload minimization, formula-injection regression cases, and migration/deployment behavior. Pinned production and development dependencies passed the point-in-time `pip-audit` check, and the application Bandit medium/high scan is clean. See [`docs/TESTING.md`](docs/TESTING.md) for the final recorded results and limitations.

## Render deployment

1. Push this repository to a GitHub repository you control.
2. In Render, create a new Blueprint deployment from that repository and select `render.yaml`.
3. Review the generated web, Postgres, and daily cron resources and their plans/charges before applying.
4. Render generates `SECRET_KEY` and `DATA_ENCRYPTION_KEY` in the shared environment group. Keep both stable and back them up in an approved secrets manager.
5. The web service runs Alembic migrations before startup, binds to Render's `$PORT`, and exposes `/health`. The database's inbound allow list is private-only.
6. After the first successful deploy, test account registration, a synthetic demo, uploads, mapping, analysis, exports, retention, and the Render logs.

See [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) for a detailed checklist. Creating a Blueprint file is not the same as provisioning or testing the production service; connect your own GitHub/Render accounts to obtain the live public URL.

## Metric governance

The approved metric catalogue and formulas are in [`specification/v1.0.0/METRIC-SPECIFICATION-v1.0.0.md`](specification/v1.0.0/METRIC-SPECIFICATION-v1.0.0.md). Fixture-level expected results are in [`specification/v1.0.0/RECONCILIATION-EXPECTED-RESULTS-v1.0.0.md`](specification/v1.0.0/RECONCILIATION-EXPECTED-RESULTS-v1.0.0.md). Missing, invalid, unmatched, unresolved, or unconfirmed inputs are not silently treated as zero. No FX conversion, tax-rate inference, speculative join, forecast, causal claim, weighted score, stockout label, or complete-P&L claim is made.

The operating-result label is deliberately constrained to **Simplified operating result before non-operating items and tax** and is withheld unless period, currency, tax basis, scope, and component coverage align.

## Repository map

```text
app/                 Flask routes, models, sessions, storage, UI, and analysis engine
app/static/          First-party responsive CSS and browser-side mapping/report controls
app/templates/       Server-rendered pages and standalone HTML report export
migrations/          Alembic schema history; applied before production startup
specification/       Versioned metric rules, reconciliation oracle, and synthetic fixtures
reference/           Preserved historical baseline; not used as the live application
screenshots/         Local UI screenshot included with the submission artifact
tests/               Engine, privacy, parser, security, and end-to-end workflow tests
render.yaml          Render web service, private Postgres, environment group, and cron job
wsgi.py              WSGI entry point
```

## Limitations to disclose

- No production service has been provisioned or connected to a domain from this workspace.
- Account email/password recovery is not configured; this is a portfolio build, not a fully operated identity service.
- Customer-managed OpenAI usage can incur charges on the customer's OpenAI account; the API key must have API access/billing enabled.
- Data encryption keys are not automatically rotated. Losing the key makes application-encrypted uploads, parsed tables, sessions, and pseudonym secrets unreadable.
- Application uploads are stored in Postgres rather than object storage; capacity and backup policies must be sized for expected customer files.
- The metric engine is not an accounting system, audit opinion, tax tool, forecasting engine, or substitute for finance review.

## License

No open-source license is included. Add a license only after selecting the intended reuse terms.
