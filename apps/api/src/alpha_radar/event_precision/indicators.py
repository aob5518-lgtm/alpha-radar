from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from decimal import Decimal
from itertools import groupby
from math import sqrt
from typing import Literal

from alpha_radar.event_precision.config import MA_BUFFER_ATR, MINUTE, SLOPE_ATR
from alpha_radar.event_trend.data import MINUTES, Candle, Series
from alpha_radar.event_trend.strategy import Smooth

Trend = Literal["up", "down", "flat", "transition"]


@dataclass(frozen=True, slots=True)
class Frame:
    ma99: float | None
    slope_atr: float | None
    atr: float | None
    dc_prior: tuple[float, float] | None
    dc_current: tuple[float, float] | None
    histogram: float | None
    previous_histogram: float | None
    volume: float | None
    volume_ma5: float | None
    volume_ma10: float | None
    relative_volume: float | None
    boll_width: float | None
    trend: Trend


def trend_at(close: float, ma: float | None, slope: float | None, atr: float | None) -> Trend:
    if ma is None or slope is None or not atr or abs(slope) < SLOPE_ATR:
        return "flat"
    signed_distance = (close - ma) / atr
    if slope > 0 and signed_distance >= -MA_BUFFER_ATR:
        return "up"
    if slope < 0 and signed_distance <= MA_BUFFER_ATR:
        return "down"
    return "transition"


def indicators(series: Series, volume: Series) -> list[Frame]:
    if (
        volume.source != "klines"
        or volume.symbol != series.symbol
        or volume.interval != series.interval
    ):
        raise ValueError("Volume requires the matching Binance USD-M trade series")
    sizes = {row.start: row.volume for row in volume.candles} if volume is not series else None
    step = MINUTES[series.interval] * MINUTE
    groups = groupby(enumerate(series.candles), key=lambda item: item[1].start - step * item[0])
    return [
        frame
        for _, group in groups
        for frame in contiguous_frames((candle for _, candle in group), sizes)
    ]


def contiguous_frames(
    candles: Iterable[Candle], sizes: dict[int, Decimal | None] | None
) -> Iterator[Frame]:
    closes: deque[float] = deque(maxlen=99)
    high_low: deque[tuple[float, float]] = deque(maxlen=20)
    means: deque[float] = deque(maxlen=6)
    volumes: deque[float] = deque(maxlen=10)
    fast, slow, signal = Smooth(12), Smooth(26), Smooth(9)
    average_range = Smooth(14, wilder=True)
    last_close: float | None = None
    last_histogram: float | None = None
    close_sum = 0.0
    for n, candle in enumerate(candles, 1):
        close, high, low = map(float, (candle.close, candle.high, candle.low))
        if len(closes) == 99:
            close_sum -= closes[0]
        close_sum += close
        closes.append(close)
        ma = close_sum / 99 if len(closes) == 99 else None
        if ma is not None:
            means.append(ma)
        atr_value = average_range.update(
            max(high - low, abs(high - last_close), abs(low - last_close))
            if last_close is not None
            else high - low
        )
        atr = atr_value if n >= 100 else None
        slope = (means[-1] - means[0]) / atr if len(means) == 6 and atr else None
        line = fast.update(close) - slow.update(close)
        histogram = line - signal.update(line) if n >= 100 else None
        if n < 100:
            signal.update(line)
        dc_prior = channel(high_low)
        high_low.append((high, low))
        dc_current = channel(high_low)
        size = candle.volume if sizes is None else sizes.get(candle.start)
        vol = float(size) if size is not None else None
        prior_vol = sum(volumes) / 10 if len(volumes) == 10 else 0.0
        ratio = vol / prior_vol if vol is not None and prior_vol else None
        if vol is None:
            volumes.clear()
        else:
            volumes.append(vol)
        ma5 = sum(tuple(volumes)[-5:]) / 5 if len(volumes) >= 5 else None
        ma10 = sum(volumes) / 10 if len(volumes) == 10 else None
        recent = tuple(closes)[-20:]
        mid = sum(recent) / 20 if len(recent) == 20 else None
        width = 4 * sqrt(sum((value - mid) ** 2 for value in recent) / 20) / mid if mid else None
        yield Frame(
            ma,
            slope,
            atr,
            dc_prior,
            dc_current,
            histogram,
            last_histogram,
            vol,
            ma5,
            ma10,
            ratio,
            width,
            trend_at(close, ma, slope, atr),
        )
        last_close, last_histogram = close, histogram


def channel(rows: deque[tuple[float, float]]) -> tuple[float, float] | None:
    if len(rows) != 20:
        return None
    return min(row[1] for row in rows), max(row[0] for row in rows)


def contracting(frame: Frame, setup_side: int) -> bool:
    if frame.histogram is None or frame.previous_histogram is None:
        return False
    return 0 < frame.histogram * setup_side < frame.previous_histogram * setup_side
