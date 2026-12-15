"""
ClawMux — Notification API.

POST /api/v1/notify

Send a system message directly to a user in Mattermost.
"""

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from src.api.auth import require_api_token
from src.api.validation import ExternalUserId, MessageText, ProviderName
from src.services.mapping import (
    DEFAULT_PROVIDER,
    InstanceNotFoundError,
    UnsupportedProviderError,
)
from src.utils.tasks import fire_and_forget

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1", tags=["control-plane"])


# ── Models ────────────────────────────────────────────────────────


class NotifyRequest(BaseModel):
    external_user_id: ExternalUserId
    provider: ProviderName = DEFAULT_PROVIDER
    text: MessageText


class NotifyResponse(BaseModel):
    status: str


@router.post("/notify", response_model=NotifyResponse, dependencies=[Depends(require_api_token)])
async def notify(
    req: NotifyRequest,
    request: Request,
) -> NotifyResponse:
    """
    Send a system notification directly to a user in Mattermost.
    Finds the user's identity by external_user_id + provider.
    """
    provider = req.provider.strip().lower()
    log = logger.bind(external_user_id=req.external_user_id, provider=provider)

    mapping = request.app.state.mapping
    app_router = request.app.state.router

    try:
        provider_user_id, _ = await mapping.get_instance_by_external_id(
            req.external_user_id,
            provider=provider,
        )
    except UnsupportedProviderError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Provider is not enabled: {e.provider!r}",
        ) from e
    except InstanceNotFoundError as e:
        log.warning("notify_external_user_not_found")
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No mapping for external_user_id={req.external_user_id!r}",
        ) from e

    log = log.bind(provider_user_id=provider_user_id)

    # Launch the send task in the background without blocking the API response
    fire_and_forget(
        app_router.handle_proactive(
            user_id=provider_user_id,
            external_user_id=req.external_user_id,
            text=req.text,
            provider=provider,
        ),
        name=f"notify-{provider_user_id[:8]}",
    )

    log.info("notify_dispatched", text_len=len(req.text))
    return NotifyResponse(status="sent")
