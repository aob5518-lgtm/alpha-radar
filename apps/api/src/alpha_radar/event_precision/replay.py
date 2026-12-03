from __future__ import annotations

import argparse
import gzip
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import TextIO

from alpha_radar.event_precision.config import (
    ABLATORS,
    DAY,
    ENTRY_DELAYS_MINUTES,
    MINUTE,
    PUBLICATION_LAG,
    SPECS,
    SPLITS,
    VERSION,
    SetupSpec,
)
from alpha_radar.event_precision.data import load_all
from alpha_radar.event_precision.metrics import ResultRow, diagnostic, summarize
from alpha_radar.event_precision.study import Study, direction, opportunity_id, rejected
from alpha_radar.event_precision.td9 import ALGORITHMS, Algorithm, Event, scan
from alpha_radar.event_trend.data import MINUTES, SYMBOLS, Candle, Series, coverage
from alpha_radar.event_trend.pricing import FIDELITY, proxy_label, targets
from alpha_radar.event_trend.replay import Opportunity, simulate
from alpha_radar.event_trend.strategy import Candidate, Direction

BASE = Decimal("1.80")
START = next(iter(SPLITS.values()))[0]
END = SPLITS["holdout"][1]


def dump(stream: TextIO, row: object) -> None:
    stream.write(json.dumps(row, default=str, separators=(",", ":")) + "\n")


def split_at(at: int) -> tuple[str, int] | None:
    for name, (start, stop) in SPLITS.items():
        if start <= at < stop:
            return name, stop
    return None


def settle(
    identity: str,
    confirmed: int,
    spec: SetupSpec,
    symbol: str,
    side: Direction,
    minute: dict[int, Candle],
    cutoff: int,
    delay: int = 0,
    reference_at: int | None = None,
) -> tuple[ResultRow | None, str | None]:
    request = confirmed + PUBLICATION_LAG + delay * MINUTE
    if request >= cutoff:
        return None, "request_at_or_after_cutoff"
    label = proxy_label(minute, request, spec.horizon, side)
    if label.known >= cutoff:
        return None, "result_censored"
    row = ResultRow(
        identity,
        request,
        (confirmed if reference_at is None else reference_at) + spec.reference_seconds * 1_000,
        symbol,
        spec.horizon,
        side,
        label,
    )
    return row, "missing_target_minute" if label.result == "unverified" else None


def overlap_counts(rows: list[ResultRow]) -> tuple[set[str], set[str]]:
    active: list[ResultRow] = []
    same, cross = set[str](), set[str]()
    for row in sorted(rows, key=lambda item: (item.label.opened, item.identity)):
        active = [other for other in active if other.label.expires > row.label.opened]
        for other in active:
            group = same if other.symbol == row.symbol else cross
            group.update((other.identity, row.identity))
        active.append(row)
    return same, cross


def as_opportunities(rows: list[ResultRow]) -> list[Opportunity]:
    # Adapter for the already-audited research bankroll engine. No production simulator writes.
    return [
        Opportunity(
            Candidate(
                row.symbol,
                row.horizon,
                "higher" if row.side == "higher" else "lower",
                "pullback",
                "TD9",
                0,
                (0, 0, 0, 0, 0, 0),
                row.request,
                row.request,
                row.reference_expires,
                sequence,
                0.0,
                (),
            ),
            row.label,
        )
        for sequence, row in enumerate(sorted(rows, key=lambda item: (item.request, item.identity)))
    ]


