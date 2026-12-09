"""Freeze pre-confirmation index observations for the ten-minute prospective comparison."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.event_contracts.shadow_schemas import HourPathObservation
from alpha_radar.event_contracts.strategy import utc
from alpha_radar.market_data.constants import MarketInterval
from alpha_radar.market_data.models import MarketCandle

MINUTE = timedelta(minutes=1)


async def observe_hour_path(
    db: AsyncSession,
    instrument: UUID,
    confirmed: datetime,
    known_at: datetime,
) -> HourPathObservation:
    anchor = datetime.fromtimestamp(int((confirmed - MINUTE).timestamp()) // 300 * 300, UTC)
    begin = anchor - 61 * MINUTE
    candle = MarketCandle
    rows = (
        (
            await db.execute(
                select(candle.open_time, candle.close_time, candle.close)
                .where(
                    candle.market_instrument_id == instrument,
                    candle.provider == "binance_index",
                    candle.interval == MarketInterval.ONE_MINUTE,
                    candle.is_closed.is_(True),
                    candle.open_time >= begin,
                    candle.open_time < anchor,
                    candle.ingested_at <= known_at,
                )
                .order_by(candle.open_time)
            )
        )
        .tuples()
        .all()
    )
    observation = HourPathObservation(
        anchor=anchor, observed_at=datetime.now(UTC), closes=(), efficiency=None, group="unknown"
    )
    if len(rows) != 61 or any(
        utc(o) != begin + i * MINUTE or utc(c) != utc(o) + MINUTE or price <= 0
        for i, (o, c, price) in enumerate(rows)
    ):
        return observation
    closes = tuple(row[2] for row in rows[::5])
    path = sum(abs(b - a) for a, b in zip(closes, closes[1:], strict=False))
    er = abs(closes[-1] - closes[0]) / path if path else Decimal(0)
    observation.closes = closes
    observation.efficiency = er
    observation.group = (
        "oneway" if er >= Decimal(".55") else ("middle" if er >= Decimal(".30") else "choppy")
    )
    return observation
