"""Synthetic correctness tests, never market evidence or parameter selection."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import zipfile
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import cast

import data
import pytest
from audit import ARCHIVE, Fetcher, timestamp
from data import HEADER, audit_kind, resample_file, rows, validate
from engine import (
    CONFIG_HASH,
    COST_ERRATUM_HASH,
    EARLY_PROMO,
    PROMO,
    Bar,
    Candidate,
    Feature,
    Market,
    adverse_fill,
    features,
    fee_rate,
    randomized,
    simulate,
)
from study import intervals, metrics

BASE = timestamp("2026-02-02T00:00:00Z")
D = Decimal


def candle(t: int = BASE) -> list[str]:
    return [str(t), "100", "102", "99", "101", "10", str(t + 59999), "1000", "10", "5", "500", "0"]


def archive_cache(root: Path, key: str, records: list[list[str]], checksum: bool = True) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("fixture.csv", ",".join(HEADER) + "\n" + "\n".join(",".join(r) for r in records))
    body = buffer.getvalue()
    for url, payload in [
        (ARCHIVE + key, body),
        (
            ARCHIVE + key + ".CHECKSUM",
            (hashlib.sha256(body).hexdigest() if checksum else "wrong").encode(),
        ),
    ]:
        name = hashlib.sha256(url.encode()).hexdigest()
        (root / name).write_bytes(payload)
        (root / (name + ".json")).write_text(
            json.dumps({"url": url, "status": "ok", "sha256": hashlib.sha256(payload).hexdigest()})
        )


def market() -> Market:
    m = Market.__new__(Market)
    m.bars = [Bar(BASE + i * 60000, 100, 100.1, 99.9, 100, 100000) for i in range(600)]
    refresh(m)
    m.higher = {15: [Bar(BASE - 900000, 100, 101, 99, 100, 100)]}
    m.ends = {15: [BASE], 5: [BASE + i * 300000 for i in range(100)]}
    m.ind = {15: [Feature(atr=1, lo8=90, hi8=110)]}
    m.funding = {}
    m.missing_funding = []
    m.settlements = defaultdict(list)
    return m


def refresh(m: Market) -> None:
    m.times = [b.t for b in m.bars]
    m.time_set = set(m.times)
    m.days = [datetime.fromtimestamp(t / 1000, UTC).strftime("%Y-%m-%d") for t in m.times]


def run(
    m: Market,
    candidates: list[Candidate] | None = None,
    mode: str = "fixed_rr",
    scenario: str = "A",
) -> dict[str, object]:
    return simulate(
        m,
        candidates if candidates is not None else [Candidate(BASE + 60000, 1, 1, 90)],
        "G3",
        mode,
        scenario,
        "regular",
        BASE,
        BASE + 600 * 60000,
    )


def trades(result: dict[str, object]) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], result["trades"])


@pytest.mark.parametrize(
    "value",
    [
        "2026-01-01T08:00:00+08:00",
        "2025-12-31T19:00:00-05:00",
        "2026-01-01T00:00:00Z",
        "2026-01-01 00:00:00",
    ],
)
def test_timezone_offsets(value: str) -> None:
    assert timestamp(value) == 1767225600000


def test_frozen_hash_is_anchored() -> None:
    assert data.digest(data.ROOT / "frozen_config.json") == CONFIG_HASH
    assert (data.ROOT / "frozen_config.sha256").read_text().split()[0] == CONFIG_HASH
    assert data.digest(data.ROOT / "frozen_cost_erratum.json") == COST_ERRATUM_HASH


@pytest.mark.parametrize(
    "index,value,error",
    [
        (0, str(BASE + 1), "absolute_grid_or_close_time"),
        (6, str(BASE + 60000), "absolute_grid_or_close_time"),
        (8, "1.5", "volume_or_trade_count"),
        (5, "0", "volume_or_trade_count"),
        (4, "NaN", "nonfinite"),
        (11, "", "field_count_or_empty"),
    ],
)
def test_candle_rejects_invalid_fields(index: int, value: str, error: str) -> None:
    row = candle()
    row[index] = value
    assert validate(row, "klines") == error


def test_checksum_is_mandatory(tmp_path: Path) -> None:
    archive_cache(tmp_path, "test.zip", [candle()], False)
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        list(rows(Fetcher(tmp_path, True), "test.zip"))


def test_full_expected_edges_and_cross_file_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(data, "START", BASE)
    monkeypatch.setattr(data, "AUDIT_START", BASE)
    monkeypatch.setattr(data, "END", BASE + 4 * 60000)

    def fixture_keys(_: str) -> list[str]:
        return ["monthly.zip", "daily.zip"]

    monkeypatch.setattr(data, "keys_for", fixture_keys)
    archive_cache(tmp_path, "monthly.zip", [candle(BASE + 60000)])
    archive_cache(tmp_path, "daily.zip", [candle(BASE + 60000), candle(BASE + 120000)])
    result = audit_kind(Fetcher(tmp_path, True), "klines", tmp_path)
    assert result["missing_minutes"] == 2
    assert result["missing_ranges"] == [[BASE, BASE + 60000], [BASE + 180000, BASE + 240000]]
    assert cast(dict[str, int], result["counts"])["cross_file_duplicates"] == 1
    bad = candle(BASE + 60000)
    bad[4] = "100"
    archive_cache(tmp_path, "daily.zip", [bad])
    with pytest.raises(ValueError, match="Conflicting duplicate"):
        audit_kind(Fetcher(tmp_path, True), "klines", tmp_path)


def test_resampling_requires_every_minute_and_unique_grid(tmp_path: Path) -> None:
    path = tmp_path / "one.csv"
    for offsets, expected in [([0, 1, 2, 3, 4], 1), ([0, 1, 3, 4], 0), ([0, 1, 1, 3, 4], 0)]:
        with path.open("w") as f:
            w = csv.writer(f)
            w.writerow(HEADER)
            w.writerows(candle(BASE + x * 60000) for x in offsets)
        result = list(resample_file(path, 5))
        assert len(result) == expected
        if result:
            assert result[0][5] == "50"
            assert result[0][8] == "50"


def test_features_are_prefix_causal_and_reset_at_gaps() -> None:
    bars = [Bar(BASE + i * 300000, 100 + i, 102 + i, 99 + i, 101 + i, 10) for i in range(80)]
    full = features(bars, 5)
    assert full[59] == features(bars[:60], 5)[-1]
    bars[60].t += 60000
    assert math.isnan(features(bars, 5)[60].fast)
    m = market()
    assert m.context(15, BASE - 1) is None
    assert m.context(15, BASE) is not None
    assert m.context(15, BASE + 900000) is None


def test_delayed_entry_both_hit_stop_first_and_decimal_reconciliation() -> None:
    m = market()
    m.bars[1].h, m.bars[1].lo = 200, 1  # Before allowed entry: cannot affect fill.
    m.bars[2].h, m.bars[2].lo = 110, 90
    result = run(m)
    row = trades(result)[0]
    assert row["entry_t"] == BASE + 120000
    assert row["reason"] == "stop"
    assert row["entry"] == "100.03"
    assert D(str(result["final_equity"])) == D(10000) + D(str(row["net_pnl"]))
    assert D(str(row["net_pnl"])) == D(str(row["gross_reference_pnl"])) - sum(
        (D(str(row[k])) for k in ["execution_cost", "fees", "funding_cost", "bnb_cost"]), D(0)
    )
    assert metrics(result)["opportunity_reconciliation"]


def test_gap_stop_is_worse_than_stop_and_stress_is_adverse() -> None:
    m = market()
    m.bars[3] = Bar(BASE + 180000, 95, 96, 94, 95, 10000)
    row = trades(run(m))[0]
    assert D(str(row["reference_exit"])) == 95
    assert row["actual_loss_exceeds_theoretical_stop"]
    assert D(str(trades(run(m, scenario="D"))[0]["net_pnl"])) < D(str(row["net_pnl"]))


def test_zero_volume_stop_stays_pending_and_cannot_benefit_from_recovery() -> None:
    m = market()
    m.bars[3] = Bar(BASE + 180000, 95, 96, 94, 95, 0)
    row = trades(run(m))[0]
    assert row["exit_t"] == BASE + 240000
    assert row["reason"] == "gap_data_stop"
    assert row["data_affected"]
    assert float(str(row["reference_exit"])) <= float(str(row["initial_stop"]))


def test_unknown_funding_rejects_and_actual_funding_reconciles() -> None:
    m = market()
    m.missing_funding = [BASE + 240000]
    result = run(m)
    assert not trades(result)
    assert cast(dict[str, int], result["rejected"])["unknown_funding_horizon"] == 1
    m.missing_funding = []
    m.settlements[BASE + 180000] = [(BASE + 180001, D("0.001"))]
    row = trades(run(m))[0]
    assert D(str(row["funding_cost"])) == (D(str(row["quantity"])) * 100 * D("0.001")).quantize(
        D("0.00000001")
    )


def test_funding_inside_entry_minute_charged_but_exact_boundary_not_charged() -> None:
    m = market()
    t = BASE + 120000
    m.settlements[t] = [(t, D("0.001")), (t + 1, D("0.002"))]
    row = trades(run(m))[0]
    assert D(str(row["funding_cost"])) == D(str(row["quantity"])) * D("0.2")


def test_partial_fill_quantity_risk_and_notional() -> None:
    m = market()
    m.bars[1].v = 1000
    row = trades(run(m))[0]
    assert row["partial_entry"]
    assert D(str(row["quantity"])) == 1
    assert D(str(row["theoretical_stop_risk"])) <= D(str(row["risk_budget"])) == 25
    assert D(str(row["quantity"])) * D(str(row["entry"])) <= 10000


def test_fee_boundary_adverse_price_and_short_entry_stop() -> None:
    assert fee_rate("B", EARLY_PROMO - 1) == D("0.0005")
    assert fee_rate("B", EARLY_PROMO) == D("0.00025")
    assert fee_rate("C", EARLY_PROMO) == D("0.000225")
    assert fee_rate("B", PROMO - 1) == D("0.00025")
    assert fee_rate("B", PROMO) == D("0.0004")
    assert fee_rate("C", PROMO) == D("0.00036")
    assert adverse_fill(100, -1, "A") < 100 < adverse_fill(100, 1, "A")
    m = market()
    m.bars[2].h = 110
    row = trades(run(m, [Candidate(BASE + 60000, -1, 1, 110)]))[0]
    assert row["reason"] == "stop"
    assert D(str(row["net_pnl"])) < 0


def test_no_same_minute_open_reentry_after_intrabar_exit() -> None:
    m = market()
    m.bars[3].lo = 90
    result = run(m, [Candidate(BASE + x * 60000, 1, 1, 90) for x in (1, 2)])
    assert len(trades(result)) == 1
    assert cast(dict[str, int], result["rejected"])["position_busy"] == 1


def test_entry_bar_trailing_activates_next_minute_only() -> None:
    m = market()
    m.bars[2].h = 102.5
    row = trades(run(m, mode="atr_trailing"))[0]
    assert row["exit_t"] == BASE + 180000
    assert row["reason"] == "stop"


def test_missing_execution_and_decision_minutes_are_rejected() -> None:
    m = market()
    del m.bars[2]
    refresh(m)
    result = run(m)
    assert not trades(result)
    assert cast(dict[str, int], result["rejected"])["missing_execution_minute"] == 1
    m = market()
    del m.bars[0]
    refresh(m)
    result = run(m)
    assert not trades(result)
    assert cast(dict[str, int], result["rejected"])["missing_decision_close"] == 1


def test_cost_gate_rejects_small_stops() -> None:
    result = run(market(), [Candidate(BASE + 60000, 1, 0.01, 90)])
    assert cast(dict[str, int], result["rejected"])["cost_ineligible"] == 1


def test_bootstrap_empty_days_and_zero_control() -> None:
    daily = {"2026-02-02": 10000.0, "2026-02-03": 10000.0}
    result = intervals(daily, [], daily)
    assert result["daily_return_95"] == [0, 0]
    assert result["paired_random_difference_95"] == [0, 0]
    assert result["trade_expectancy_R_95"] is None
    assert result["trade_expectancy_USDT_95"] is None
    assert result["tail_resolution_insufficient_for_promotion"]


def test_random_control_is_seeded_and_keeps_monthly_direction_counts() -> None:
    m = market()
    # All sampled grids have a finite closed context; no future price used by randomization.
    m.higher[15] = [Bar(BASE + i * 900000, 100, 101, 99, 100, 1) for i in range(-1, 40)]
    m.ends[15] = [b.t + 900000 for b in m.higher[15]]
    m.ind[15] = [Feature(atr=1, lo8=90, hi8=110) for _ in m.higher[15]]
    source = [Candidate(BASE + i * 300000, 1 if i % 2 else -1, 1, 90) for i in range(8)]
    result = randomized(m, source, "G3")
    assert result == randomized(m, source, "G3")
    assert len(result) == len(source)
    assert sum(c.side for c in result) == sum(c.side for c in source)
