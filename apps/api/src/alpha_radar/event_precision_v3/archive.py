from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from io import TextIOWrapper
from pathlib import Path
from zipfile import ZipFile

from alpha_radar.event_trend.data import MINUTES, Candle, Series, coverage, iso, read_zip

SYMBOL = "BTCUSDT"
INDEX = "indexPriceKlines"
TRADE = "klines"
STEP = MINUTES["5m"] * 60_000
HEADER = (
    "open_time",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "close_time",
    "quote_volume",
    "count",
    "taker_buy_volume",
    "taker_buy_quote_volume",
    "ignore",
)


@dataclass(frozen=True, slots=True)
class FlowBar:
    start: int
    end: int
    base: Decimal
    quote: Decimal
    trades: int
    buy_base: Decimal
    buy_quote: Decimal

    @property
    def sell_base(self) -> Decimal:
        return self.base - self.buy_base

    @property
    def sell_quote(self) -> Decimal:
        return self.quote - self.buy_quote

    def imbalance(self, *, quote: bool = False) -> Decimal | None:
        total, buy = (self.quote, self.buy_quote) if quote else (self.base, self.buy_base)
        return (2 * buy - total) / total if total else None


def parse_flow(row: list[str]) -> FlowBar:
    if len(row) != len(HEADER):
        raise ValueError("Unexpected USD-M CSV column count")
    start, end = int(row[0]), int(row[6]) + 1
    base, quote, buy_base, buy_quote = (Decimal(row[i]) for i in (5, 7, 9, 10))
    trades = int(row[8])
    values = (base, quote, buy_base, buy_quote)
    if (
        start <= 0
        or start % STEP
        or end != start + STEP
        or not all(value.is_finite() and value >= 0 for value in values)
        or buy_base > base
        or buy_quote > quote
        or trades < 0
        or (base == 0) != (quote == 0)
        or (base == 0 and trades != 0)
    ):
        raise ValueError(f"Invalid USD-M candle flow at {start}")
    return FlowBar(start, end, base, quote, trades, buy_base, buy_quote)


def read_flow(path: Path) -> list[FlowBar]:
    with ZipFile(path) as archive:
        (member,) = archive.namelist()
        if member != path.with_suffix(".csv").name:
            raise ValueError(f"Unexpected USD-M ZIP member in {path.name}")
        with archive.open(member) as raw:
            rows = csv.reader(TextIOWrapper(raw, encoding="utf-8"))
            first = next(rows)
            if first[0] == "open_time" and tuple(first) != HEADER:
                raise ValueError("Unrecognized USD-M CSV header")
            output = [] if first[0] == "open_time" else [parse_flow(first)]
            output.extend(parse_flow(row) for row in rows)
    return output


def load_inputs(
    archive: Path, manifest_path: Path
) -> tuple[dict[tuple[str, str], Series], dict[int, FlowBar], list[dict[str, object]]]:
    series: dict[tuple[str, str], Series] = {}
    flows: list[FlowBar] = []
    provenance: list[dict[str, object]] = []
    required = {
        (source, period) for source in (INDEX, TRADE) for period in ("5m", "15m", "30m", "1h")
    }
    required.add((INDEX, "1m"))
    # JSON is the frozen manifest. Every consumed ZIP must match both it and the provider checksum.
    for record in json.loads(manifest_path.read_bytes()):
        source, interval = str(record["source"]), str(record["interval"])
        if (source, interval) not in required or record["symbol"] != SYMBOL:
            continue
        candles: list[Candle] = []
        for entry in record["archives"]:
            date, digest = entry.split(":")
            daily = date.startswith("daily/")
            date = date.removeprefix("daily/")
            name = f"{SYMBOL}-{interval}-{date}.zip"
            location = archive / "daily" if daily else archive
            path = location / source / SYMBOL / interval / name
            payload = path.read_bytes()
            provider_checksum = path.with_suffix(".zip.CHECKSUM").read_text().split()
            if provider_checksum != [digest, name] or hashlib.sha256(payload).hexdigest() != digest:
                raise ValueError(f"Checksum mismatch in {path.name}")
            rows = read_zip(payload, interval, volume=source == TRADE)
            if not rows or any(not iso(row.start).startswith(date) for row in rows):
                raise ValueError(f"Wrong archive date in {path.name}")
            candles.extend(rows)
            if (source, interval) == (TRADE, "5m"):
                parsed = read_flow(path)
                if [(r.start, r.end, r.base) for r in parsed] != [
                    (r.start, r.end, r.volume) for r in rows
                ]:
                    raise ValueError(f"Flow to OHLCV alignment failed for {path.name}")
                flows.extend(parsed)
        loaded = Series(
            SYMBOL,
            interval,
            source,
            tuple(sorted(candles, key=lambda c: c.start)),
            tuple(record["archives"]),
        )
        actual = coverage(loaded)
        if json.dumps(actual, sort_keys=True) != json.dumps(record, sort_keys=True):
            raise ValueError(f"Frozen input coverage differs for {source}/{interval}")
        series[source, interval] = loaded
        provenance.append(actual)
    if set(series) != required:
        raise ValueError("Incomplete BTC input archive")
    if any(a.end != b.start for a, b in zip(flows, flows[1:], strict=False)):
        raise ValueError("Trade flow has missing, duplicate or unordered bars")
    return series, {bar.start: bar for bar in flows}, provenance
