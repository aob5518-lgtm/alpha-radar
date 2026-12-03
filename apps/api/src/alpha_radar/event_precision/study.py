from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass

from alpha_radar.event_precision.config import (
    ABLATORS,
    BOLL_WIDTH_MAX,
    BREAKOUT_ATR,
    BREAKOUT_VOLUME_RATIO,
    DC_CONTROL_ATR,
    DC_DISTANCE_ATR,
    ENTRY_WAIT_BARS,
    MA_BUFFER_ATR,
    MINUTE,
    PUBLICATION_LAG,
    SHOCK_ATR,
    SLOPE_ATR,
    VOL_MAX_RATIO,
    SetupSpec,
)
from alpha_radar.event_precision.indicators import Frame, Trend, contracting, indicators
from alpha_radar.event_precision.td9 import Algorithm, Event
from alpha_radar.event_trend.data import MINUTES, Series
from alpha_radar.event_trend.strategy import Direction


@dataclass(frozen=True, slots=True)
class Context:
    interval: str
    closed_at: int
    trend: Trend


@dataclass(frozen=True, slots=True)
class Features:
    data_issues: tuple[str, ...]
    context: tuple[Context, ...]
    dc_distance_atr: float | None
    dc_position: float | None
    tested_boundary: str | None
    ma_slope_aligned: bool
    ma_location_aligned: bool
    context_conflict: bool
    context_support: bool
    macd_contracting: bool
    volume_softening: bool
    volatility_shock: bool
    expanding_breakout: bool


def rejected(features: Features, frame: Frame, perfected: bool) -> dict[str, tuple[str, ...]]:
    trend = features.ma_slope_aligned and features.ma_location_aligned
    close = features.dc_distance_atr
    checks = {
        "perfect": (perfected, "not_perfected_at_td9"),
        "dc": (close is not None and close <= DC_DISTANCE_ATR, "away_from_dc20"),
        "dc50": (close is not None and close <= DC_CONTROL_ATR, "away_from_dc20_050"),
        "ma": (trend, "ma99_unaligned"),
        "macd": (features.macd_contracting, "macd_not_contracting"),
        "volume": (features.volume_softening, "volume_not_softening"),
        "context": (
            features.context_support and not features.context_conflict,
            "context_unaligned",
        ),
        "boll": (frame.boll_width is not None and frame.boll_width <= BOLL_WIDTH_MAX, "boll_wide"),
        "location": (features.ma_location_aligned, "ma99_location_unaligned"),
        "market": (
            not (features.volatility_shock or features.expanding_breakout),
            "breakout_or_shock",
        ),
    }
    rules = (
        (),
        ("perfect",),
        ("dc",),
        ("dc", "ma"),
        ("dc", "ma", "perfect"),
        ("dc", "ma", "perfect", "macd"),
        ("dc", "ma", "perfect", "macd", "volume"),
        ("ma",),
        ("dc", "ma", "macd"),
        ("dc50", "ma"),
        ("dc", "ma", "context"),
        ("dc", "ma", "boll"),
        ("dc", "location"),
        ("dc", "ma", "market"),
    )
    return {
        name: (*features.data_issues, *(checks[test][1] for test in tests if not checks[test][0]))
        for name, tests in zip(ABLATORS, rules, strict=True)
    }


