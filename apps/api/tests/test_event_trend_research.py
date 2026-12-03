from dataclasses import replace
from decimal import Decimal
from io import StringIO
from typing import Literal

import pytest
from pydantic import ValidationError

from alpha_radar.event_trend.data import Candle, Series
from alpha_radar.event_trend.diagnostics import Diagnostic, PathMetrics, summarize
from alpha_radar.event_trend.pricing import (
    ExactObservation,
    Label,
    exact_price,
    proxy_label,
    result,
    targets,
)
from alpha_radar.event_trend.reconcile import Observation, PlatformOrder, compare
from alpha_radar.event_trend.replay import Opportunity, select, simulate
from alpha_radar.event_trend.strategy import HORIZONS, Candidate, indicators


def bar(start: int, value: int) -> Candle:
    price = Decimal(value)
    return Candle(start, start + 60_000, price, price + 1, price - 1, price, None)


def test_native_index_features_are_causal_and_restart_warmup_after_gap() -> None:
    candles = tuple(bar(i * 60_000, i + 10) for i in range(81))
    source = Series("BTCUSDT", "1m", "indexPriceKlines", candles, ())
    expected = indicators(source)
    assert not expected[78].warm
    assert expected[79].warm
    assert expected[80].trend == 1
    revised = replace(source, candles=(*candles, bar(83 * 60_000, 200)))
    assert indicators(revised)[:-1] == expected
    assert not indicators(revised)[-1].warm
    with pytest.raises(ValueError, match="require the Binance USD-M index"):
        indicators(replace(source, source="klines"))
    with pytest.raises(ValueError, match="Duplicate or unordered"):
        replace(source, candles=(candles[1], candles[0]))
    with pytest.raises(ValueError, match="Unsupported series"):
        replace(source, symbol="SOLUSDT")


def test_exact_timing_price_and_source_are_mandatory() -> None:
    for horizon in HORIZONS:
        assert targets(59_999, horizon) == (60_000, 60_000 + horizon * 60_000)
        assert targets(60_000, horizon)[0] == 61_000
    with pytest.raises(ValueError, match="Unsupported duration"):
        targets(59_999, 240)
    obs = ExactObservation("BTCUSDT", 60_000, 61_000, Decimal("1.0000000001"), "binance-usdm-index")
    assert exact_price(obs, "BTCUSDT", 60_000, 61_000) == obs.price
    assert exact_price(obs, "BTCUSDT", 60_000, 60_999) is None
    assert exact_price(obs, "BTCUSDT", 60_001, 89_000) is None
    assert exact_price(obs, "ETHUSDT", 60_000, 89_000) is None
    assert result("higher", Decimal(1), obs.price) == "win"
    assert result("lower", Decimal(1), obs.price) == "loss"
    assert result("higher", obs.price, obs.price) == "tie"


def test_minute_proxy_never_selects_neighbor_and_has_known_time() -> None:
    candles = {60_000: bar(60_000, 20), 660_000: bar(660_000, 21)}
    label = proxy_label(candles, 999, 10, "higher")
    assert (label.opened, label.expires, label.known, label.result) == (
        60_000,
        660_000,
        720_000,
        "win",
    )
    assert proxy_label(candles, 60_000, 10, "higher").result == "unverified"


def test_delay_comparison_respects_reference_window_and_observation_cutoff() -> None:
    candles = {
        at: bar(at, price)
        for at, price in ((60_000, 100), (120_000, 101), (660_000, 102), (720_000, 99))
    }
    baseline = proxy_label(candles, 5_000, 10, "higher")
    later = proxy_label(candles, 65_000, 10, "higher")
    missing = proxy_label(candles, 125_000, 10, "higher")
    diagnostic = Diagnostic(
        id="fixed-candidate",
        symbol="BTCUSDT",
        horizon=10,
        shape="pullback",
        direction="higher",
        score=85,
        confirmed_at=0,
        requested_at=5_000,
        reference_expires_at=45_000,
        opened_at=baseline.opened,
        expires_at=baseline.expires,
        known_at=baseline.known,
        outcome=baseline.result,
        delayed=(later, missing),
        metrics=PathMetrics(None, None, 0.0, None, None, None, None, None, None, None, 0, 1, 1),
    )
    first = summarize([diagnostic], later.known)
    assert first["requested_within_window"] == 1
    assert first["proxy_entry_at_or_after_window"] == 1
    assert first["request_to_proxy_entry_ms"] == [55_000]
    assert first["paired_whole_minute_delay"] == {
        1: {"matched": 0, "excluded": 1, "transitions": {}},
        2: {"matched": 0, "excluded": 1, "transitions": {}},
    }
    assert summarize([diagnostic], later.known + 60_001)["paired_whole_minute_delay"] == {
        1: {"matched": 1, "excluded": 0, "transitions": {"win_to_loss": 1}},
        2: {"matched": 0, "excluded": 1, "transitions": {}},
    }


