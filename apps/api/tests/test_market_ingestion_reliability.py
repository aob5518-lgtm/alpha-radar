import asyncio
from datetime import UTC, datetime
from time import time
from typing import cast

import httpx
import pytest
from celery import Task
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from alpha_radar.assets.seed import seed_assets
from alpha_radar.config import Settings
from alpha_radar.market_data import tasks
from alpha_radar.market_data.constants import MarketInterval
from alpha_radar.market_data.models import InstrumentType, MarketCandle
from alpha_radar.market_data.providers import BybitMarketDataProvider, MarketInstrumentRef
from alpha_radar.market_data.providers.bybit import BybitRateLimited
from alpha_radar.market_data.seed import seed_market_instruments
from alpha_radar.worker import app

BOUNDARY = datetime(2026, 12, 3, 9, 15, tzinfo=UTC)


class MemoryRedis:
    def __init__(self) -> None:
        self.keys: set[str] = set()
        self.ttl = 0

    def from_url(self, url: str, *, socket_timeout: int) -> "MemoryRedis":
        return self

    async def __aenter__(self) -> "MemoryRedis":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def set(self, key: str, value: str, *, nx: bool, ex: int) -> bool:
        assert nx and ex >= tasks.BATCH_WINDOW
        if key in self.keys:
            return False
        self.keys.add(key)
        return True

    async def pttl(self, key: str) -> int:
        assert key == tasks.COOLDOWN_KEY
        return self.ttl

    async def eval(self, script: str, count: int, key: str, delay: str) -> int:
        assert count == 1 and key == tasks.COOLDOWN_KEY
        self.ttl = max(self.ttl, int(delay))
        return 1


class SharedTestEngine:
    async def dispose(self) -> None:
        pass


def adapter(handler: httpx.MockTransport) -> BybitMarketDataProvider:
    return BybitMarketDataProvider(
        base_url="https://bybit.invalid", transport=handler, clock=lambda: BOUNDARY
    )


