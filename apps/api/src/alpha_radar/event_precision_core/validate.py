from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from alpha_radar.event_precision.config import MINUTE, PUBLICATION_LAG, SPECS, SPLITS
from alpha_radar.event_precision.indicators import indicators
from alpha_radar.event_precision.metrics import ResultRow, summarize
from alpha_radar.event_precision.replay import dump, overlap_counts
from alpha_radar.event_precision.study import direction, opportunity_id
from alpha_radar.event_precision.td9 import scan
from alpha_radar.event_precision_v2.replay import gzip_output
from alpha_radar.event_precision_v3.analysis import absolute_interval
from alpha_radar.event_precision_v3.features import Regime, market_regime
from alpha_radar.event_trend.data import Candle, Series
from alpha_radar.event_trend.pricing import FIDELITY, proxy_label, targets
from alpha_radar.event_trend.strategy import Direction

from .archives import MARKET, SOURCE, SYMBOL, at_ms, load_index, utc_day

VERSION = "event-precision-core.predeclared.1"
RULES_COMMIT = "c79f66f27e4cb07acf92f368ae6d1e009eeb2a07"
WARMUP_BARS = 388
MIN_SAMPLES = 100
SPEC = next(item for item in SPECS if item.horizon == 30 and item.trigger == "5m")


@dataclass(frozen=True, slots=True)
class Window:
    name: str
    start: int
    end: int

    def __post_init__(self) -> None:
        if self.start < 0 or self.end <= self.start:
            raise ValueError("Expected a non-empty UTC window")

    def contains(self, request: int) -> bool:
        return self.start <= request < self.end


REGISTERED = Window("prospective", at_ms(date(2026, 12, 5)), at_ms(date(2027, 4, 5)))
HISTORICAL = tuple(Window(name, start, stop) for name, (start, stop) in SPLITS.items())


