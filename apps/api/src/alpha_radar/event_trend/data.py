from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from urllib.request import urlopen

ARCHIVE = "https://data.binance.vision/data/futures/um"
SYMBOLS = ("BTCUSDT", "ETHUSDT")
MINUTES = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240, "1d": 1440}
VERSION = "event-trend-v1.predeclared.1"


@dataclass(frozen=True, slots=True)
class Candle:
    start: int
    end: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None


@dataclass(frozen=True)
class Series:
    symbol: str
    interval: str
    source: str
    candles: tuple[Candle, ...]
    hashes: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.symbol not in SYMBOLS or self.interval not in MINUTES:
            raise ValueError("Unsupported series identity")
        if self.source not in ("indexPriceKlines", "klines"):
            raise ValueError("Unsupported Binance USD-M archive type")
        if any(a.start >= b.start for a, b in zip(self.candles, self.candles[1:], strict=False)):
            raise ValueError("Duplicate or unordered candle identity")


def read_zip(payload: bytes, interval: str, *, volume: bool) -> tuple[Candle, ...]:
    duration = MINUTES[interval] * 60_000
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        (member,) = archive.namelist()
        with archive.open(member) as raw:
            rows = csv.reader(io.TextIOWrapper(raw, encoding="utf-8"))
            candles: list[Candle] = []
            for row in rows:
                if row and row[0] == "open_time" and not candles:
                    continue
                start, end = int(row[0]), int(row[6]) + 1
                opening, high, low, close = (Decimal(price) for price in row[1:5])
                size = Decimal(row[5]) if volume else None
                if (
                    start % duration
                    or end != start + duration
                    or not all(p.is_finite() and p > 0 for p in (opening, high, low, close))
                    or not low <= min(opening, close) <= max(opening, close) <= high
                    or (size is not None and (not size.is_finite() or size < 0))
                ):
                    raise ValueError(f"Invalid Binance candle at {start}")
                candles.append(Candle(start, end, opening, high, low, close, size))
    return tuple(candles)


def fetch(path: str) -> bytes:
    with urlopen(f"{ARCHIVE}/{path}", timeout=25) as response:
        return response.read()


def verified_archive(
    root: Path, source: str, symbol: str, interval: str, date: str
) -> tuple[Path, str]:
    daily = len(date) == 10
    name = f"{symbol}-{interval}-{date}.zip"
    relative = f"{source}/{symbol}/{interval}/{name}"
    destination = root / "daily" / relative if daily else root / relative
    remote = f"{'daily' if daily else 'monthly'}/{relative}"
    checksum_file = destination.with_suffix(".zip.CHECKSUM")
    checksum = checksum_file.read_bytes() if checksum_file.exists() else fetch(f"{remote}.CHECKSUM")
    digest, basename = checksum.decode("ascii").split()
    content = destination.read_bytes() if destination.exists() else fetch(remote)
    if basename != name or hashlib.sha256(content).hexdigest() != digest:
        raise ValueError(f"Binance checksum mismatch: {relative}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not destination.exists():
        destination.write_bytes(content)
    if not checksum_file.exists():
        checksum_file.write_bytes(checksum)
    return destination, digest


def inputs(root: Path, month_map: dict[str, tuple[str, ...]]) -> dict[tuple[str, str, str], Series]:
    jobs = [
        (source, symbol, interval, months)
        for source in ("indexPriceKlines", "klines")
        for symbol in SYMBOLS
        for interval, months in month_map.items()
        if source == "indexPriceKlines" or interval in ("1m", "5m", "15m", "1h")
    ]

    def load(job: tuple[str, str, str, tuple[str, ...]]) -> Series:
        source, symbol, interval, months = job
        candles: list[Candle] = []
        hashes: list[str] = []
        for month in months:
            path, digest = verified_archive(root, source, symbol, interval, month)
            candles.extend(read_zip(path.read_bytes(), interval, volume=source == "klines"))
            hashes.append(f"{month}:{digest}")
        if source == "indexPriceKlines" and interval == "1d" and "2026-06" in months:
            # The June monthly archive omits this day. Use its original native daily archive.
            date = "2026-06-29"
            start = int(datetime.fromisoformat(date).replace(tzinfo=UTC).timestamp()) * 1000
            if not any(row.start == start for row in candles):
                path, digest = verified_archive(root, source, symbol, interval, date)
                (row,) = read_zip(path.read_bytes(), interval, volume=False)
                if row.start != start:
                    raise ValueError(f"Unexpected native daily candle for {symbol}")
                candles.append(row)
                candles.sort(key=lambda row: row.start)
                hashes.append(f"daily/{date}:{digest}")
        return Series(symbol, interval, source, tuple(candles), tuple(hashes))

    with ThreadPoolExecutor(max_workers=4) as pool:
        return {(s.source, s.symbol, s.interval): s for s in pool.map(load, jobs)}


def iso(milliseconds: int) -> str:
    return datetime.fromtimestamp(milliseconds / 1000, UTC).isoformat()


def coverage(series: Series) -> dict[str, object]:
    candles = series.candles
    missing = sum(
        (b.start - a.end) // (MINUTES[series.interval] * 60_000)
        for a, b in zip(candles, candles[1:], strict=False)
    )
    return {
        "symbol": series.symbol,
        "interval": series.interval,
        "source": series.source,
        "rows": len(candles),
        "first_open": iso(candles[0].start),
        "last_close": iso(candles[-1].end),
        "internal_missing": missing,
        "archives": series.hashes,
        "manifest_sha256": hashlib.sha256(json.dumps(series.hashes).encode()).hexdigest(),
    }


def research_months() -> dict[str, tuple[str, ...]]:
    short = tuple(f"2026-{month:02d}" for month in range(7, 12))
    long = tuple(f"2025-{month:02d}" for month in range(9, 13)) + tuple(
        f"2026-{month:02d}" for month in range(1, 12)
    )
    return {interval: long if interval == "1d" else short for interval in MINUTES}
