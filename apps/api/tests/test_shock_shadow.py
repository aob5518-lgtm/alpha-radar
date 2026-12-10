from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from alpha_radar.event_contracts.shadow_strategy import Candle
from alpha_radar.event_contracts.strategy import Bar
from alpha_radar.shock_shadow.journal import Journal
from alpha_radar.shock_shadow.public import Quotes
from alpha_radar.shock_shadow.rules import WARMUP, Alert, M, Snapshot, Tick, detect, instant

B = 6000 * M


def bar(start: int, width: int, lo: float, hi: float, price: float, vol: float) -> Candle:
    return Candle(instant(start), instant(start + width * M), price, hi, lo, price, vol)


def series(width: int, higher: bool) -> tuple[list[Candle], list[Candle], list[Bar]]:
    hist = [bar(B - (WARMUP - i) * width * M, width, 99, 101, 100, 10) for i in range(WARMUP)]
    low, high, close = (96, 100, 96.01) if higher else (100, 104, 103.99)
    minutes = [bar(B, 1, low, high, close, 17)]
    indices = [
        Bar(
            open_time=instant(B),
            close_time=instant(B + M),
            open=Decimal(str(close)),
            close=Decimal(str(close)),
            low=Decimal(low),
            high=Decimal(high),
            is_closed=True,
        )
    ]
    return hist, minutes, indices


def candidate(w: int = 5, higher: bool = True) -> Alert:
    a = detect("BTCUSDT", w, B + M, *series(w, higher))
    assert a is not None
    return a


def snapshot(a: Alert, at: int) -> Snapshot:
    t = Tick(Decimal(str(a.close)), at, at)
    return Snapshot(t, t, a.close_ms, a.close, a.close, a.close, a.close, True)


@pytest.mark.parametrize(("width", "horizon"), [(5, 10), (15, 30)])
@pytest.mark.parametrize("higher", [True, False])
def test_shock_requires_all_conditions(width: int, horizon: int, higher: bool) -> None:
    a = candidate(width, higher)
    assert a.horizon == horizon and a.multiple == 1.7
    assert a.direction == ("higher" if higher else "lower")
    h, m, i = series(width, higher)
    for changed in (
        replace(m[0], volume=16.99),
        replace(m[0], close=100),
        bar(B, 1, 99, 101, 100, 20),
        bar(B, 1, 95, 105, 104, 20),
    ):
        assert detect("BTCUSDT", width, B + M, h, [changed], i) is None
    with pytest.raises(ValueError, match="incomplete"):
        detect("BTCUSDT", width, B + M, h[1:], m, i)
    with pytest.raises(ValueError, match="incomplete"):
        detect("BTCUSDT", width, B + M, h, m, [i[0].model_copy(update={"is_closed": False})])
    with pytest.raises(ValueError):
        detect("BTCUSDT", width, B + M, h, [replace(m[0], confirmed=False)], i)
    more = replace(m[0], opened=instant(B + M), closed=instant(B + 2 * M))
    index2 = i[0].model_copy(update={"open_time": more.opened, "close_time": more.closed})
    assert detect("BTCUSDT", width, B + 2 * M, h, [*m, more], [*i, index2]) is None


def test_request_checks_visible_prices() -> None:
    a = candidate()
    now = a.close_ms + 1250
    s = snapshot(a, now)
    assert s.reason(a, now) == "requested"
    assert replace(s, low=a.tip - 0.01).reason(a, now) == "new_extreme"
    assert replace(s, index_low=a.index_tip - 0.01).reason(a, now) == "new_extreme"
    assert replace(s, index=Tick(Decimal(100), now, now)).reason(a, now) == "request_outside_band"
    assert s.reason(replace(a, index_close=101), now) == "alert_outside_band"
    assert s.reason(a, now + 3000) == "quote_gap"
    assert replace(s, covered=False).reason(a, now) == "quote_gap"
    assert replace(s, start=B).reason(a, now) == "quote_gap"


@pytest.mark.parametrize(("settle", "outcome"), [("98", "win"), ("94", "loss"), ("97", "tie")])
def test_restart_dedup_and_slippage(tmp_path: Path, settle: str, outcome: str) -> None:
    a = candidate()
    at = a.close_ms + 1500
    path = tmp_path / "paper.ndjson"
    with path.open("a+") as f:
        first = Journal(f)
        first.decide(a, snapshot(a, at), at)
        start = first.pending[a.key].target
        first.price(a.symbol, Tick(Decimal("97"), start, start + 5), None)
        assert first.pending[a.key].opening == 97
    with path.open("a+") as f:
        again = Journal(f)
        again.decide(a, snapshot(a, at), at)
        later = replace(a, bucket=a.bucket + 5 * M, close_ms=a.close_ms + 5 * M)
        again.decide(later, snapshot(later, at + 5 * M), at + 5 * M)
        assert again.stats[10, "overlap"] == 1
        expiry = again.pending[a.key].expiry
        again.price(a.symbol, Tick(Decimal(settle), expiry, expiry + 40), None)
        again.price(a.symbol, Tick(Decimal(settle), expiry, expiry + 40), None)
        assert not again.pending and again.stats[10, outcome] == 1
        assert again.stats[10, "requested"] == 1 and again.stats[10, "alerts"] == 2


def test_missing_target_second(tmp_path: Path) -> None:
    a = candidate()
    at = a.close_ms + 350
    with (tmp_path / "paper").open("a+") as f:
        j = Journal(f)
        j.decide(a, snapshot(a, at), at)
        target = j.pending[a.key].target
        j.price(a.symbol, Tick(Decimal("96"), target - 1, target + 100), None)
        assert j.pending[a.key].opening is None
        j.expire_missing(target + 1000)
        assert not j.pending and j.stats[10, "missing_open"] == 1
        later = replace(a, bucket=a.bucket + 5 * M, close_ms=a.close_ms + 5 * M)
        j.decide(later, snapshot(later, at + 5 * M), at + 5 * M)
        assert j.stats[10, "overlap"] == 1


def test_index_stream_gap_and_field_identity() -> None:
    q = Quotes()
    for t in (B - 1000, B, B + 3000):
        tick = q.consume(
            "BTCUSDT",
            {
                "stream": "btcusdt@markPrice@1s",
                "data": {"s": "BTCUSDT", "E": t, "e": "markPriceUpdate", "i": "90", "p": "999"},
            },
            t + 5,
        )
        assert tick and tick.price == 90
        assert q.covered == (t == B)
