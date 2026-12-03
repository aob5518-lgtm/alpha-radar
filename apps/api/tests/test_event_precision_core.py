import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Never
from zipfile import ZipFile

import pytest

from alpha_radar.event_precision.config import MINUTE
from alpha_radar.event_precision_core.archives import SOURCE, STEP, SYMBOL, at_ms, load_index
from alpha_radar.event_precision_core.validate import (
    REGISTERED,
    Times,
    Window,
    run,
    run_candidates,
    select_windows,
    settlement,
)
from alpha_radar.event_trend.data import Candle, Series


def candle(start: int, price: str, step: int) -> Candle:
    close = Decimal(price)
    return Candle(start, start + step, close, close + 1, close - 1, close, None)


def fixture_archive(
    root: Path, interval: str, period: str, rows: tuple[Candle, ...], *, daily: bool = False
) -> Path:
    parent = (root / "daily" if daily else root) / SOURCE / SYMBOL / interval
    parent.mkdir(parents=True, exist_ok=True)
    file = parent / f"{SYMBOL}-{interval}-{period}.zip"
    contents = "".join(
        f"{b.start},{b.open},{b.high},{b.low},{b.close},0,{b.end - 1},0,0,0,0,0\n" for b in rows
    )
    with ZipFile(file, "w") as archive:
        archive.writestr(file.with_suffix(".csv").name, contents)
    sha256 = hashlib.sha256(file.read_bytes()).hexdigest()
    file.with_suffix(".zip.CHECKSUM").write_text(f"{sha256}  {file.name}\n", encoding="ascii")
    return file


def test_archive_verifies_native_checksum_elapsed_rows_and_daily_fallback(tmp_path: Path) -> None:
    start = at_ms(date(2026, 12, 5))
    first = candle(start, "101", STEP)
    second = candle(start + STEP, "102", STEP)
    last = candle(start + 2 * STEP, "103", STEP)
    fixture_archive(tmp_path, "5m", "2026-12", (first,))
    daily = fixture_archive(tmp_path, "5m", "2026-12-05", (first, second, last), daily=True)
    data = load_index(tmp_path, "5m", start, second.end)
    assert data.series.candles == (first, second)
    assert len(data.archives) == 2 and data.missing == 0
    daily.with_suffix(".zip.CHECKSUM").write_text(f"{'0' * 64}  {daily.name}", "ascii")
    with pytest.raises(ValueError, match="checksum"):
        load_index(tmp_path, "5m", start, second.end)


def test_archives_preserve_missing_bars_and_reject_conflicting_duplicates(tmp_path: Path) -> None:
    start = at_ms(date(2026, 12, 6))
    source = candle(start, "101", STEP)
    fixture_archive(tmp_path, "5m", "2026-12", (source,))
    result = load_index(tmp_path, "5m", start, source.end + STEP)
    assert result.missing == 1 and result.series.candles == (source,)
    fixture_archive(tmp_path, "5m", "2026-12-06", (candle(start, "102", STEP),), daily=True)
    with pytest.raises(ValueError, match="Conflicting"):
        load_index(tmp_path, "5m", start, source.end + STEP)


def test_registered_validation_window_is_embargoed_until_closing() -> None:
    first, end = date(2026, 12, 5), date(2027, 4, 5)
    with pytest.raises(ValueError, match="after the observation window"):
        select_windows(first, end, False, REGISTERED.end - 1)
    with pytest.raises(ValueError, match="registered dates"):
        select_windows(first, date(2026, 12, 6), False, REGISTERED.end)
    assert select_windows(first, end, False, REGISTERED.end) == (REGISTERED,)
    assert REGISTERED.contains(REGISTERED.start) and not REGISTERED.contains(REGISTERED.end)