class Study:
    def __init__(self, prices: dict[str, Series], trades: dict[str, Series]) -> None:
        self.prices = prices
        self.frames = {
            interval: indicators(series, trades[interval]) for interval, series in prices.items()
        }
        self.closes = {
            key: tuple(row.end for row in series.candles) for key, series in prices.items()
        }

    def context(self, spec: SetupSpec, available: int) -> tuple[Context, ...] | None:
        rows: list[Context] = []
        for interval in dict.fromkeys((spec.structure, *spec.context)):
            ends = self.closes[interval]
            # Apply the same publication lag to equal-time higher timeframe closes.
            index = bisect_right(ends, available - PUBLICATION_LAG) - 1
            if index < 0 or available - PUBLICATION_LAG - ends[index] >= MINUTES[interval] * MINUTE:
                return None
            frame = self.frames[interval][index]
            if frame.slope_atr is None:
                return None
            rows.append(Context(interval, ends[index], frame.trend))
        return tuple(rows)

    def features(self, spec: SetupSpec, event: Event) -> Features:
        candle = self.prices[spec.trigger].candles[event.index]
        frame = self.frames[spec.trigger][event.index]
        context = self.context(spec, event.at + PUBLICATION_LAG)
        issues: list[str] = []
        if frame.ma99 is None or frame.slope_atr is None or not frame.atr or not frame.dc_prior:
            issues.append("trigger_warmup_or_gap")
        if context is None:
            issues.append("context_warmup_or_gap")
        if frame.relative_volume is None:
            issues.append("trade_volume_unavailable")
        close = float(candle.close)
        extreme = float(candle.high if event.side == 1 else candle.low)
        atr = frame.atr
        boundary = frame.dc_prior[1 if event.side == 1 else 0] if frame.dc_prior else None
        excursion = (
            (extreme - boundary) * event.side / atr if boundary is not None and atr else None
        )
        beyond = (close - boundary) * event.side / atr if boundary is not None and atr else None
        lower, upper = frame.dc_prior or (0.0, 0.0)
        expanding = (
            beyond is not None
            and beyond >= BREAKOUT_ATR
            and frame.relative_volume is not None
            and frame.relative_volume >= BREAKOUT_VOLUME_RATIO
        )
        test = None
        if excursion is not None and beyond is not None:
            if expanding:
                test = "expanding_breakout"
            elif excursion > 0 and beyond <= 0:
                test = "break_and_reject"
            elif beyond > 0:
                test = "close_outside"
            elif excursion >= 0:
                test = "touch"
            elif excursion >= -DC_DISTANCE_ATR:
                test = "near"
            else:
                test = "away"
        aligned = "up" if event.side == -1 else "down"
        opposite = "down" if aligned == "up" else "up"
        return Features(
            tuple(issues),
            context or (),
            max(0.0, -excursion) if excursion is not None else None,
            (close - lower) / (upper - lower) if upper > lower else None,
            test,
            frame.slope_atr is not None and frame.slope_atr * -event.side >= SLOPE_ATR,
            frame.ma99 is not None
            and bool(atr)
            and (close - frame.ma99) * -event.side >= -(atr or 0) * MA_BUFFER_ATR,
            any(row.trend == opposite for row in context or ()),
            any(row.trend == aligned for row in context or ()),
            contracting(frame, event.side),
            frame.relative_volume is not None and frame.relative_volume <= VOL_MAX_RATIO,
            bool(atr and float(candle.high - candle.low) >= SHOCK_ATR * atr),
            expanding,
        )

    def delayed(self, spec: SetupSpec, event: Event, cutoff: int) -> tuple[int | None, str | None]:
        series = self.prices[spec.trigger]
        previous_end = event.at
        indices = range(
            event.index + 1, min(len(series.candles), event.index + 1 + ENTRY_WAIT_BARS)
        )
        for index in indices:
            candle = series.candles[index]
            if candle.end + PUBLICATION_LAG >= cutoff:
                return None, "confirmation_censored"
            if candle.start != previous_end:
                return None, "confirmation_data_gap"
            if (candle.close - candle.open) * event.side < 0:
                current = Event("IDLE", index, candle.end, event.start_at, event.side, 0)
                if self.features(spec, current).data_issues:
                    return None, "confirmation_data_unavailable"
                return candle.end, None
            previous_end = candle.end
        if previous_end < event.at + ENTRY_WAIT_BARS * MINUTES[spec.trigger] * MINUTE:
            return None, "confirmation_censored"
        return None, "confirmation_expired"


def direction(event: Event) -> Direction:
    return "higher" if event.side == -1 else "lower"


def opportunity_id(series: Series, spec: SetupSpec, event: Event, algorithm: Algorithm) -> str:
    return f"{event.episode(series, algorithm)}:{spec.horizon}"