def opportunity(
    at: int, known: int, outcome: Literal["win", "loss", "tie", "unverified"], horizon: int = 10
) -> Opportunity:
    signal = Candidate(
        "BTCUSDT",
        horizon,
        "higher",
        "pullback",
        "PULLBACK",
        90,
        (15, 20, 25, 10, 10, 10),
        at,
        at,
        at + 100,
        at,
        1.25,
        (),
    )
    label = Label(0, known - 1, known, Decimal(10), Decimal(10), outcome)
    return Opportunity(signal, label)


def test_episode_deduplication_and_split_purge() -> None:
    first = opportunity(10, 100, "win")
    other_shape = replace(first, signal=replace(first.signal, generated=110, shape="breakout"))
    assert select([first, other_shape], 0, 100, 85, "combined") == []
    assert select([first, other_shape], 100, 200, 85, "combined") == []
    assert select([first, other_shape], 100, 200, 85, "breakout") == [other_shape]


def test_shadow_drains_and_tie_or_missing_remain_blocked() -> None:
    trace = StringIO()
    rows = [
        opportunity(1, 10, "loss"),
        opportunity(2, 20, "loss", 30),
        opportunity(3, 25, "loss", 60),
        opportunity(21, 31, "win"),  # Draining
        opportunity(25, 31, "win"),  # Cannot reuse terminal drain tick
        opportunity(27, 35, "tie"),
        opportunity(30, 38, "win"),  # One pending shadow
        opportunity(36, 45, "unverified"),
        opportunity(46, 55, "win"),
        opportunity(55, 65, "win"),
        opportunity(56, 65, "win"),
    ]
    report = simulate(rows, "shadow", Decimal("1.80"), trace)
    assert report["normal"] == {"loss": 3, "win": 1}
    assert report["shadow"] == {"tie": 1, "unverified": 1, "win": 1}
    assert report["net"] == Decimal("-222.40")
    assert report["first_recovery_outcomes"] == {"win": 1}
    assert report["longest_losses"] == 3
    assert trace.getvalue().count('"action": "accepted"') == 7


def test_recovery_open_order_survives_cross_horizon_settlement_and_next_block() -> None:
    minute = 60_000
    offset = 1414  # Begin the recovery follow-up on a new UTC risk day.

    def normal(at: int, horizon: int, outcome: Literal["win", "loss"]) -> Opportunity:
        return opportunity(
            (offset + at) * minute, (offset + at + horizon + 1) * minute, outcome, horizon
        )

    eth = normal(2, 10, "loss")
    rows = [
        normal(1, 10, "loss"),
        replace(eth, signal=replace(eth.signal, symbol="ETHUSDT")),
        normal(14, 10, "win"),  # Shadow resolves at minute 25.
        normal(26, 1440, "win"),
        normal(27, 60, "win"),  # Same open time as 30m, deliberately supplied first.
        normal(27, 30, "loss"),
        normal(28, 10, "loss"),
    ]
    partial = simulate(rows, "shadow", Decimal("1.80"), observe_until=(offset + 60) * minute)
    assert partial["observation_cutoff_at"] == (offset + 60) * minute
    assert partial["first_recovery_outcomes"] == {}
    assert partial["first_three_recovery_outcomes"] == {"loss": 1}
    assert partial["current_normal_loss_streak"] == 4
    assert partial["current_dynamic_risk_loss_streak"] == 2
    assert partial["recovery_followups"] == [
        {
            "resumed_at": (offset + 25) * minute,
            "next_block_at": (offset + 58) * minute,
            "opened": 4,
            "settled": 2,
            "pending": 2,
            "fewer_than_three_opened": False,
            "first_three_in_open_order": [None, "loss", None],
        }
    ]
    full = simulate(list(reversed(rows)), "shadow", Decimal("1.80"))
    assert full["first_recovery_outcomes"] == {"win": 1}
    assert full["first_three_recovery_outcomes"] == {"win": 2, "loss": 1}
    assert full["complete_recovery_triples"] == 1
    assert full["longest_losses"] == 4


