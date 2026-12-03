from __future__ import annotations

import argparse
import gzip
import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from io import TextIOWrapper
from pathlib import Path
from random import Random
from statistics import median
from typing import TextIO

from alpha_radar.event_precision.config import DAY, PUBLICATION_LAG, SPECS, SPLITS
from alpha_radar.event_precision.data import load_all
from alpha_radar.event_precision.metrics import ResultRow, summarize
from alpha_radar.event_precision.replay import END, dump, overlap_counts, settle, split_at
from alpha_radar.event_precision.study import Features, Study, direction, opportunity_id, rejected
from alpha_radar.event_precision.td9 import scan
from alpha_radar.event_precision_v2.risk import MODES, Environment, random_controls, simulate
from alpha_radar.event_trend.data import Candle, coverage
from alpha_radar.event_trend.pricing import FIDELITY, targets

VERSION = "event-precision-v2.predeclared.1"
SOURCE_MODEL = {"candidate_A": ("klines", "V3"), "candidate_B": ("indexPriceKlines", "V3_CONTEXT")}
SOURCES = ("klines", "indexPriceKlines")
MODELS = ("V3", "V3_CONTEXT", "R1", "R2", "R3")
BOUNDARIES = ("near", "touch", "break_and_reject", "close_outside", "expanding_breakout")
SYMBOL = "BTCUSDT"
SPEC = next(spec for spec in SPECS if spec.horizon == 30 and spec.trigger == "5m")
MARKET = f"{SYMBOL}:{SPEC.horizon}:{SPEC.trigger}"


@dataclass(frozen=True, slots=True)
class Cue:
    source: str
    confirmed_at: int
    features: Features
    model: tuple[str, ...]
    row: ResultRow
    wait: ResultRow | None
    wait_reason: str | None

    @property
    def key(self) -> tuple[int, str]:
        return self.confirmed_at, self.row.side


def rejection_pattern(candle: Candle, prior: tuple[Candle, ...], side: int) -> tuple[bool, bool]:
    if (
        len(prior) != 20
        or prior[-1].end != candle.start
        or any(a.end != b.start for a, b in zip(prior, prior[1:], strict=False))
    ):
        return False, False
    lower, upper = min(bar.low for bar in prior), max(bar.high for bar in prior)
    within = lower < candle.close < upper
    pierced = candle.high > upper if side == 1 else candle.low < lower
    width = candle.high - candle.low
    wick = (
        candle.high - max(candle.open, candle.close)
        if side == 1
        else min(candle.open, candle.close) - candle.low
    )
    favorable_half = (2 * candle.close - candle.high - candle.low) * side <= 0
    rejected_boundary = within and pierced
    return (
        rejected_boundary,
        rejected_boundary and width > 0 and 3 * wick >= width and favorable_half,
    )


def models(base_rules: dict[str, tuple[str, ...]], reject: bool, wick: bool) -> tuple[str, ...]:
    flags = {
        "V3": not base_rules["V3"],
        "V3_CONTEXT": not base_rules["V3_CONTEXT"],
        "R1": not base_rules["V3"] and reject,
        "R2": not base_rules["V3_CONTEXT"] and reject,
        "R3": not base_rules["V3"] and wick,
    }
    return tuple(key for key, passed in flags.items() if passed)


def eligible_environment(study: Study) -> Iterator[Environment]:
    for close in study.closes["15m"]:
        at = close + PUBLICATION_LAG
        if split_at(at) is None:
            continue
        context = study.context(SPEC, at)
        if context is None:
            continue
        latest = next(row for row in context if row.interval == "15m")
        if latest.closed_at != close or latest.trend not in ("up", "down"):
            continue
        opposite = "down" if latest.trend == "up" else "up"
        if all(row.trend != opposite for row in context):
            yield Environment(at, "higher" if latest.trend == "up" else "lower")


