from __future__ import annotations

import argparse
import gzip
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
from itertools import product
from pathlib import Path
from statistics import median
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, TypeAdapter

from alpha_radar.event_precision.metrics import diagnostic
from alpha_radar.event_precision_v2.replay import gzip_output
from alpha_radar.event_precision_v3.analysis import week
from alpha_radar.event_simulator.schemas import SimulationSettings
from alpha_radar.event_trend.data import (
    SYMBOLS,
    Candle,
    Series,
    coverage,
    read_zip,
    verified_archive,
)
from alpha_radar.event_trend.pricing import Label, Result
from alpha_radar.event_trend.strategy import Direction

from .production import (
    Assessment,
    audit,
    load_production,
    ms,
    production_opportunities,
    signal_candidate,
)
from .replay import (
    MISSING_AFTER_MS,
    Candidate,
    Horizon,
    Opportunity,
    Recovery,
    Risk,
    calendar,
    common_label,
    day_name,
    describe,
    pool,
    replay,
    resolution_counts,
)
from .signals import generate

VERSION = "event-adaptive-v1.exploratory.1"
MONTHS = tuple(f"2026-{month:02d}" for month in range(7, 12))
COMBINATIONS = {
    "M0": {"signal"},
    "M1": {"signal"},
    "M2": {"signal", "pullback"},
    "M3": {"signal", "range"},
    "M4": {"signal", "core"},
    "M5": {"signal", "pullback", "range", "core"},
}
FILTERS = ("F0", "F1", "F2", "F3", "F4", "regular", "regular_structure")
RISKS: tuple[Risk, ...] = ("original", "one_direction", "cross_symbol", "direction_budget")
RECOVERIES: tuple[Recovery, ...] = ("fixed", "off", "shared", "independent")


def instant(text: str) -> int:
    return ms(datetime.fromisoformat(text))


START = instant("2026-08-01T00:00:00+00:00")
END = instant("2026-11-27T15:55:00+00:00")
SPLITS = (
    START,
    instant("2026-09-26T00:00:00+00:00"),
    instant("2026-10-24T00:00:00+00:00"),
    END,
)


class ArchiveAssessment(Assessment):
    as_of: str


class FrozenObservation(BaseModel):
    at: datetime
    expiry: datetime
    settled_price: Decimal | None
    reference_price: Decimal
    result: Literal["win", "loss", "missing"]
    assessment: ArchiveAssessment


class FrozenMarket(BaseModel):
    symbol: str
    horizon: Horizon
    observations: list[FrozenObservation]


class FrozenAudit(BaseModel):
    start: datetime
    end: datetime
    version: Literal["event-signal-v1"]
    settlement_version: Literal["event-shadow-v1"]
    reports: list[FrozenMarket]


class CoreTimes(BaseModel):
    confirmed: int
    request: int
    reference_expiry: int
    proxy_open: int
    proxy_expiry: int
    proxy_known: int


class CoreRecord(BaseModel):
    identity: str
    direction: Direction
    qualification: str
    times: CoreTimes


class IndexCandle(BaseModel):
    symbol: str
    open_time: datetime
    close_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


def load_production_prices(path: Path, cutoff: int) -> dict[str, dict[int, Candle]]:
    prices: dict[str, dict[int, Candle]] = defaultdict(dict)
    for row in TypeAdapter(list[IndexCandle]).validate_json(path.read_bytes()):
        start, end = ms(row.open_time), ms(row.close_time)
        if (
            row.symbol not in SYMBOLS
            or start % 60_000
            or end != start + 60_000
            or not (0 < row.low <= min(row.open, row.close) <= max(row.open, row.close) <= row.high)
            or start in prices[row.symbol]
        ):
            raise ValueError("Inconsistent production candle")
        if end <= cutoff:
            prices[row.symbol][start] = Candle(
                start, end, row.open, row.high, row.low, row.close, None
            )
    return prices


