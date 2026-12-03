from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from alpha_radar.event_precision.config import DAY, MINUTE
from alpha_radar.event_trend.data import MINUTES, Candle, Series, read_zip

SYMBOL = "BTCUSDT"
SOURCE = "indexPriceKlines"
STEP = 5 * MINUTE
MARKET = "Binance USD-M BTCUSDT indexPriceKlines"


def at_ms(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp()) * 1000


def utc_day(at: int) -> date:
    return datetime.fromtimestamp(at / 1000, UTC).date()


@dataclass(frozen=True, slots=True)
class ArchiveFile:
    path: str
    sha256: str
    rows: int


@dataclass(frozen=True, slots=True)
class IndexInput:
    series: Series
    archives: tuple[ArchiveFile, ...]
    expected: int
    missing: int


def load_file(
    root: Path, interval: str, day: date, *, daily: bool
) -> tuple[tuple[Candle, ...], ArchiveFile] | None:
    period = day.isoformat() if daily else day.strftime("%Y-%m")
    filename = f"{SYMBOL}-{interval}-{period}.zip"
    rel = Path(SOURCE, SYMBOL, interval, filename)
    if daily:
        rel = Path("daily") / rel
    path = root / rel
    checksum_path = path.with_suffix(".zip.CHECKSUM")
    if not path.exists() and not checksum_path.exists():
        return None
    payload = path.read_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    if checksum_path.read_text(encoding="ascii").split() != [digest, filename]:
        raise ValueError(f"Invalid Binance archive checksum for {rel}")
    with ZipFile(BytesIO(payload)) as archive:
        if archive.namelist() != [path.with_suffix(".csv").name]:
            raise ValueError(f"Invalid Binance archive member for {rel}")
    rows = read_zip(payload, interval, volume=False)
    if (
        not rows
        or any(not utc_day(row.start).isoformat().startswith(period) for row in rows)
        or any(a.start >= b.start for a, b in zip(rows, rows[1:], strict=False))
    ):
        raise ValueError(f"Invalid Binance archive timestamp sequence for {rel}")
    return rows, ArchiveFile(rel.as_posix(), digest, len(rows))


def load_index(root: Path, interval: str, start: int, end: int) -> IndexInput:
    if interval not in ("1m", "5m"):
        raise ValueError("Expected native Binance index 1m or 5m")
    step = MINUTES[interval] * MINUTE
    first = ((start + step - 1) // step) * step
    expected = max(0, end // step - first // step)
    by_start: dict[int, Candle] = {}
    archived: list[ArchiveFile] = []

    def add(package: tuple[tuple[Candle, ...], ArchiveFile] | None) -> None:
        if package is None:
            return
        rows, origin = package
        archived.append(origin)
        for row in rows:
            if first <= row.start and row.end <= end:
                if by_start.setdefault(row.start, row) != row:
                    raise ValueError(f"Conflicting native index archives at {row.start}")

    day = utc_day(start)
    month_loaded = None
    while at_ms(day) < end:
        month = day.replace(day=1)
        if month != month_loaded:
            add(load_file(root, interval, month, daily=False))
            month_loaded = month
        day_start = at_ms(day)
        if any(
            stamp not in by_start
            for stamp in range(
                max(first, day_start), min(end // step * step, day_start + DAY), step
            )
        ):
            add(load_file(root, interval, day, daily=True))
        day += timedelta(days=1)
    series = Series(
        SYMBOL,
        interval,
        SOURCE,
        tuple(by_start[key] for key in sorted(by_start)),
        tuple(f"{item.path}:{item.sha256}" for item in archived),
    )
    return IndexInput(series, tuple(archived), expected, expected - len(by_start))
