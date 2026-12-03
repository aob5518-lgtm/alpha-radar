from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from random import uniform
from time import monotonic, time
from typing import cast

import httpx
import structlog
from celery import Task
from redis.asyncio import Redis

from alpha_radar.assets.repository import AssetRepository
from alpha_radar.assets.service import AssetService
from alpha_radar.config import get_settings
from alpha_radar.db.session import async_session_factory, engine
from alpha_radar.market_data.constants import (
    BYBIT_HISTORY_RETENTION,
    BYBIT_MAX_BACKFILL_PAGES,
    INTERVAL_DEFINITIONS,
    MarketInterval,
)
from alpha_radar.market_data.factory import create_market_data_provider
from alpha_radar.market_data.providers.base import PaginatedHistoricalMarketDataProvider
from alpha_radar.market_data.providers.bybit import BybitMarketDataProvider, BybitRateLimited
from alpha_radar.market_data.repository import MarketDataRepository
from alpha_radar.market_data.service import MarketDataService
from alpha_radar.worker import app

logger = structlog.get_logger(__name__)
MAX_RETRIES = 2
BATCH_WINDOW = 32
COOLDOWN_KEY = "alpha-radar:market-data:bybit:rest-cooldown"
# Extend but never shorten an existing provider cooldown, even when workers overlap.
_EXTEND_COOLDOWN = """
if redis.call('pttl', KEYS[1]) < tonumber(ARGV[1]) then
  redis.call('psetex', KEYS[1], ARGV[1], '1')
end
return 1
"""


class BybitCooldown:
    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    async def check(self) -> None:
        remaining = await self.redis.pttl(COOLDOWN_KEY)  # pyright: ignore[reportUnknownMemberType]
        if remaining > 0:
            raise BybitRateLimited(remaining / 1000)

    async def extend(self, delay: float) -> None:
        await cast(
            Awaitable[object],
            self.redis.eval(_EXTEND_COOLDOWN, 1, COOLDOWN_KEY, str(math.ceil(delay * 1000))),
        )

    def attach(self, provider: BybitMarketDataProvider) -> None:
        provider.before_rest_request = self.check
        provider.defer_rest_requests = self.extend


@dataclass
class BatchResult:
    rows: int = 0
    succeeded: int = 0
    failed: int = 0
    remaining: list[str] = field(default_factory=list[str])
    delay: float = 0.0


def retry_delay(result: BatchResult, attempt: int, time_left: float) -> float | None:
    if not result.remaining or attempt >= MAX_RETRIES:
        return None
    delay = max(2.0 ** (attempt + 1), result.delay) + uniform(0.25, 1.0)
    return delay if delay + 1 < time_left else None


def _service(repository: MarketDataRepository) -> MarketDataService:
    settings = get_settings()
    return MarketDataService(
        repository,
        AssetService(AssetRepository(repository.session)),
        quote_freshness=timedelta(seconds=settings.market_data_quote_freshness_seconds),
        future_tolerance=timedelta(seconds=settings.market_data_future_tolerance_seconds),
    )


async def _fetch_batch(
    interval: MarketInterval | None,
    limit: int,
    started: float,
    attempt: int,
    remaining: list[str] | None,
) -> BatchResult:
    settings = get_settings()
    result = BatchResult()
    if not settings.market_data_ingestion_enabled or time() >= started + BATCH_WINDOW:
        return result
    provider = create_market_data_provider(settings)
    kind = interval.value if interval is not None else "quote"
    seconds = int(INTERVAL_DEFINITIONS[interval].duration.total_seconds()) if interval else 30
    key = f"alpha-radar:market-data:{provider.name}:{kind}:{int(started) // seconds}:{attempt}"
    timer = monotonic()
    try:
        async with Redis.from_url(settings.redis_url, socket_timeout=2) as redis:  # pyright: ignore[reportUnknownMemberType]
            acquired = await redis.set(key, "1", nx=True, ex=2 * BATCH_WINDOW)
            if not acquired:
                return result
            if isinstance(provider, BybitMarketDataProvider):
                BybitCooldown(redis).attach(provider)
            async with async_session_factory() as session:
                instruments = await MarketDataRepository(session).list_active_instruments(
                    provider.name
                )
            selected = [row for row in instruments if remaining is None or str(row.id) in remaining]
            for index, instrument in enumerate(selected):
                time_left = started + BATCH_WINDOW - time()
                if time_left <= 0:
                    result.remaining.extend(str(row.id) for row in selected[index:])
                    break
                try:
                    async with asyncio.timeout(time_left), async_session_factory() as session:
                        service = _service(MarketDataRepository(session))
                        if interval is None:
                            await service.fetch_and_ingest_quote(instrument, provider)
                            result.rows += 1
                        else:
                            result.rows += await service.fetch_and_ingest_closed_candles(
                                instrument, provider, interval, limit=min(max(limit, 1), 10)
                            )
                    result.succeeded += 1
                except BybitRateLimited as error:
                    result.remaining.extend(str(row.id) for row in selected[index:])
                    result.delay = error.delay
                    await logger.awarning(
                        "market_ingestion_batch_deferred",
                        provider=provider.name,
                        interval=kind,
                        instrument_id=str(instrument.id),
                        retry_delay_seconds=error.delay,
                    )
                    break
                except (ValueError, TimeoutError, httpx.HTTPError) as error:
                    identity = str(instrument.id)
                    if isinstance(error, TimeoutError | httpx.TransportError) or (
                        isinstance(error, httpx.HTTPStatusError)
                        and error.response.status_code >= 500
                    ):
                        result.remaining.append(identity)
                    result.failed += 1
                    await logger.awarning(
                        "market_ingestion_instrument_failed",
                        provider=provider.name,
                        interval=kind,
                        instrument_id=identity,
                        error_type=type(error).__name__,
                    )
        await logger.ainfo(
            "market_ingestion_batch",
            provider=provider.name,
            interval=kind,
            attempt=attempt,
            rows=result.rows,
            succeeded=result.succeeded,
            failed=result.failed,
            deferred=len(result.remaining),
            rate_limited=result.delay > 0,
            rest_requests=(
                provider.rest_requests if isinstance(provider, BybitMarketDataProvider) else None
            ),
            duration_ms=round((monotonic() - timer) * 1000, 1),
        )
        return result
    finally:
        await engine.dispose()