def diagnostic_groups(
    items: list[Opportunity], prices: dict[str, dict[int, Candle]]
) -> tuple[dict[str, object], list[dict[str, object]]]:
    measures: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    rows: list[dict[str, object]] = []
    for item in items:
        c = item.candidate
        if item.label.result not in ("win", "loss") or c.symbol not in prices:
            continue
        details = diagnostic(item.row(), prices[c.symbol], c.confirmed)
        groups = (
            f"{c.strategy}/{item.label.result}",
            f"{c.strategy}/{c.horizon}m/{item.label.result}",
        )
        for group in groups:
            for name, value in details.items():
                if value is not None:
                    measures[group][name].append(value)
        rows.append({"identity": c.identity, "group": groups[0], "path_bps": details})
    return {
        group: {
            name: {"count": len(values), "median_bps": median(values)}
            for name, values in columns.items()
        }
        for group, columns in measures.items()
    }, rows


def load_archives(
    root: Path,
) -> dict[tuple[str, str, str], Series]:
    series: dict[tuple[str, str, str], Series] = {}
    for symbol in SYMBOLS:
        for source, interval in (
            ("klines", "1m"),
            ("klines", "5m"),
            ("klines", "15m"),
            ("indexPriceKlines", "1m"),
        ):
            bars: list[Candle] = []
            hashes: list[str] = []
            for month in MONTHS:
                path, checksum = verified_archive(root, source, symbol, interval, month)
                bars.extend(read_zip(path.read_bytes(), interval, volume=source == "klines"))
                hashes.append(f"{month}:{checksum}")
            series[symbol, source, interval] = Series(
                symbol, interval, source, tuple(bars), tuple(hashes)
            )
    return series


def old_signals(audit_file: FrozenAudit) -> list[Opportunity]:
    items: list[Opportunity] = []
    for report in audit_file.reports:
        for row in report.observations:
            confirmed = ms(row.at)
            c = signal_candidate(
                str(
                    uuid5(NAMESPACE_URL, f"{report.symbol}:{report.horizon}:{row.assessment.as_of}")
                ),
                report.symbol,
                report.horizon,
                row.assessment,
                confirmed,
                confirmed,
                "archived_bybit",
            )
            outcome: Result = "unverified" if row.result == "missing" else row.result
            label = Label(
                confirmed,
                ms(row.expiry),
                ms(row.expiry),
                row.reference_price,
                row.settled_price,
                outcome,
            )
            items.append(
                Opportunity(
                    c,
                    label,
                    missing_at=label.expires + MISSING_AFTER_MS
                    if row.result == "missing"
                    else None,
                )
            )
    return items


def core_rows(path: Path, pricing: dict[int, Candle], start: int) -> list[Opportunity]:
    rows: list[Opportunity] = []
    with gzip.open(path, "rt") as stream:
        for raw in stream:
            row = CoreRecord.model_validate_json(raw)
            t = row.times
            if row.qualification == "eligible" and start <= t.request < END:
                c = Candidate(
                    row.identity,
                    "core",
                    "BTCUSDT",
                    30,
                    row.direction,
                    t.confirmed,
                    t.request,
                    t.reference_expiry,
                    "binance_usdm_index",
                )
                item = common_label(c, pricing, END)
                if (item.label.opened, item.label.expires, item.label.known) != (
                    t.proxy_open,
                    t.proxy_expiry,
                    t.proxy_known,
                ):
                    raise ValueError("Frozen Core timestamp mismatch")
                rows.append(item)
    return rows


def compare_filters(
    items: list[Opportunity],
    start: int,
    end: int,
    settings: SimulationSettings,
    *,
    prod: bool = False,
) -> tuple[dict[str, object], dict[str, object]]:
    result: dict[str, object] = {}
    decisions: dict[str, object] = {}
    originals, _ = pool(items, dedup=False)
    for name in FILTERS:
        chosen, reasons = pool(items, name, dedup=False)
        chosen_ids = {item.candidate.identity for item in chosen}
        rejected = Counter(
            item.label.result for item in originals if item.candidate.identity not in chosen_ids
        )
        money, path = replay(
            chosen,
            start,
            end,
            settings,
            "one_direction" if name == "F4" else "original",
            production_clock=prod,
        )
        result[name] = {
            "prediction": describe(chosen, start, end),
            "rejected_baseline": dict(rejected),
            "funds": money,
        }
        decisions[name] = {"eligibility": reasons, "funds": path}
    return result, decisions


