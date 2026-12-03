from dataclasses import replace
from decimal import Decimal
from io import StringIO

import pytest

from alpha_radar.event_precision.config import DAY, MINUTE, PUBLICATION_LAG, SPECS, SetupSpec
from alpha_radar.event_precision.indicators import contracting, indicators
from alpha_radar.event_precision.metrics import ResultRow, summarize
from alpha_radar.event_precision.replay import Replay, as_opportunities, overlap_counts, settle
from alpha_radar.event_precision.study import Study, direction, opportunity_id, rejected
from alpha_radar.event_precision.td9 import Event, scan
from alpha_radar.event_trend.data import MINUTES, Candle, Series
from alpha_radar.event_trend.pricing import Label, Result, result
from alpha_radar.event_trend.replay import simulate


def bars(
    prices: list[int],
    interval: str = "1m",
    *,
    start: int = 0,
    source: str = "klines",
) -> Series:
    step = MINUTES[interval] * MINUTE
    return Series(
        "BTCUSDT",
        interval,
        source,
        tuple(
            Candle(
                start + i * step,
                start + (i + 1) * step,
                Decimal(price),
                Decimal(price + 1),
                Decimal(price - 1),
                Decimal(price),
                Decimal(100) if source == "klines" else None,
            )
            for i, price in enumerate(prices)
        ),
        (),
    )


@pytest.mark.parametrize("side", [1, -1])
def test_nine_only_at_confirmation_and_never_repeated(side: int) -> None:
    series = bars([100 + side * i for i in range(20)])
    for n in range(1, 9):
        events = scan(series, "simple", (4 + n) * MINUTE)
        assert [event.count for event in events] == list(range(6, n + 1))
    events = scan(series, "simple", 20 * MINUTE)
    td9 = [event for event in events if event.status == "TD9_CONFIRMED"]
    assert len(td9) == 1
    assert td9[0].at == 13 * MINUTE
    assert td9[0].start_at == 4 * MINUTE
    assert td9[0].perfected
    assert direction(td9[0]) == ("lower" if side == 1 else "higher")
    assert [bar.start for bar in td9[0].evidence] == [i * MINUTE for i in range(9, 13)]
    assert all(event.status != "TD9_CONFIRMED" for event in scan(series, "simple", 13 * MINUTE - 1))


@pytest.mark.parametrize("last", [107, 106])
def test_td8_invalidates_on_equality_or_opposite_comparison(last: int) -> None:
    series = bars([*range(100, 112), last])
    events = scan(series, "simple", 13 * MINUTE)
    assert [(event.status, event.count) for event in events][-2:] == [
        ("TD8", 8),
        ("INVALIDATED", 8),
    ]


def test_price_flip_requires_an_observed_strict_opposite_relation() -> None:
    assert scan(bars(list(range(100, 120))), "flip_setup", 20 * MINUTE) == []
    series = bars([100, 100, 100, 100, 99, *range(101, 113)])
    event = next(event for event in scan(series, "flip_setup", 17 * MINUTE) if event.count == 9)
    assert event.status == "TD9_CONFIRMED"
    assert event.start_at == 5 * MINUTE
    assert opportunity_id(series, SPECS[0], event, "simple") != opportunity_id(
        series, SPECS[0], event, "flip_setup"
    )


def test_later_perfection_does_not_rewrite_the_confirmed_setup() -> None:
    series = bars(list(range(100, 115)))
    candles = list(series.candles)
    candles[9] = replace(candles[9], high=Decimal(150))
    candles[13] = replace(candles[13], high=Decimal(150))
    series = replace(series, candles=tuple(candles))
    confirmed = scan(series, "simple", 13 * MINUTE)[-1]
    assert confirmed.status == "TD9_CONFIRMED"
    assert not confirmed.perfected
    final = scan(series, "simple", 15 * MINUTE)
    assert confirmed in final
    assert final[-1].status == "PERFECTED_LATER"
    assert final[-1].at == 14 * MINUTE
    assert final[-1].start_at == confirmed.start_at


def test_sma_slope_channel_macd_and_gap_restart() -> None:
    series = bars(list(range(100, 220)))
    joined = replace(series, candles=series.candles + bars([300, 301], start=121 * MINUTE).candles)
    frames = indicators(joined, joined)
    assert frames[97].ma99 is None
    assert frames[98].ma99 == 149
    assert frames[103].slope_atr == 2.5
    assert frames[103].trend == "up"
    assert frames[103].dc_prior == (182, 203)
    assert frames[103].dc_current == (183, 204)
    assert frames[98].histogram is None
    assert frames[100].previous_histogram == frames[99].histogram
    assert contracting(replace(frames[100], histogram=1, previous_histogram=2), 1)
    assert contracting(replace(frames[100], histogram=-1, previous_histogram=-2), -1)
    assert not contracting(replace(frames[100], histogram=-1, previous_histogram=2), 1)
    assert frames[120].ma99 is None and frames[120].dc_prior is None
    assert frames[120].histogram is None
    assert all(event.at <= 120 * MINUTE for event in scan(joined, "simple", 123 * MINUTE))


