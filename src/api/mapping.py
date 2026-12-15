"""
ClawMux — Mapping Administration API.

POST /api/v1/mappings/reload

Invalidate in-memory mapping caches (identity and external_id lookups).
Used by external deployment scripts or admin operations after updating DB mappings.
Authentication: `X-Api-Token` header.
"""

import structlog
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from src.api.auth import require_api_token

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1", tags=["mappings"])


class ReloadMappingResponse(BaseModel):
    status: str
    message: str


@router.post("/mappings/reload", response_model=ReloadMappingResponse, dependencies=[Depends(require_api_token)])
async def reload_mappings(
    request: Request,
) -> ReloadMappingResponse:
    """
    Invalidate in-memory mapping caches.
    """
    mapping = getattr(request.app.state, "mapping", None)
    if mapping is not None:
        version = await mapping.reload_cache_version()
        logger.info("mapping_cache_invalidated", mapping_version=version)

    return ReloadMappingResponse(
        status="ok",
        message="mapping cache invalidated",
    )
