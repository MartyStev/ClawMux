"""
ClawMux — FastAPI Application.

Entry point for the WebSocket Router service.
Manages lifecycle of all components:
  - Mattermost WS listener
  - OpenClaw WS connection pool
  - PostgreSQL connection
  - Idle cleanup task
"""

import asyncio

# ── Structured Logging Setup ─────────────────────────────────────
import logging
from contextlib import asynccontextmanager

import structlog
import uvicorn
from fastapi import FastAPI
from prometheus_client import make_asgi_app

from src.api.auth import MetricsGuard
from src.api.bitrix import router as bitrix_router
from src.api.body_limit import BodySizeLimitMiddleware
from src.api.mapping import router as mapping_router
from src.api.mm_action import router as mm_action_router
from src.api.notify import router as notify_router
from src.api.teams import router as teams_router
from src.api.trigger import router as trigger_router
from src.core.config import settings
from src.core.database import dispose_engine
from src.core.security import enforce_security_settings
from src.router import Router
from src.services.bitrix import BitrixAdapter
from src.services.chat_adapter import ProviderRegistry
from src.services.mapping import MappingStorage
from src.services.mattermost import MattermostClient
from src.services.slack import SlackAdapter
from src.services.teams import TeamsAdapter
from src.services.telegram import TelegramAdapter
from src.services.vk_teams import VkTeamsAdapter
from src.services.ws_manager import WSConnectionManager
from src.utils.health import health_router, init_health
from src.utils.log_redaction import RedactQuerySecretsFilter
from src.utils.tasks import drain_background_tasks, start_supervised_listeners

_log_level_int = getattr(logging, settings.log_level.upper(), logging.INFO)

structlog.configure(
    processors=[
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.StackInfoRenderer(),
        structlog.dev.set_exc_info,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.dev.ConsoleRenderer() if settings.log_level == "DEBUG" else structlog.processors.JSONRenderer(),
    ],
    wrapper_class=structlog.make_filtering_bound_logger(_log_level_int),
    context_class=dict,
    logger_factory=structlog.PrintLoggerFactory(),
    cache_logger_on_first_use=True,
)

logger = structlog.get_logger(__name__)

# ?secret= / ?secure= are the only way some integrations can authenticate; keep them out of access logs
logging.getLogger("uvicorn.access").addFilter(RedactQuerySecretsFilter())


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan — startup and shutdown."""

    logger.info(
        "starting",
        mattermost_enabled=settings.enable_mattermost,
        telegram_enabled=settings.enable_telegram,
        bitrix_enabled=settings.enable_bitrix,
        idle_timeout_sec=settings.ws_idle_timeout_sec,
    )

    enforce_security_settings()

    # ── Initialize components ─────────────────────────────────────
    mapping = MappingStorage()
    registry = ProviderRegistry()

    # Register enabled chat adapters
    if settings.enable_mattermost and settings.mattermost_token:
        mm_adapter = MattermostClient()
        registry.register(mm_adapter)

    if settings.enable_telegram and settings.telegram_bot_token:
        tg_adapter = TelegramAdapter(bot_token=settings.telegram_bot_token)
        registry.register(tg_adapter)

    if settings.enable_bitrix and settings.bitrix_webhook_url:
        bx_adapter = BitrixAdapter(
            webhook_url=settings.bitrix_webhook_url,
            bot_id=settings.bitrix_bot_id,
        )
        registry.register(bx_adapter)

    if settings.enable_slack and settings.slack_bot_token and settings.slack_app_token:
        slack_adapter = SlackAdapter(
            bot_token=settings.slack_bot_token,
            app_token=settings.slack_app_token,
        )
        registry.register(slack_adapter)

    if settings.enable_vk_teams and settings.vk_teams_bot_token:
        vk_adapter = VkTeamsAdapter(
            bot_token=settings.vk_teams_bot_token,
            api_url=settings.vk_teams_api_url,
        )
        registry.register(vk_adapter)

    if settings.enable_teams and settings.teams_app_id:
        teams_adapter = TeamsAdapter(
            app_id=settings.teams_app_id,
            app_password=settings.teams_app_password,
        )
        registry.register(teams_adapter)

    ws_manager = WSConnectionManager(mapping=mapping)
    await ws_manager.start()
    router = Router(mapping=mapping, ws_manager=ws_manager, providers=registry)
    ws_manager.set_proactive_handler(router.handle_proactive)

    # Expose shared components for API endpoints
    app.state.ws_manager = ws_manager
    app.state.mapping = mapping
    app.state.router = router
    app.state.registry = registry
    app.state.mattermost = router.mattermost

    # Inject WS manager and provider registry into health checks
    init_health(ws_manager, mattermost=router.mattermost, providers=registry)

    # Start background listener loops for registered adapters
    listener_tasks = start_supervised_listeners(registry.all(), router.handle_event)

    logger.info("started_ok", active_providers=list(registry.supported_providers()))

    yield

    # ── Shutdown ──────────────────────────────────────────────
    logger.info("shutting_down")

    for adapter in registry.all():
        await adapter.stop()

    for t in listener_tasks:
        t.cancel()
    if listener_tasks:
        await asyncio.gather(*listener_tasks, return_exceptions=True)

    # Let in-flight message handlers finish before their WS/DB resources go away.
    await drain_background_tasks(timeout=settings.shutdown_drain_timeout_sec)
    await ws_manager.close_all()
    await dispose_engine()

    logger.info("shutdown_complete")


# ── FastAPI App ──────────────────────────────────────────────────
app = FastAPI(
    title="ClawMux",
    description="Multi-channel AI router for OpenClaw instances (Mattermost, Telegram, Bitrix24, Slack, VK Teams, Teams)",
    version="4.0.0",
    lifespan=lifespan,
)

app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_body_bytes)

# Health endpoints
app.include_router(health_router)

# Control-plane API
app.include_router(trigger_router)
app.include_router(notify_router)
app.include_router(mapping_router)

# Multi-channel webhooks
app.include_router(mm_action_router)
app.include_router(bitrix_router)
app.include_router(teams_router)

# Prometheus metrics endpoint
app.mount("/metrics", MetricsGuard(make_asgi_app()))


if __name__ == "__main__":
    uvicorn.run(
        "src.main:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
    )
