import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI

from alpha_radar.api.router import api_router
from alpha_radar.config import get_settings
from alpha_radar.db.session import engine
from alpha_radar.errors import register_error_handlers
from alpha_radar.logging import configure_logging
from alpha_radar.middleware import request_logging_middleware
from alpha_radar.signal_broadcast.hub import BroadcastHub

settings = get_settings()
configure_logging(settings.log_level)
logger = structlog.get_logger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    current_settings = get_settings()
    hub = BroadcastHub(current_settings) if current_settings.signal_broadcast_enabled else None
    _app.state.signal_broadcast = hub
    if hub:
        hub.start()
    await logger.ainfo("application_started", environment=settings.app_env)
    from alpha_radar.shock_shadow.live import supervise

    task = (
        asyncio.create_task(supervise())
        if settings.event_shock_paper_enabled and settings.event_simulator_enabled
        else None
    )
    try:
        yield
    finally:
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if hub:
            await hub.stop()
        await engine.dispose()
    await logger.ainfo("application_stopped")


def create_app() -> FastAPI:
    application = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)
    application.middleware("http")(request_logging_middleware)
    register_error_handlers(application)
    application.include_router(api_router)
    return application


app = create_app()
