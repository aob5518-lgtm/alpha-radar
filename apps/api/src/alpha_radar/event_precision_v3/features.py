from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from alpha_radar.event_precision.indicators import Frame
from alpha_radar.event_trend.data import Candle

from .archive import STEP, FlowBar

REGIMES = (
    "extreme_volatility",
    "compression",
    "transition",
    "acceleration",
    "stable_trend",
    "range",
    "unknown",
)


@dataclass(frozen=True, slots=True)
class Regime:
    category: str
    atr_percentile: float | None = None
    efficiency: float | None = None
    slope_atr: float | None = None
    prior_slope_atr: float | None = None

    def allows(self, direction: str) -> bool | None:
        if self.slope_atr is None:
            return None
        sign = 1 if direction == "higher" else -1
        return self.category == "stable_trend" and sign * self.slope_atr > 0


def market_regime(candles: tuple[Candle, ...], frames: list[Frame], index: int) -> Regime:
    if index < 288 or candles[index].end - candles[index - 288].start != 289 * STEP:
        return Regime("unknown")
    current, prior = frames[index], frames[index - 5]
    atr, slope, previous = current.atr, current.slope_atr, prior.slope_atr
    prior_atr = [frame.atr for frame in frames[index - 288 : index]]
    if atr is None or atr <= 0 or slope is None or previous is None or None in prior_atr:
        return Regime("unknown")
    rank = sum((x < atr) + 0.5 * (x == atr) for x in prior_atr if x is not None) / 288
    closes = [bar.close for bar in candles[index - 20 : index + 1]]
    path = sum(abs(b - a) for a, b in zip(closes, closes[1:], strict=False))
    efficiency = float(abs(closes[-1] - closes[0]) / path) if path else 0.0
    if rank >= 0.90:
        category = "extreme_volatility"
    elif rank <= 0.10:
        category = "compression"
    elif current.trend == "transition" or (
        slope * previous < 0 and min(abs(slope), abs(previous)) >= 0.10
    ):
        category = "transition"
    elif efficiency >= 0.55 and abs(slope) - abs(previous) >= 0.15:
        category = "acceleration"
    elif efficiency >= 0.30 and abs(slope) >= 0.15:
        category = "stable_trend"
    else:
        category = "range"
    return Regime(category, rank, efficiency, slope, previous)


@dataclass(frozen=True, slots=True)
class FlowEvidence:
    bars: tuple[FlowBar, ...]
    price_continues: bool | None = None
    base_imbalance: tuple[Decimal | None, ...] = ()
    quote_imbalance: tuple[Decimal | None, ...] = ()
    base_end_minus_start: Decimal | None = None
    base_end_minus_prior_mean: Decimal | None = None
    quote_end_minus_start: Decimal | None = None
    quote_end_minus_prior_mean: Decimal | None = None
    base_pass: bool | None = None
    quote_pass: bool | None = None


def changes(
    values: tuple[Decimal | None, ...], side: int
) -> tuple[Decimal | None, Decimal | None, bool | None]:
    first, second, third, last = values
    if first is None or second is None or third is None or last is None:
        return None, None, None
    delta = side * (last - first)
    recent = side * (last - (second + third) / 2)
    return delta, recent, side * first > 0 and delta < 0 and recent < 0


def trade_flow(
    evidence: tuple[Candle, ...], flows: dict[int, FlowBar], confirmed: int, side: int
) -> FlowEvidence:
    if (
        len(evidence) != 4
        or evidence[-1].end != confirmed
        or any(a.end != b.start for a, b in zip(evidence, evidence[1:], strict=False))
    ):
        return FlowEvidence(())
    first, _, penultimate, last = evidence
    aligned = tuple(flows.get(bar.start) for bar in evidence)
    if any(row is None or row.end != bar.end for row, bar in zip(aligned, evidence, strict=True)):
        return FlowEvidence(())
    observed = tuple(row for row in aligned if row is not None)
    base = tuple(row.imbalance() for row in observed)
    quote = tuple(row.imbalance(quote=True) for row in observed)
    continues = (
        side * (last.close - first.close) > 0 and side * (last.close - penultimate.close) > 0
    )
    b_delta, b_recent, b_pass = changes(base, side)
    q_delta, q_recent, q_pass = changes(quote, side)
    return FlowEvidence(
        observed,
        continues,
        base,
        quote,
        b_delta,
        b_recent,
        q_delta,
        q_recent,
        continues and b_pass if b_pass is not None else None,
        continues and q_pass if q_pass is not None else None,
    )


MODELS = ("P0", "P1", "P2", "P3", "P4", "P5")


def qualifying(p0: bool, regime: bool | None, flow: bool | None, dual: bool) -> tuple[str, ...]:
    if not p0:
        return ()
    flags = (
        True,
        bool(regime),
        bool(flow),
        dual,
        bool(regime and flow),
        bool(regime and flow and dual),
    )
    return tuple(model for model, passed in zip(MODELS, flags, strict=True) if passed)
