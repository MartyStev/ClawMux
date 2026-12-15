"""
ClawMux — Control-Plane API.

POST /api/v1/trigger

Fire-and-forget: an external system sends a task for a specific user.
OpenClaw receives the task and replies to the user via the regular channel
(Mattermost / proactive callback).

Authentication: `X-Api-Token` header (value from env `API_TOKEN`).

Routing: the request contains `external_user_id` as the user's external identifier.
The router looks up the DB row by (`external_user_id`, `provider`) and resolves
the provider-specific `user_id` used to connect to the target OpenClaw instance.
"""

import uuid

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from src.api.auth import require_api_token
from src.api.validation import ExternalUserId, MessageText, ProviderName, SessionKey
from src.services.mapping import (
    DEFAULT_PROVIDER,
    InstanceNotFoundError,
    UnsupportedProviderError,
)
from src.utils.tasks import fire_and_forget

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1", tags=["control-plane"])


# ── Models ────────────────────────────────────────────────────────


class TriggerRequest(BaseModel):
    external_user_id: ExternalUserId
    provider: ProviderName = DEFAULT_PROVIDER
    text: MessageText
    session_key: SessionKey | None = None  # default: "agent:main:main"


class TriggerResponse(BaseModel):
    status: str  # "sent"
    request_id: str  # UUID for tracing in logs


# ── Endpoint ─────────────────────────────────────────────────────


@router.post("/trigger", response_model=TriggerResponse, dependencies=[Depends(require_api_token)])
async def trigger(
    req: TriggerRequest,
    request: Request,
) -> TriggerResponse:
    """
    Send a task to a user in OpenClaw (fire-and-forget).

    - Accepts `external_user_id` and `provider`.
    - Router finds the correct OpenClaw instance through the DB.
    - Returns {"status": "sent"} immediately.
    - OpenClaw processes the task and replies to the user.
    - Requires an `X-Api-Token` header.
    """
    mapping = request.app.state.mapping

    request_id = str(uuid.uuid4())
    provider = req.provider.strip().lower()
    log = logger.bind(
        external_user_id=req.external_user_id,
        provider=provider,
        request_id=request_id,
    )

    # ── Resolve: external_user_id + provider → provider_user_id + InstanceInfo ──
    try:
        provider_user_id, info = await mapping.get_instance_by_external_id(
            req.external_user_id,
            provider=provider,
        )
    except UnsupportedProviderError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Provider is not enabled: {e.provider!r}",
        ) from e
    except InstanceNotFoundError as e:
        log.warning("trigger_external_user_not_found")
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No OpenClaw instance configured for external_user_id={req.external_user_id!r}",
        ) from e

    log = log.bind(provider_user_id=provider_user_id)

    # ── Dispatch to Router for processing and UI feedback ────────
    app_router = request.app.state.router

    # We pass the trigger logic to the router so it can:
    # 1. Resolve the correct session_key from the Mattermost channel
    # 2. Show a streaming placeholder ("⏳ Thinking (API task)...")
    # 3. Handle the response
    fire_and_forget(
        app_router.trigger_message(
            user_id=provider_user_id,
            external_user_id=req.external_user_id,
            info=info,
            text=req.text,
            session_key=req.session_key,
            provider=provider,
        ),
        name=f"trigger-{request_id[:8]}",
    )

    log.info(
        "trigger_dispatched",
        session_key_requested=req.session_key,
        text_len=len(req.text),
    )
    return TriggerResponse(status="sent", request_id=request_id)
