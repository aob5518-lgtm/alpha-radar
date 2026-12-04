from __future__ import annotations

import argparse
import json
import time
from dataclasses import asdict
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from alpha_radar.event_adaptive.replay import Candidate, Opportunity, common_label
from alpha_radar.event_precision_core.validate import Window, run_candidates
from alpha_radar.event_precision_v3.analysis import holm
from alpha_radar.event_trend.data import Series

from .analysis import paired_brier, probability_quality, uncertainty
from .config import COHORTS, DAY, MODELS, TARGETS, instant
from .data import digest, load_index, load_signals, unique, write_json
from .models import Model, allows
from .study import cohort, evaluation, seal, select


class Bundle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal["event-signal-calibration-v1.predeclared.1"]
    rules_commit: str
    frozen_at: int
    registered_start: int
    registered_end: int
    model_freeze_before_window: bool
    training_snapshot: str
    models: dict[str, Model]
    thresholds: dict[str, float]
    family_size: int
    source_signal_sha256: str


def check_window(bundle: Bundle, start: int, end: int, now: int) -> str:
    expected = {
        f"{model}/{target}/{scope}" for model in MODELS for target in TARGETS for scope in COHORTS
    }
    if (
        set(bundle.models) != set(MODELS)
        or set(bundle.thresholds) != expected
        or bundle.family_size != len(expected)
        or any(key != model.name for key, model in bundle.models.items())
    ):
        raise ValueError("Incomplete frozen model family")
    if not 0 <= bundle.frozen_at < start < end <= now:
        raise ValueError("Freeze must precede observation; evaluate only after the window closes")
    if any(model.calibration_end >= bundle.frozen_at for model in bundle.models.values()):
        raise ValueError("Training/calibration overlaps the freeze")
    if any(not 0 <= threshold <= 1.000001 for threshold in bundle.thresholds.values()):
        raise ValueError("Invalid frozen threshold")
    registered = (start, end) == (bundle.registered_start, bundle.registered_end)
    if registered and not bundle.model_freeze_before_window:
        raise ValueError("Missed registered freeze deadline")
    return (
        "registered_prospective" if registered else "new_window_requires_separate_preregistration"
    )