def risk_trials(
    items: list[Opportunity],
    start: int,
    end: int,
    settings: SimulationSettings,
    *,
    prod: bool = False,
    legacy_order: bool = False,
) -> tuple[dict[str, object], dict[str, object]]:
    results: dict[str, object] = {}
    paths: dict[str, object] = {}
    for mode, risk in product(RECOVERIES[:3], RISKS):
        name = f"{mode}/{risk}"
        result, path = replay(
            items,
            start,
            end,
            settings,
            risk,
            mode,
            production_clock=prod,
            legacy_order=legacy_order,
        )
        results[name], paths[name] = result, path
    return results, paths


def strata(items: list[Opportunity]) -> dict[str, dict[str, dict[str, int]]]:
    counts: dict[str, dict[str, Counter[str]]] = defaultdict(lambda: defaultdict(Counter))
    for item in items:
        c = item.candidate
        groups = {
            "regime": str(c.regime),
            "score": str((c.score or 0) // 5 * 5),
            "market": f"{c.symbol}/{c.horizon}/{c.side}",
            **{
                name: str(c.evidence.get(name))
                for name in (
                    "acceleration",
                    "momentum_deceleration",
                    "volume_exhaustion",
                    "failed_breakout",
                    "near_structure",
                    "wick_rejection",
                    "band_reentry",
                    "trend_conflict",
                )
            },
        }
        for group, key in groups.items():
            counts[group][key][item.label.result] += 1
    return {group: {key: dict(row) for key, row in data.items()} for group, data in counts.items()}


def model_tests(groups: dict[str, list[Opportunity]]) -> dict[str, dict[str, object]]:
    tests: list[tuple[str, float]] = []
    measured: dict[str, dict[str, object]] = {}
    for name, items in groups.items():
        blocks: Counter[int] = Counter()
        for item in items:
            if item.label.result in ("win", "loss"):
                blocks[week(item.candidate.request)] += 1 if item.label.result == "win" else -1
        values = tuple(blocks.values())
        if len(values) < 4:
            measured[name] = {"week_blocks": len(values), "p": None, "p_holm": None}
            continue
        score = sum(values)
        signs = product((-1, 1), repeat=len(values))
        extreme = sum(
            sum(x * sign for x, sign in zip(values, variant, strict=True)) >= score
            for variant in signs
        )
        tests.append((name, extreme / (2 ** len(values))))
        measured[name] = {"week_blocks": len(values)}
    adjusted = 0.0
    for rank, (name, p) in enumerate(sorted(tests, key=lambda test: test[1])):
        adjusted = max(adjusted, min(1.0, (len(groups) - rank) * p))
        measured[name].update(p=p, p_holm=adjusted, block_sign_test="one_sided_against_50pct")
    return measured


def sha(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def execute(
    production: Path,
    baseline: Path,
    archive: Path,
    core: Path,
    output: Path,
    production_index: Path,
) -> None:
    snapshot = load_production(production)
    ledger, production_path = audit(snapshot)
    (session,) = [session for session in snapshot.sessions if session.status != "archived"]
    settings = session.settings_snapshot
    prod_start, prod_end = ms(session.started_at), ms(snapshot.as_of)
    actual = production_opportunities(snapshot, session)
    production_prices = load_production_prices(production_index, prod_end)
    production_diagnostics, private_diagnostics = diagnostic_groups(actual, production_prices)
    prod_filters, prod_decisions = compare_filters(
        actual, prod_start, prod_end, settings, prod=True
    )
    prod_chosen, _ = pool(actual, dedup=False)
    prod_risks, prod_risk_decisions = risk_trials(
        prod_chosen, prod_start, prod_end, settings, prod=True
    )
    frozen = FrozenAudit.model_validate_json(baseline.read_bytes())
    old = old_signals(frozen)
    old_start, old_end = ms(frozen.start), ms(frozen.end) + 1
    old_chosen, _ = pool(old, dedup=False)
    old_filters, old_decisions = compare_filters(old, old_start, old_end, settings)
    old_risks, old_risk_decisions = risk_trials(
        old_chosen, old_start, old_end, settings, legacy_order=True
    )

    archives = load_archives(archive)
    prices = {
        symbol: {b.start: b for b in archives[symbol, "indexPriceKlines", "1m"].candles}
        for symbol in SYMBOLS
    }
    for (_, source, _), rows in archives.items():
        if coverage(rows)["internal_missing"]:
            raise ValueError(f"Gap in {rows.symbol} {source} {rows.interval} archives")
    simple: list[Opportunity] = []
    checked: dict[str, dict[str, int]] = {}
    td9: set[str] = set()
    for symbol in SYMBOLS:
        pricing = archives[symbol, "indexPriceKlines", "1m"]
        for horizon, trigger, context in ((10, "1m", "5m"), (30, "5m", "15m")):
            h: Horizon = 10 if horizon == 10 else 30
            items, subset, counts = generate(
                archives[symbol, "klines", trigger],
                archives[symbol, "klines", context],
                pricing,
                h,
                START,
                END,
            )
            simple.extend(items)
            td9.update(subset)
            checked[f"{symbol}/{horizon}"] = counts
    entries = [common_label(item.candidate, prices[item.candidate.symbol], END) for item in old]
    entries.extend(simple)
    entries.extend(core_rows(core, prices["BTCUSDT"], START))
    start = max(START, old_start)
    common = [item for item in entries if start <= item.candidate.request < END]
    common_original = [item for item in common if item.candidate.strategy in ("signal", "core")]
    common_filters, common_filter_decisions = compare_filters(
        [item for item in common_original if item.candidate.strategy == "signal"],
        start,
        END,
        settings,
    )
    groups: dict[str, list[Opportunity]] = {
        "F0": pool([o for o in common if o.candidate.strategy == "signal"], dedup=False)[0],
    }
    for name in ("F1", "F2", "F3", "regular", "regular_structure"):
        groups[name] = pool(
            [o for o in common if o.candidate.strategy == "signal"], name, dedup=False
        )[0]
    groups.update(
        {
            name: [o for o in entries if o.candidate.strategy == name]
            for name in ("pullback", "range", "core")
        }
    )
    groups["range_td9"] = [o for o in entries if o.candidate.identity in td9]
    models = {
        name: describe(
            group, start if name.startswith("F") or name.startswith("regular") else START, END
        )
        for name, group in groups.items()
    }

    combos: dict[str, object] = {}
    combos_paths: dict[str, object] = {}
    for route in (False, True):
        prefix = "B" if route else "A"
        anchor_dates: set[str] = set()
        for name, members in COMBINATIONS.items():
            key = f"{prefix}/{name}"
            raw = [item for item in common if item.candidate.strategy in members]
            chosen, reasons = pool(raw, route=route and name != "M0", dedup=name != "M0")
            if name == "M1":
                anchor_dates = {day_name(item.candidate.request) for item in chosen}
            additions = [item for item in chosen if item.candidate.strategy != "signal"]
            outcomes: dict[str, object] = {}
            paths: dict[str, object] = {}
            for mode in RECOVERIES:
                outcomes[mode], paths[mode] = replay(
                    chosen,
                    start,
                    END,
                    settings,
                    "original" if name == "M0" else "one_direction",
                    mode,
                )
            combos[key] = {
                "raw_days": calendar(start, END, [o.candidate.request for o in raw]),
                "prediction": describe(chosen, start, END),
                "reasons": dict(Counter(reasons.values())),
                "additions": describe(additions, start, END),
                "funds": outcomes,
                "added_only_dates": sorted(
                    {day_name(o.candidate.request) for o in additions} - anchor_dates
                ),
            }
            combos_paths[key] = {"eligibility": reasons, "funds": paths}
    segments: dict[str, dict[str, object]] = {}
    for left, right in zip(SPLITS, SPLITS[1:], strict=False):
        segments[str(left)] = {}
        for name, group in groups.items():
            segment = [o for o in group if left <= o.candidate.request < right]
            segments[str(left)][name] = describe(segment, left, right)

    report = {
        "version": VERSION,
        "as_of": snapshot.as_of,
        "combined_start": start,
        "combined_end": END,
        "sha256": {
            "production": sha(production),
            "production_index": sha(production_index),
            "frozen_bybit": sha(baseline),
            "core": sha(core),
        },
        "archive_coverage": [coverage(rows) for rows in archives.values()],
        "settlement_labels": {
            "confirmed_platform_refunds": 0,
            "platform_order_records": 0,
            "production": resolution_counts(actual, prod_end),
            "legacy_90_days": resolution_counts(old, old_end),
            "common_overlap": resolution_counts(common, END),
            "common_all": resolution_counts(entries, END),
        },
        "production": {
            "ledger": ledger,
            "raw_signals": len(snapshot.signals),
            "raw_decisions": len(snapshot.decisions),
            "decision_reasons": dict(Counter(row.reason for row in snapshot.decisions)),
            "index_path_rows": {symbol: len(rows) for symbol, rows in production_prices.items()},
            "index_posthoc_diagnostics": production_diagnostics,
            "filters": prod_filters,
            "risk": prod_risks,
            "strata": strata(actual),
        },
        "legacy_90_days": {"filters": old_filters, "risk": old_risks, "strata": strata(old)},
        "common_proxy_filters": common_filters,
        "models": models,
        "combinations": combos,
        "model_tests": model_tests(groups),
        "sequential_segments": segments,
        "market_shapes": checked,
    }
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    (output / "report.json").write_text(json.dumps(report, default=str, indent=2) + "\n", "utf-8")
    with gzip_output(output / "opportunities.ndjson.gz") as stream:
        for dataset, rows, cutoff in (
            ("archived_proxy", old, old_end),
            ("common_proxy", entries, END),
        ):
            for row in rows:
                visible = row.observed_by(cutoff)
                details = (
                    diagnostic(row.row(), prices[row.candidate.symbol], row.candidate.confirmed)
                    if dataset == "common_proxy" and visible.label.result != "unverified"
                    else None
                )
                stream.write(
                    json.dumps(
                        {
                            "dataset": dataset,
                            **asdict(visible),
                            "resolution": row.resolution(cutoff),
                            "diagnostics": details,
                        },
                        default=str,
                    )
                    + "\n"
                )
    with gzip_output(output / "decisions.json.gz") as stream:
        stream.write(
            json.dumps(
                {
                    "legacy_filters": old_decisions,
                    "legacy_risks": old_risk_decisions,
                    "common_filters": common_filter_decisions,
                    "portfolios": combos_paths,
                },
                default=str,
            )
            + "\n"
        )
    (output / "production-private.json").write_text(
        json.dumps(
            {
                "ledger": production_path,
                "signals": [{**asdict(o), "resolution": o.resolution(prod_end)} for o in actual],
                "posthoc_index_paths": private_diagnostics,
                "filters": prod_decisions,
                "risk": prod_risk_decisions,
            },
            default=str,
        )
        + "\n",
        "utf-8",
    )
    names = ("report.json", "opportunities.ndjson.gz", "decisions.json.gz")
    (output / "SHA256SUMS").write_text(
        "".join(f"{sha(output / name)}  {name}\n" for name in names), "ascii"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay frozen Event Adaptive research inputs")
    for argument in ("production", "baseline", "archive", "core", "output", "production-index"):
        parser.add_argument(f"--{argument}", type=Path, required=True)
    args = parser.parse_args()
    execute(
        args.production, args.baseline, args.archive, args.core, args.output, args.production_index
    )


if __name__ == "__main__":
    main()