@dataclass(frozen=True, slots=True)
class Times:
    confirmed: int
    request: int
    next_second_target_open: int
    next_second_target_expiry: int
    proxy_open: int
    proxy_expiry: int
    proxy_known: int
    reference_expiry: int

    @classmethod
    def from_confirmation(cls, confirmed: int) -> Times:
        request = confirmed + PUBLICATION_LAG
        opening, expiry = targets(request, SPEC.horizon)
        proxy_open = (request // MINUTE + 1) * MINUTE
        proxy_expiry = proxy_open + SPEC.horizon * MINUTE
        return cls(
            confirmed,
            request,
            opening,
            expiry,
            proxy_open,
            proxy_expiry,
            proxy_expiry + MINUTE,
            confirmed + SPEC.reference_seconds * 1_000,
        )


@dataclass(frozen=True, slots=True)
class Record:
    identity: str
    episode_at: int
    split: str
    direction: Direction
    times: Times
    consecutive_closed_bars: int
    regime: Regime
    qualification: str
    label_status: str
    result: ResultRow | None
    td6_through_td9: tuple[Candle, ...]


def settlement(
    minute: dict[int, Candle], times: Times, window: Window, identity: str, side: Direction
) -> tuple[ResultRow | None, str]:
    if times.proxy_known >= window.end:
        return None, "window_end_censored"
    label = proxy_label(minute, times.request, SPEC.horizon, side)
    row = ResultRow(
        identity, times.request, times.reference_expiry, SYMBOL, SPEC.horizon, side, label
    )
    return row, "missing_target_minute" if label.result == "unverified" else label.result


def check_index(series: Series, expected_interval: str) -> None:
    if (
        series.symbol != SYMBOL
        or series.source != SOURCE
        or series.interval != expected_interval
        or any(row.volume is not None for row in series.candles)
    ):
        raise ValueError(f"Expected native {MARKET} {expected_interval} price-only series")


def run_candidates(trigger: Series, pricing: Series, windows: tuple[Window, ...]) -> list[Record]:
    check_index(trigger, "5m")
    check_index(pricing, "1m")
    # Frozen indicators' index mode takes its optional volume from a separate trade series.
    # The Core uses the price-only indicators, so the aligned volume input is empty.
    frames = indicators(trigger, Series(SYMBOL, "5m", "klines", (), ()))
    minute = {row.start: row for row in pricing.candles}
    consecutive: list[int] = []
    previous_end = None
    for candle in trigger.candles:
        consecutive.append(consecutive[-1] + 1 if candle.start == previous_end else 1)
        previous_end = candle.end

    records: list[Record] = []
    max_confirmation = max(window.end for window in windows) - PUBLICATION_LAG - 1
    for event in scan(trigger, "simple", max_confirmation):
        if event.status != "TD9_CONFIRMED":
            continue
        times = Times.from_confirmation(event.at)
        window = next((observed for observed in windows if observed.contains(times.request)), None)
        if window is None:
            continue
        side = direction(event)
        identity = opportunity_id(trigger, SPEC, event, "simple")
        count = consecutive[event.index]
        regime = market_regime(trigger.candles, frames, event.index)
        allowed = regime.allows(side)
        if count < WARMUP_BARS:
            qualification = "insufficient_contiguous_warmup"
        elif allowed is None:
            qualification = "regime_unknown"
        elif not allowed:
            qualification = "regime_rejected"
        elif max(times.request, times.proxy_open) >= times.reference_expiry:
            qualification = "reference_expired"
        else:
            qualification = "eligible"
        label, status = settlement(minute, times, window, identity, side)
        records.append(
            Record(
                identity,
                event.start_at,
                window.name,
                side,
                times,
                count,
                regime,
                qualification,
                status,
                label,
                event.evidence,
            )
        )
    return records


def metrics(records: list[Record]) -> dict[str, object]:
    qualified = [record for record in records if record.qualification == "eligible"]
    rows = [record.result for record in qualified if record.result is not None]
    counts = Counter(row.label.result for row in rows)
    overlap, _ = overlap_counts(rows)
    return {
        **summarize(rows, len(records)),
        "weekly_bootstrap": absolute_interval(rows),
        "qualified_before_labels": len(qualified),
        "effective_directional": counts["win"] + counts["loss"],
        "minimum_sample_met": counts["win"] + counts["loss"] >= MIN_SAMPLES,
        "overlapping_eligible": len(overlap),
        "raw_qualification": dict(Counter(record.qualification for record in records)),
        "raw_label_status": dict(Counter(record.label_status for record in records)),
        "eligible_label_status": dict(Counter(record.label_status for record in qualified)),
    }


def select_windows(start: date, end: date, historical: bool, now: int) -> tuple[Window, ...]:
    expected = HISTORICAL if historical else (REGISTERED,)
    if (at_ms(start), at_ms(end)) != (expected[0].start, expected[-1].end):
        raise ValueError("Window must match this version's registered dates")
    if not historical and now < expected[-1].end:
        raise ValueError("Registered validation is available after the observation window closes")
    return expected


def run(root: Path, output: Path, windows: tuple[Window, ...]) -> None:
    start, end = windows[0].start, windows[-1].end
    previous_month = (utc_day(start).replace(day=1) - timedelta(days=1)).replace(day=1)
    trigger = load_index(root, "5m", at_ms(previous_month), end)
    pricing = load_index(root, "1m", start, end)
    if not trigger.archives or not pricing.archives:
        raise ValueError("Both native index archive series are required")
    records = run_candidates(trigger.series, pricing.series, windows)
    output.mkdir(parents=True, exist_ok=False)
    with gzip_output(output / "opportunities.ndjson.gz") as stream:
        for row in records:
            dump(stream, asdict(row))
    months: list[date] = []
    month = utc_day(start).replace(day=1)
    while at_ms(month) < end:
        months.append(month)
        month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
    complete = not (trigger.missing or pricing.missing)
    summary = metrics(records)
    if windows == HISTORICAL:
        assessment = "historical_exploration"
    elif not complete:
        assessment = "incomplete_inputs"
    elif not summary["minimum_sample_met"]:
        assessment = "insufficient_samples"
    else:
        assessment = "reported_for_review"
    report = {
        "version": VERSION,
        "rules_commit": RULES_COMMIT,
        "price_fidelity": FIDELITY,
        "price_grade": "C",
        "windows": [asdict(window) for window in windows],
        "archive_market": MARKET,
        "warmup_start": previous_month.isoformat(),
        "complete_window_inputs": complete,
        "assessment": assessment,
        "inputs": {
            input_.series.interval: {
                "expected": input_.expected,
                "missing": input_.missing,
                "archives": [asdict(item) for item in input_.archives],
            }
            for input_ in (trigger, pricing)
        },
        "all": summary,
        "splits": {
            window.name: metrics([record for record in records if record.split == window.name])
            for window in windows
        },
        "months": {
            month.strftime("%Y-%m"): metrics(
                [
                    record
                    for record in records
                    if utc_day(record.times.request).replace(day=1) == month
                ]
            )
            for month in months
        },
    }
    (output / "report.json").write_text(json.dumps(report, default=str, indent=2) + "\n", "utf-8")
    outputs = ("opportunities.ndjson.gz", "report.json")
    (output / "SHA256SUMS").write_text(
        "".join(
            f"{hashlib.sha256((output / name).read_bytes()).hexdigest()}  {name}\n"
            for name in outputs
        ),
        "ascii",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Evaluate frozen Event Precision Core offline")
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--historical-audit", action="store_true")
    args = parser.parse_args()
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    try:
        windows = select_windows(args.start, args.end, args.historical_audit, now_ms)
        run(args.archive, args.output, windows)
    except (ValueError, OSError) as exc:
        parser.exit(2, f"{exc}\n")
