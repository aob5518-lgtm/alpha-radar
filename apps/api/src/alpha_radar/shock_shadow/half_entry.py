"""Causal 5m volume shock and observed two-price reversal for 10m paper orders."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from alpha_radar.event_contracts.shadow_strategy import Candle, continuous, rsi_series

from .public import decimal_price
from .rules import (
    ASSETS,
    FRESH_MS,
    HALF_ENTRY,
    VOLUME_MULTIPLE,
    WARMUP,
    Alert,
    M,
    Snapshot,
    Tick,
    instant,
)

WIDTH = 5 * M


@dataclass(frozen=True)
class Update:
    candle: Candle
    tick: Tick
    start: int

    @classmethod
    def parse(cls, symbol: str, data: dict[str, Any], received: int) -> Update:
        k = data["k"]
        start = int(k["t"])
        if (
            data["s"] != symbol
            or k["s"] != symbol
            or data["e"] != "kline"
            or k["i"] != "5m"
            or start % WIDTH
            or int(k["T"]) != start + WIDTH - 1
            or type(k["x"]) is not bool
            or type(data["E"]) is not int
        ):
            raise ValueError("invalid_five_minute_update")
        o, h, lo, c = (decimal_price(k[key]) for key in ("o", "h", "l", "c"))
        volume = Decimal(k["v"])
        if not volume.is_finite() or volume < 0 or not lo <= min(o, c) <= max(o, c) <= h:
            raise ValueError("invalid_five_minute_ohlcv")
        return cls(
            Candle(
                instant(start),
                instant(start + WIDTH),
                float(o),
                float(h),
                float(lo),
                float(c),
                float(volume),
                k["x"],
            ),
            Tick(c, data["E"], received),
            start,
        )


class HalfEntry:
    def __init__(self, symbol: str) -> None:
        self.symbol = symbol
        self.final: Update | None = None
        self.current: Update | None = None
        self.history: list[Candle] = []
        self.bucket = -1
        self.index: Tick | None = None
        self.covered = False
        self.opening = self.low = self.high = 0.0
        self.previous: tuple[float, float] | None = None
        self.previous_tips: tuple[float, float] | None = None
        self.armed: Literal["higher", "lower"] | None = None
        self.armed_ms = 0
        self.finished = False
        self.reason = "quote_gap"
        self.multiple = 0.0
        self.rsi = 50.0

    def trade(self, u: Update) -> None:
        if u.candle.confirmed:
            if self.final is None or u.start > self.final.start:
                self.final = u
        elif self.current is None or u.tick.event > self.current.tick.event:
            self.current = u

    def set_history(self, history: list[Candle], bucket: int) -> None:
        final = self.final
        if final is None or final.start + WIDTH != bucket or len(history) != WARMUP:
            return
        # REST can revise a just-closed bar. Anchor the last one to the exchange's close event.
        if history[-1].opened != final.candle.opened:
            return
        history = [*history[:-1], final.candle]
        if continuous(history, 5) and all(c.confirmed and c.volume is not None for c in history):
            self.history = history

    def snapshot(self) -> Snapshot | None:
        u = self.current
        if u is None or self.index is None or u.start != self.bucket:
            return None
        return Snapshot(
            u.tick,
            self.index,
            self.bucket,
            u.candle.low,
            u.candle.high,
            self.low,
            self.high,
            self.covered,
        )

    def observe(self, index: Tick, now: int) -> Alert | None:
        prev = self.index
        if prev and index.event <= prev.event:
            return None
        bucket = index.event // WIDTH * WIDTH
        price = float(index.price)
        consecutive = bool(
            prev
            and 0 < index.event - prev.event <= FRESH_MS
            and 0 <= index.received - prev.received <= FRESH_MS
            and index.fresh(now)
        )
        self.index = index
        if self.bucket != bucket:
            self.bucket = bucket
            self.opening = self.low = self.high = price
            self.covered = consecutive and index.event - bucket <= FRESH_MS
            self.armed, self.previous, self.finished = None, None, False
            self.previous_tips = None
            self.armed_ms, self.multiple, self.rsi = 0, 0.0, 50.0
        self.low, self.high = min(self.low, price), max(self.high, price)
        self.covered = self.covered and consecutive
        u, snap = self.current, self.snapshot()
        if self.finished:
            return None
        if (
            not self.covered
            or snap is None
            or u is None
            or not u.tick.fresh(now)
            or not self.history
            or self.history[-1].closed != instant(bucket)
        ):
            self.previous = None
            self.reason = "quote_gap"
            return None
        c = u.candle
        previous, self.previous = self.previous, (c.close, price)
        prior = self.history[-20:]
        baseline = sum(b.volume or 0 for b in prior) / 20
        self.multiple = (c.volume or 0) / baseline if baseline > 0 else 0
        self.rsi = rsi_series([*self.history, c])[-1]
        if self.multiple < VOLUME_MULTIPLE:
            self.reason = "waiting_volume"
            return None
        up, down = c.high > max(b.high for b in prior), c.low < min(b.low for b in prior)
        if up and down:
            self.reason, self.finished = "both_extremes", True
            return None
        if self.armed is None:
            if down and self.rsi <= 30:
                self.armed = "higher"
            elif up and self.rsi >= 70:
                self.armed = "lower"
            else:
                self.reason = "rsi_not_extreme" if up or down else "no_breakout"
                return None
            self.armed_ms = now
            previous = None
        higher = self.armed == "higher"
        tip, itip = (c.low, self.low) if higher else (c.high, self.high)
        old_tips, self.previous_tips = self.previous_tips, (tip, itip)
        sign = 1 if higher else -1
        if any(
            sign * (v - t) > sign * (o - t) / 2
            for v, t, o in ((c.close, tip, c.opening), (price, itip, self.opening))
        ):
            self.reason, self.finished = "half_passed", True
            return None
        self.reason = "half_wait_turn"
        if old_tips != self.previous_tips:
            return None
        if not previous or sign * (c.close - previous[0]) <= 0 or sign * (price - previous[1]) <= 0:
            return None
        alert = Alert(
            ASSETS[self.symbol],
            self.symbol,
            10,
            5,
            bucket,
            now,
            self.armed,
            tip,
            itip,
            0,
            self.multiple,
            self.rsi,
            c.close,
            price,
            HALF_ENTRY,
            c.opening,
            self.opening,
            self.armed_ms,
        )
        if not alert.near(c.close, price):
            return None
        self.reason, self.finished = "qualified", True
        return alert
