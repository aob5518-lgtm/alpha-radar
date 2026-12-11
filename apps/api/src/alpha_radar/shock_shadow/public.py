from __future__ import annotations

import json
import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx
from pydantic import RootModel

from alpha_radar.event_contracts.provider import BinanceIndexProvider
from alpha_radar.event_contracts.shadow_strategy import Candle
from alpha_radar.event_evidence_observer.protocol import WS_URL

from .monitor import ScanSlot, describe
from .rules import ASSETS, FRESH_MS, HORIZONS, WARMUP, Alert, M, Snapshot, Tick, detect, instant

STREAM = WS_URL + "".join(f"/{s.lower()}@kline_1m" for s in ASSETS)


class Candles:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.index = BinanceIndexProvider(client)
        self.prior: dict[tuple[str, int], tuple[int, list[Candle]]] = {}
        self.slots: dict[tuple[str, int], ScanSlot] = {}

    async def trades(self, symbol: str, width: int, end: int, count: int) -> list[Candle]:
        response = await self.client.get(
            "https://fapi.binance.com/fapi/v1/klines",
            params={
                "symbol": symbol,
                "interval": "4h" if width == 240 else f"{width}m",
                "limit": count,
                "endTime": end - 1,
            },
        )
        response.raise_for_status()
        rows = RootModel[list[list[str | int | float]]].model_validate(response.json()).root
        bars: list[Candle] = []
        for row in rows:
            start = int(row[0])
            if len(row) < 7 or int(row[6]) + 1 != start + width * M:
                raise ValueError("invalid_perp_timestamp")
            o, h, lo, c, volume = map(float, row[1:6])
            if not (
                all(map(math.isfinite, (o, h, lo, c, volume)))
                and 0 < lo <= min(o, c) <= max(o, c) <= h
                and volume >= 0
            ):
                raise ValueError("invalid_perp_ohlcv")
            bars.append(Candle(instant(start), instant(start + width * M), o, h, lo, c, volume))
        return bars

    async def alerts(
        self, symbol: str, at: int, widths: tuple[int, ...] = tuple(HORIZONS)
    ) -> list[Alert]:
        window = max(widths) * M
        base = (at - 1) // window * window
        size = (at - base) // M
        minutes = await self.trades(symbol, 1, at, size)
        index = await self.index.fetch(symbol, end=instant(at), limit=size)
        found: list[Alert] = []
        for width in widths:
            bucket = (at - 1) // (width * M) * (width * M)
            key = (symbol, width)
            if key not in self.prior or self.prior[key][0] != bucket:
                self.prior[key] = (bucket, await self.trades(symbol, width, bucket, WARMUP))
            offset = (bucket - base) // M
            alert = detect(symbol, width, at, self.prior[key][1], minutes[offset:], index[offset:])
            self.slots[key] = describe(
                symbol, width, at, self.prior[key][1], minutes[offset:], triggered=alert is not None
            )
            if alert:
                found.append(alert)
        return found


def decimal_price(raw: Any) -> Decimal:
    if not isinstance(raw, str):
        raise ValueError("invalid_price")
    value = Decimal(raw)
    if not value.is_finite() or value <= 0:
        raise ValueError("invalid_price")
    return value


def closed_minute(symbol: str, data: dict[str, Any], received: int) -> Candle | None:
    k = data["k"]
    start = int(k["t"])
    if (
        data["s"] != symbol
        or k["s"] != symbol
        or data["e"] != "kline"
        or k["i"] != "1m"
        or type(k["x"]) is not bool
        or type(data["E"]) is not int
        or start % M
        or int(k["T"]) + 1 != start + M
        or data["E"] > received + FRESH_MS
    ):
        raise ValueError("invalid_closed_minute")
    if not k["x"]:
        return None
    if received < start + M - 1 or data["E"] < start + M - 1:
        raise ValueError("future_closed_minute")
    o, h, low, close = (decimal_price(k[key]) for key in ("o", "h", "l", "c"))
    volume = Decimal(k["v"])
    if not volume.is_finite() or volume < 0 or not low <= min(o, close) <= max(o, close) <= h:
        raise ValueError("invalid_closed_ohlcv")
    return Candle(
        instant(start),
        instant(start + M),
        float(o),
        float(h),
        float(low),
        float(close),
        float(volume),
    )


@dataclass
class Quotes:
    index: Tick | None = None
    perp: Tick | None = None
    start: int = -1
    perp_start: int = -1
    index_low: float = 0
    index_high: float = 0
    low: float = 0
    high: float = 0
    covered: bool = False

    def consume(self, symbol: str, raw: dict[str, Any], received: int) -> Tick | None:
        stream = raw["stream"]
        d = raw["data"]
        if symbol not in ASSETS or d["s"] != symbol or type(d["E"]) is not int:
            raise ValueError("unexpected_message_identity")
        event = int(d["E"])
        if stream == f"{symbol.lower()}@markPrice@1s" and d["e"] == "markPriceUpdate":
            tick = Tick(decimal_price(d["i"]), event, received)
            old = self.index
            if old and event <= old.event:
                return None
            start = event // M * M
            continuous = bool(
                old
                and 0 < event - old.event <= FRESH_MS
                and 0 <= received - old.received <= FRESH_MS
                and tick.fresh(received)
            )
            if self.start != start:
                self.start = start
                self.index_low = self.index_high = float(tick.price)
                self.covered = continuous and event - start <= FRESH_MS
            else:
                self.index_low = min(self.index_low, float(tick.price))
                self.index_high = max(self.index_high, float(tick.price))
                self.covered = self.covered and continuous
            self.index = tick
            return tick
        if stream != f"{symbol.lower()}@kline_1m" or d["e"] != "kline":
            raise ValueError("unexpected_public_stream")
        k = d["k"]
        if (
            k["s"] != symbol
            or k["i"] != "1m"
            or int(k["T"]) + 1 != int(k["t"]) + M
            or int(k["t"]) % M
        ):
            raise ValueError("invalid_live_kline")
        if self.perp and event <= self.perp.event:
            return None
        price, low, high = (decimal_price(k[key]) for key in ("c", "l", "h"))
        if not low <= price <= high:
            raise ValueError("invalid_live_ohlc")
        self.perp = Tick(price, event, received)
        self.perp_start = int(k["t"])
        self.low, self.high = float(low), float(high)
        return None

    def snapshot(self) -> Snapshot | None:
        if self.perp is None or self.index is None or self.start != self.perp_start:
            return None
        return Snapshot(
            self.perp,
            self.index,
            self.start,
            self.low,
            self.high,
            self.index_low,
            self.index_high,
            self.covered,
        )


def decode(raw: str | bytes) -> tuple[str, dict[str, Any]]:
    payload: dict[str, Any] = json.loads(raw)
    symbol = payload["data"]["s"]
    if symbol not in ASSETS:
        raise ValueError("unknown_market")
    return symbol, payload
