import asyncio
from datetime import UTC, datetime

import structlog

from alpha_radar.config import get_settings
from alpha_radar.db.session import async_session_factory, engine
from alpha_radar.event_reviews.ai_reports import config_ready, generate, scheduled_day
from alpha_radar.event_reviews.periods import Period
from alpha_radar.event_reviews.repository import session_for
from alpha_radar.worker import app

logger = structlog.get_logger(__name__)


async def scheduled_review(period: Period) -> str:
    settings = get_settings()
    if not (settings.event_simulator_enabled and settings.event_signal_shadow_enabled):
        return "simulator_disabled"
    if not config_ready():
        return "provider_disabled"
    day = scheduled_day(period, datetime.now(UTC))
    if day is None:
        return "outside_schedule"
    try:
        async with async_session_factory() as db:
            run = await session_for(db, None)
            if run is None:
                return "no_session"
            result = await generate(db, run.id, period, day, expected_attempt=None)
            await logger.ainfo("paper_ai_review", period=period, day=day.isoformat(), result=result)
            return result
    finally:
        await engine.dispose()


@app.task(  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    name="alpha_radar.event_reviews.generate",
    soft_time_limit=50,
    time_limit=55,
    acks_late=False,
    ignore_result=True,
)
def review_task(period: Period) -> str:
    return asyncio.run(scheduled_review(period))
