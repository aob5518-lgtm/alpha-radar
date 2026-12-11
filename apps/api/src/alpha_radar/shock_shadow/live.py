"""Market input for the formal paper account in the existing API process."""

import asyncio
import json
import time
from collections import Counter
from typing import Any

import httpx
import structlog
from redis.asyncio import Redis
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from alpha_radar.config import get_settings
from alpha_radar.db.session import async_session_factory
from alpha_radar.event_evidence_observer.protocol import TIME_URL

from .formal import reserve, touch
from .half_entry import WIDTH, HalfEntry, Update
from .monitor import HEALTH_KEY
from .public import STREAM, Candles, Quotes, decode
from .rules import ASSETS, WARMUP, Alert, M

FORMAL_STREAM = STREAM + "".join(f"/{s.lower()}@kline_5m" for s in ASSETS)

logger = structlog.get_logger(__name__)


def clock() -> int:
    return time.time_ns() // 1_000_000


async def stream() -> None:
    quotes = {s: Quotes() for s in ASSETS}
    half = {s: HalfEntry(s) for s in ASSETS}
    entries: asyncio.Queue[Alert] = asyncio.Queue(maxsize=len(ASSETS))
    counts: Counter[str] = Counter()
    clock_offset = time.time() - time.monotonic()

    def now() -> int:
        if abs(time.time() - time.monotonic() - clock_offset) > 0.5:
            raise ValueError("local_clock_jump")
        return clock()

    async with (
        httpx.AsyncClient(timeout=8) as client,
        Redis.from_url(  # pyright: ignore[reportUnknownMemberType]
            get_settings().redis_url, socket_timeout=2
        ) as redis,
    ):
        before = now()
        probe = await client.get(TIME_URL)
        probe.raise_for_status()
        after = now()
        if (
            after - before > 3000
            or not before - 1000 <= int(probe.json()["serverTime"]) <= after + 1000
        ):
            raise ValueError("unusable_time_probe")
        async with connect(FORMAL_STREAM, open_timeout=8, max_size=16384, max_queue=16) as ws:
            source = Candles(client)
            async with async_session_factory() as db:
                pending = await touch(db, "", None, now())
            updates = asyncio.Lock()

            async def receive() -> None:
                nonlocal pending
                while True:
                    raw = await asyncio.wait_for(ws.recv(), timeout=10)
                    ms = now()
                    symbol, payload = decode(raw)
                    if payload["stream"] == f"{symbol.lower()}@kline_5m":
                        half[symbol].trade(Update.parse(symbol, payload["data"], ms))
                        continue
                    tick = quotes[symbol].consume(symbol, payload, ms)
                    if tick:
                        counts[symbol] += 1
                        entry = half[symbol].observe(tick, ms)
                        if entry:
                            entries.put_nowait(entry)
                        if pending:
                            async with updates:
                                async with async_session_factory() as db:
                                    pending = await touch(db, symbol, tick, ms)

            async def submit() -> None:
                nonlocal pending
                while True:
                    entry = await entries.get()
                    tracker = half[entry.symbol]
                    async with updates, async_session_factory() as db:
                        if await reserve(
                            db,
                            entry,
                            tracker.snapshot(),
                            now(),
                            refresh=lambda t=tracker: (now(), t.snapshot()),
                        ):
                            pending += 1

            async def warm() -> None:
                while True:
                    bucket = now() // WIDTH * WIDTH
                    for symbol, tracker in half.items():
                        if (
                            tracker.final
                            and tracker.final.start + WIDTH == bucket
                            and (
                                not tracker.history
                                or tracker.history[-1].closed != tracker.final.candle.closed
                            )
                        ):
                            tracker.set_history(
                                await source.trades(symbol, 5, bucket, WARMUP), bucket
                            )
                    await asyncio.sleep(1)

            async def scan() -> None:
                nonlocal pending
                at = (now() // M + 1) * M
                while True:
                    await asyncio.sleep(max(0, (at + 1100 - now()) / 1000))
                    for widths in ((5, 15), (30, 240)):
                        for symbol in ASSETS:
                            for alert in await source.alerts(symbol, at, widths):
                                if alert.horizon == 10:
                                    continue
                                async with updates, async_session_factory() as db:
                                    if await reserve(
                                        db,
                                        alert,
                                        quotes[symbol].snapshot(),
                                        now(),
                                        refresh=lambda q=quotes[symbol]: (now(), q.snapshot()),
                                    ):
                                        pending += 1
                    for symbol, tracker in half.items():
                        slot = source.slots[symbol, 5]
                        slot.reason, slot.multiple, slot.rsi = (
                            tracker.reason,
                            tracker.multiple,
                            tracker.rsi,
                        )
                        slot.bucket = tracker.bucket
                    await redis.set(
                        HEALTH_KEY,
                        json.dumps(
                            {
                                "scan_ms": at,
                                "messages": dict(counts),
                                "slots": [s.model_dump(mode="json") for s in source.slots.values()],
                            }
                        ),
                        ex=150,
                    )
                    at = (now() // M + 1) * M

            tasks = [asyncio.create_task(job()) for job in (receive, scan, warm, submit)]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for job in done:
                    job.result()
            finally:
                for job in tasks:
                    job.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)


async def supervise() -> None:
    while True:
        try:
            await stream()
        except Exception as exc:
            status: Any = None
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            if isinstance(exc, InvalidStatus):
                status = exc.response.status_code
            await logger.awarning(
                "shock_paper_feed_interrupted", error=type(exc).__name__, status=status
            )
            if status in (403, 418, 429, 451):
                return
            await asyncio.sleep(30)