class Replay:
    def __init__(self) -> None:
        self.cohorts: dict[tuple[str, ...], list[ResultRow]] = defaultdict(list)
        self.counts: Counter[tuple[str, ...]] = Counter()
        self.failures: Counter[tuple[str, ...]] = Counter()
        self.funnel: dict[tuple[str, ...], Counter[str]] = defaultdict(Counter)
        self.loss_reasons: dict[tuple[str, ...], Counter[str]] = defaultdict(Counter)
        self.delay_pairs: dict[tuple[str, ...], Counter[str]] = defaultdict(Counter)
        self.matches: dict[tuple[str, ...], set[tuple[int, int]]] = defaultdict(set)
        self.overlap_candidates: dict[tuple[str, str, str], list[ResultRow]] = defaultdict(list)
        self.td8: dict[tuple[str, ...], Counter[str]] = defaultdict(Counter)

    def record(
        self,
        group: tuple[str, ...],
        name: str,
        row: ResultRow | None,
        reason: str | None = None,
        *,
        filtered: bool = False,
    ) -> None:
        for key in (group + (name,), group[:3] + ("all", name)):
            self.counts[key] += 1
            stage = self.funnel[key]
            if filtered:
                stage["filtered"] += 1
            else:
                stage["qualified"] += 1
            if reason in ("request_at_or_after_cutoff", "result_censored", "confirmation_censored"):
                stage["censored"] += 1
            if row is not None or reason == "result_censored":
                stage["requested"] += 1
            if row is not None:
                self.cohorts[key].append(row)
            if reason:
                self.failures[key + (reason,)] += 1

    def counts_for(self, key: tuple[str, ...]) -> dict[str, int]:
        return {reason[-1]: count for reason, count in self.failures.items() if reason[:-1] == key}

    def evaluate(
        self,
        study: Study,
        minute: dict[int, Candle],
        spec: SetupSpec,
        algorithm: Algorithm,
        events: list[Event],
        out: TextIO,
    ) -> None:
        series = study.prices[spec.trigger]
        market = f"{series.symbol}:{spec.horizon}:{spec.trigger}"
        complete = {row.start_at: row for row in events if row.status == "TD9_CONFIRMED"}
        later = {row.start_at: row.at for row in events if row.status == "PERFECTED_LATER"}
        td9_times = {row.at for row in complete.values()}
        candles_by_end = {row.end: index for index, row in enumerate(series.candles)}
        used: set[int] = set()
        for event in events:
            scope = split_at(event.at + PUBLICATION_LAG)
            if not scope:
                continue
            split, cutoff = scope
            group = (split, series.source, algorithm, market)
            identity = opportunity_id(series, spec, event, algorithm)
            if event.status != "TD9_CONFIRMED":
                if event.status == "TD8":
                    self.td8[group]["warnings"] += 1
                    future = complete.get(event.start_at)
                    if future and future.at + PUBLICATION_LAG < cutoff:
                        self.td8[group]["confirmed"] += 1
                        self.td8[group]["lead_ms_total"] += future.at - event.at
                    elif event.at + MINUTES[spec.trigger] * MINUTE + PUBLICATION_LAG >= cutoff:
                        self.td8[group]["censored"] += 1
                    else:
                        self.td8[group]["not_confirmed"] += 1
                dump(
                    out,
                    {
                        "kind": event.status,
                        "id": identity,
                        "at": event.at,
                        "start_at": event.start_at,
                        "count": event.count,
                        "side": event.side,
                        "available_at": event.at + PUBLICATION_LAG,
                    },
                )
                continue
            frame = study.frames[spec.trigger][event.index]
            features = study.features(spec, event)
            rejections = rejected(features, frame, event.perfected)
            side = direction(event)
            base, base_issue = settle(identity, event.at, spec, series.symbol, side, minute, cutoff)
            if not features.data_issues:
                self.matches[group].add((event.at, event.side))
            for name, reasons in rejections.items():
                self.record(
                    group,
                    name,
                    base if not reasons else None,
                    "|".join(reasons) if reasons else base_issue,
                    filtered=bool(reasons),
                )
            if base is not None and not rejections["V0"]:
                self.overlap_candidates[group[:3]].append(base)
            for regime in (
                f"side:{side}",
                f"trend:{frame.trend}",
                f"month:{datetime.fromtimestamp(event.at / 1000, UTC):%Y-%m}",
                "perfection:at_9"
                if event.perfected
                else "perfection:later"
                if later.get(event.start_at, cutoff) < cutoff
                else "perfection:not_observed",
            ):
                self.record(
                    group,
                    regime,
                    base if not rejections["V0"] else None,
                    base_issue if not rejections["V0"] else None,
                    filtered=bool(rejections["V0"]),
                )
            for minutes in ENTRY_DELAYS_MINUTES[1:]:
                result, reason = settle(
                    identity, event.at, spec, series.symbol, side, minute, cutoff, minutes
                )
                self.record(
                    group,
                    f"DELAY_{minutes}M",
                    result if not rejections["V0"] else None,
                    reason if not rejections["V0"] else None,
                    filtered=bool(rejections["V0"]),
                )
                if (
                    not rejections["V0"]
                    and base
                    and result
                    and all(row.label.result != "unverified" for row in (base, result))
                ):
                    for key in (group, group[:3] + ("all",)):
                        self.delay_pairs[key + (str(minutes),)][
                            f"{base.label.result}_to_{result.label.result}"
                        ] += 1
                dump(
                    out,
                    {
                        "kind": "proxy_delay",
                        "id": identity,
                        "delay_minutes": minutes,
                        "result": result,
                        "reason": reason,
                    }
                    if result is None
                    else {
                        "kind": "proxy_delay",
                        "id": identity,
                        "delay_minutes": minutes,
                        "result": asdict(result),
                        "reason": reason,
                    },
                )
            next_at, next_issue = study.delayed(spec, event, cutoff)
            follow, follow_issue = (
                settle(
                    identity,
                    next_at,
                    spec,
                    series.symbol,
                    side,
                    minute,
                    cutoff,
                    reference_at=event.at,
                )
                if next_at is not None
                else (None, next_issue)
            )
            self.record(
                group,
                "AFTER_TD9",
                follow if not rejections["V0"] else None,
                follow_issue if not rejections["V0"] else None,
                filtered=bool(rejections["V0"]) or follow_issue == "confirmation_expired",
            )
            if base and not rejections["V0"]:
                for variant, selected in (
                    ("PERFECT_AT_9_PAIRED", base if event.perfected else None),
                    ("AFTER_TD9_PAIRED", follow),
                ):
                    if selected and all(
                        row.label.result != "unverified" for row in (base, selected)
                    ):
                        self.record(group, f"{variant}_IMMEDIATE", base)
                        self.record(group, variant, selected)
            if not rejections["V3"]:
                self.match_control(
                    study,
                    minute,
                    spec,
                    event,
                    side,
                    group,
                    cutoff,
                    candles_by_end,
                    td9_times,
                    used,
                    out,
                    base,
                )
            path = (
                diagnostic(base, minute, event.at)
                if base is not None and base.label.result == "loss"
                else None
            )
            if path is not None and not rejections["V0"]:
                excursion = path["confirmation_to_proxy_bps"]
                favorable = path["max_favorable_bps"]
                facts = {
                    "against_ma_slope": frame.slope_atr is not None
                    and frame.slope_atr * event.side > 0,
                    "dc_central_third": features.dc_position is not None
                    and 1 / 3 <= features.dc_position <= 2 / 3,
                    "expanding_breakout": features.expanding_breakout,
                    "context_conflict": features.context_conflict,
                    "volatility_shock": features.volatility_shock,
                    "volume_expansion": frame.relative_volume is not None
                    and frame.relative_volume >= 1.5,
                    "proxy_drift_ge_10bps": excursion is not None and abs(excursion) >= 10,
                    "proxy_at_or_after_reference_expiry": base is not None
                    and base.label.opened >= base.reference_expires,
                    "no_favorable_movement": favorable is not None and favorable <= 0,
                }
                for key in (group, group[:3] + ("all",)):
                    self.loss_reasons[key]["losses"] += 1
                    self.loss_reasons[key].update(name for name, found in facts.items() if found)
            dump(
                out,
                {
                    "kind": event.status,
                    "id": identity,
                    "market": market,
                    "split": split,
                    "source": series.source,
                    "algorithm": algorithm,
                    "side": side,
                    "confirmed_at": event.at,
                    "published_at": event.at + PUBLICATION_LAG,
                    "next_second_targets": targets(event.at + PUBLICATION_LAG, spec.horizon),
                    "episode_at": event.start_at,
                    "perfected_at_td9": event.perfected,
                    "perfected_at_later": later[event.start_at]
                    if later.get(event.start_at, cutoff) + PUBLICATION_LAG < cutoff
                    else None,
                    "evidence": [asdict(row) for row in event.evidence],
                    "features": asdict(features),
                    "indicators": asdict(frame),
                    "rejected": rejections,
                    "base": asdict(base) if base else None,
                    "base_issue": base_issue,
                    "after_td9": asdict(follow) if follow else None,
                    "after_td9_issue": follow_issue,
                    "failure_path": path,
                },
            )

        self.trend_control(study, minute, spec, series, algorithm, market, td9_times, out)

    def trend_control(
        self,
        study: Study,
        minute: dict[int, Candle],
        spec: SetupSpec,
        series: Series,
        algorithm: Algorithm,
        market: str,
        td9_times: set[int],
        out: TextIO,
    ) -> None:
        for index, candle in enumerate(series.candles):
            if candle.end % (60 * MINUTE) or candle.end in td9_times:
                continue
            scope = split_at(candle.end + PUBLICATION_LAG)
            trend = study.frames[spec.trigger][index].trend
            if scope is None or trend not in ("up", "down"):
                continue
            split, cutoff = scope
            group = (split, series.source, algorithm, market)
            side: Direction = "higher" if trend == "up" else "lower"
            identity = f"{':'.join(group)}:MA_ONLY:{candle.end}"
            row, issue = settle(identity, candle.end, spec, series.symbol, side, minute, cutoff)
            self.record(group, "MA_ONLY", row, issue)
            dump(
                out,
                {
                    "kind": "MA_ONLY",
                    "id": identity,
                    "result": asdict(row) if row else None,
                    "reason": issue,
                },
            )

    def match_control(
        self,
        study: Study,
        minute: dict[int, Candle],
        spec: SetupSpec,
        event: Event,
        side: Direction,
        group: tuple[str, ...],
        cutoff: int,
        candles_by_end: dict[int, int],
        td9_times: set[int],
        used: set[int],
        out: TextIO,
        candidate: ResultRow | None,
    ) -> None:
        series = study.prices[spec.trigger]
        specified = study.features(spec, event)
        start = SPLITS[group[0]][0]
        for days in range(1, 8):
            matched_at = event.at - days * DAY
            index = candles_by_end.get(matched_at)
            if matched_at < start or index is None or matched_at in used or matched_at in td9_times:
                continue
            possible = study.features(
                spec, Event("IDLE", index, matched_at, matched_at, event.side, 0)
            )
            if (
                possible.data_issues
                or not possible.ma_slope_aligned
                or not possible.ma_location_aligned
                or possible.context_conflict != specified.context_conflict
                or possible.context_support != specified.context_support
            ):
                continue
            identity = f"{':'.join(group)}:MA_MATCH:{event.at}:{matched_at}"
            row, issue = settle(identity, matched_at, spec, series.symbol, side, minute, cutoff)
            self.record(group, "MA_MATCH", row, issue)
            if (
                row
                and candidate
                and all(item.label.result != "unverified" for item in (row, candidate))
            ):
                self.record(group, "MA_MATCH_PAIRED", row)
                self.record(group, "V3_MATCHED", candidate)
            used.add(matched_at)
            dump(
                out,
                {
                    "kind": "MA_MATCH",
                    "id": identity,
                    "matched_at": matched_at,
                    "candidate_at": event.at,
                    "result": asdict(row) if row else None,
                    "reason": issue,
                    "candidate_id": candidate.identity if candidate else None,
                },
            )
            return
        self.record(group, "MA_MATCH", None, "no_matching_control")

    def report(self) -> dict[str, object]:
        source_agreement = {}
        for group, trades in sorted(self.matches.items()):
            if group[1] != "klines":
                continue
            index = self.matches.get((group[0], "indexPriceKlines", *group[2:]), set())
            source_agreement[":".join(group)] = {
                "trade": len(trades),
                "index": len(index),
                "same_time_direction": len(trades & index),
                "jaccard": len(trades & index) / len(trades | index) if trades or index else None,
                "trade_only": len(trades - index),
                "index_only": len(index - trades),
            }
        return {
            "cohorts": {
                ":".join(key): {
                    **summarize(
                        self.cohorts[key], count, bootstrap=key[3] == "all" and key[4] in ABLATORS
                    ),
                    "reasons": self.counts_for(key),
                    "funnel": dict(self.funnel[key]),
                }
                for key, count in sorted(self.counts.items())
            },
            "source_agreement": source_agreement,
            "td8": {":".join(key): dict(value) for key, value in sorted(self.td8.items())},
            "loss_diagnostics": {
                ":".join(key): dict(value) for key, value in sorted(self.loss_reasons.items())
            },
            "paired_delay_results": {
                ":".join(key): dict(value) for key, value in sorted(self.delay_pairs.items())
            },
        }


