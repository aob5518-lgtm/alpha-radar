from dataclasses import replace
from decimal import Decimal

from alpha_radar.event_adaptive.replay import (
    DAY,
    MINUTE,
    Candidate,
    Opportunity,
    calendar,
    pool,
    replay,
)
from alpha_radar.event_adaptive.signals import signal_shapes
from alpha_radar.event_adaptive.study import common_label
from alpha_radar.event_simulator.schemas import SimulationSettings
from alpha_radar.event_trend.data import Candle
from alpha_radar.event_trend.pricing import Label, Result


def opportunity(
    identity: str,
    start: int,
    end: int,
    result: Result,
    strategy: str = "signal",
    symbol: str = "BTCUSDT",
) -> Opportunity:
    candidate = Candidate(
        identity,
        strategy,
        symbol,
        10,
        "higher",
        start,
        start,
        start + 90_000,
        "fixture",
        85,
        "reversal",
        {"strong": True},
    )
    return Opportunity(candidate, Label(start, end, end, Decimal(100), Decimal(101), result))


def test_duplicates_and_conflicts_use_fixed_order_and_never_choose_winner() -> None:
    source = opportunity("v1", 0, MINUTE, "loss")
    continuation = opportunity("B", 0, MINUTE, "win", "pullback")
    rejected_conflict = replace(
        opportunity("C", 0, MINUTE, "win", "range"),
        candidate=replace(continuation.candidate, strategy="range", side="lower", identity="C"),
    )
    next_signal = opportunity("next", 90_000, 2 * MINUTE, "loss", "range")
    selected, reasons = pool([continuation, rejected_conflict, next_signal, source])
    assert selected == [source, next_signal]
    assert reasons == {
        "v1": "eligible",
        "B": "duplicate",
        "C": "direction_conflict",
        "next": "eligible",
    }


def test_shadow_settlement_is_isolated_and_same_timestamp_signal_cannot_resume() -> None:
    a = opportunity("a", MINUTE, 2 * MINUTE, "loss")
    b = opportunity("b", 3 * MINUTE, 4 * MINUTE, "loss")
    c = opportunity("c", 4 * MINUTE, 5 * MINUTE, "win")
    d = opportunity("shadow", 5 * MINUTE, 7 * MINUTE, "win")
    e = opportunity("at_recovery", 7 * MINUTE, 8 * MINUTE, "win")
    f = opportunity("post_recovery", 8 * MINUTE, 9 * MINUTE, "win")
    summary, rows = replay([f, e, d, c, b, a], 0, DAY, SimulationSettings(), recovery="shared")
    decisions = {row["identity"]: row["decision"] for row in rows}
    assert decisions == {
        "a": "opened",
        "b": "opened",
        "c": "predates_shadow",
        "shadow": "shadow",
        "at_recovery": "predates_recovery",
        "post_recovery": "opened",
    }
    assert summary["normal"] == 3 and summary["shadow"] == 1
    assert summary["equity"] == Decimal("9879.41")
    assert "balance" not in rows[3]


def test_same_direction_limit_and_known_time() -> None:
    first = opportunity("first", 0, 3 * MINUTE, "win")
    concurrent = opportunity("concurrent", MINUTE, 2 * MINUTE, "loss", symbol="ETHUSDT")
    later = opportunity("later", 3 * MINUTE, 4 * MINUTE, "win", symbol="ETHUSDT")
    result, rows = replay([later, concurrent, first], 0, DAY, SimulationSettings(), "one_direction")
    assert [row["decision"] for row in rows] == ["opened", "same_direction", "opened"]
    assert result["normal"] == 2 and result["equity"] == Decimal("10160.64")


def test_reference_expiry_and_window_right_end_are_strict() -> None:
    c = opportunity("v1", 0, MINUTE, "win").candidate
    value = Decimal(100)
    price = Candle(MINUTE, 2 * MINUTE, value, value, value, value, None)
    expiry = replace(price, start=11 * MINUTE, end=12 * MINUTE)
    index = {price.start: price, expiry.start: expiry}
    assert common_label(c, index, 12 * MINUTE).label.result == "unverified"
    assert common_label(c, index, 12 * MINUTE + 1).label.result == "tie"
    assert common_label(replace(c, valid_until=MINUTE), index, DAY).label.result == "unverified"


def test_utc_plus_eight_calendar_counts_zero_dates() -> None:
    start = 15 * 60 * MINUTE
    result = calendar(start, DAY * 2, [start, start + 60 * MINUTE])
    assert result["days"] == 3
    assert result["zero_dates"] == ["1970-01-03"]


def test_range_uses_prior_channel_and_mirrors_rejection() -> None:
    def bar(
        i: int, opening: str = "100", high: str = "101", low: str = "99", close: str = "100"
    ) -> Candle:
        return Candle(
            i * MINUTE,
            (i + 1) * MINUTE,
            Decimal(opening),
            Decimal(high),
            Decimal(low),
            Decimal(close),
            None,
        )

    context = tuple(bar(i) for i in range(55))
    prior = tuple(bar(i, high="103", low="97") if i == 0 else bar(i) for i in range(20))
    bottom = bar(20, "97.5", "100.5", "96.7", "98.5")
    top = bar(20, "102.5", "103.3", "99.5", "101.5")
    assert signal_shapes((*prior, bottom), context) == (None, "higher")
    assert signal_shapes((*prior, top), context) == (None, "lower")
    both = bar(20, "97.5", "103.5", "96.7", "98.5")
    assert signal_shapes((*prior, both), context) == (None, None)
