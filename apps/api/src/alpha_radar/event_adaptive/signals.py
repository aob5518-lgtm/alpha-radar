from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from decimal import Decimal
from statistics import median
from typing import Literal

from alpha_radar.event_precision.study import direction
from alpha_radar.event_precision.td9 import scan
from alpha_radar.event_trend.data import MINUTES, Candle, Series
from alpha_radar.event_trend.pricing import proxy_label
from alpha_radar.event_trend.strategy import Direction

from .replay import MINUTE, ZERO, Candidate, Horizon, Opportunity

Model = Literal["pullback", "range"]


def ranges(bars: tuple[Candle, ...]) -> list[Decimal]:
    return [
        max(bar.high - bar.low, abs(bar.high - prior.close), abs(bar.low - prior.close))
        for prior, bar in zip(bars, bars[1:], strict=False)
    ]


def consecutive(bars: tuple[Candle, ...], step: int) -> bool:
    return all(
        a.end == b.start and b.end - b.start == step for a, b in zip(bars, bars[1:], strict=False)
    )


def signal_shapes(
    trigger: tuple[Candle, ...], context: tuple[Candle, ...]
) -> tuple[Direction | None, Direction | None]:
    if len(trigger) < 21 or len(context) < 55:
        return None, None
    bar, prior = trigger[-1], trigger[-2]
    atr = sum(ranges(trigger[-15:]), ZERO) / 14
    env_atr = sum(ranges(context[-15:]), ZERO) / 14
    if atr <= 0 or env_atr <= 0:
        return None, None
    ma50 = sum((b.close for b in context[-50:]), ZERO) / 50
    ma20 = sum((b.close for b in context[-20:]), ZERO) / 20
    slope = (ma20 - sum((b.close for b in context[-25:-5]), ZERO) / 20) / env_atr
    direction: Direction | None = None
    for sign, side in ((1, "higher"), (-1, "lower")):
        if sign * (ma20 - ma50) < env_atr * Decimal(".25") or sign * slope < Decimal(".15"):
            continue
        swing = trigger[-4:-1]
        edge = min(b.low for b in swing) if sign > 0 else max(b.high for b in swing)
        depth = sign * (swing[0].close - edge) / atr
        if (
            Decimal(".5") <= depth <= Decimal("1.5")
            and min(sign * (b.close - ma50) for b in (*swing, bar)) >= 0
            and sign * (bar.close - bar.open) >= atr * Decimal(".25")
            and sign * (bar.close - (prior.high if sign > 0 else prior.low)) > 0
        ):
            direction = "higher" if side == "higher" else "lower"
    closes = [b.close for b in context[-21:]]
    path = sum(abs(b - a) for a, b in zip(closes, closes[1:], strict=False))
    er = abs(closes[-1] - closes[0]) / path if path else 0
    high, low = max(b.high for b in trigger[:-1]), min(b.low for b in trigger[:-1])
    width = (high - low) / atr
    reversal: Direction | None = None
    if (
        abs(slope) <= Decimal(".15")
        and er <= Decimal(".30")
        and env_atr <= 2 * median(b.high - b.low for b in context[-50:])
        and 2 <= width <= 10
        and not (bar.low <= low and bar.high >= high)
    ):
        if (
            0 <= low - bar.low <= atr * Decimal(".5")
            and low + atr * Decimal(".10") <= bar.close < high
            and bar.close > bar.open
        ):
            reversal = "higher"
        elif (
            0 <= bar.high - high <= atr * Decimal(".5")
            and low < bar.close <= high - atr * Decimal(".10")
            and bar.close < bar.open
        ):
            reversal = "lower"
    return direction, reversal


def generate(
    trigger: Series,
    background: Series,
    pricing: Series,
    horizon: Horizon,
    start: int,
    end: int,
) -> tuple[list[Opportunity], set[str], dict[str, int]]:
    expected = ("1m", "5m") if horizon == 10 else ("5m", "15m")
    if (
        (trigger.interval, background.interval) != expected
        or trigger.symbol != background.symbol
        or trigger.symbol != pricing.symbol
        or trigger.source != "klines"
        or background.source != "klines"
        or pricing.source != "indexPriceKlines"
        or pricing.interval != "1m"
    ):
        raise ValueError("Unexpected market, interval or source identity")
    trigger_step, env_step = (MINUTES[interval] * MINUTE for interval in expected)
    ends = [b.end for b in background.candles]
    minute = {b.start: b for b in pricing.candles}
    td9 = {
        (event.at, direction(event))
        for event in scan(trigger, "simple", end - 1)
        if event.status == "TD9_CONFIRMED"
    }
    out: list[Opportunity] = []
    td9_subset: set[str] = set()
    outcomes: Counter[str] = Counter()
    previous: dict[Model, Direction | None] = {"pullback": None, "range": None}
    for i, bar in enumerate(trigger.candles):
        if bar.end + 5_000 >= end:
            break
        ctx = bisect_right(ends, bar.end)
        t = trigger.candles[max(0, i - 20) : i + 1]
        h = background.candles[max(0, ctx - 55) : ctx]
        if (
            len(t) < 21
            or len(h) < 55
            or bar.end - h[-1].end >= env_step
            or not consecutive(t, trigger_step)
            or not consecutive(h, env_step)
        ):
            previous = {"pullback": None, "range": None}
            if bar.end >= start:
                outcomes["insufficient_or_gapped"] += 1
            continue
        pullback, reversal = signal_shapes(t, h)
        shapes: tuple[tuple[Model, Direction | None], ...] = (
            ("pullback", pullback),
            ("range", reversal),
        )
        for name, side in shapes:
            repeated = side is not None and side == previous[name]
            previous[name] = side
            if bar.end + 5_000 < start:
                continue
            if side is None or repeated:
                outcomes[f"{name}_repeated" if repeated else f"{name}_shape_rejected"] += 1
                continue
            request = bar.end + 5_000
            c = Candidate(
                f"{name}:{trigger.symbol}:{horizon}:{bar.end}",
                name,
                trigger.symbol,
                horizon,
                side,
                bar.end,
                request,
                bar.end + 90_000,
                "binance_usdm_perpetual",
            )
            label = proxy_label(minute, request, horizon, side)
            if label.known >= end:
                label = type(label)(
                    label.opened, label.expires, label.known, None, None, "unverified"
                )
            out.append(Opportunity(c, label))
            if name == "range" and (bar.end, side) in td9:
                td9_subset.add(c.identity)
    return out, td9_subset, dict(outcomes)