def test_index_volume_alignment_and_wrong_source_rejection() -> None:
    index = bars(list(range(100, 220)), source="indexPriceKlines")
    trades = bars(list(range(100, 220)))
    with pytest.raises(ValueError, match="trade series"):
        indicators(index, index)
    with pytest.raises(ValueError, match="trade series"):
        indicators(index, replace(trades, symbol="ETHUSDT"))
    gap = replace(trades, candles=trades.candles[:104] + trades.candles[105:])
    frames = indicators(index, gap)
    assert frames[103].relative_volume == 1
    assert frames[104].volume is None
    assert frames[105].relative_volume is None
    assert frames[115].relative_volume == 1


def test_context_uses_only_available_higher_close_and_flags_conflict() -> None:
    spec = SetupSpec(10, "1m", "5m", ("5m",), 45)
    series = bars(list(range(100, 800)))
    context = bars(list(range(500, 360, -1)), "5m")
    data = {"1m": series, "5m": context}
    study = Study(data, data)
    end = 550 * MINUTE
    before = study.context(spec, end + PUBLICATION_LAG - 1)
    after = study.context(spec, end + PUBLICATION_LAG)
    assert before and after
    assert before[0].closed_at == end - 5 * MINUTE
    assert after[0].closed_at == end
    event = Event("TD9_CONFIRMED", 549, end, end - 9 * MINUTE, -1, 9)
    features = study.features(spec, event)
    assert features.context_conflict and not features.data_issues
    assert "context_unaligned" in rejected(features, study.frames["1m"][549], False)["V3_CONTEXT"]
    assert not rejected(features, study.frames["1m"][549], False)["V0"]


@pytest.mark.parametrize("horizon", [10, 30, 60, 1440])
def test_decimal_proxy_causality_cross_day_and_split_cutoff(horizon: int) -> None:
    spec = next(spec for spec in SPECS if spec.horizon == horizon)
    entry = DAY
    expiry = entry + horizon * MINUTE
    known = expiry + MINUTE
    rows = {at: bars([100], start=at).candles[0] for at in (entry, expiry)}
    confirmed = DAY - MINUTE
    assert settle("id", confirmed, spec, "BTCUSDT", "higher", rows, known) == (
        None,
        "result_censored",
    )
    row, issue = settle("id", confirmed, spec, "BTCUSDT", "higher", rows, known + 1)
    assert issue is None and row is not None
    assert (row.label.opened, row.label.expires, row.label.known) == (entry, expiry, known)
    assert row.label.result == "tie"
    assert summarize([row], 1)["roi"] == dict.fromkeys(("1.70", "1.75", "1.80", "1.85", "1.90"), 0)
    rows[expiry] = replace(rows[expiry], open=Decimal("100.00000000000000000001"))
    row, _ = settle("id", confirmed, spec, "BTCUSDT", "higher", rows, known + 1)
    assert row and row.label.result == "win"
    row, issue = settle("id", confirmed, spec, "BTCUSDT", "higher", {}, known + 1)
    assert row and row.label.result == "unverified" and issue == "missing_target_minute"


def test_4h_is_analysis_only_and_exact_equality_is_a_tie() -> None:
    with pytest.raises(ValueError, match="contract"):
        SetupSpec(240, "1h", "4h", (), 45)
    assert result("lower", Decimal("100.00100"), Decimal("100.001")) == "tie"


def test_funnel_distinguishes_rejection_and_observation_cutoff() -> None:
    replay = Replay()
    group = ("holdout", "klines", "simple", "BTCUSDT:10:1m")
    replay.record(group, "V0", None, "context_warmup_or_gap", filtered=True)
    replay.record(group, "V0", None, "result_censored")
    assert replay.funnel[(*group, "V0")] == {
        "qualified": 1,
        "filtered": 1,
        "requested": 1,
        "censored": 1,
    }


def test_overlap_and_reused_shadow_bankroll_isolate_normal_funds() -> None:
    def row(
        identity: str, at: int, horizon: int, value: Result, symbol: str = "BTCUSDT"
    ) -> ResultRow:
        return ResultRow(
            identity,
            at,
            at + MINUTE,
            symbol,
            horizon,
            "higher",
            Label(at, at + 5, at + 10, Decimal(100), Decimal(101), value),
        )

    overlap_rows = [row("a", 0, 10, "loss"), row("b", 1, 30, "win", "ETHUSDT")]
    assert overlap_counts(overlap_rows) == (set(), {"a", "b"})
    inputs = [
        row("a", 0, 10, "loss"),
        row("b", 11, 30, "loss"),
        row("c", 22, 60, "tie"),
        row("d", 33, 1440, "win"),
        row("e", 44, 30, "win"),
    ]
    trace = StringIO()
    report = simulate(as_opportunities(inputs), "shadow", Decimal("1.80"), trace)
    assert report["normal"] == {"loss": 2, "win": 1}
    assert report["shadow"] == {"tie": 1, "win": 1}
    assert report["longest_losses"] == 2
    assert report["first_recovery_outcomes"] == {"win": 1}
    assert report["net"] == Decimal("-120.59")
