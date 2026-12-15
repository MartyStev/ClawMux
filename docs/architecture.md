# Architecture Guide

ClawMux is designed as a lightweight multi-user router for OpenClaw workspaces.

## High-level architecture

```text
Mattermost WS/HTTP
      │
      ▼
  ClawMux Router
      ├─ MappingStorage (PostgreSQL)
      ├─ WSConnectionManager (persistent OpenClaw WS)
      ├─ Router core (message and proactive delivery)
      ├─ Control-Plane API (/api/v1/trigger, /api/v1/notify)
      └─ FileManager (attachments/media sync)
      │
      ▼
OpenClaw instances (one per user mapping)
```

## Components

### Routing core

- Accepts incoming Mattermost events and external control-plane requests.
- Resolves user identity via `provider` + `provider_user_id`.
- Uses user mapping to route messages to the correct OpenClaw workspace.

### MappingStorage

- Stores `app_user`, `user_identity`, `user_instance`, and `user_channel` entries in PostgreSQL.
- Ensures each external user is mapped to only one OpenClaw instance.
- Instance lookups are cached per-process but version-checked against the
  `mapping_state` singleton row: every mutation bumps the global version in the
  same transaction. Other replicas see the change within `MAPPING_VERSION_TTL_SEC`.
  Live WebSocket sends also verify the assignment under the user send lock.
  `MAPPING_CACHE_TTL_SEC` only bounds staleness of direct external DB edits
  (also bustable via `POST /api/v1/mappings/reload`).
- Persists the last known channel per identity (`remember_channel` / `get_channel`),
  so proactive delivery survives restarts and works across replicas.
- Persists long-poll cursors per polling provider in `poll_cursor`
  (Telegram offset, VK Teams lastEventId), so a restart does not re-request
  the provider's buffered update backlog and re-deliver old messages.
  The same transaction records pending events in `poll_inbox`. Workers claim
  batches with expiring leases and delete processed messages.

### WSConnectionManager

- Maintains persistent WebSocket connections to OpenClaw instances.
- Reconnects automatically on failure and drains idle connections
  (cleanup loop started via `await ws_manager.start()` in the app lifespan).
- One `idempotencyKey` per logical send (reused on reconnect-retry) and
  per-user send serialization prevent duplicate message processing.
- Matches streaming and final events to the acknowledged run ID (the
  idempotency key before acknowledgement) and verifies the session when supplied.
  Late answers use the original channel. Notifications retain the provider.

### FileManager

- Proxies attachments and media between chat platforms and OpenClaw instances.
- Downloads files from Mattermost and Telegram via their bot APIs and from Microsoft Teams
  (Bot Framework `downloadUrl` / connector attachment endpoints, with the
  serviceUrl host allowlist) into the user's `workspace/downloads/` folder on
  the shared volume. Replies can include files in Mattermost and Telegram.
  Slack, Bitrix24 and VK Teams display an unsupported-upload notice without local paths.
- Teams outbound files use the file-consent flow: the bot posts a
  `FileConsentCard` per file, the user's acceptance (`fileConsent/invoke`)
  triggers a PUT of the bytes to the one-time OneDrive `uploadUrl`, and a
  `file.info` card renders the file in the chat. Requires `"supportsFiles":
  true` in the Teams app manifest; group/channel file delivery needs Graph
  API access and is not implemented.

### Control-plane API

- `POST /api/v1/trigger` for async task triggers.
- `POST /api/v1/notify` for proactive Mattermost notifications.
- Protected by `X-Api-Token` authentication.

## Isolation model

- One OpenClaw instance per user mapping.
- No shared chat state between users.
- Single bot channel in Mattermost for all inbound messages.
- Instance URLs and internal routing remain hidden behind the ClawMux service.

## Security and observability

- Keep API tokens and database credentials out of source control.
- Use `requirements.lock` for deterministic dependency installs.
- Monitor health and metrics for WebSocket connectivity and active mappings.