def run(archive: Path, output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    data = load_all(archive)
    manifest = [coverage(value) for _, value in sorted(data.items())]
    manifest_json = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
    (output / "inputs.json").write_text(manifest_json, encoding="utf-8")
    replay = Replay()
    with gzip.open(output / "decisions.ndjson.gz", "wt", encoding="utf-8") as out:
        for symbol in SYMBOLS:
            minute = {row.start: row for row in data["indexPriceKlines", symbol, "1m"].candles}
            trades = {tf: data["klines", symbol, tf] for tf in MINUTES}
            for source in ("klines", "indexPriceKlines"):
                prices = {tf: data[source, symbol, tf] for tf in MINUTES}
                study = Study(prices, trades)
                for algorithm in ALGORITHMS:
                    events = {
                        spec.trigger: scan(prices[spec.trigger], algorithm, END) for spec in SPECS
                    }
                    for spec in SPECS:
                        replay.evaluate(study, minute, spec, algorithm, events[spec.trigger], out)
                del study

    bankroll = {}
    with gzip.open(output / "bankroll.ndjson.gz", "wt", encoding="utf-8") as out:
        for split, (_, cutoff) in SPLITS.items():
            rows = replay.cohorts[split, "klines", "simple", "all", "V3"]
            # Merge simultaneous 1m/5m (or 5m/15m) proposals for the same symbol and term.
            unique = {
                (row.symbol, row.horizon, row.request): row
                for row in sorted(rows, key=lambda row: row.identity, reverse=True)
            }
            opportunities = as_opportunities(list(unique.values()))
            for mode in ("bankroll", "shadow"):
                key = f"{split}:{mode}"
                bankroll[key] = simulate(
                    opportunities, mode, BASE, out, scenario=key, observe_until=cutoff - 1
                )
    overlaps = {}
    with gzip.open(output / "overlaps.ndjson.gz", "wt", encoding="utf-8") as out:
        for key, rows in sorted(replay.overlap_candidates.items()):
            same, cross = overlap_counts(rows)
            overlaps[":".join(key)] = {"same_symbol": len(same), "cross_symbol": len(cross)}
            for row in sorted(rows, key=lambda row: row.identity):
                dump(
                    out,
                    {
                        "id": row.identity,
                        "overlap_same": row.identity in same,
                        "overlap_cross": row.identity in cross,
                    },
                )
    report = {
        "version": VERSION,
        "precision_grade": "C",
        "price_source": FIDELITY,
        "split_boundaries_ms": SPLITS,
        "input_sha256": hashlib.sha256(manifest_json.encode()).hexdigest(),
        **replay.report(),
        "bankroll": bankroll,
        "overlaps": overlaps,
    }
    (output / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the frozen offline Event Precision V1 replay")
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    run(args.archive, args.output)
