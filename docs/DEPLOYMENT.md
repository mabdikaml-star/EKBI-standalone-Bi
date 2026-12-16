# Deployment guide

## Before provisioning

- Use a Git repository you control and keep `.env`, database files, screenshots of customer data, and real credentials out of version control.
- The `render.yaml` Blueprint creates three resources in Singapore: a web service, a private Postgres database, and a daily retention-cleanup cron job. The selected plans are paid plans; review Render's current billing details before applying.
- The app requires stable `SECRET_KEY` and `DATA_ENCRYPTION_KEY` values. The Blueprint generates both once and shares them with the web and cron services. Store recovery copies in an approved secrets manager. Do not rotate or replace either key casually.
- The application encrypts upload bytes and parsed source rows before database storage. All retained data is still subject to the configured Postgres backup/retention behavior.

## Render Blueprint flow

1. Push the project root (the directory containing `render.yaml`) to GitHub.
2. In Render, create a Blueprint from the repository and review the proposed resources and their current prices.
3. Confirm the private Postgres inbound allow list is empty, so database access is limited to internal Render networking.
4. Apply the Blueprint. On web deploy, `preDeployCommand` runs `flask --app wsgi:app db upgrade`; then Gunicorn starts `wsgi:app` on Render's injected `$PORT`.
5. The cron service runs `flask --app wsgi:app cleanup-expired` daily at 02:00 UTC. It removes expired uploads, reports, rate-limit events, and sessions.
6. Wait for `/health` to report `{"status":"ok"}`. The check includes a database round trip.
7. Test a new account, load the synthetic demo, run a report, download CSV/XLSX/HTML, exercise retention controls, and inspect logs for errors. Do not test with real sensitive customer data until security, backup, recovery, and privacy obligations are reviewed.
8. Add a custom domain only after the Render service is healthy and HTTPS is active. The app trusts one standard proxy hop in production and enables secure cookies/HSTS.

The Blueprint is configuration only; a Render account, GitHub authorization, initial provisioning, billing approval, and production acceptance test are still required to create the public site.

## Environment variables

The Render Blueprint supplies the production values. If configuring services manually, use:

| Variable | Required | Purpose |
|---|---:|---|
| `APP_ENV` | Yes | Set `production`; enables secure cookies, proxy handling, and strict production checks. |
| `SECRET_KEY` | Yes | At least 32 characters of generated high-entropy material; Flask/CSRF key material. |
| `DATA_ENCRYPTION_KEY` | Yes | At least 32 characters of generated high-entropy material (prefer a Fernet-generated key); protects encrypted uploads, parsed tables, server sessions, and per-account pseudonym secrets. |
| `DATABASE_URL` | Yes | PostgreSQL URL; `postgres://`/`postgresql://` is normalized to psycopg 3. |
| `AUTO_CREATE_SCHEMA` | No | Production must leave false; deploy migrations instead. |
| `SESSION_TTL_MINUTES` | No | Idle session timeout; default 30. |
| `SESSION_ABSOLUTE_HOURS` | No | Absolute session lifetime; default 12. |
| `UPLOAD_MAX_BYTES` | No | Upload cap; default 20 MiB. |
| `ASSET_RETENTION_DAYS` | No | Inactivity expiry; default 90 days. |
| `RETENTION_WARNING_DAYS` | No | Warning window; default 14 days. |
| `OPENAI_MODEL` | No | Optional customer-keyed Responses API model; default `gpt-4.1-mini`. |

The app rejects production startup if `SECRET_KEY` is missing/short or `DATA_ENCRYPTION_KEY` is absent. Production startup does not call `create_all`; Alembic migrations are authoritative.

## Local deployment-equivalent smoke test

With a virtualenv and dependencies installed:

```bash
export APP_ENV=production
export SECRET_KEY='replace-with-a-local-test-secret-at-least-32-characters'
export DATA_ENCRYPTION_KEY="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
export DATABASE_URL='sqlite:///ekbi-deploy-smoke.db'
export AUTO_CREATE_SCHEMA=false
flask --app wsgi:app db upgrade
flask --app wsgi:app db current
```

Use SQLite only for local migration smoke tests. Production deployments should use the private PostgreSQL service declared in the Blueprint.

## Backups and encryption-key recovery

- Test Postgres backups and restore procedures before onboarding real customers. Restoring the DB without the matching application encryption key is not useful for encrypted upload/session content.
- Key rotation is not automated. A safe rotation requires a controlled re-encryption migration with access to the old and new keys, a verified backup, and a rollback plan; merely changing `DATA_ENCRYPTION_KEY` makes existing encrypted records unreadable.
- Do not put keys in the repository, a Docker image, Render Blueprint literals, screenshots, issue trackers, or support logs.
- The cron service shares the database and the two encryption secrets because it creates the same application. It does not send data to OpenAI.
