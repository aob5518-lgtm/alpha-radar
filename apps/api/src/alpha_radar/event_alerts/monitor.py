from datetime import datetime

from pydantic import BaseModel
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.config import get_settings
from alpha_radar.event_contracts.shadow_repository import ShadowRepository
from alpha_radar.event_contracts.shadow_rules import HORIZONS
from alpha_radar.event_simulator.schemas import CurrentSignal
from alpha_radar.event_simulator.views import MARKETS, snapshot


class MonitorView(BaseModel):
    signals: list[CurrentSignal]


async def monitor_snapshot(db: AsyncSession, now: datetime) -> MonitorView:
    # Reuse research snapshot validation without reading the simulation ledger.
    repo = ShadowRepository(db)
    async with Redis.from_url(get_settings().redis_url, socket_timeout=1) as redis:  # pyright: ignore[reportUnknownMemberType]
        signals = [
            await snapshot(redis, repo, symbol, horizon, now, None, [])
            for symbol in MARKETS
            for horizon in HORIZONS
        ]
    return MonitorView(signals=signals)