def test_sanitized_compare_deduplicates_opportunity_and_preserves_small_error() -> None:
    row = PlatformOrder.model_validate(
        {
            "symbol": "BTCUSDT",
            "direction": "higher",
            "horizon": 10,
            "requested_at": 1001,
            "opened_at": 2000,
            "settled_at": 602000,
            "entry_index": "1.00000001",
            "settlement_index": "1.00000002",
            "stake": "10",
            "total_payout": "18",
            "outcome": "win",
        }
    )

    def observation(at: int, price: str) -> Observation:
        return Observation.model_validate(
            {
                "symbol": "BTCUSDT",
                "index_at": at,
                "observed_at": at + 2,
                "price": price,
                "source": "binance-usdm-index",
            }
        )

    report = compare([row, row], [observation(2000, "1.00000001")])
    assert report["orders"] == 2
    assert report["unmatched"] == 1
    report = compare(
        [row, row],
        [
            observation(2000, "1.00000001"),
            observation(602000, "1.00000000"),
        ],
    )
    assert report["matched"] == 1
    assert report["outcome_agreement"] == 0


@pytest.mark.parametrize(
    ("price", "outcome", "refund", "quote", "issue"),
    [
        ("99", "loss", "0", "1.80", None),
        ("100", "tie", "10", None, None),
        ("101", "win", "18.00", "1.80", None),
        ("99", "win", "18", None, "reported_outcome_differs_from_price_direction"),
        ("101", "win", "10", None, "win_without_positive_return"),
        ("101", "win", "18", "1.9", "win_return_differs_from_contract_quote"),
        ("99", "loss", "10", None, "loss_with_nonzero_return"),
        ("100", "tie", "9", "1.80", "tie_without_full_refund"),
    ],
)
def test_platform_order_consistency_and_contract_quote(
    price: str, outcome: str, refund: str, quote: str | None, issue: str | None
) -> None:
    data: dict[str, object] = {
        "symbol": "BTCUSDT",
        "direction": "higher",
        "horizon": 10,
        "opened_at": 2000,
        "settled_at": 602000,
        "entry_index": "100",
        "settlement_index": price,
        "stake": "10",
        "total_payout": refund,
        "outcome": outcome,
    }
    if quote is not None:
        data["contract_payout_multiplier"] = quote
    row = PlatformOrder.model_validate(data)
    observed = [
        Observation.model_validate(
            {
                "symbol": "BTCUSDT",
                "index_at": at,
                "observed_at": at,
                "price": index,
                "source": "binance-usdm-index",
            }
        )
        for at, index in ((2000, "100"), (602000, price))
    ]
    report = compare([row, row], observed)
    assert report["distinct_opportunities"] == 1
    assert report["matched"] == (issue is None)
    assert report["platform_inconsistent"] == (issue is not None)
    assert report["orders_with_internal_issues"] == (2 if issue else 0)
    assert isinstance(measurements := report["measurements"], list)
    row_data = measurements[0]
    assert row_data["platform_order_issues"] == ([issue] if issue else [])
    assert row_data["actual_return_multiplier"] == Decimal(refund) / Decimal(10)
    assert row_data["contract_payout_multiplier"] == (Decimal(quote) if quote else None)
    if quote is not None:
        with pytest.raises(ValidationError, match="Supply decimal values as strings"):
            PlatformOrder.model_validate({**data, "contract_payout_multiplier": float(quote)})


def test_split_price_conflicts_are_flagged_and_excluded() -> None:
    data = {
        "symbol": "ETHUSDT",
        "direction": "lower",
        "horizon": 10,
        "opened_at": 2000,
        "settled_at": 602000,
        "entry_index": "100",
        "settlement_index": "99",
        "stake": "10",
        "total_payout": "18",
        "outcome": "win",
    }
    orders = [
        PlatformOrder.model_validate(data),
        PlatformOrder.model_validate({**data, "settlement_index": "98"}),
    ]
    report = compare(orders, [])
    assert report["matched"] == report["unmatched"] == 0
    assert report["platform_inconsistent"] == 1