def test_settlement_does_not_read_cutoff_prices_and_preserves_missing_and_refund() -> None:
    at = at_ms(date(2026, 12, 5))
    times = Times.from_confirmation(at)
    assert (times.request - at, times.next_second_target_open - at) == (5_000, 6_000)
    assert times.proxy_open - times.request == 55_000
    assert times.reference_expiry - at == 120_000

    class NoPriceRead(dict[int, Candle]):
        def get(self, key: int, default: object = None, /) -> Never:
            raise AssertionError("Censored outcome must not read prices")

    assert settlement(NoPriceRead(), times, Window("x", at, times.proxy_known), "id", "higher") == (
        None,
        "window_end_censored",
    )
    window = Window("x", at, times.proxy_known + 1)
    entry = candle(times.proxy_open, "101", MINUTE)
    expiry = candle(times.proxy_expiry, "101", MINUTE)
    assert settlement({entry.start: entry}, times, window, "id", "higher")[1] == (
        "missing_target_minute"
    )
    assert (
        settlement({entry.start: entry, expiry.start: expiry}, times, window, "id", "higher")[1]
        == "tie"
    )


def price_series() -> Series:
    start = at_ms(date(2026, 12, 5))
    closes = [Decimal(1000 + i) for i in range(420)]
    closes.extend(Decimal(1419) - Decimal(i) / 4 for i in range(1, 13))
    return Series(
        SYMBOL,
        "5m",
        SOURCE,
        tuple(candle(start + i * STEP, str(price), STEP) for i, price in enumerate(closes)),
        (),
    )


def test_prefix_only_eligibility_and_gap_restarts_warmup() -> None:
    trigger = price_series()
    last = trigger.candles[-1]
    scope = Window("synthetic", trigger.candles[0].start, last.end + 60 * MINUTE)
    minutes = Series(SYMBOL, "1m", SOURCE, (), ())
    clean = run_candidates(trigger, minutes, (scope,))
    qualifying = [record for record in clean if record.qualification == "eligible"]
    assert len(qualifying) == 1
    reference = qualifying[0]
    assert reference.direction == "higher" and reference.label_status == "missing_target_minute"
    later = tuple(candle(last.end + STEP * i, "5000", STEP) for i in range(4))
    full = Series(SYMBOL, "5m", SOURCE, trigger.candles + later, ())
    assert (
        next(
            row
            for row in run_candidates(full, minutes, (scope,))
            if row.identity == reference.identity
        )
        == reference
    )
    gapped = Series(SYMBOL, "5m", SOURCE, trigger.candles[:260] + trigger.candles[261:], ())
    after_gap = next(
        row
        for row in run_candidates(gapped, minutes, (scope,))
        if row.times.confirmed == reference.times.confirmed
    )
    assert after_gap.qualification == "insufficient_contiguous_warmup"
    wrong_price = Series(SYMBOL, "1m", "klines", (), ())
    with pytest.raises(ValueError, match="indexPriceKlines"):
        run_candidates(trigger, wrong_price, (scope,))


def test_synthetic_archive_to_offline_report(tmp_path: Path) -> None:
    trigger = price_series()
    times = Times.from_confirmation(trigger.candles[-1].end)
    window = Window("synthetic", trigger.candles[0].start, times.proxy_known + MINUTE)
    fixture_archive(tmp_path, "5m", "2026-12", trigger.candles)
    fixture_archive(
        tmp_path,
        "1m",
        "2026-12",
        (
            candle(times.proxy_open, "101", MINUTE),
            candle(times.proxy_expiry, "102", MINUTE),
        ),
    )
    output = tmp_path / "report"
    run(tmp_path, output, (window,))
    report = json.loads((output / "report.json").read_text("utf-8"))
    assert report["all"]["win"] == 1 and report["all"]["qualified_before_labels"] == 1
    assert report["assessment"] == "incomplete_inputs"
    assert report["price_grade"] == "C"
    assert (output / "opportunities.ndjson.gz").exists()
    assert (output / "SHA256SUMS").exists()
