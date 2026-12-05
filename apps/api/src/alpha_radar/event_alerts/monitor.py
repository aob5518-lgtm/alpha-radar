from collections.abc import Sequence
from datetime import datetime

from pydantic import BaseModel, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.config import get_settings
from alpha_radar.event_alerts.early_warning import (
    ConfirmedSignal,
    MonitorSignal,
    project,
    unavailable,
)
from alpha_radar.event_alerts.models import SignalAlert
from alpha_radar.event_alerts.service import alert_query, alerts_enabled, reference_expiry
from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_contracts.shadow_repository import ShadowRepository
from alpha_radar.event_contracts.shadow_rules import HORIZONS, SYMBOLS, VERSION, snapshot_key
from alpha_radar.event_contracts.shadow_schemas import ShadowAssessment, ShadowResponse
from alpha_radar.event_contracts.strategy import utc


class MonitorView(BaseModel):
    server_now: datetime
    signals: list[MonitorSignal]


async def read_sample(redis: Redis, key: str) -> ShadowResponse | None:
    try:
        raw = await redis.get(key)
        return ShadowResponse.model_validate_json(raw) if isinstance(raw, str | bytes) else None
    except (RedisError, ValidationError):
        return None


async def read_monitor(db: AsyncSession, redis: Redis, now: datetime) -> MonitorView:
    repo = ShadowRepository(db)
    slots: list[MonitorSignal] = []
    ready = alerts_enabled()
    active: Sequence[tuple[SignalAlert, EventShadowSignal]] = (
        (
            await db.execute(
                alert_query()
                .where(SignalAlert.expires_at > now)
                .order_by(EventShadowSignal.generated_at.desc(), EventShadowSignal.id)
            )
        )
        .tuples()
        .all()
        if ready
        else []
    )
    for symbol in SYMBOLS:
        instrument = await repo.instrument(symbol=symbol)
        for horizon in HORIZONS:
            sample = (
                await read_sample(redis, snapshot_key(instrument.id, horizon))
                if instrument
                else None
            )
            view = unavailable(symbol, horizon, ShadowAssessment(reason="warming_up"))
            if sample and instrument:
                if (
                    sample.asset_id != instrument.asset_id
                    or sample.market_instrument_id != instrument.id
                    or sample.symbol != instrument.base_currency
                    or sample.horizon_minutes != horizon
                ):
                    view = unavailable(
                        symbol, horizon, ShadowAssessment(reason="identity_mismatch")
                    )
                else:
                    view = project(symbol, sample, now)
                    if view.warning and await db.scalar(
                        select(EventShadowSignal.id).where(
                            EventShadowSignal.market_instrument_id == instrument.id,
                            EventShadowSignal.version == VERSION,
                            EventShadowSignal.horizon_minutes == horizon,
                            EventShadowSignal.episode_at == view.warning.episode_at,
                            EventShadowSignal.direction == view.warning.direction,
                        )
                    ):
                        view = project(symbol, sample, now, seen_episode=True)
            for alert, signal in active:
                direction = signal.direction
                if (
                    instrument is not None
                    and signal.market_instrument_id == instrument.id
                    and signal.asset_id == instrument.asset_id
                    and signal.symbol == symbol
                    and signal.horizon_minutes == horizon
                    and (direction == "higher" or direction == "lower")
                    and (expiry := reference_expiry(signal, now, allow_ordinary=True)) is not None
                    and (deadline := min(expiry, utc(alert.expires_at))) > now
                ):
                    view.confirmed = ConfirmedSignal(
                        signal_id=signal.id,
                        symbol=signal.symbol,
                        horizon_minutes=horizon,
                        direction=direction,
                        score=signal.score,
                        confirmed_at=utc(signal.confirmed_at),
                        expires_at=deadline,
                    )
                    # Do not expose an actionable preparation alert for this slot.
                    view.warning = None
                    break
            slots.append(view)
    return MonitorView(server_now=now, signals=slots)


async def monitor_snapshot(db: AsyncSession, now: datetime) -> MonitorView:
    async with Redis.from_url(get_settings().redis_url, socket_timeout=1) as redis:  # pyright: ignore[reportUnknownMemberType]
        return await read_monitor(db, redis, now)
