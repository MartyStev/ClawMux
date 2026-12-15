# Deployment Guide

This guide covers the main deployment options for ClawMux.

## Docker Compose

The easiest way to run ClawMux is with Docker Compose.

```bash
docker compose up -d --build
```

This will build the service container and start it with the configuration from `.env`.

### Environment variables

Copy `.env.example` to `.env` and update the values:

- `DATABASE_URL`
- `MATTERMOST_URL`, `MATTERMOST_TOKEN`, `MATTERMOST_BOT_USERNAME`
- `API_TOKEN` — control-plane secret (`X-Api-Token`)
- `OPENCLAW_CONFIGS_PATH` — host path mounted at `/configs` for workspaces

Optional channels (set `ENABLE_*=true` plus their tokens): Telegram, Slack,
VK Teams, Bitrix24, Microsoft Teams, Dify fallback. See `.env.example` for
the full list.

### Required secrets for exposed endpoints

| Variable | Purpose | If empty |
|---|---|---|
| `API_TOKEN` | Protects `/api/v1/trigger` and `/api/v1/notify` | endpoints reject all requests |
| `CREDENTIAL_ENCRYPTION_KEY` | Fernet-encrypts OpenClaw private keys/tokens at rest in PostgreSQL | credentials stored as plaintext (dev only; startup logs a warning) |
| `BITRIX_INBOUND_SECRET` | Verifies inbound events to `/api/v1/bitrix/event` | endpoint disabled |
| `MM_ACTION_SHARED_SECRET` | Verifies `/api/v1/mm/action` callbacks from Mattermost | endpoint disabled |

Generate strong values:

```bash
# Fernet key for credential encryption
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

# Any of the remaining secrets
openssl rand -hex 32
```

If the database already contains instances (plaintext credentials), run the
one-shot encryption script once after setting `CREDENTIAL_ENCRYPTION_KEY`
(`--dry-run` first to preview):

```bash
python scripts/encrypt_existing_credentials.py --dry-run
python scripts/encrypt_existing_credentials.py
```

Already-encrypted rows are skipped, so re-running is safe.

### Database migrations

Migrations run automatically on container start (`docker/entrypoint.sh`
executes `alembic upgrade head` before uvicorn). For local runs execute them
manually before starting the app. Revision `005` adds `poll_inbox` and
`006` adds `provision_reservation`. Stop older polling workers before switching
to the new version. Drain pending deliveries before downgrading below `005`.

Telegram and VK Teams persist normalized messages alongside the cursor until
processing completes. A worker renews its 90-second lease every 30 seconds.
After a crash the next worker can resume expired deliveries with the same
OpenClaw idempotency key. A crash between posting to chat and recording
completion can still duplicate a reply. Configure credential encryption to
encrypt queued messages too. Run the rotation script with both keys available
before removing the previous key.

Provisioning reserves capacity across replicas before calling the external
orchestrator. The orchestrator should honor the `Idempotency-Key` header for
retries. Provider IDs may be up to 128 characters. If `provider:user_id`
exceeds 64 characters, ClawMux uses its SHA-256 hex digest as the internal
and default external ID. The original provider ID remains in `user_identity`.

### Health check

Verify the service is running:

```bash
curl http://localhost:8060/health          # liveness
curl http://localhost:8060/health/ready    # readiness (DB + channel adapters)
```

## Local Python deployment

For local development without Docker:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.lock
alembic upgrade head
python -m src.main
```

This runs the service directly in Python using the same configuration from `.env`.

## Production considerations

- Run behind a reverse proxy or load balancer.
- Use a managed PostgreSQL instance for reliable storage.
- Store secrets in a secure vault or environment management system.
- Configure logging and metrics collection to monitor OpenClaw WS activity.
- Use GitHub Actions or another CI/CD pipeline to validate changes before deploy.

## Capacity and tuning

- **Database connections.** Each process keeps `DB_POOL_SIZE` connections and may open `DB_MAX_OVERFLOW` more under load. Keep `replicas x (DB_POOL_SIZE + DB_MAX_OVERFLOW)` below Postgres `max_connections`; behind PgBouncer in transaction mode set `DB_PGBOUNCER=true`.
- **Timeouts.** `DB_STATEMENT_TIMEOUT_MS` and `DB_IDLE_IN_TRANSACTION_TIMEOUT_MS` are applied as server-side settings on every session, so a stuck query or an abandoned transaction cannot hold a pooled connection indefinitely.
- **Backpressure.** `MAX_CONCURRENT_MESSAGES` bounds how many messages are processed at once; a burst beyond it waits (the log shows `message_waiting_for_capacity`) instead of exhausting the pool and the OpenClaw sockets.
- **Multiple replicas.** A mapping change made by one replica reaches the others within `MAPPING_VERSION_TTL_SEC` (default 1 s). Changes made through the same replica, and `POST /api/v1/mappings/reload`, apply immediately.
