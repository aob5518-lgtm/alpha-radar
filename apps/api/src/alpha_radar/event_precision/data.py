from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

from alpha_radar.event_trend.data import (
    MINUTES,
    SYMBOLS,
    Candle,
    Series,
    read_zip,
    verified_archive,
)

YEAR = tuple(f"2026-{month:02d}" for month in range(1, 12))
MONTHS = ("2025-11", "2025-12", *YEAR)
DAILY_MONTHS = tuple(f"2025-{month:02d}" for month in range(7, 13)) + YEAR


def load_all(root: Path) -> dict[tuple[str, str, str], Series]:
    jobs = [
        (source, symbol, interval)
        for source in ("indexPriceKlines", "klines")
        for symbol in SYMBOLS
        for interval in MINUTES
    ]

    def load(job: tuple[str, str, str]) -> Series:
        source, symbol, interval = job
        months = DAILY_MONTHS if interval == "1d" else MONTHS
        candles: list[Candle] = []
        hashes: list[str] = []
        for month in months:
            path, digest = verified_archive(root, source, symbol, interval, month)
            rows = read_zip(path.read_bytes(), interval, volume=source == "klines")
            if not rows or any(
                datetime.fromtimestamp(row.start / 1_000, UTC).strftime("%Y-%m") != month
                for row in rows
            ):
                raise ValueError(f"Invalid archive month for {source}/{symbol}/{interval}/{month}")
            candles.extend(rows)
            hashes.append(f"{month}:{digest}")
        if source == "indexPriceKlines":
            date = "2026-06-29"
            start = int(datetime.fromisoformat(date).replace(tzinfo=UTC).timestamp()) * 1000
            if not any(row.start == start for row in candles):
                path, digest = verified_archive(root, source, symbol, interval, date)
                rows = read_zip(path.read_bytes(), interval, volume=False)
                if not rows or rows[0].start != start or rows[-1].end != start + 86_400_000:
                    raise ValueError(f"Unexpected native daily candle for {symbol}")
                candles.extend(rows)
                candles.sort(key=lambda row: row.start)
                hashes.append(f"daily/{date}:{digest}")
        return Series(
            source=source,
            symbol=symbol,
            interval=interval,
            candles=tuple(candles),
            hashes=tuple(hashes),
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        return {(row.source, row.symbol, row.interval): row for row in pool.map(load, jobs)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Verify and cache official Binance USD-M archives")
    parser.add_argument("archive", type=Path)
    options = parser.parse_args()
    for loaded in load_all(options.archive).values():
        print(loaded.source, loaded.symbol, loaded.interval, len(loaded.candles), flush=True)