def execute(
    models: Path,
    models_sha: str,
    signals: Path,
    signals_sha: str,
    archive: Path,
    start: int,
    end: int,
    output: Path,
    now: int | None = None,
) -> None:
    if digest(models) != models_sha:
        raise ValueError("Model bundle checksum mismatch")
    bundle = Bundle.model_validate_json(models.read_bytes())
    kind = check_window(bundle, start, end, int(time.time() * 1000) if now is None else now)
    frozen = load_signals(signals, signals_sha)
    prices, manifest = load_index(archive, start, end)
    candidates: list[Opportunity] = []
    raw: list[dict[str, object]] = []
    for row in frozen:
        reason = row.reason()
        if row.request is not None and not start <= row.request < end:
            reason = "outside_window"
        entry: dict[str, object] = {"signal": row.model_dump(), "qualification": reason}
        if reason == "eligible":
            item = common_label(row.candidate(), prices[row.symbol], end)
            candidates.append(item)
            entry["label"] = asdict(item.label)
            entry["resolution"] = item.resolution(end)
            entry["predictions"] = {
                name: {
                    "raw": model.raw(item.candidate),
                    "calibrated": model.predict(item.candidate),
                    "allowed": allows(name, item.candidate),
                }
                for name, model in bundle.models.items()
            }
        raw.append(entry)
    triggers, core_manifest = load_index(archive, start - 7 * DAY, end, "5m", ("BTCUSDT",))
    core_records = run_candidates(
        Series("BTCUSDT", "5m", "indexPriceKlines", tuple(triggers["BTCUSDT"].values()), ()),
        Series("BTCUSDT", "1m", "indexPriceKlines", tuple(prices["BTCUSDT"].values()), ()),
        (Window("calibration_validation", start, end),),
    )
    extra: list[Opportunity] = []
    for row in core_records:
        if row.qualification == "eligible":
            t = row.times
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
            extra.append(common_label(c, prices["BTCUSDT"], end))
    baseline = unique(cohort(candidates, "strong"))[0]
    quality: dict[str, object] = {}
    for name, model in bundle.models.items():
        eligible = [
            item
            for item in candidates
            if item.label.result in ("win", "loss") and allows(name, item.candidate)
        ]
        labels = [int(item.label.result == "win") for item in eligible]
        quality[name] = {
            "raw": probability_quality([model.raw(o.candidate) for o in eligible], labels),
            "calibrated": probability_quality(
                [model.predict(o.candidate) for o in eligible], labels
            ),
            "paired_brier_vs_constant": paired_brier(
                [
                    (
                        o.candidate.request,
                        (model.predict(o.candidate) - y) ** 2
                        - (bundle.models["B0"].global_rate - y) ** 2,
                    )
                    for o, y in zip(eligible, labels, strict=True)
                ]
            ),
        }
    baseline_paths: dict[str, object] = {}
    report: dict[str, object] = {
        "mode": kind,
        "start": start,
        "end": end,
        "model_sha256": models_sha,
        "signal_sha256": signals_sha,
        "signal_population_completeness_proven": False,
        "signal_availability_unknown": sum(
            row.available is None or row.available_basis == "unknown" for row in frozen
        ),
        "signal_request_unknown": sum(
            row.request is None or row.request_basis == "unknown" for row in frozen
        ),
        "signal_generation_time_proxies": sum(
            row.request_basis == "generation_time_proxy" for row in frozen
        ),
        "signal_rejection_counts": {
            reason: sum(row["qualification"] == reason for row in raw)
            for reason in sorted({str(row["qualification"]) for row in raw})
        },
        "signal_integrity_limit": (
            "File SHA verifies identity only; reconcile the complete persisted population "
            "with the read-only database census. Unknown available/request times and omitted "
            "provenance are not inferred. Generation-time proxies are not strict requests."
        ),
        "official_archives": manifest,
        "core_archives": core_manifest,
        "core_raw_count": len(core_records),
        "grade": "C",
        "automatic_pass": False,
        "quality": quality,
        "baseline": evaluation(baseline, baseline, start, end, baseline_paths),
    }
    results: dict[str, object] = {}
    paths: dict[str, object] = {"baseline": baseline_paths}
    p_values: dict[str, float | None] = {}
    samples: dict[str, int] = {}
    for key, cutoff in bundle.thresholds.items():
        name, _, scope = key.split("/")
        selected, reasons = select(cohort(candidates, scope), bundle.models[name], cutoff)
        if scope == "combined_core":
            selected, core_reasons = unique(selected + extra)
            reasons.update(core_reasons)
        funds: dict[str, object] = {}
        results[key] = evaluation(selected, baseline, start, end, funds)
        paths[key] = {"selection": reasons, "funds": funds}
        samples[key] = sum(o.label.result in ("win", "loss") for o in selected)
        p = uncertainty(selected)["economic_p"]
        p_values[key] = p if isinstance(p, float) else None
    report["candidates"] = results
    report["economic_holm_p"] = holm(p_values)
    report["effective_non_ties"] = samples
    report["below_minimum_sample"] = [key for key, n in samples.items() if n < 100]
    report["input_coverage_incomplete"] = any(
        row.get("expected_closed_minutes") != row.get("loaded_closed_minutes")
        for row in manifest + core_manifest
        if "expected_closed_minutes" in row
    )
    report["core_coverage_incomplete"] = any(
        row.get("expected_closed_minutes") != row.get("loaded_closed_minutes")
        for row in core_manifest
        if "expected_closed_minutes" in row
    )
    report["incomplete_cohorts"] = ["combined_core"] if report["core_coverage_incomplete"] else []
    report["signal_timing_incomplete"] = any(
        row.available is None
        or row.available_basis == "unknown"
        or row.request is None
        or row.request_basis != "recorded"
        for row in frozen
    )
    if report["signal_timing_incomplete"]:
        report["input_coverage_incomplete"] = True
        report["incomplete_cohorts"] = list(COHORTS)
    output.mkdir(parents=True, exist_ok=False)
    write_json(output / "report.json", report)
    write_json(output / "raw-candidates.json", raw)
    write_json(output / "raw-core.json", [asdict(row) for row in core_records])
    write_json(output / "decisions.json", paths)
    seal(output)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Evaluate frozen calibration on a completed future window"
    )
    for name in ("models", "signals", "archive", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    for name in ("models-sha", "signals-sha", "start", "end"):
        parser.add_argument(f"--{name}", required=True)
    args = parser.parse_args()
    execute(
        args.models,
        args.models_sha,
        args.signals,
        args.signals_sha,
        args.archive,
        instant(args.start),
        instant(args.end),
        args.output,
    )
    print(json.dumps({"output": str(args.output), "status": "requires_independent_review"}))


if __name__ == "__main__":
    main()