async def _backfill_technical_history(interval: MarketInterval, max_pages: int) -> int:
    settings = get_settings()
    if not settings.market_data_ingestion_enabled:
        return 0
    provider = create_market_data_provider(settings)
    try:
        async with (
            Redis.from_url(settings.redis_url, socket_timeout=2) as redis,  # pyright: ignore[reportUnknownMemberType]
            async_session_factory() as session,
        ):
            if isinstance(provider, BybitMarketDataProvider):
                BybitCooldown(redis).attach(provider)
            repository = MarketDataRepository(session)
            instruments = await repository.list_active_instruments(provider.name)
            service = _service(repository)
            count = 0
            for instrument in instruments:
                if isinstance(provider, PaginatedHistoricalMarketDataProvider):
                    retention = BYBIT_HISTORY_RETENTION[interval]
                    end = datetime.now(UTC)
                    horizon = end - retention if retention is not None else None
                    pages = provider.iter_candle_pages(
                        service.instrument_ref(instrument),
                        interval,
                        end=end,
                        horizon=horizon,
                        max_pages=max_pages,
                    )
                    async for page in pages:
                        count += await service.ingest_candles(
                            instrument, [candle for candle in page if candle.is_closed]
                        )
                else:
                    count += await service.fetch_and_ingest_candles(
                        instrument, provider, interval, limit=1000
                    )
            return count
    finally:
        await engine.dispose()


def _run_periodic(
    task: Task,
    interval: MarketInterval | None,
    limit: int,
    started: float | None,
    remaining: list[str] | None,
) -> int:
    started = time() if started is None else started
    attempt: int = task.request.retries  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    result = asyncio.run(_fetch_batch(interval, limit, started, attempt, remaining))
    delay = retry_delay(result, attempt, started + BATCH_WINDOW - time())
    if delay is not None:
        raise task.retry(  # pyright: ignore[reportUnknownMemberType]
            countdown=delay,
            kwargs={"started": started, "remaining": result.remaining},
        )
    return result.rows


@app.task(  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    bind=True, name="alpha_radar.market_data.fetch_quotes", max_retries=MAX_RETRIES
)
def fetch_quotes(
    task: Task, *, started: float | None = None, remaining: list[str] | None = None
) -> int:
    return _run_periodic(task, None, 1, started, remaining)


@app.task(  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    bind=True, name="alpha_radar.market_data.fetch_candles", max_retries=MAX_RETRIES
)
def fetch_candles(
    task: Task,
    interval: str = MarketInterval.ONE_MINUTE.value,
    limit: int = 3,
    *,
    started: float | None = None,
    remaining: list[str] | None = None,
) -> int:
    return _run_periodic(task, MarketInterval(interval), limit, started, remaining)


@app.task(  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    name="alpha_radar.market_data.backfill_technical_history"
)
def backfill_technical_history(interval: str, max_pages: int = 64) -> int:
    """Explicit bounded backfill; intentionally absent from the periodic schedule."""
    market_interval = MarketInterval(interval)
    bounded_pages = min(max(max_pages, 1), BYBIT_MAX_BACKFILL_PAGES)
    return asyncio.run(_backfill_technical_history(market_interval, bounded_pages))