def replay_cues(study: Study, minute: dict[int, Candle], trace: TextIO) -> list[Cue]:
    series = study.prices[SPEC.trigger]
    cues: list[Cue] = []
    for event in scan(series, "simple", END):
        if event.status != "TD9_CONFIRMED":
            continue
        scope = split_at(event.at + PUBLICATION_LAG)
        if scope is None:
            continue
        name, cutoff = scope
        candle = series.candles[event.index]
        frame = study.frames[SPEC.trigger][event.index]
        features = study.features(SPEC, event)
        base_rules = rejected(features, frame, event.perfected)
        reject, wick = rejection_pattern(
            candle, series.candles[max(0, event.index - 20) : event.index], event.side
        )
        selected = models(base_rules, reject, wick)
        side = direction(event)
        key = opportunity_id(series, SPEC, event, "simple")
        row, issue = settle(key, event.at, SPEC, SYMBOL, side, minute, cutoff)
        wait_at, wait_reason = study.delayed(SPEC, event, cutoff)
        wait, wait_reason = (
            settle(key, wait_at, SPEC, SYMBOL, side, minute, cutoff, reference_at=event.at)
            if wait_at is not None
            else (None, wait_reason)
        )
        if row is not None:
            cues.append(Cue(series.source, event.at, features, selected, row, wait, wait_reason))
        dump(
            trace,
            {
                "source": series.source,
                "split": name,
                "id": key,
                "confirmed_at": event.at,
                "episode_at": event.start_at,
                "direction": side,
                "evidence": [asdict(item) for item in event.evidence],
                "features": asdict(features),
                "prior_dc20": frame.dc_prior,
                "strict_rejection": reject,
                "wick_close_confirmation": wick,
                "v1_rejections": {k: base_rules[k] for k in ("V3", "V3_CONTEXT")},
                "eligible_models": selected,
                "target": targets(event.at + PUBLICATION_LAG, SPEC.horizon),
                "immediate": asdict(row) if row else None,
                "immediate_issue": issue,
                "wait_confirmation_at": wait_at,
                "wait": asdict(wait) if wait else None,
                "wait_issue": wait_reason,
            },
        )
    return cues


def stats(rows: list[ResultRow], total: int) -> dict[str, object]:
    same, _ = overlap_counts(rows)
    return {**summarize(rows, total, bootstrap=True), "overlap": len(same)}


def conditional(cues: list[Cue]) -> dict[str, object]:
    known = sorted(
        (cue.row for cue in cues if cue.row.label.result in ("win", "loss")),
        key=lambda row: (row.label.known, row.identity),
    )
    decided = 0
    grouped: dict[str, list[ResultRow]] = {
        key: []
        for key in (
            "after_win",
            "after_loss",
            "after_two_losses",
            "no_known_result",
            "background_support",
            "background_conflict",
            "background_neutral",
        )
    }
    for cue in sorted(cues, key=lambda item: (item.row.request, item.row.identity)):
        row = cue.row
        while decided < len(known) and known[decided].label.known <= row.request:
            decided += 1
        if decided:
            prior = known[decided - 1].label.result
            grouped[f"after_{prior}"].append(row)
            if decided >= 2 and prior == "loss" and known[decided - 2].label.result == "loss":
                grouped["after_two_losses"].append(row)
        else:
            grouped["no_known_result"].append(row)
        background = (
            "conflict"
            if cue.features.context_conflict
            else "support"
            if cue.features.context_support
            else "neutral"
        )
        grouped[f"background_{background}"].append(row)
    return {key: stats(rows, len(cues)) for key, rows in grouped.items()}


