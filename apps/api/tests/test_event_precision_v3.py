from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from alpha_radar.event_precision.config import DAY
from alpha_radar.event_precision.indicators import Frame
from alpha_radar.event_precision_v3.analysis import Cue, agreement, holm, week
from alpha_radar.event_precision_v3.archive import INDEX, STEP, TRADE, FlowBar, parse_flow
from alpha_radar.event_precision_v3.features import (
    FlowEvidence,
    Regime,
    market_regime,
    qualifying,
    trade_flow,
)
from alpha_radar.event_trend.data import Candle


def fields() -> list[str]:
    return [
        str(STEP),
        "100",
        "101",
        "98",
        "100",
        "20",
        str(2 * STEP - 1),
        "2000",
        "7",
        "13",
        "1400",
        "0",
    ]


def bar(i: int, close: int) -> Candle:
    price = Decimal(close)
    return Candle(i * STEP, (i + 1) * STEP, price, price + 1, price - 1, price, None)


def test_native_fields_and_independent_units() -> None:
    flow = parse_flow(fields())
    assert flow.trades == 7 and flow.end == 2 * STEP
    assert flow.sell_base == 7 and flow.sell_quote == 600
    assert flow.imbalance() == Decimal("0.3")
    assert flow.imbalance(quote=True) == Decimal("0.4")


@pytest.mark.parametrize(
    ("index", "value"),
    [(0, "123"), (6, "300000"), (5, "-1"), (7, "NaN"), (8, "-1"), (9, "21"), (10, "2001")],
)
def test_rejects_bad_native_rows(index: int, value: str) -> None:
    row = fields()
    row[index] = value
    with pytest.raises(ValueError):
        parse_flow(row)


def test_zero_volume_has_unknown_imbalance() -> None:
    row = fields()
    for i in (5, 7, 8, 9, 10):
        row[i] = "0"
    parsed = parse_flow(row)
    assert parsed.imbalance() is None and parsed.imbalance(quote=True) is None


@pytest.mark.parametrize("side", [1, -1])
def test_flow_is_mirrored_and_never_uses_future_or_missing_bars(side: int) -> None:
    candles = tuple(bar(i, 100 + side * i) for i in range(1, 6))
    buys = (8, 7, 6, 4, 10)
    flow: dict[int, FlowBar] = {}
    for candle, original in zip(candles, buys, strict=True):
        buy = Decimal(original if side == 1 else 10 - original)
        flow[candle.start] = FlowBar(
            candle.start, candle.end, Decimal(10), Decimal(100), 4, buy, 10 * buy
        )
    evidence = candles[:4]
    completed = trade_flow(evidence, flow, evidence[-1].end, side)
    assert completed.base_pass is True and completed.quote_pass is True
    assert completed.base_end_minus_start == Decimal("-0.8")
    assert trade_flow(candles[1:], flow, evidence[-1].end, side).base_pass is None
    flow.pop(evidence[1].start)
    assert trade_flow(evidence, flow, evidence[-1].end, side).base_pass is None


def test_regime_is_historical_and_unknown_across_gap() -> None:
    candles = tuple(bar(i, 100 + i) for i in range(1, 310))
    frame = Frame(100, 0.2, 1.0, None, None, None, None, None, None, None, None, None, "up")
    frames = [frame] * len(candles)
    position = 300
    initial = market_regime(candles, frames, position)
    assert initial == Regime("stable_trend", 0.5, 1.0, 0.2, 0.2)
    assert initial.allows("lower") is False and initial.allows("higher") is True
    frames[position + 1] = replace(frame, atr=1_000)
    assert market_regime(candles, frames, position) == initial
    frames[position] = replace(frame, atr=1_000)
    assert market_regime(candles, frames, position).category == "extreme_volatility"
    assert market_regime(candles[1:], frames[1:], 287).category == "unknown"
    assert market_regime(candles[:20] + candles[21:], frames[1:], 299).category == "unknown"


def cue(source: str, at: int, direction: str, *, eligible: bool = True) -> Cue:
    return Cue(
        f"{source}:{at}",
        source,
        at,
        direction,
        "development",
        None,
        None,
        eligible,
        eligible,
        Regime("unknown"),
        FlowEvidence(()),
    )


def test_dual_matches_same_time_direction_and_both_context_eligibilities() -> None:
    cues = [
        cue(INDEX, 1, "higher"),
        cue(TRADE, 1, "higher"),
        cue(INDEX, 2, "lower"),
        cue(TRADE, 2, "higher"),
        cue(INDEX, 3, "higher"),
        cue(TRADE, 4, "higher"),
        cue(INDEX, 5, "higher"),
        cue(TRADE, 5, "higher", eligible=False),
    ]
    assert agreement(cues) == {
        1: "confirmed",
        2: "conflict",
        3: "index_only",
        4: "trade_only",
        5: "index_only",
    }
    assert qualifying(False, True, True, True) == ()
    assert qualifying(True, True, True, True) == ("P0", "P1", "P2", "P3", "P4", "P5")
    assert qualifying(True, None, True, False) == ("P0", "P2")


def test_holm_keeps_missing_comparisons_and_utc_monday_blocks() -> None:
    adjusted = holm({"first": 0.01, "second": 0.04, "sparse": None})
    assert adjusted == {"first": 0.03, "second": 0.08, "sparse": None}
    assert week(4 * DAY - 1) + 1 == week(4 * DAY)