@pytest.mark.parametrize(
    ("status", "payload", "headers", "delay"),
    [
        (200, {"retCode": 10006}, {"x-bapi-limit-reset-timestamp": "1796289309000"}, 9),
        (429, {}, {"retry-after": "Thu, 03 Dec 2026 09:15:11 GMT"}, 11),
        (429, {}, {"retry-after": "4"}, 4),
        (403, None, {}, 600),
    ],
)
async def test_bybit_rate_limit_respects_response_hint(
    status: int, payload: dict[str, int] | None, headers: dict[str, str], delay: int
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if payload is None:
            return httpx.Response(status, text="access too frequent", headers=headers)
        return httpx.Response(status, json=payload, headers=headers)

    provider = adapter(httpx.MockTransport(handler))
    instrument = MarketInstrumentRef(
        provider_instrument_id="ETHUSDT",
        instrument_type=InstrumentType.PERPETUAL,
        base_currency="ETH",
        quote_currency="USDT",
    )
    with pytest.raises(BybitRateLimited) as raised:
        await provider.get_candles(instrument, MarketInterval.FIFTEEN_MINUTES)
    assert raised.value.delay == delay


def test_bounded_retry_never_schedules_before_hint_or_after_budget() -> None:
    result = tasks.BatchResult(remaining=["instrument"], delay=9)
    delay = tasks.retry_delay(result, 0, 30)
    assert delay is not None and 9.25 <= delay <= 10
    assert tasks.retry_delay(result, 2, 30) is None
    assert tasks.retry_delay(result, 0, 10) is None
    assert tasks.retry_delay(tasks.BatchResult(), 0, 30) is None


def test_celery_retry_preserves_interval_and_retries_only_remaining(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts: list[int] = []

    async def batch(
        interval: MarketInterval,
        limit: int,
        started: float,
        attempt: int,
        remaining: list[str] | None,
    ) -> tasks.BatchResult:
        assert interval == MarketInterval.FIFTEEN_MINUTES and limit == 3
        assert time() - started < tasks.BATCH_WINDOW
        attempts.append(attempt)
        if attempt == 0:
            assert remaining is None
            return tasks.BatchResult(remaining=["instrument"], delay=2)
        assert remaining == ["instrument"]
        return tasks.BatchResult(rows=1)

    monkeypatch.setattr(tasks, "_fetch_batch", batch)
    task = cast(Task, app.tasks["alpha_radar.market_data.fetch_candles"])  # pyright: ignore[reportUnknownMemberType]
    result = task.apply(args=["15m", 3])  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    assert result.get() == 1  # pyright: ignore[reportUnknownMemberType]
    assert attempts == [0, 1]


@pytest.mark.parametrize("global_limit", [False, True])
async def test_worker_resumes_only_required_symbols_and_keeps_closed_candles(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, global_limit: bool
) -> None:
    await seed_assets(session)
    await seed_market_instruments(session)
    assert isinstance(session.bind, AsyncEngine)
    monkeypatch.setattr(
        tasks, "async_session_factory", async_sessionmaker(session.bind, expire_on_commit=False)
    )
    redis = MemoryRedis()
    monkeypatch.setattr(tasks, "Redis", redis)
    monkeypatch.setattr(tasks, "engine", SharedTestEngine())
    monkeypatch.setattr(
        tasks,
        "get_settings",
        lambda: Settings(market_data_ingestion_enabled=True, market_data_provider="bybit"),
    )
    calls: list[str] = []
    failing = True
    next_open = int(BOUNDARY.timestamp() * 1000)

    def handler(request: httpx.Request) -> httpx.Response:
        symbol = request.url.params["symbol"]
        calls.append(symbol)
        assert request.url.params["interval"] == "15"
        if failing and symbol == "ETHUSDT":
            if global_limit:
                return httpx.Response(200, json={"retCode": 10006}, headers={"retry-after": "4"})
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "retCode": 0,
                "result": {
                    "symbol": symbol,
                    "list": [
                        [str(next_open), "100", "110", "90", "101", "14", "1400"],
                        [str(next_open - 900_000), "100", "110", "90", "101", "14", "1400"],
                    ],
                },
            },
        )

    def create_provider(settings: Settings) -> BybitMarketDataProvider:
        assert settings.market_data_provider == "bybit"
        return adapter(httpx.MockTransport(handler))

    monkeypatch.setattr(tasks, "create_market_data_provider", create_provider)
    batch = tasks._fetch_batch  # pyright: ignore[reportPrivateUsage]
    # The two dispatches contend for the same Redis claim before opening a DB session.
    started = time()
    one, duplicate = await asyncio.gather(
        batch(MarketInterval.FIFTEEN_MINUTES, 3, started, 0, None),
        batch(MarketInterval.FIFTEEN_MINUTES, 3, started, 0, None),
    )
    active, empty = sorted((one, duplicate), key=lambda result: result.rows, reverse=True)
    assert empty.rows == 0
    assert active.remaining
    assert calls.count("ETHUSDT") == 1
    if global_limit:
        assert active.delay == 4
        assert calls[-1] == "ETHUSDT"
        assert redis.ttl == 4000
        original = list(calls)
        other = await batch(MarketInterval.FIVE_MINUTES, 3, started, 0, None)
        assert other.delay == 4 and calls == original
        redis.ttl = 0
    else:
        assert active.delay == 0 and active.failed == 1 and "SOLUSDT" in calls

    failing = False
    follow_up = await batch(MarketInterval.FIFTEEN_MINUTES, 3, started, 1, active.remaining)
    assert follow_up.remaining == []
    assert calls.count("ETHUSDT") == 2
    assert calls.count("BTCUSDT") == 1
    candles = list(await session.scalars(select(MarketCandle)))
    assert len(candles) == 12
    assert {candle.close_time.replace(tzinfo=UTC) for candle in candles} == {BOUNDARY}
    assert all(candle.is_closed for candle in candles)
