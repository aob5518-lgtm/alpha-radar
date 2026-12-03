from __future__ import annotations

from bisect import bisect_right
from collections import deque
from dataclasses import dataclass
from itertools import chain
from math import sqrt
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from alpha_radar.event_trend.data import MINUTES, VERSION, Series

Direction = Literal["higher", "lower"]
Shape = Literal["pullback", "breakout"]
THRESHOLDS = (85, 90, 95)
WARMUP = 80
PUBLICATION_LAG = 5_000


@dataclass(frozen=True)
class Horizon:
    direction: tuple[str, ...]
    structure: str
    trigger: str
    background: tuple[str, ...]
    valid_ms: int


HORIZONS = {
    10: Horizon(("15m", "30m", "1h"), "5m", "1m", ("4h", "1d"), 45_000),
    30: Horizon(("30m", "1h", "4h"), "15m", "5m", ("1d",), 120_000),
    60: Horizon(("1h", "4h", "1d"), "30m", "15m", (), 240_000),
    1440: Horizon(("1d", "4h"), "4h", "1h", (), 600_000),
}


@dataclass(frozen=True, slots=True)
class Features:
    start: int
    end: int
    open: float
    high: float
    low: float
    close: float
    ema20: float
    ema50: float
    slope: float
    atr: float
    adx: float
    plus_di: float
    minus_di: float
    rsi: float
    bandwidth: float
    warm: bool

    @property
    def trend(self) -> int:
        if self.atr <= 0 or self.adx < 20:
            return 0
        if self.ema20 > self.ema50 and self.slope > 0 and self.plus_di > self.minus_di:
            return 1
        if self.ema20 < self.ema50 and self.slope < 0 and self.plus_di < self.minus_di:
            return -1
        return 0


class Smooth:
    def __init__(self, period: int, *, wilder: bool = False):
        self.period = period
        self.alpha = 1 / period if wilder else 2 / (period + 1)
        self.values = 0
        self.value = 0.0

    def update(self, value: float) -> float:
        self.values += 1
        alpha = 1 / self.values if self.values <= self.period else self.alpha
        self.value += (value - self.value) * alpha
        return self.value


def indicators(series: Series) -> tuple[Features, ...]:
    if series.source != "indexPriceKlines":
        raise ValueError("Price features require the Binance USD-M index")
    result: list[Features] = []
    segments = chain(
        (0,),
        (
            index
            for index, (previous, row) in enumerate(
                zip(series.candles, series.candles[1:], strict=False), start=1
            )
            if previous.end != row.start
        ),
        (len(series.candles),),
    )
    start = next(segments)
    for end in segments:
        calculate_segment(series, start, end, result)
        start = end
    return tuple(result)


def calculate_segment(series: Series, start: int, end: int, result: list[Features]) -> None:
    ema20, ema50 = Smooth(20), Smooth(50)
    tr, positive, negative, adx, gain, loss = (Smooth(14, wilder=True) for _ in range(6))
    closes: deque[float] = deque(maxlen=20)
    means: deque[float] = deque(maxlen=6)
    previous: Features | None = None
    for index in range(start, end):
        bar = series.candles[index]
        opening, high, low, close = map(float, (bar.open, bar.high, bar.low, bar.close))
        last = previous.close if previous else close
        diff = close - last
        increases, decreases = gain.update(max(diff, 0)), loss.update(max(-diff, 0))
        up = high - previous.high if previous else 0
        down = previous.low - low if previous else 0
        atr = tr.update(max(high - low, abs(high - last), abs(low - last)))
        pos = positive.update(up if up > max(0, down) else 0)
        neg = negative.update(down if down > max(0, up) else 0)
        e20, e50 = ema20.update(close), ema50.update(close)
        closes.append(close)
        means.append(e20)
        mean = sum(closes) / len(closes)
        width = 4 * sqrt(sum((value - mean) ** 2 for value in closes) / len(closes)) / mean
        result.append(
            Features(
                bar.start,
                bar.end,
                opening,
                high,
                low,
                close,
                e20,
                e50,
                e20 - means[0],
                atr,
                adx.update(100 * abs(pos - neg) / (pos + neg) if pos + neg else 0),
                100 * pos / atr if atr else 0,
                100 * neg / atr if atr else 0,
                100 * increases / (increases + decreases) if increases + decreases else 50,
                width,
                ema50.values >= WARMUP,
            )
        )
        previous = result[-1]


def volumes(series: Series) -> dict[int, float]:
    if series.source != "klines":
        raise ValueError("Volume requires Binance USD-M perpetual trades")
    previous: deque[float] = deque(maxlen=20)
    output: dict[int, float] = {}
    last = None
    for bar in series.candles:
        if bar.start != last:
            previous.clear()
        last = bar.end
        if bar.volume is None:
            previous.clear()
            continue
        size = float(bar.volume)
        baseline = sum(previous) / len(previous) if len(previous) == 20 else 0
        if baseline > 0:
            output[bar.end] = size / baseline
        previous.append(size)
    return output


@dataclass(frozen=True, slots=True)
class Candidate:
    symbol: str
    horizon: int
    direction: Direction
    shape: Shape
    regime: str
    score: int
    points: tuple[int, int, int, int, int, int]
    confirmed: int
    generated: int
    expires: int
    episode: int
    volume_ratio: float
    frames: tuple[tuple[str, Features], ...]

    @property
    def id(self) -> str:
        key = (VERSION, self.symbol, self.horizon, self.direction, self.episode)
        return str(uuid5(NAMESPACE_URL, ":".join(map(str, key))))


