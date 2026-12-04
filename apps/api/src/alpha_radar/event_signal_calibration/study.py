from __future__ import annotations

import argparse
import hashlib
import json
import resource
import sys
import time
from collections import Counter, defaultdict
from dataclasses import asdict
from pathlib import Path

from alpha_radar.event_adaptive.replay import Opportunity, day_name, replay
from alpha_radar.event_precision_v2.replay import gzip_output
from alpha_radar.event_precision_v3.analysis import holm
from alpha_radar.event_simulator.schemas import SimulationSettings

from .analysis import (
    evidence_analysis,
    month_bounds,
    paired_brier,
    probability_quality,
    stats,
    uncertainty,
)
from .config import (
    COHORTS,
    DAY,
    END,
    FOLDS,
    FUTURE_END,
    FUTURE_START,
    MODELS,
    PURGE,
    RULES_COMMIT,
    START,
    TARGETS,
    VERSION,
    iso,
)
from .data import (
    core,
    digest,
    history,
    load_index,
    pair_row,
    proxy,
    signal_export,
    unique,
    write_json,
)
from .models import Model, allows, calibrate, fit


def interval_rows(
    items: list[Opportunity], start: int, end: int, *, fitting: bool = False
) -> list[Opportunity]:
    return [
        item.observed_by(end)
        for item in items
        if start <= item.candidate.request < end - (PURGE if fitting else 0)
        and (not fitting or item.label.known < end and item.label.result in ("win", "loss"))
    ]


def cohort(items: list[Opportunity], name: str) -> list[Opportunity]:
    if name == "strong":
        return [o for o in items if o.candidate.evidence.get("strong")]
    if name == "ordinary":
        return [o for o in items if not o.candidate.evidence.get("strong")]
    return items


def threshold(items: list[Opportunity], model: Model, target: int, days: float) -> float:
    budget = int(days * target)
    rates = Counter(
        model.predict(o.candidate) for o in unique(items)[0] if allows(model.name, o.candidate)
    )
    count = 0
    cutoff = 1.000001
    for value, n in sorted(rates.items(), reverse=True):
        if count + n > budget:
            break
        cutoff, count = value, count + n
    return cutoff


def select(
    items: list[Opportunity], model: Model, cutoff: float
) -> tuple[list[Opportunity], dict[str, str]]:
    decisions = {
        o.candidate.identity: "boolean_rejected"
        if not allows(model.name, o.candidate)
        else "below_threshold"
        if model.predict(o.candidate) < cutoff
        else "qualified"
        for o in items
    }
    selected, reasons = unique([o for o in items if decisions[o.candidate.identity] == "qualified"])
    decisions.update(reasons)
    return selected, decisions


def portfolio(
    selected: list[Opportunity], start: int, end: int, capture: dict[str, object]
) -> dict[str, object]:
    result: dict[str, object] = {}
    for recovery in ("off", "shared"):
        for risk in ("original", "one_direction"):
            name = f"{recovery}/{risk}"
            funds, path = replay(
                selected,
                start,
                end,
                SimulationSettings(),
                risk="original" if risk == "original" else "one_direction",
                recovery="off" if recovery == "off" else "shared",
            )
            count = funds["normal"]
            assert isinstance(count, int)
            funds["normal_per_24h"] = count * DAY / (end - start)
            result[name], capture[name] = funds, path
    return result


def evaluation(
    selected: list[Opportunity],
    baseline: list[Opportunity],
    start: int,
    end: int,
    paths: dict[str, object],
) -> dict[str, object]:
    ids = {o.candidate.identity for o in selected}
    added = [o for o in selected if not o.candidate.evidence.get("strong")]
    removed = [o for o in baseline if o.candidate.identity not in ids]
    return {
        "prediction": stats(selected, start, end, blocks=True),
        "added_non_strong": stats(added, start, end, blocks=True),
        "removed_strong": stats(removed, start, end),
        "months": {
            month: stats(
                [o for o in selected if day_name(o.candidate.request).startswith(month)],
                *month_bounds(month, start, end),
            )
            for month in sorted({day_name(at)[:7] for at in (*range(start, end, DAY), end - 1)})
        },
        "funds": portfolio(selected, start, end, paths),
    }


