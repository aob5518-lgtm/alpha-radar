"""独立运行 BTC、ETH 影子模拟，账本采用本地 NDJSON。"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from alpha_radar.event_evidence_observer.protocol import TIME_URL

from .journal import Journal, open_journal
from .public import STREAM, Candles, Quotes, decode
from .rules import ASSETS, M


def clock_ms() -> int:
    return time.time_ns() // 1_000_000


async def run(book: Journal, seconds: int) -> dict[str, Any]:
    quotes = {s: Quotes() for s in ASSETS}
    scans: Counter[str] = Counter()
    messages: Counter[str] = Counter()
    started = clock_ms()
    monotonic = time.monotonic()

    def now() -> int:
        stamp = clock_ms()
        if abs((stamp - started) / 1000 - (time.monotonic() - monotonic)) > 0.5:
            raise ValueError("local_clock_jump")
        return stamp

    async def scan(source: Candles) -> None:
        at = (now() // M + 1) * M
        while True:
            await asyncio.sleep(max(0, (at + 1200 - now()) / 1000))
            for symbol in ASSETS:
                alerts = await source.alerts(symbol, at)
                for alert in alerts:
                    book.decide(alert, quotes[symbol].snapshot(), now())
                scans[symbol] += 1
            book.write("minute", at=at, read_completed=now(), scans=dict(scans))
            next_at = (now() // M + 1) * M
            if next_at > at + M:
                book.write("gap", start=at + M, end=next_at, reason="missed_scan")
            at = next_at

    book.write("started", at=started, seconds=seconds)
    book.expire_missing(now())
    status = "completed"
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            before = now()
            probe = await client.get(TIME_URL)
            probe.raise_for_status()
            after = now()
            remote = int(probe.json()["serverTime"])
            if not before - 1000 <= remote <= after + 1000 or after - before > 3000:
                raise ValueError("time_probe_unusable")
            async with connect(STREAM, open_timeout=8, max_size=16384, max_queue=16) as ws:

                async def receive() -> None:
                    while True:
                        raw = await ws.recv()
                        stamp = now()
                        symbol, payload = decode(raw)
                        quote = quotes[symbol]
                        tick = quote.consume(symbol, payload, stamp)
                        messages[str(payload["stream"])] += 1
                        if tick:
                            book.price(symbol, tick, quote.perp)
                        book.expire_missing(stamp)

                tasks = [asyncio.create_task(receive()), asyncio.create_task(scan(Candles(client)))]
                try:
                    done, _ = await asyncio.wait(
                        tasks, timeout=seconds, return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in done:
                        task.result()
                    if any(
                        not scans[s]
                        or not messages[s.lower() + "@kline_1m"]
                        or not messages[s.lower() + "@markPrice@1s"]
                        for s in ASSETS
                    ):
                        status = "incomplete_coverage"
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
    except (
        OSError,
        httpx.HTTPError,
        WebSocketException,
        TimeoutError,
        ValueError,
        KeyError,
    ) as error:
        status = f"{type(error).__name__}: {error}"
    finally:
        stopped = clock_ms()
        book.expire_missing(stopped)
        book.write("stopped", at=stopped, status=status, scans=dict(scans), messages=dict(messages))
    return dict(
        status=status,
        scans=dict(scans),
        messages=dict(messages),
        ledger=book.summary(),
        paper_account=book.account.report(),
        route_outcomes=book.route_stats,
        pending=len(book.pending),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--seconds", type=int, default=600)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 86400:
        parser.error("观察秒数须在 1 至 86400 内")
    with open_journal(args.ledger) as file:
        report = asyncio.run(run(Journal(file), args.seconds))
    print(json.dumps(report, ensure_ascii=False))
    if report["status"] != "completed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
