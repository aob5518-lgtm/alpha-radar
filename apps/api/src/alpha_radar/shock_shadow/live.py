"""One public connection for causal horizon entries and the existing paper ledger."""

import asyncio
import json
import time
from collections import Counter
from dataclasses import replace
from typing import Any

import httpx
import structlog
from redis.asyncio import Redis
from sqlalchemy import select
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from alpha_radar.config import get_settings
from alpha_radar.db.session import async_session_factory
from alpha_radar.event_contracts.provider import BinanceIndexProvider
from alpha_radar.event_evidence_observer.protocol import TIME_URL

from .formal import MISSING_DEADLINE, interrupt_setups, record_candidate, reserve, touch
from .horizon_entry import Candidate, HorizonEntry
from .horizon_policy import POLICY, VERSION
from .models import ShockRequest
from .monitor import HEALTH_KEY, ScanSlot
from .public import STREAM, Candles, Quotes, closed_minute, decode
from .rules import ALL_HORIZONS, ASSETS, MAX_DECISION_MS, M, instant
from .settlement import minute_end

FORMAL_STREAM = STREAM
logger = structlog.get_logger(__name__)


def clock() -> int:
    return time.time_ns() // 1_000_000


async def recover_expiries() -> None:
    """Check only expired positions, independently of WebSocket delivery."""
    async with httpx.AsyncClient(timeout=8) as client:
        provider = BinanceIndexProvider(client)
        retry_at = 0
        while True:
            await asyncio.sleep(5)
            ms = clock()
            try:
                async with async_session_factory() as db:
                    due = (
                        await db.execute(
                            select(ShockRequest.symbol, ShockRequest.expiry)
                            .where(
                                ShockRequest.status == "opened", ShockRequest.expiry <= instant(ms)
                            )
                            .order_by(ShockRequest.expiry)
                            .limit(8)
                        )
                    ).all()
                for symbol, expiry in due:
                    end = minute_end(expiry)
                    if end > instant(ms):
                        continue
                    bar = None
                    checked = False
                    if ms >= retry_at:
                        try:
                            bars = await provider.fetch(symbol, end=end, limit=1)
                            bar = bars[0] if len(bars) == 1 else None
                            checked = True
                        except (httpx.HTTPError, ValueError) as exc:
                            status = (
                                exc.response.status_code
                                if isinstance(exc, httpx.HTTPStatusError)
                                else None
                            )
                            retry_at = clock() + (
                                300_000 if status in (403, 418, 429, 451) else 15_000
                            )
                            await logger.awarning("shock_expiry_index_unavailable", status=status)
                    observed = clock()
                    if not checked and instant(observed) < end + MISSING_DEADLINE:
                        continue
                    async with async_session_factory() as db:
                        await touch(
                            db,
                            symbol,
                            None,
                            observed,
                            minute=bar,
                            expiry=expiry,
                            finalize_expired=True,
                        )
            except Exception as exc:
                await logger.awarning("shock_expiry_check_failed", error=type(exc).__name__)


async def stream() -> None:
    async with async_session_factory() as db:
        await interrupt_setups(db, clock())
    quotes = {s: Quotes() for s in ASSETS}
    engines = {s: HorizonEntry(s) for s in ASSETS}
    changed = {s: asyncio.Event() for s in ASSETS}
    entries: asyncio.Queue[Candidate] = asyncio.Queue(maxsize=16)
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
                    tick = quotes[symbol].consume(symbol, payload, ms)
                    if tick:
                        counts[symbol] += 1
                        changed[symbol].set()
                        if pending:
                            async with updates, async_session_factory() as db:
                                pending = await touch(db, symbol, tick, ms)
                    elif payload["stream"] == f"{symbol.lower()}@kline_1m":
                        candle = closed_minute(symbol, payload["data"], ms)
                        if candle:
                            close_ms = int(candle.closed.timestamp() * 1000)
                            if close_ms > ms:
                                await asyncio.sleep((close_ms - ms) / 1000)
                            for candidate in engines[symbol].push(candle, now()):
                                entries.put_nowait(candidate)

            async def submit() -> None:
                nonlocal pending
                while True:
                    candidate = await entries.get()
                    try:
                        if candidate.phase != "entry":
                            async with updates, async_session_factory() as db:
                                await record_candidate(db, candidate, now())
                            continue
                        market = quotes[candidate.symbol]
                        deadline = candidate.confirm_ms + MAX_DECISION_MS
                        while now() < deadline:
                            snapshot = market.snapshot()
                            if (
                                snapshot
                                and snapshot.reason(candidate.alert(snapshot), now()) != "quote_gap"
                            ):
                                break
                            changed[candidate.symbol].clear()
                            try:
                                await asyncio.wait_for(changed[candidate.symbol].wait(), 0.25)
                            except TimeoutError:
                                pass
                        async with updates, async_session_factory() as db:
                            snapshot = market.snapshot()
                            if snapshot is None:
                                await record_candidate(
                                    db, replace(candidate, phase="quote_gap"), now()
                                )
                            elif await reserve(
                                db,
                                candidate.alert(snapshot),
                                snapshot,
                                now(),
                                refresh=lambda q=market: (now(), q.snapshot()),
                                strategy=candidate.evidence(),
                            ):
                                pending += 1
                    finally:
                        entries.task_done()

            async def warm() -> None:
                while True:
                    for symbol, engine in engines.items():
                        if not engine.ready:
                            end = now() // M * M
                            rows = await source.trades(symbol, 1, end, POLICY.history_minutes)
                            engine.seed(rows, now())
                            await logger.ainfo(
                                "horizon_warmup_ready", symbol=symbol, version=VERSION
                            )
                    await asyncio.sleep(5)

            async def observations() -> None:
                # The longer horizons keep their legacy, observation-only identity.
                while True:
                    at = (now() // M + 1) * M
                    await asyncio.sleep(max(0, (at + 1100 - now()) / 1000))
                    for symbol in ASSETS:
                        for alert in await source.alerts(symbol, at, (30, 240)):
                            async with updates, async_session_factory() as db:
                                await reserve(db, alert, quotes[symbol].snapshot(), now())

            async def monitor() -> None:
                while True:
                    ms = now()
                    slots = [
                        item
                        for symbol, engine in engines.items()
                        for item in engine.slots(ms, quotes[symbol].snapshot())
                    ]
                    for symbol in ASSETS:
                        for period in (30, 240):
                            slots.append(
                                source.slots.get((symbol, period))
                                or ScanSlot(
                                    symbol=symbol,
                                    period=period,
                                    horizon=ALL_HORIZONS[period],
                                    bucket=0,
                                    multiple=0,
                                    rsi=50,
                                    reason="observation_waiting",
                                )
                            )
                    await redis.set(
                        HEALTH_KEY,
                        json.dumps(
                            dict(
                                version=VERSION,
                                scan_ms=ms,
                                messages=dict(counts),
                                slots=[s.model_dump(mode="json") for s in slots],
                            )
                        ),
                        ex=90,
                    )
                    await asyncio.sleep(2)

            tasks = [
                asyncio.create_task(job())
                for job in (receive, warm, observations, monitor, submit, submit, submit, submit)
            ]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for job in done:
                    job.result()
            finally:
                for job in tasks:
                    job.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)


async def reconnect() -> None:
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


async def supervise() -> None:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(reconnect())
        tasks.create_task(recover_expiries())
