import asyncio
from datetime import UTC, datetime
from time import perf_counter

import structlog
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from alpha_radar.config import Settings, get_settings
from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_contracts.shadow_rules import FRESHNESS
from alpha_radar.event_contracts.strategy import utc
from alpha_radar.event_simulator.models import SimulationBet
from alpha_radar.event_simulator.rules import frozen_assessment
from alpha_radar.event_simulator.schemas import SimulationSettings
from alpha_radar.shock_shadow import rules as shock_rules
from alpha_radar.signal_broadcast.hub import CHANNEL
from alpha_radar.signal_broadcast.schemas import (
    BroadcastEvent,
    SignalData,
    SignalMessage,
    timestamp,
)

logger = structlog.get_logger(__name__)
OpenedSignal = tuple[EventShadowSignal, SimulationBet]


def opened_message(
    signal: EventShadowSignal,
    settings: Settings,
    now: datetime,
    *,
    bet: SimulationBet | None = None,
    shock_paper: bool = False,
) -> SignalMessage | None:
    """Map a normal opening decision; caller owns the complete account risk gate."""
    if shock_paper:
        if (
            signal.version != shock_rules.VERSION
            or signal.settlement_version != shock_rules.SETTLEMENT_VERSION
            or signal.reference_source != shock_rules.INDEX_SOURCE
            or signal.settlement_source != shock_rules.INDEX_SOURCE
            or signal.direction not in ("higher", "lower")
            or utc(signal.confirmed_at) > utc(signal.generated_at)
        ):
            return None
    elif frozen_assessment(signal) is None:
        return None
    deadline = min(utc(signal.expires_at), utc(signal.confirmed_at) + FRESHNESS)
    if (
        signal.symbol not in ("BTCUSDT", "ETHUSDT")
        or signal.horizon_minutes not in (10, 30)
        or signal.result != "pending"
        or not utc(signal.generated_at) <= now < deadline
    ):
        return None
    multiplier: int | float = 1
    if bet is not None:
        doubling = SimulationSettings.model_validate(bet.settings_snapshot).doubling
        if doubling.enabled:
            value = bet.virtual_stake / doubling.initial_stake
            multiplier = int(value) if value == value.to_integral_value() else float(value)
    return SignalMessage(
        version=1,
        type="signal",
        providerId=settings.signal_broadcast_provider_id,
        data=SignalData(
            id=signal.id.hex,
            symbol=signal.symbol,
            timeframe="10m" if signal.horizon_minutes == 10 else "30m",
            direction="up" if signal.direction == "higher" else "down",
            referencePrice=format(signal.reference_price, "f"),
            score=str(signal.score),
            doublingMultiplier=multiplier,
            occurredAt=timestamp(utc(signal.generated_at)),
            expiresAt=timestamp(deadline),
        ),
    )


def prepare_opened(
    signals: list[OpenedSignal], qualified_at: datetime, *, shock_paper: bool = False
) -> tuple[BroadcastEvent, ...]:
    """Copy ORM state before commit; the publisher must never access the shared session."""
    settings = get_settings()
    if not settings.signal_broadcast_enabled or not signals:
        return ()
    events: list[BroadcastEvent] = []
    for signal, bet in signals:
        try:
            message = opened_message(
                signal, settings, qualified_at, bet=bet, shock_paper=shock_paper
            )
            if message is not None:
                events.append(
                    BroadcastEvent(
                        qualified_at=timestamp(qualified_at),
                        produced_at=timestamp(utc(signal.generated_at), microseconds=True),
                        message=message,
                    )
                )
        except ValueError:
            logger.warning("signal_broadcast_invalid_open", signal_id=signal.id.hex)
    return tuple(events)


async def publish_qualified(events: tuple[BroadcastEvent, ...]) -> None:
    if not events:
        return
    settings = get_settings()
    # No retry, durable outbox or later scan: a failure must never replay stale execution signals.
    try:
        async with Redis.from_url(  # pyright: ignore[reportUnknownMemberType]
            settings.redis_url,
            socket_connect_timeout=0.25,
            socket_timeout=0.25,
            retry=Retry(NoBackoff(), 0),
        ) as redis:
            for event in events:
                now = datetime.now(UTC)
                if not event.message.data.occurrence <= now < event.message.data.expiry:
                    continue
                started = perf_counter()
                async with asyncio.timeout(0.25):
                    relays = await redis.publish(  # pyright: ignore[reportUnknownMemberType]
                        CHANNEL, event.model_dump_json(by_alias=True)
                    )
                await logger.ainfo(
                    "signal_broadcast_published",
                    signal_id=event.message.data.id,
                    relays=relays,
                    publish_ms=round((perf_counter() - started) * 1000, 3),
                    qualified_to_publish_ms=round(
                        (
                            datetime.now(UTC) - datetime.fromisoformat(event.qualified_at)
                        ).total_seconds()
                        * 1000,
                        3,
                    ),
                )
    except (RedisError, OSError, TimeoutError, ValueError) as error:
        await logger.awarning("signal_broadcast_publish_failed", error_type=type(error).__name__)
