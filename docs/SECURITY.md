# Security and privacy notes

This is a portfolio implementation, not a third-party security audit or compliance certification. Review the controls and operational limitations below before using production data.

## Implemented controls

- **Authentication:** Argon2id password hashes; password length and rate limits; opaque random session IDs; only SHA-256 session-ID hashes are stored as lookup keys; session payloads are Fernet-encrypted in Postgres; 30-minute idle and 12-hour absolute expiry defaults; HttpOnly, SameSite=Lax cookies and Secure cookies in production.
- **Request protections:** Flask-WTF CSRF on form mutations, safe same-origin redirect validation, generic login failures, response security headers, a restrictive same-origin CSP, no-store responses, proxy-aware HTTPS handling, and route-level owner scoping.
- **Uploads:** extension allowlist (CSV, TSV, XLSX), request/body/file caps, parser limits on rows, columns, worksheets, total cells, decompressed XLSX bytes, and compression ratio; malformed or external-link workbooks are rejected. XLSX worksheet dimensions are re-read from streamed cells so inaccurate workbook metadata cannot silently truncate rows or columns. Original file bytes and parsed source rows are Fernet-encrypted before persistence.
- **Reports and AI:** report access and exports are owner-scoped; output identifiers are account-scoped HMAC pseudonyms; spreadsheet formula-leading export cells are escaped. The optional OpenAI request is sent only after a per-question consent checkbox and uses the account's customer-managed key. The payload contains aggregate metric values/status/caveats/exception counts and the user's question; source rows, raw table identifiers, filenames, and row-level data are omitted. The Responses API request sets `store: false`.
- **Retention:** uploads and reports expire 90 days after their own last access (default). Owner-scoped reads reject expired assets even before the daily deletion job runs. The UI offers keep/delete controls and a 14-day warning. Old sessions and rate events are also purged by the cron task.
- **Export safety:** CSV/XLSX cells neutralize formula-leading values, including values preceded by whitespace or control characters. All scalar report/export fields pass through the same escape helper.
- **Provider transport:** the optional OpenAI client connects only to the fixed `api.openai.com` HTTPS host and `/v1/responses` path, verifies TLS using Python's default HTTPS context, bounds response reads, disables response storage, and does not echo provider response bodies or authorization data into UI errors.

## Release security-review checks (2026-12-12)

- Manually reviewed authentication/session handling, CSRF coverage, same-origin redirect validation, upload parsing/size limits, owner-scoped access, retention behavior, export handling, and the optional provider call path.
- `pip-audit` reported no known vulnerabilities for the pinned production and development requirement files at review time. This is a point-in-time advisory check, not a guarantee against future advisories.
- Bandit application scan at medium/high severity (`bandit -q -r app -ll`) reported no findings. Tests include formula-injection cases for direct formula markers, leading whitespace, tabs/newlines, and BOM-prefixed values.
- This is still a portfolio implementation and not a third-party penetration test, production security certification, or a clearance to process regulated data.

## Data that is retained

- The encrypted original upload and encrypted parsed rows/multi-sheet tables.
- Account email, password hash, upload title/filename, table headers/mappings/inclusion settings, report aggregate snapshot, session rows, and operational rate-limit hashes.
- Customer OpenAI keys only in encrypted server-side session payloads; they are not saved to user settings in the relational schema and are removed on logout/session expiry.

Hosting-provider database encryption, snapshots, logs, and backup retention remain subject to the provider/account configuration. Application-level encryption of uploads does not mean all metadata or backups are automatically deleted at the exact second the 90-day deadline passes; the cron job removes expired database rows, while access is blocked immediately after expiry.

## Key handling

`SECRET_KEY` and `DATA_ENCRYPTION_KEY` must remain stable and private; production startup rejects either value when absent or shorter than 32 characters. Use generated high-entropy values, not memorable passphrases. The latter protects encrypted upload/session bytes and account pseudonym secrets. Losing or changing it without a controlled re-encryption procedure makes those records unreadable. The current project does not implement automated key rotation or dual-key migrations. Keep independent recovery copies and rehearse a restore.

## Operational controls still required

- Create and test database backups, restore, incident response, account deletion, monitoring, and secret rotation procedures.
- Review privacy notices, customer consent, data processing terms, jurisdiction, and retention obligations for the intended deployment.
- Monitor dependency advisories and rebuild the lockfile deliberately; the pinned package versions are the verified build baseline, not a permanent security guarantee.
- Consider email verification, account recovery, stronger abuse protection, structured audit events, centralized secret management, object storage, and a professional penetration test before broader use.
- Do not upload production/customer data to the local screenshot or synthetic demo.
