from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

import structlog
from sqlalchemy import Table, select, tuple_
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from alpha_radar.market_data.constants import MarketInterval
from alpha_radar.market_data.models import (
    InstrumentStatus,
    InstrumentType,
    MarketCandle,
    MarketInstrument,
    MarketQuote,
)

logger = structlog.get_logger(__name__)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class MarketDataRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_instrument(self, instrument_id: UUID) -> MarketInstrument | None:
        query = (
            select(MarketInstrument)
            .where(MarketInstrument.id == instrument_id)
            .options(selectinload(MarketInstrument.asset))
        )
        return (await self.session.scalars(query)).one_or_none()

    async def get_instrument_by_provider_identity(
        self, provider: str, provider_instrument_id: str
    ) -> MarketInstrument | None:
        query = select(MarketInstrument).where(
            MarketInstrument.provider == provider,
            MarketInstrument.provider_instrument_id == provider_instrument_id,
        )
        return (await self.session.scalars(query)).one_or_none()

    async def list_active_instruments(
        self, provider: str, instrument_type: InstrumentType | None = None
    ) -> list[MarketInstrument]:
        filters = [
            MarketInstrument.provider == provider,
            MarketInstrument.status == InstrumentStatus.ACTIVE,
        ]
        if instrument_type is not None:
            filters.append(MarketInstrument.instrument_type == instrument_type)
        query = (
            select(MarketInstrument)
            .where(*filters)
            .options(selectinload(MarketInstrument.asset))
            .order_by(MarketInstrument.provider_instrument_id.asc())
        )
        return list((await self.session.scalars(query)).all())

    async def get_preferred_instrument(self, asset_id: UUID) -> MarketInstrument | None:
        query = (
            select(MarketInstrument)
            .where(
                MarketInstrument.asset_id == asset_id,
                MarketInstrument.provider != "binance_index",
                MarketInstrument.status == InstrumentStatus.ACTIVE,
            )
            .order_by(
                MarketInstrument.provider.asc(),
                MarketInstrument.provider_instrument_id.asc(),
            )
            .options(selectinload(MarketInstrument.asset))
            .limit(1)
        )
        return (await self.session.scalars(query)).first()

    async def get_instrument_for_history(
        self, asset_id: UUID, interval: MarketInterval
    ) -> MarketInstrument | None:
        query = (
            select(MarketInstrument)
            .join(
                MarketCandle,
                MarketCandle.market_instrument_id == MarketInstrument.id,
            )
            .where(
                MarketInstrument.asset_id == asset_id,
                MarketInstrument.provider != "binance_index",
                MarketInstrument.status == InstrumentStatus.ACTIVE,
                MarketCandle.interval == interval,
            )
            .order_by(MarketCandle.open_time.desc(), MarketInstrument.provider.asc())
            .options(selectinload(MarketInstrument.asset))
            .limit(1)
        )
        return (await self.session.scalars(query)).first()

    async def add_quote(self, quote: MarketQuote) -> MarketQuote:
        self.session.add(quote)
        await self.session.commit()
        await self.session.refresh(quote)
        return quote

    async def latest_quote(self, asset_id: UUID) -> MarketQuote | None:
        query = (
            select(MarketQuote)
            .where(MarketQuote.asset_id == asset_id)
            .order_by(MarketQuote.observed_at.desc(), MarketQuote.ingested_at.desc())
            .limit(1)
        )
        return (await self.session.scalars(query)).first()

    async def latest_quote_for_instrument(self, instrument_id: UUID) -> MarketQuote | None:
        query = (
            select(MarketQuote)
            .where(MarketQuote.market_instrument_id == instrument_id)
            .order_by(MarketQuote.observed_at.desc(), MarketQuote.ingested_at.desc())
            .limit(1)
        )
        return (await self.session.scalars(query)).first()

    async def candle_exists(
        self,
        *,
        provider: str,
        market_instrument_id: UUID,
        interval: MarketInterval,
        open_time: datetime,
    ) -> bool:
        query = select(MarketCandle.provider).where(
            MarketCandle.provider == provider,
            MarketCandle.market_instrument_id == market_instrument_id,
            MarketCandle.interval == interval,
            MarketCandle.open_time == open_time,
        )
        return (await self.session.scalar(query)) is not None

    async def upsert_candle(self, values: dict[str, Any]) -> None:
        dialect_name = self.session.get_bind().dialect.name
        insert_factory = postgresql_insert if dialect_name == "postgresql" else sqlite_insert
        table = cast(Table, MarketCandle.__table__)
        statement = insert_factory(table).values(**values)
        identity = ["provider", "market_instrument_id", "interval", "open_time"]
        update_values = {key: value for key, value in values.items() if key not in set(identity)}
        statement = statement.on_conflict_do_update(
            index_elements=identity,
            set_=update_values,
        )
        await self.session.execute(statement)

    async def existing_candle_times(
        self,
        *,
        provider: str,
        market_instrument_id: UUID,
        interval: MarketInterval,
        open_times: list[datetime],
    ) -> set[datetime]:
        if not open_times:
            return set()
        query = select(MarketCandle.open_time).where(
            MarketCandle.provider == provider,
            MarketCandle.market_instrument_id == market_instrument_id,
            MarketCandle.interval == interval,
            MarketCandle.open_time.in_(open_times),
        )
        return set((await self.session.scalars(query)).all())

    async def upsert_candles(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        dialect_name = self.session.get_bind().dialect.name
        insert_factory = postgresql_insert if dialect_name == "postgresql" else sqlite_insert
        table = cast(Table, MarketCandle.__table__)
        identity = ["provider", "market_instrument_id", "interval", "open_time"]
        for offset in range(0, len(rows), 200):
            chunk = rows[offset : offset + 200]
            revisions = await self._index_price_revisions(chunk)
            statement = insert_factory(table).values(chunk)
            excluded = statement.excluded
            statement = statement.on_conflict_do_update(
                index_elements=identity,
                set_={key: getattr(excluded, key) for key in chunk[0] if key not in set(identity)},
            )
            await self.session.execute(statement)
            for revision in revisions:
                logger.info("binance_index_minute_price_revision_observed", **revision)

    async def _index_price_revisions(self, rows: list[dict[str, Any]]) -> list[dict[str, str]]:
        incoming: dict[tuple[UUID, datetime], dict[str, Any]] = {
            (row["market_instrument_id"], _utc(row["open_time"])): row
            for row in rows
            if row["provider"] == "binance_index"
            and row["interval"] == MarketInterval.ONE_MINUTE
            and row.get("is_closed") is True
        }
        if not incoming:
            return []
        existing = await self.session.execute(
            select(
                MarketCandle.market_instrument_id,
                MarketCandle.open_time,
                MarketCandle.open,
                MarketCandle.close,
                MarketCandle.ingested_at,
            ).where(
                MarketCandle.provider == "binance_index",
                MarketCandle.interval == MarketInterval.ONE_MINUTE,
                MarketCandle.is_closed.is_(True),
                tuple_(MarketCandle.market_instrument_id, MarketCandle.open_time).in_(
                    list(incoming)
                ),
            )
        )
        revisions: list[dict[str, str]] = []
        for (
            instrument_id,
            open_time,
            previous_open,
            previous_close,
            previous_ingested_at,
        ) in existing:
            row = incoming[(instrument_id, _utc(open_time))]
            if (previous_open, previous_close) != (row["open"], row["close"]):
                revisions.append(
                    {
                        "market_instrument_id": str(instrument_id),
                        "open_time": _utc(open_time).isoformat(),
                        "close_time": _utc(row["close_time"]).isoformat(),
                        "previous_open": str(previous_open),
                        "previous_close": str(previous_close),
                        "incoming_open": str(row["open"]),
                        "incoming_close": str(row["close"]),
                        "previous_ingested_at": _utc(previous_ingested_at).isoformat(),
                        "incoming_ingested_at": _utc(row["ingested_at"]).isoformat(),
                    }
                )
        return revisions

    async def commit(self) -> None:
        await self.session.commit()

    async def list_candles(
        self,
        *,
        asset_id: UUID,
        market_instrument_id: UUID,
        interval: MarketInterval,
        start: datetime | None,
        end: datetime | None,
        limit: int,
    ) -> list[MarketCandle]:
        query = select(MarketCandle).where(
            MarketCandle.asset_id == asset_id,
            MarketCandle.market_instrument_id == market_instrument_id,
            MarketCandle.interval == interval,
        )
        if start is not None:
            query = query.where(MarketCandle.open_time >= start)
        if end is not None:
            query = query.where(MarketCandle.open_time < end)
        query = query.order_by(MarketCandle.open_time.desc()).limit(limit)
        newest_first = list((await self.session.scalars(query)).all())
        return list(reversed(newest_first))
