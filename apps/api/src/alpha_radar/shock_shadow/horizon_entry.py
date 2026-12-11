"""Closed-minute, causal entry rules sharing the existing paper account."""

from collections import deque
from dataclasses import dataclass, replace
from datetime import timedelta
from hashlib import sha256
from json import dumps
from math import isfinite
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from alpha_radar.event_contracts.shadow_strategy import Candle, continuous, ema, rsi_series, scale

from .horizon_policy import POLICY as P
from .horizon_policy import POLICY_HASH, PULLBACK, REVERSAL, VERSION
from .monitor import ScanSlot, VolumeNotice
from .rules import ASSETS, MAX_DECISION_MS, Alert, M, Snapshot, instant

Direction = Literal["higher", "lower"]


def record(c: Candle) -> dict[str, object]:
    return dict(
        opened=c.opened.isoformat(),
        closed=c.closed.isoformat(),
        open=c.opening,
        high=c.high,
        low=c.low,
        close=c.close,
        volume=c.volume,
    )


def aggregate(rows: list[Candle], width: int) -> list[Candle]:
    groups: dict[int, list[Candle]] = {}
    for c in rows:
        start = int(c.opened.timestamp() * 1000) // (width * M) * width * M
        groups.setdefault(start, []).append(c)
    return [
        Candle(
            instant(start),
            instant(start + width * M),
            group[0].opening,
            max(c.high for c in group),
            min(c.low for c in group),
            group[-1].close,
            sum(c.volume or 0 for c in group),
        )
        for start, group in groups.items()
        if len(group) == width and group[0].opened == instant(start) and continuous(group, 1)
    ]


def trend(rows: list[Candle]) -> str:
    if len(rows) < P.ema_history_bars:
        return "unknown"
    closes = [c.close for c in rows[-P.ema_history_bars :]]
    current, previous = ema(closes, P.ema_period), ema(closes[: -P.slope_bars], P.ema_period)
    if closes[-1] > current > previous:
        return "up"
    if closes[-1] < current < previous:
        return "down"
    return "range"


@dataclass(frozen=True)
class Candidate:
    symbol: str
    horizon: int
    period: int
    bucket: int
    confirm_ms: int
    direction: Direction
    rule: str
    level: float
    opposite: float
    tip: float
    original_tip: float
    atr: float
    close: float
    multiple: float
    rsi: float
    expires_ms: int
    context: dict[str, object]
    phase: str = "setup"

    @property
    def key(self) -> str:
        return f"{self.rule}/{ASSETS[self.symbol]}/{self.period}/{self.bucket}"

    def alert(self, quote: Snapshot) -> Alert:
        return Alert(
            ASSETS[self.symbol],
            self.symbol,
            self.horizon,
            self.period,
            self.bucket,
            self.confirm_ms,
            self.direction,
            self.tip,
            quote.index_low if self.direction == "higher" else quote.index_high,
            self.atr * P.request_slippage_atr,
            self.multiple,
            self.rsi,
            self.close,
            float(quote.index.price),
            self.rule,
        )

    def evidence(self) -> dict[str, object]:
        return dict(
            version=VERSION,
            rule=self.rule,
            parameter_sha256=POLICY_HASH,
            phase=self.phase,
            level=self.level,
            opposite=self.opposite,
            known_extreme=self.tip,
            expires_at=instant(self.expires_ms).isoformat(),
            **self.context,
        )