def execute(baseline: Path, archive: Path, core_path: Path, output: Path) -> None:
    begin = time.perf_counter()
    raw = history(baseline)
    prices, archives = load_index(archive, START, END)
    records = [
        o
        for o in raw
        if o.candidate.score is not None
        and o.candidate.score >= 75
        and START <= o.candidate.request < END
    ]
    items = [proxy(o, prices[o.candidate.symbol], END) for o in records]
    core_items = core(core_path, prices["BTCUSDT"], START, END)
    pairs = [
        dict(
            delay_minutes=delay,
            **pair_row(o, proxy(o, prices[o.candidate.symbol], END, delay), END),
        )
        for delay in (0, 1)
        for o in records
    ]
    paired: dict[str, object] = {}
    for delay in (0, 1):
        for symbol in ("BTCUSDT", "ETHUSDT"):
            for horizon in (10, 30):
                group = [
                    row
                    for row in pairs
                    if (row["delay_minutes"], row["symbol"], row["horizon"])
                    == (delay, symbol, horizon)
                ]
                paired[f"delay{delay}/{symbol}/{horizon}"] = {
                    "n": len(group),
                    "transitions": dict(Counter(str(row["transition"]) for row in group)),
                    "proxy_outside_reference": sum(
                        not bool(row["proxy_within_reference"]) for row in group
                    ),
                    "original_resolution": dict(
                        Counter(str(row["original_resolution"]) for row in group)
                    ),
                    "proxy_resolution": dict(
                        Counter(str(row["proxy_resolution"]) for row in group)
                    ),
                }
    output.mkdir(parents=True, exist_ok=False)
    fold_reports: dict[str, object] = {}
    prediction_rows: list[dict[str, object]] = []
    decisions: dict[str, object] = {}
    accumulated: dict[str, list[Opportunity]] = defaultdict(list)
    quality: dict[str, list[tuple[float, float, int]]] = defaultdict(list)
    matched_brier: dict[str, list[tuple[int, float]]] = defaultdict(list)
    final_models: dict[str, object] = {}
    final_thresholds: dict[str, float] = {}
    for fold_name, train_end, calibration_end, selection_end, test_end in FOLDS:
        training = interval_rows(items, START, train_end, fitting=True)
        calibration_rows = interval_rows(items, train_end, calibration_end, fitting=True)
        selection = [
            o
            for o in interval_rows(items, calibration_end, selection_end)
            if o.candidate.request < selection_end - PURGE
        ]
        # Aggregate portfolios continue across fold boundaries; release only at the actual
        # label-known time. Fold-only summaries apply their own censoring in stats().
        testing = [o for o in items if selection_end <= o.candidate.request < test_end]
        baselines = cohort(testing, "strong")
        fold_result: dict[str, object] = {
            "train_end": train_end,
            "calibration_end": calibration_end,
            "selection_end": selection_end,
            "test_end": test_end,
            "train_n": len(training),
            "calibration_n": len(calibration_rows),
            "selection_n": len(selection),
            "test_n": len(testing),
            "models": {},
        }
        model_reports: dict[str, object] = {}
        constant_rate = fit("B0", training).global_rate
        for name in MODELS:
            model = fit(name, training)
            model.train_start, model.train_end = START, train_end
            model.calibration_start, model.calibration_end = train_end, calibration_end
            model.train_ids_sha256 = hashlib.sha256(
                "\n".join(o.candidate.identity for o in training).encode()
            ).hexdigest()
            calibrate(model, calibration_rows)
            model_reports[name] = {**model.model_dump(), "readable_tree_rules": model.tree_rules()}
            for item in testing:
                c = item.candidate
                raw_p, p = model.raw(c), model.predict(c)
                allowed = allows(name, c)
                prediction_rows.append(
                    {
                        "fold": fold_name,
                        "model": name,
                        "identity": c.identity,
                        "confirmed": c.confirmed,
                        "request": c.request,
                        "raw": raw_p,
                        "calibrated": p,
                        "allowed": allowed,
                        "label": asdict(item.label),
                        "fold_label": asdict(item.observed_by(test_end).label),
                        "strong": c.evidence.get("strong"),
                        "symbol": c.symbol,
                        "horizon": c.horizon,
                    }
                )
                if allowed and item.label.result in ("win", "loss"):
                    label = int(item.label.result == "win")
                    quality[name].append((raw_p, p, label))
                    matched_brier[name].append(
                        (c.request, (p - label) ** 2 - (constant_rate - label) ** 2)
                    )
            for target in TARGETS:
                for scope in COHORTS:
                    key = f"{name}/{target}/{scope}"
                    selected_scope = "combined" if scope == "combined_core" else scope
                    cutoff = threshold(
                        cohort(selection, selected_scope),
                        model,
                        target,
                        (selection_end - calibration_end) / DAY,
                    )
                    chosen, reasons = select(cohort(testing, selected_scope), model, cutoff)
                    if scope == "combined_core":
                        chosen, extra_reasons = unique(
                            chosen
                            + [
                                o
                                for o in core_items
                                if selection_end <= o.candidate.request < test_end
                            ]
                        )
                        reasons.update(extra_reasons)
                    accumulated[key].extend(chosen)
                    decisions[f"{fold_name}/{key}"] = {"threshold": cutoff, "selection": reasons}
                    final_thresholds[key] = cutoff
            final_models[name] = model.model_dump()
        fold_result["models"] = model_reports
        fold_result["baseline"] = stats(baselines, selection_end, test_end, blocks=True)
        fold_reports[fold_name] = fold_result

    eval_start = FOLDS[0][3]
    evaluated = [o for o in items if eval_start <= o.candidate.request < END]
    baseline_rows = unique(cohort(evaluated, "strong"))[0]
    funds: dict[str, object] = {}
    results: dict[str, object] = {}
    p_values: dict[str, float | None] = {}
    for key, chosen in accumulated.items():
        paths: dict[str, object] = {}
        result = evaluation(chosen, baseline_rows, eval_start, END, paths)
        results[key] = result
        funds[key] = paths
        p = uncertainty(chosen)["economic_p"]
        p_values[key] = p if isinstance(p, float) else None
    correction = holm(p_values)
    baseline_paths: dict[str, object] = {}
    report = {
        "version": VERSION,
        "rules_commit": RULES_COMMIT,
        "grade": "C",
        "assessment": "historical_exploration_only",
        "inputs": {
            "frozen_signal_sha256": digest(baseline),
            "core_sha256": digest(core_path),
            "archives": archives,
        },
        "window": {"start": START, "end": END, "evaluation_start": eval_start},
        "population": stats(items, START, END, blocks=True),
        "strong": stats(cohort(items, "strong"), START, END, blocks=True),
        "regular_75_84": stats(
            [o for o in items if o.candidate.score is not None and 75 <= o.candidate.score < 85],
            START,
            END,
            blocks=True,
        ),
        "ordinary_ge85": stats(
            [
                o
                for o in cohort(items, "ordinary")
                if o.candidate.score is not None and o.candidate.score >= 85
            ],
            START,
            END,
            blocks=True,
        ),
        "price_pairs": paired,
        "evidence": evidence_analysis(items, FOLDS[0][1], END),
        "folds": fold_reports,
        "quality": {
            name: {
                "raw": probability_quality([r for r, _, _ in rows], [y for _, _, y in rows]),
                "calibrated": probability_quality([p for _, p, _ in rows], [y for _, _, y in rows]),
            }
            for name, rows in quality.items()
        },
        "matched_brier_vs_constant": {
            name: paired_brier(rows) for name, rows in matched_brier.items()
        },
        "baseline": evaluation(baseline_rows, baseline_rows, eval_start, END, baseline_paths),
        "candidates": results,
        "economic_holm_p": correction,
        "runtime": {
            "seconds": time.perf_counter() - begin,
            "max_rss_native": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            "max_rss_unit": "bytes" if sys.platform == "darwin" else "KiB",
        },
    }
    write_json(output / "report.json", report)
    frozen_at = int(time.time() * 1000)
    bundle = {
        "version": VERSION,
        "rules_commit": RULES_COMMIT,
        "frozen_at": frozen_at,
        "registered_start": FUTURE_START,
        "registered_end": FUTURE_END,
        "model_freeze_before_window": frozen_at < FUTURE_START,
        "training_snapshot": "W3_without_final_test_refit",
        "models": final_models,
        "thresholds": final_thresholds,
        "family_size": len(final_thresholds),
        "source_signal_sha256": digest(baseline),
    }
    write_json(output / "models.json", bundle)
    write_json(output / "frozen-signals.json", [signal_export(o.candidate) for o in records])
    with gzip_output(output / "price-pairs.ndjson.gz") as stream:
        for row in pairs:
            stream.write(json.dumps(row, default=str) + "\n")
    with gzip_output(output / "predictions.ndjson.gz") as stream:
        for row in prediction_rows:
            stream.write(json.dumps(row, default=str) + "\n")
    with gzip_output(output / "opportunities.ndjson.gz") as stream:
        for row in items:
            stream.write(json.dumps(asdict(row), default=str) + "\n")
    with gzip_output(output / "decisions.json.gz") as stream:
        stream.write(
            json.dumps(
                {"selection": decisions, "funds": funds, "baseline": baseline_paths}, default=str
            )
        )
    seal(output)
    print(
        json.dumps(
            {
                "output": str(output),
                "elapsed": time.perf_counter() - begin,
                "freeze_utc": iso(frozen_at),
            },
            ensure_ascii=False,
        )
    )


def seal(output: Path) -> None:
    files = sorted(
        path for path in output.iterdir() if path.is_file() and path.name != "SHA256SUMS"
    )
    (output / "SHA256SUMS").write_text(
        "".join(f"{digest(path)}  {path.name}\n" for path in files), "ascii"
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Frozen Signal V1 exploratory calibration; no production access"
    )
    for name in ("baseline", "archive", "core", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    execute(args.baseline, args.archive, args.core, args.output)


if __name__ == "__main__":
    main()