class Study:
    def __init__(self, symbol: str, series: dict[tuple[str, str, str], Series]):
        self.symbol = symbol
        self.frames = {tf: indicators(series["indexPriceKlines", symbol, tf]) for tf in MINUTES}
        self.times = {tf: tuple(row.end for row in rows) for tf, rows in self.frames.items()}
        self.volumes = {
            tf: volumes(series["klines", symbol, tf]) for tf in ("1m", "5m", "15m", "1h")
        }

    def candidates(self, horizon: int, start: int, end: int) -> list[Candidate]:
        spec = HORIZONS[horizon]
        opportunities: list[Candidate] = []
        previous_direction = 0
        episode = 0
        neutral = 0
        previous_trigger = 0
        for index, current in enumerate(self.frames[spec.trigger]):
            if current.end >= end:
                break
            if current.end < start - 7 * 86_400_000 or index < 25:
                continue
            contiguous = current.start == previous_trigger
            previous_trigger = current.end
            if not contiguous:
                # Do not imply that a data outage invalidated an existing episode.
                neutral = 0
            context = self.context(spec, current.end)
            if context is None:
                neutral = 0
                continue
            votes = [context[tf].trend for tf in spec.direction]
            direction = votes[0] or (1 if sum(votes) >= 2 else -1 if sum(votes) <= -2 else 0)
            if direction and (
                any(v == -direction for v in votes) or all(v == 0 for v in votes[1:])
            ):
                direction = 0
            if not direction:
                neutral += 1
                if neutral >= 3:
                    previous_direction = 0
                continue
            neutral = 0
            if previous_direction != direction:
                episode, previous_direction = current.end, direction
            if current.end < start:
                continue
            ratio = self.volumes[spec.trigger].get(current.end)
            if ratio is None or ratio < 1 or current.atr <= 0:
                continue
            if current.high - current.low > 2.5 * current.atr:
                continue
            if any(
                context[tf].trend == -direction and context[tf].adx >= 25 for tf in spec.background
            ):
                continue
            result = self.shapes(spec, index, context, direction)
            for shape, structure_points, momentum_points in result:
                points = (
                    15 if all(v == direction for v in votes) else 12,
                    20 if context[spec.direction[0]].adx >= 25 else 17,
                    structure_points,
                    momentum_points,
                    10 if ratio >= 1.25 else 5,
                    10,
                )
                generated = current.end + PUBLICATION_LAG
                if generated >= end:
                    continue
                opportunities.append(
                    Candidate(
                        self.symbol,
                        horizon,
                        "higher" if direction == 1 else "lower",
                        shape,
                        "PULLBACK" if shape == "pullback" else "COMPRESSION",
                        sum(points),
                        points,
                        current.end,
                        generated,
                        current.end + spec.valid_ms,
                        episode,
                        ratio,
                        tuple(context.items()),
                    )
                )
        return opportunities

    def context(self, spec: Horizon, as_of: int) -> dict[str, Features] | None:
        context: dict[str, Features] = {}
        for tf in dict.fromkeys((*spec.direction, spec.structure, spec.trigger, *spec.background)):
            index = bisect_right(self.times[tf], as_of) - 1
            if index < 0:
                return None
            frame = self.frames[tf][index]
            if not frame.warm or as_of - frame.end >= MINUTES[tf] * 60_000:
                return None
            context[tf] = frame
        return context

    def shapes(
        self,
        spec: Horizon,
        index: int,
        context: dict[str, Features],
        direction: int,
    ) -> list[tuple[Shape, int, int]]:
        current = context[spec.trigger]
        trigger = self.frames[spec.trigger]
        previous = trigger[index - 1]
        structure = context[spec.structure]
        structure_index = bisect_right(self.times[spec.structure], current.end) - 1
        recent_structure = self.frames[spec.structure][structure_index - 5 : structure_index + 1]
        if len(recent_structure) < 6 or structure.trend == -direction or structure.atr <= 0:
            return []
        highs = [bar.high if direction == 1 else -bar.low for bar in recent_structure]
        lows = [bar.low if direction == 1 else -bar.high for bar in recent_structure]
        prior = trigger[index - 21 : index]
        if any(a.end != b.start for a, b in zip(prior, (*prior[1:], current), strict=False)):
            return []
        displacement = (current.close - current.ema20) * direction
        body = (current.close - current.open) * direction
        wick = current.high - current.close if direction == 1 else current.close - current.low
        if not 0 < displacement <= current.atr * 2 or body < current.atr * 0.25:
            return []
        if wick > 0.35 * (current.high - current.low):
            return []
        shapes: list[tuple[Shape, int, int]] = []
        intact = max(highs[3:]) > max(highs[:3]) and min(lows[3:]) >= min(lows[:3])
        touch = min((bar.low if direction == 1 else -bar.high) for bar in prior[-4:])
        depth = (previous.ema20 * direction - touch) / previous.atr if previous.atr else 0
        recovered_rsi = (previous.rsi - 50) * direction <= 0 < (current.rsi - 50) * direction
        prior_edge = previous.high if direction == 1 else -previous.low
        if (
            intact
            and 0.5 <= depth <= 1.5
            and recovered_rsi
            and current.close * direction > prior_edge
        ):
            shapes.append(("pullback", 25, 20 if body >= current.atr * 0.5 else 17))
        boundary = max(bar.high if direction == 1 else -bar.low for bar in prior[-12:])
        baseline_width = sum(bar.bandwidth for bar in prior) / len(prior)
        extension = current.close * direction - boundary
        if (
            previous.bandwidth <= baseline_width * 0.95
            and current.bandwidth >= previous.bandwidth * 1.02
            and 0.10 * current.atr <= extension <= 0.85 * current.atr
            and body >= current.atr * 0.5
            and (current.rsi - 50) * direction >= 5
        ):
            shapes.append(("breakout", 25 if intact else 21, 20))
        return shapes
