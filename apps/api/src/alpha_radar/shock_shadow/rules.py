from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from alpha_radar.event_contracts.shadow_strategy import Candle, continuous, rsi_series, scale
from alpha_radar.event_contracts.strategy import Bar

from .horizon_policy import ENTRY_RULES

VERSION = "event-shock-tip-shadow-v1"
INDEX_SOURCE = "binance_public_index_target_second"
SETTLEMENT_VERSION = "shock-index-second-v1"
HALF_ENTRY = "shock-half-reversal-10m-v1"
HORIZONS = {5: 10, 15: 30}
ALL_HORIZONS = {**HORIZONS, 30: 60, 240: 1440}
ASSETS = {
    symbol: str(uuid5(NAMESPACE_URL, f"alpha-radar:asset:{slug}"))
    for symbol, slug in (("BTCUSDT", "bitcoin"), ("ETHUSDT", "ethereum"))
}
WARMUP = 200
M = 60_000
FRESH_MS = 2_000
MAX_DECISION_MS = 10_000
VOLUME_MULTIPLE = 1.7


def instant(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, UTC)


@dataclass(frozen=True)
class Alert:
    asset: str
    symbol: str
    horizon: int
    period: int
    bucket: int
    close_ms: int
    direction: Literal["higher", "lower"]
    tip: float
    index_tip: float
    band: float
    multiple: float
    rsi: float
    close: float
    index_close: float
    entry_rule: str = VERSION
    opening: float = 0
    index_opening: float = 0
    armed_ms: int = 0

    @property
    def key(self) -> str:
        version = self.entry_rule if self.entry_rule in ENTRY_RULES else VERSION
        return f"{version}/{self.asset}/{self.period}/{self.bucket}"

    def near(self, perp: float, index: float) -> bool:
        if self.entry_rule in ENTRY_RULES:
            return (
                abs(perp - self.close) <= self.band
                and abs(index - self.index_close) <= self.band * self.index_close / self.close
            )
        if self.entry_rule == HALF_ENTRY:
            sign = 1 if self.direction == "higher" else -1
            return all(
                0 < sign * (price - tip) <= sign * (opening - tip) / 2
                for price, tip, opening in (
                    (perp, self.tip, self.opening),
                    (index, self.index_tip, self.index_opening),
                )
            )
        return (
            abs(perp - self.tip) <= self.band
            and abs(index - self.index_tip) <= self.band * self.index_tip / self.tip
        )


def detect(
    symbol: str,
    period: int,
    at: int,
    history: list[Candle],
    minutes: list[Candle],
    index: list[Bar],
) -> Alert | None:
    bucket = (at - 1) // (period * M) * period * M
    if (
        symbol not in ASSETS
        or period not in ALL_HORIZONS
        or at % M
        or len(history) != WARMUP
        or not continuous(history, period)
        or history[-1].closed != instant(bucket)
        or not minutes
        or not continuous(minutes, 1)
        or minutes[0].opened != instant(bucket)
        or minutes[-1].closed != instant(at)
        or len(index) != len(minutes)
        or any(not c.confirmed or c.volume is None or c.volume < 0 for c in history + minutes)
        or any(
            not b.is_closed or b.open_time != c.opened or b.close_time != c.closed
            for b, c in zip(index, minutes, strict=True)
        )
    ):
        raise ValueError("incomplete_causal_history")
    prior = history[-20:]
    threshold = sum(c.volume or 0 for c in prior) / 20
    band = scale(history) * 0.1
    if threshold <= 0 or band <= 0:
        return None
    top, bottom = max(c.high for c in prior), min(c.low for c in prior)
    hi = lo = 0
    volume = 0.0
    for i, current in enumerate(minutes):
        if current.high > minutes[hi].high:
            hi = i
        if current.low < minutes[lo].low:
            lo = i
        volume += current.volume or 0
        multiple = volume / threshold
        if multiple < VOLUME_MULTIPLE:
            continue
        up, down = minutes[hi].high > top, minutes[lo].low < bottom
        if up and down:
            return None
        rsi = rsi_series([*history, current])[-1]
        if not ((up and rsi >= 70) or (down and rsi <= 30)):
            continue
        if i != len(minutes) - 1:  # First qualifying minute already passed.
            return None
        return Alert(
            ASSETS[symbol],
            symbol,
            ALL_HORIZONS[period],
            period,
            bucket,
            at,
            "lower" if up else "higher",
            minutes[hi].high if up else minutes[lo].low,
            float(index[hi].high if up else index[lo].low),
            band,
            multiple,
            rsi,
            current.close,
            float(index[i].close),
        )
    return None


@dataclass(frozen=True)
class Tick:
    price: Decimal
    event: int
    received: int

    def fresh(self, now: int) -> bool:
        return 0 <= now - self.received <= FRESH_MS and 0 <= now - self.event <= FRESH_MS


@dataclass(frozen=True)
class Snapshot:
    perp: Tick
    index: Tick
    start: int
    low: float
    high: float
    index_low: float
    index_high: float
    covered: bool

    def reason(self, alert: Alert, now: int) -> str:
        if not alert.near(alert.close, alert.index_close):
            return "alert_outside_band"
        half = alert.entry_rule == HALF_ENTRY
        if (
            not self.covered
            or self.start != (alert.bucket if half else alert.close_ms)
            or not 0 <= now - alert.close_ms <= MAX_DECISION_MS
            or (not half and min(self.perp.event, self.index.event) < alert.close_ms)
            or (half and now >= alert.bucket + 5 * M)
            or not self.perp.fresh(now)
            or not self.index.fresh(now)
        ):
            return "quote_gap"
        if (
            alert.direction == "higher"
            and (
                self.low < alert.tip
                or (alert.entry_rule not in ENTRY_RULES and self.index_low < alert.index_tip)
            )
            or alert.direction == "lower"
            and (
                self.high > alert.tip
                or (alert.entry_rule not in ENTRY_RULES and self.index_high > alert.index_tip)
            )
        ):
            return "new_extreme"
        if not alert.near(float(self.perp.price), float(self.index.price)):
            return "request_outside_band"
        return "requested"
