# Security Policy

## Reporting a Vulnerability

If you discover a security issue in ClawMux, please report it so the maintainers can investigate and fix it quickly.

Preferred reporting process:

1. Open a GitHub issue titled `SECURITY: <short description>`.
2. Include a brief summary of the issue, the affected version, and steps to reproduce it.
3. Avoid posting sensitive data (passwords, tokens, keys) directly in the issue body.

If you need a private disclosure channel, open the issue and request private communication; the maintainers will respond with a secure way to share sensitive details.

## What to include

- A short description of the vulnerability.
- The version or commit SHA of ClawMux you are using.
- Exact steps to reproduce the issue, if available.
- Any relevant logs or error output.

## Response

Maintainers will aim to acknowledge the report promptly and track remediation openly when possible.

## Security best practices

- Do not share credentials, API tokens, or private keys in public issues.
- If you are unsure whether a report is sensitive, ask for a private communication channel after opening the issue.

## Hardening (production checklist)

Inbound channels and stored secrets are protected as follows — configure all of these before exposing ClawMux publicly:

| Surface | Control | Env var |
|---|---|---|
| `POST /api/v1/trigger`, `/notify`, `/mappings/reload` | Constant-time `X-Api-Token` check (non-ASCII safe); empty token = endpoint disabled; failed attempts are throttled per client (429); text and identifiers are length-bounded and bodies capped at 1 MiB (413). Use a token of at least 32 characters | `API_TOKEN`, `AUTH_MAX_FAILURES`, `AUTH_FAILURE_WINDOW_SEC`, `MAX_REQUEST_BODY_BYTES` |
| `POST /api/v1/teams/messages` | Bot Framework JWT verification (signature via Microsoft JWKS, `aud`, `iss`, expiry) + HTTPS host whitelist for `serviceUrl` so the adapter's Bearer token is never sent to an untrusted host (anti-SSRF) | `TEAMS_APP_ID`, `TEAMS_JWT_AUDIENCE`, `TEAMS_JWKS_URLS`, `TEAMS_ALLOWED_ISSUERS`, `TEAMS_ALLOWED_SERVICE_URL_HOSTS` |
| `POST /api/v1/bitrix/event` | Shared webhook secret (`auth.access_token` or `?secure=`), constant-time compare; empty secret = endpoint disabled | `BITRIX_INBOUND_SECRET` |
| `POST /api/v1/mm/action` | Shared secret via `X-MM-Action-Secret` header or `?secret=` in the callback URL registered in Mattermost; empty secret = endpoint disabled | `MM_ACTION_SHARED_SECRET` |
| OpenClaw device credentials in PostgreSQL (`private_key_b64`, `device_token`, `gateway_token`) | Encrypted at rest with Fernet (rotation via `MultiFernet`); transparent read/write via SQLAlchemy; plaintext rows can be refused once migrated | `CREDENTIAL_ENCRYPTION_KEYS` / `CREDENTIAL_ENCRYPTION_KEY`, `CREDENTIAL_ALLOW_PLAINTEXT` |
| Auto-provisioning | Only allowlisted identities can create instances; optional global instance cap; failures show users a generic message | `PROVISIONING_ALLOWLIST`, `PROVISIONING_MAX_INSTANCES` |
| OpenClaw instance URL | Re-validated against a host allowlist right before every connect, so a tampered DB row cannot redirect device/gateway tokens | `PROVISIONING_ALLOWED_INSTANCE_HOSTS` |
| `/metrics`, `/health/detail` | Require the API token (`X-Api-Token` or `Authorization: Bearer`); `/health` and `/health/ready` stay open and never include internal error text; `OBSERVABILITY_PUBLIC=true` opens the first two for trusted networks | `API_TOKEN`, `OBSERVABILITY_PUBLIC` |
| Access logs | Secret query params (`secret`, `secure`, `access_token`, `token`, `api_key`) are masked in the uvicorn access log | — |
| Container | Image runs as uid 10001 with a read-only application directory; `docker-compose.prod.yml` requires `POSTGRES_PASSWORD` and `MM_ADMIN_PASSWORD`; the dev compose defaults are for local use only | `CLAWMUX_UID`, `CLAWMUX_GID`, `POSTGRES_PASSWORD`, `MM_ADMIN_PASSWORD` |
| Downloaded attachments | File mode is configurable instead of a fixed world-writable `0666` | `ATTACHMENT_FILE_MODE` |
| Whole configuration | `STRICT_SECURITY=true` refuses to start (and to store plaintext) while any of the above is missing or weak; otherwise each gap is logged as a warning | `STRICT_SECURITY` |

To enable credential encryption on an existing database:

1. Generate a key: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
2. Set `CREDENTIAL_ENCRYPTION_KEY` in the environment.
3. Run `python scripts/encrypt_existing_credentials.py --dry-run`, then without `--dry-run`.

Plaintext rows written before the rollout remain readable, so the migration can happen without downtime. Once the script has run, set `CREDENTIAL_ALLOW_PLAINTEXT=false` so a plaintext row injected into the database is rejected.

To rotate the key (back up the database first):

1. Put the new key **first** in `CREDENTIAL_ENCRYPTION_KEYS` and keep the old one after it: `new,old`.
2. Restart, then run `python scripts/encrypt_existing_credentials.py --rotate` (use `--dry-run` first).
3. Remove the old key. Rows still encrypted under it become unreadable, so make sure step 2 reported nothing left to rotate.

Note: Fernet does not bind a ciphertext to its row or column, so an attacker with database write access could swap encrypted values between rows. Treat write access to the `instance` table as equivalent to control of the instances.

Behind a reverse proxy, run uvicorn with `--proxy-headers --forwarded-allow-ips=<proxy ip>` so failed-auth throttling keys on the real client address instead of the proxy.

Notes for the container deployment:

- The router runs as uid/gid 10001 by default. On Linux the `/configs` bind mount must be writable by that uid (`chown 10001:10001 <dir>`), or set `CLAWMUX_UID`/`CLAWMUX_GID` to the owner of the volume. Use `ATTACHMENT_FILE_MODE=664` when the router and the OpenClaw containers share a gid, so downloaded files do not need to be world-writable.
- Changing `POSTGRES_PASSWORD` does not change the password of an already initialised `postgres_data` volume: run `ALTER USER router PASSWORD '...'` or recreate the volume.
- The Mattermost image in the compose files is `mattermost-preview` (a demo image). Do not use it as a production chat server.
- For Prometheus, scrape `/metrics` with `authorization: { credentials: <API_TOKEN> }` (it is sent as `Authorization: Bearer`).