class HorizonEntry:
    def __init__(self, symbol: str) -> None:
        if symbol not in ASSETS:
            raise ValueError("unknown_market")
        self.symbol = symbol
        self.history: deque[Candle] = deque(maxlen=P.history_minutes)
        self.buffer: deque[Candle] = deque(maxlen=4)
        self.started_ms = 0
        self.ready = False
        self.block_long = self.block_short = True
        self.reversal: Candidate | None = None
        self.pullback: Candidate | None = None
        self.reasons = {10: "warming_up", 30: "warming_up"}
        self.volume = {10: 0.0, 30: 0.0}
        self.rsi = 50.0
        self.environment = {10: "unknown", 30: "unknown"}
        self.notice: VolumeNotice | None = None

    def seed(self, rows: list[Candle], now: int) -> None:
        merged = {c.opened: c for c in [*rows, *self.buffer] if c.closed <= instant(now)}
        ordered = sorted(merged.values(), key=lambda c: c.opened)[-P.history_minutes :]
        if (
            len(ordered) != P.history_minutes
            or not continuous(ordered, 1)
            or ordered[-1].closed != instant(now // M * M)
            or any(
                not c.confirmed
                or c.volume is None
                or c.volume < 0
                or not isfinite(c.volume)
                or not all(isfinite(v) and v > 0 for v in (c.opening, c.high, c.low, c.close))
                or not c.low <= min(c.opening, c.close) <= max(c.opening, c.close) <= c.high
                for c in ordered
            )
        ):
            raise ValueError("incomplete_horizon_warmup")
        self.history = deque(ordered, maxlen=P.history_minutes)
        self.buffer.clear()
        self.started_ms = now
        self.ready = True
        self.reversal = self.pullback = None
        self.rsi = rsi_series(ordered[-P.rsi_history :])[-1]
        # A restart cannot manufacture an old request or re-enter an ongoing RSI episode.
        self.block_long, self.block_short = self.rsi < P.reset_low, self.rsi > P.reset_high
        self.reasons = {10: "waiting_volume", 30: "waiting_pullback"}

    def push(self, c: Candle, observed: int) -> list[Candidate]:
        if (
            not c.confirmed
            or c.closed > instant(observed)
            or not continuous([c], 1)
            or c.volume is None
            or not isfinite(c.volume)
            or c.volume < 0
            or not all(isfinite(v) and v > 0 for v in (c.opening, c.high, c.low, c.close))
            or not c.low <= min(c.opening, c.close) <= max(c.opening, c.close) <= c.high
        ):
            raise ValueError("unclosed_horizon_input")
        if not self.ready:
            self.buffer.append(c)
            return []
        if c.closed <= self.history[-1].closed:
            return []
        if c.opened != self.history[-1].closed:
            result = [replace(x, phase="data_gap") for x in (self.reversal, self.pullback) if x]
            self.ready = False
            self.reversal = self.pullback = None
            self.buffer.append(c)
            self.reasons = {10: "data_gap", 30: "data_gap"}
            return result
        before = list(self.history)
        self.history.append(c)
        rows = list(self.history)
        self.rsi = rsi_series(rows[-P.rsi_history :])[-1]
        self.block_long &= self.rsi < P.reset_low
        self.block_short &= self.rsi > P.reset_high
        if int(c.closed.timestamp() * 1000) <= self.started_ms:
            return []
        if observed - int(c.closed.timestamp() * 1000) > MAX_DECISION_MS:
            self.reasons = {10: "late_signal", 30: "late_signal"}
            expired = [replace(x, phase="late_signal") for x in (self.reversal, self.pullback) if x]
            self.reversal = self.pullback = None
            return expired
        frames = {width: aggregate(rows, width) for width in (3, 5, 15, 30)}
        self.environment[10] = trend(frames[5])
        t15, t30 = trend(frames[15]), trend(frames[30])
        self.environment[30] = t15 if t15 == t30 else "range"
        prior = before[-P.volume_window :]
        baseline = sum(x.volume or 0 for x in prior) / P.volume_window
        self.volume[10] = (c.volume or 0) / baseline if baseline else 0
        context: dict[str, object] = dict(
            first_observed_at=instant(observed).isoformat(),
            input_sha256=sha256(
                dumps([record(x) for x in rows], sort_keys=True).encode()
            ).hexdigest(),
            environment_5m=self.environment[10],
            trend_15m=t15,
            trend_30m=t30,
            trigger=record(c),
            frames={str(w): record(items[-1]) for w, items in frames.items()},
            ema={
                str(w): ema([b.close for b in frames[w][-P.ema_history_bars :]], P.ema_period)
                for w in (5, 15, 30)
            },
        )
        result = self._reversal(c, before, frames[3], context)
        result.extend(self._pullback(c, before[-1], frames[5], context))
        return result

    def _reversal(
        self, c: Candle, before: list[Candle], three: list[Candle], context: dict[str, object]
    ) -> list[Candidate]:
        at = int(c.closed.timestamp() * 1000)
        events: list[Candidate] = []
        if self.reversal is None:
            prior = [b for b in three if b.closed <= c.opened]
            if not prior:
                self.reasons[10] = "warming_up"
                return []
            structure = prior[-1]
            higher = self.rsi <= P.rsi_low and not self.block_long
            lower = self.rsi >= P.rsi_high and not self.block_short
            if self.volume[10] < P.volume_multiple:
                self.reasons[10] = "waiting_volume"
                return []
            if not (higher or lower):
                self.reasons[10] = "rsi_episode_wait"
                return []
            if not (c.low < structure.low if higher else c.high > structure.high):
                self.reasons[10] = "no_structure_break"
                return []
            atr = scale(before)
            if atr <= 0:
                return []
            self.reversal = Candidate(
                self.symbol,
                10,
                1,
                int(c.opened.timestamp() * 1000),
                at,
                "higher" if higher else "lower",
                REVERSAL,
                min(structure.low, (c.opening + c.close) / 2)
                if higher
                else max(structure.high, (c.opening + c.close) / 2),
                max(structure.high, c.high) if higher else min(structure.low, c.low),
                c.low if higher else c.high,
                c.low if higher else c.high,
                atr,
                c.close,
                self.volume[10],
                self.rsi,
                at + P.reversal_wait_minutes * M,
                dict(context, structure_3m=record(structure)),
            )
            if higher:
                self.block_long = True
            else:
                self.block_short = True
            events.append(self.reversal)
            self.notice = VolumeNotice(
                id=uuid5(NAMESPACE_URL, self.reversal.key),
                symbol=self.symbol,
                horizon=10,
                period=1,
                expires_at=c.closed + timedelta(minutes=1),
                dedup_until=instant(self.reversal.expires_ms + 2 * M),
            )
        item = self.reversal
        assert item is not None
        sign = 1 if item.direction == "higher" else -1
        tip = min(item.tip, c.low) if sign == 1 else max(item.tip, c.high)
        item = replace(item, tip=tip)
        self.reversal = item
        failure = (
            "setup_timeout"
            if at > item.expires_ms
            else "structure_invalid"
            if sign * (item.original_tip - tip) > P.adverse_atr * item.atr
            else "price_chased"
            if sign * (c.close - tip) > P.max_reversal_retracement * sign * (item.opposite - tip)
            else None
        )
        if failure:
            self.reversal = None
            self.reasons[10] = failure
            return [*events, replace(item, phase=failure)]
        previous = list(self.history)[-2]
        if (
            sign * (c.close - item.level) > 0
            and sign * (c.close - c.opening) > 0
            and sign * (c.close - previous.close) > 0
        ):
            self.reversal = None
            self.reasons[10] = "qualified"
            return [
                *events,
                replace(
                    item,
                    confirm_ms=at,
                    close=c.close,
                    phase="entry",
                    context=dict(
                        item.context,
                        confirmation=record(c),
                        confirmation_observed_at=context["first_observed_at"],
                        confirmation_input_sha256=context["input_sha256"],
                    ),
                ),
            ]
        self.reasons[10] = "waiting_reclaim"
        return events

    def _pullback(
        self, c: Candle, previous: Candle, five: list[Candle], context: dict[str, object]
    ) -> list[Candidate]:
        at = int(c.closed.timestamp() * 1000)
        events: list[Candidate] = []
        direction = self.environment[30]
        if len(five) < P.ema_history_bars + 1:
            return []
        baseline = sum(x.volume or 0 for x in five[-21:-1]) / P.volume_window
        self.volume[30] = (five[-1].volume or 0) / baseline if baseline else 0
        if direction not in ("up", "down"):
            self.reasons[30] = "trend_unclear"
            if self.pullback:
                events.append(replace(self.pullback, phase="trend_changed"))
                self.pullback = None
            return events
        sign = 1 if direction == "up" else -1
        if self.pullback:
            item = self.pullback
            failure = (
                "setup_timeout"
                if at > item.expires_ms
                else "trend_changed"
                if (item.direction == "higher") != (sign == 1)
                else "structure_invalid"
                if (c.low < item.tip if sign == 1 else c.high > item.tip)
                else None
            )
            if failure:
                self.pullback = None
                self.reasons[30] = failure
                return [replace(item, phase=failure)]
        if self.pullback is None and five[-1].closed == c.closed:
            last = five[-1]
            center = ema([b.close for b in five[-P.ema_history_bars :]], P.ema_period)
            prior_center = ema([b.close for b in five[:-1][-P.ema_history_bars :]], P.ema_period)
            atr = scale(five[:-1])
            if (
                atr > 0
                and sign * (five[-2].close - prior_center) > 0
                and sign * (last.close - last.opening) < 0
                and last.low <= center + P.pullback_zone_atr * atr
                and last.high >= center - P.pullback_zone_atr * atr
                and sign * (last.close - center) >= -P.pullback_close_atr * atr
            ):
                self.pullback = Candidate(
                    self.symbol,
                    30,
                    5,
                    int(last.opened.timestamp() * 1000),
                    at,
                    "higher" if sign == 1 else "lower",
                    PULLBACK,
                    center,
                    last.high if sign == 1 else last.low,
                    last.low if sign == 1 else last.high,
                    last.low if sign == 1 else last.high,
                    scale(list(self.history)[:-1]),
                    c.close,
                    self.volume[30],
                    self.rsi,
                    at + P.pullback_wait_minutes * M,
                    dict(context, pullback_5m=record(last), ema_5m=center, atr_5m=atr),
                )
                events.append(self.pullback)
        item = self.pullback
        if item is not None and (
            sign * (c.close - (previous.high if sign == 1 else previous.low)) > 0
            and sign * (c.close - c.opening) > 0
            and sign * (c.close - item.level) > 0
        ):
            self.pullback = None
            self.reasons[30] = "qualified"
            return [
                *events,
                replace(
                    item,
                    confirm_ms=at,
                    close=c.close,
                    phase="entry",
                    context=dict(
                        item.context,
                        confirmation=record(c),
                        confirmation_observed_at=context["first_observed_at"],
                        confirmation_input_sha256=context["input_sha256"],
                    ),
                ),
            ]
        self.reasons[30] = "waiting_resume" if item else "waiting_pullback"
        return events

    def slots(self, now: int, quote: Snapshot | None) -> list[ScanSlot]:
        last = int(self.history[-1].closed.timestamp() * 1000) if self.history else 0
        quality = (
            "warming_up"
            if not self.ready
            else "data_gap"
            if now - last >= M + MAX_DECISION_MS
            else "quote_gap"
            if quote is None
            or not quote.covered
            or not quote.perp.fresh(now)
            or not quote.index.fresh(now)
            else None
        )
        return [
            ScanSlot(
                symbol=self.symbol,
                period=1 if horizon == 10 else 5,
                horizon=horizon,
                bucket=last,
                multiple=self.volume[horizon],
                rsi=self.rsi,
                reason=quality or self.reasons[horizon],
                strategy=REVERSAL if horizon == 10 else PULLBACK,
                environment=self.environment[horizon],
                notice=self.notice
                if horizon == 10 and self.notice and instant(now) < self.notice.expires_at
                else None,
            )
            for horizon in (10, 30)
        ]
