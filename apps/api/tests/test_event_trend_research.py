from dataclasses import replace
from decimal import Decimal
from io import StringIO
from typing import Literal

import pytest

from alpha_radar.event_trend.data import Candle, Series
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
    assert trace.getvalue().count('"action": "accepted"') == 7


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