def paired_difference(test: list[ResultRow], control: list[ResultRow]) -> dict[str, object]:
    blocks: dict[int, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    for offset, rows in ((0, test), (2, control)):
        for row in rows:
            if row.label.result in ("win", "loss"):
                block = blocks[row.request // (7 * DAY)]
                block[offset] += int(row.label.result == "win")
                block[offset + 1] += 1
    totals = [sum(row[index] for row in blocks.values()) for index in range(4)]
    point = totals[0] / totals[1] - totals[2] / totals[3] if totals[1] and totals[3] else None
    if len(blocks) < 4 or point is None:
        return {"hit_delta": point, "block_ci": None}
    generator = Random(904)
    estimates: list[float] = []
    for _ in range(1000):
        sample = generator.choices(list(blocks.values()), k=len(blocks))
        a, b, c, d = (sum(row[index] for row in sample) for index in range(4))
        if b and d:
            estimates.append(a / b - c / d)
    estimates.sort()
    interval = (
        [estimates[int(0.025 * len(estimates))], estimates[int(0.975 * len(estimates))]]
        if len(estimates) >= 500
        else None
    )
    return {"hit_delta": point, "block_ci": interval}


def month(at: int) -> str:
    return datetime.fromtimestamp(at / 1000, UTC).strftime("%Y-%m")


def ablation(cues: list[Cue], source: str, variant: str) -> dict[str, object]:
    selected = [cue for cue in cues if cue.source == source and variant in cue.model]
    rows = [cue.row for cue in selected]
    wait = [cue.wait for cue in selected if cue.wait is not None]
    paired = [
        cue
        for cue in selected
        if cue.wait is not None
        and "unverified" not in (cue.wait.label.result, cue.row.label.result)
    ]
    return {
        "immediate": stats(rows, len(cues)),
        "paired_immediate": stats([cue.row for cue in paired], len(rows)),
        "paired_wait": stats([cue.wait for cue in paired if cue.wait is not None], len(rows)),
        "wait": stats(wait, len(rows)),
        "wait_in_reference": stats(
            [row for row in wait if row.request < row.reference_expires], len(rows)
        ),
        "wait_reasons": dict(Counter(cue.wait_reason for cue in selected if cue.wait_reason)),
    }


def source_groups(cues: list[Cue], variant: str) -> dict[str, object]:
    perpetual = {
        cue.key: cue.row for cue in cues if cue.source == "klines" and variant in cue.model
    }
    index = {
        cue.key: cue.row
        for cue in cues
        if cue.source == "indexPriceKlines" and variant in cue.model
    }
    shared = sorted(perpetual.keys() & index.keys())
    if any(perpetual[key].label != index[key].label for key in shared):
        raise ValueError("Paired source opportunities must use identical proxy observations")
    only_p = [perpetual[key] for key in sorted(perpetual.keys() - index.keys())]
    only_i = [index[key] for key in sorted(index.keys() - perpetual.keys())]
    disagreement = {
        at for at, side in perpetual if (at, "lower" if side == "higher" else "higher") in index
    }
    n = len(shared) + len(only_p) + len(only_i)
    return {
        "common": stats([perpetual[key] for key in shared], n),
        "only_perpetual": stats(only_p, n),
        "only_index": stats(only_i, n),
        "same_time_opposite_direction": len(disagreement),
    }


def verify_v1(cues: list[Cue], expected: dict[str, dict[str, object]]) -> None:
    for part in SPLITS:
        for source in SOURCES:
            for model in MODELS[:2]:
                key = f"{part}:{source}:simple:{MARKET}:{model}"
                selected = [
                    cue.row
                    for cue in cues
                    if cue.source == source
                    and model in cue.model
                    and split_at(cue.row.request) == (part, SPLITS[part][1])
                ]
                counts = summarize(selected, len(selected))
                reference = expected[key]
                if any(
                    counts[k] != reference[k]
                    for k in ("accepted", "win", "loss", "tie", "unverified")
                ):
                    raise ValueError(f"Frozen V1 aggregate mismatch: {key}")


def envelope(replicates: list[dict[str, object]], target: object, key: str) -> dict[str, object]:
    values = sorted(float(str(run[key])) for run in replicates if run[key] is not None)
    if not values:
        return {"n": 0}
    return {
        "n": len(values),
        "median": median(values),
        "q025": values[int(0.025 * (len(values) - 1))],
        "q975": values[int(0.975 * (len(values) - 1))],
        "share_at_least_dynamic": (
            sum(value >= float(str(target)) for value in values) / len(values)
            if target is not None
            else None
        ),
    }


def analysis(
    cues: list[Cue], context: dict[str, list[Environment]], bankroll: TextIO, random_trace: TextIO
) -> dict[str, object]:
    report: dict[str, object] = {}
    for part, (start, cutoff) in SPLITS.items():
        scoped = [cue for cue in cues if start <= cue.row.request < cutoff]
        variants = {}
        for source in SOURCES:
            available = [cue for cue in scoped if cue.source == source]
            by_model = {}
            for variant in MODELS:
                parent = "V3_CONTEXT" if variant == "R2" else "V3"
                by_model[variant] = {
                    **ablation(available, source, variant),
                    "by_month": {
                        date: ablation(
                            [cue for cue in available if month(cue.row.request) == date],
                            source,
                            variant,
                        )["immediate"]
                        for date in sorted({month(cue.row.request) for cue in scoped})
                    },
                    "delta_vs_parent": paired_difference(
                        [cue.row for cue in available if variant in cue.model],
                        [cue.row for cue in available if parent in cue.model],
                    ),
                }
            variants[source] = {
                "models": by_model,
                "boundary": {
                    variant: {
                        boundary: stats(
                            [
                                cue.row
                                for cue in available
                                if variant in cue.model and cue.features.tested_boundary == boundary
                            ],
                            sum(variant in cue.model for cue in available),
                        )
                        for boundary in BOUNDARIES
                    }
                    for variant in MODELS[:2]
                },
            }
        risk = {}
        for candidate, (source, variant) in SOURCE_MODEL.items():
            selected = [cue for cue in scoped if cue.source == source and variant in cue.model]
            rows = [cue.row for cue in selected]
            modes = {}
            f = {}
            base = simulate(rows, [], "A", cutoff, trace=False)
            for mode in MODES:
                run = simulate(
                    rows,
                    [item for item in context[source] if start <= item.available_at < cutoff],
                    mode,
                    cutoff,
                )
                summary = run.report(len(rows))
                modes[mode] = {
                    **summary,
                    "delta_vs_no_block": paired_difference(run.normal, base.normal),
                    "after_recovery_followup": [
                        [row.identity for row in group] for group in run.followups
                    ],
                }
                for item in run.decisions:
                    dump(bankroll, {"split": part, "candidate": candidate, "mode": mode, **item})
                if mode == "A":
                    continue
                replicates, attempts = random_controls(rows, run, cutoff)
                for number, replicate in enumerate(replicates):
                    dump(
                        random_trace,
                        {
                            "split": part,
                            "candidate": candidate,
                            "matches_mode": mode,
                            "draw": number,
                            **replicate,
                        },
                    )
                normal = summarize(run.normal, len(rows))
                f[mode] = {
                    "accepted_draws": len(replicates),
                    "attempts": attempts,
                    "matched_normal_count": len(run.normal),
                    "hit": envelope(replicates, normal["hit"], "hit"),
                    "stake_roi": envelope(replicates, summary["stake_roi"], "stake_roi"),
                    "net": envelope(replicates, summary["net"], "net"),
                    "drawdown": envelope(replicates, summary["drawdown"], "drawdown"),
                }
            risk[candidate] = {"conditional": conditional(selected), "modes": modes, "F": f}
        report[part] = {
            "sources": variants,
            "source_pairs": {variant: source_groups(scoped, variant) for variant in MODELS[:2]},
            "risk": risk,
        }
    return report


def gzip_output(path: Path) -> TextIOWrapper:
    return TextIOWrapper(gzip.GzipFile(path, mode="wb", mtime=0), encoding="utf-8", newline="\n")


def run(archive: Path, v1: Path, output: Path) -> None:
    output.mkdir(parents=True, exist_ok=False)
    frozen_input = (v1 / "inputs.json").read_bytes()
    frozen_report = (v1 / "report.json").read_bytes()
    input_digest = hashlib.sha256(frozen_input).hexdigest()
    report_digest = hashlib.sha256(frozen_report).hexdigest()
    if (
        input_digest != "b6515ac953f1a0f52d44182fbb093cd4920368d9cbb606ba8afe71d1e44a01e5"
        or report_digest != "7d6d493a8b02132158d9fbc48dd132a2117fd69c61971d3502e93ea07b2d68d8"
    ):
        raise ValueError("Unexpected Event Precision V1 research artifacts")
    dataset = load_all(archive)
    manifest = [coverage(value) for _, value in sorted(dataset.items())]
    if (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode() != frozen_input:
        raise ValueError("Verified archives differ from V1's frozen input")
    minute = {row.start: row for row in dataset["indexPriceKlines", SYMBOL, "1m"].candles}
    periods = tuple(dict.fromkeys((SPEC.trigger, SPEC.structure, *SPEC.context)))
    trades = {interval: dataset["klines", SYMBOL, interval] for interval in periods}
    sources = {
        source: {interval: dataset[source, SYMBOL, interval] for interval in periods}
        for source in SOURCES
    }
    del dataset
    (output / "inputs.json").write_bytes(frozen_input)
    (output / "provenance.json").write_text(
        json.dumps(
            {
                "version": VERSION,
                "index_context_version": "event-precision-v2.index-context.1",
                "input_v1_sha256": input_digest,
                "report_v1_sha256": report_digest,
                "split_ms": SPLITS,
                "fidelity": FIDELITY,
                "grade": "C",
            },
            indent=2,
        )
        + "\n"
    )
    cues: list[Cue] = []
    context: dict[str, list[Environment]] = {}
    with gzip_output(output / "opportunities.ndjson.gz") as stream:
        for source, prices in sources.items():
            study = Study(prices, trades)
            cues.extend(replay_cues(study, minute, stream))
            context[source] = list(eligible_environment(study))
    verify_v1(cues, json.loads(frozen_report)["cohorts"])
    with (
        gzip_output(output / "bankroll.ndjson.gz") as bankroll,
        gzip_output(output / "random_controls.ndjson.gz") as random_trace,
        gzip_output(output / "context.ndjson.gz") as environment,
    ):
        for source, findings in context.items():
            for item in findings:
                dump(environment, {"source": source, **asdict(item)})
        report = analysis(cues, context, bankroll, random_trace)
    (output / "report.json").write_text(json.dumps(report, default=str, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Replay frozen Precision V2 offline rules")
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--v1", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    run(args.archive, args.v1, args.output)
