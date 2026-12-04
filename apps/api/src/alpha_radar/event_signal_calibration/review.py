"""Statistical revision and selection-order audit of immutable, already fitted artifacts.

No training, calibration, model selection or historical trading replay is performed here.
"""

from __future__ import annotations

import argparse
import copy
import gzip
import json
import resource
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, cast

from pydantic import TypeAdapter

from alpha_radar.event_adaptive.replay import Candidate, Opportunity
from alpha_radar.event_precision_v3.analysis import holm
from alpha_radar.event_trend.pricing import Label

from .analysis import COMPARISON_FAMILY, paired_brier, statistics_spec, uncertainty
from .config import COHORTS, DAY, END, FOLDS, MODELS, PURGE, START, TARGETS, iso
from .data import digest, unique, write_json
from .models import Model, allows
from .study import cohort, interval_rows, seal, select, threshold

MODEL_SHA = "95d54f390491087c7847592bbf5453be00ad1176535315d5172181f56c6fd3ed"


def verify_archive(root: Path) -> dict[str, str]:
    checks: dict[str, str] = {}
    for line in (root / "SHA256SUMS").read_text("ascii").splitlines():
        checksum, name = line.split("  ", 1)
        if Path(name).name != name or name in checks or digest(root / name) != checksum:
            raise ValueError("Archived artifact checksum mismatch")
        checks[name] = checksum
    if checks.get("models.json") != MODEL_SHA:
        raise ValueError("Original frozen model changed")
    return checks


def core_archive(path: Path) -> list[Opportunity]:
    """Use the preserved Core label, with no data download or re-evaluation of its rule."""
    rows: list[Opportunity] = []
    with gzip.open(path, "rt") as stream:
        for line in stream:
            raw = json.loads(line)
            t = raw["times"]
            if raw["qualification"] != "eligible" or not START <= t["request"] < END:
                continue
            label = TypeAdapter(Label).validate_python(raw["result"]["label"])
            c = Candidate(
                raw["identity"],
                "core",
                "BTCUSDT",
                30,
                raw["direction"],
                t["confirmed"],
                t["request"],
                t["reference_expiry"],
                "binance_usdm_index",
            )
            rows.append(Opportunity(c, label).observed_by(END))
    return rows


def consistent_cutoff_proposal(
    items: list[Opportunity], model: Model, target: int, days: float
) -> float:
    """Audit only; never used by V1 threshold, selection, validation or model artifacts.

    Test each whole probability tie-group through the actual selection pipeline.
    Counts need not be monotone when an earlier opportunity displaces later ones.
    No outcome is read; no daily replenishment occurs.
    """
    budget = int(target * days)
    choices = sorted({model.predict(o.candidate) for o in items if allows(model.name, o.candidate)})
    return next((cut for cut in choices if len(select(items, model, cut)[0]) <= budget), 1.000001)


def threshold_audit(
    items: list[Opportunity], old: dict[str, Any], decisions: dict[str, Any]
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for fold, _, left, right, _ in FOLDS:
        selection = [
            o for o in interval_rows(items, left, right) if o.candidate.request < right - PURGE
        ]
        for name in MODELS:
            payload = dict(old["folds"][fold]["models"][name])
            payload.pop("readable_tree_rules")
            model = Model.model_validate(payload)
            for target in TARGETS:
                for scope in COHORTS:
                    key = f"{fold}/{name}/{target}/{scope}"
                    source = cohort(selection, scope)
                    cut = decisions["selection"][key]["threshold"]
                    days = (right - left) / DAY
                    if threshold(source, model, target, days) != cut:
                        raise ValueError("Archived threshold cannot be reproduced without training")
                    before = [
                        o
                        for o in unique(source)[0]
                        if allows(name, o.candidate) and model.predict(o.candidate) >= cut
                    ]
                    actual, _ = select(source, model, cut)
                    first_ids = {o.candidate.identity for o in before}
                    actual_ids = {o.candidate.identity for o in actual}
                    proposed = consistent_cutoff_proposal(source, model, target, days)
                    rows.append(
                        {
                            "key": key,
                            "selection_days": days,
                            "budget": int(target * days),
                            "frozen_threshold": cut,
                            "dedup_first_count": len(before),
                            "actual_select_count": len(actual),
                            "count_difference": len(actual) - len(before),
                            "over_budget": len(actual) > int(target * days),
                            "only_actual_ids": sorted(actual_ids - first_ids),
                            "only_dedup_first_ids": sorted(first_ids - actual_ids),
                            "proposal_only_not_applied": proposed,
                            "proposal_count": len(select(source, model, proposed)[0]),
                            "combined_core_note": "Core added after signal target; excluded here"
                            if scope == "combined_core"
                            else None,
                        }
                    )
    return rows


def revise(root: Path, core_path: Path, output: Path) -> None:
    begin = time.perf_counter()
    cpu = resource.getrusage(resource.RUSAGE_SELF)
    checks = verify_archive(root)
    old = json.loads((root / "report.json").read_bytes())
    if digest(core_path) != old["inputs"]["core_sha256"]:
        raise ValueError("Frozen Core input changed")
    with gzip.open(root / "opportunities.ndjson.gz", "rt") as stream:
        items = [TypeAdapter(Opportunity).validate_json(line) for line in stream]
    with gzip.open(root / "decisions.json.gz", "rt") as stream:
        decisions = json.load(stream)
    all_items = items + core_archive(core_path)
    by_id = {o.candidate.identity: o for o in all_items}
    if len(by_id) != len(all_items):
        raise ValueError("Duplicate frozen opportunity identity")
    revised = copy.deepcopy(old)
    changes: list[dict[str, object]] = []

    def update(node: dict[str, Any], rows: list[Opportunity], end: int, path: str) -> None:
        observed = [o.observed_by(end) for o in rows]
        if (node["accepted"], node["win"], node["loss"]) != (
            len(rows),
            sum(o.label.result == "win" for o in observed),
            sum(o.label.result == "loss" for o in observed),
        ):
            raise ValueError(f"Frozen population mismatch at {path}")
        before = node["time_blocks"]
        node["time_blocks"] = uncertainty(observed)
        changes.append({"path": path, "before": before, "after": node["time_blocks"]})

    update(revised["population"], items, END, "population")
    update(revised["strong"], cohort(items, "strong"), END, "strong")
    update(
        revised["regular_75_84"],
        [o for o in items if 75 <= (o.candidate.score or 0) < 85],
        END,
        "regular_75_84",
    )
    update(
        revised["ordinary_ge85"],
        [o for o in cohort(items, "ordinary") if (o.candidate.score or 0) >= 85],
        END,
        "ordinary_ge85",
    )
    for group, data in revised["evidence"]["scores"].items():
        low, high = map(int, group.split("-"))
        update(
            data["all"],
            [o for o in items if low <= (o.candidate.score or 0) <= high],
            END,
            f"scores/{group}",
        )
    for fold, _, _, left, right in FOLDS:
        update(
            revised["folds"][fold]["baseline"],
            cohort([o for o in items if left <= o.candidate.request < right], "strong"),
            right,
            f"folds/{fold}/baseline",
        )
    baseline = unique(
        cohort([o for o in items if FOLDS[0][3] <= o.candidate.request < END], "strong")
    )[0]
    update(revised["baseline"]["prediction"], baseline, END, "baseline/prediction")
    update(revised["baseline"]["added_non_strong"], [], END, "baseline/added_non_strong")
    p_values: dict[str, float | None] = {}
    for key, result in revised["candidates"].items():
        selected_ids = [
            identity
            for fold, *_ in FOLDS
            for identity, reason in decisions["selection"][f"{fold}/{key}"]["selection"].items()
            if reason == "accepted"
        ]
        if len(selected_ids) != len(set(selected_ids)):
            raise ValueError("Repeated selected identity across folds")
        chosen = [by_id[identity] for identity in selected_ids]
        update(result["prediction"], chosen, END, f"candidates/{key}/prediction")
        update(
            result["added_non_strong"],
            [o for o in chosen if not o.candidate.evidence.get("strong")],
            END,
            f"candidates/{key}/added_non_strong",
        )
        p_values[key] = result["prediction"]["time_blocks"]["economic_p"]
    if len(p_values) != COMPARISON_FAMILY:
        raise ValueError("Full 112-comparison family required, including empty candidates")
    revised["economic_holm_p"] = holm(p_values)
    brier: dict[str, list[tuple[int, float]]] = defaultdict(list)
    with gzip.open(root / "predictions.ndjson.gz", "rt") as stream:
        for line in stream:
            row = json.loads(line)
            if row["allowed"] and row["label"]["result"] in ("win", "loss"):
                y = int(row["label"]["result"] == "win")
                constant = old["folds"][row["fold"]]["models"]["B0"]["global_rate"]
                brier[row["model"]].append(
                    (row["request"], (row["calibrated"] - y) ** 2 - (constant - y) ** 2)
                )
    revised["matched_brier_vs_constant"] = {
        name: paired_brier(rows) for name, rows in brier.items()
    }
    for name, result in revised["matched_brier_vs_constant"].items():
        if any(
            result[key] != old["matched_brier_vs_constant"][name][key]
            for key in ("n", "mean_brier_difference")
        ):
            raise ValueError("Frozen paired Brier predictions changed")

    # All original numeric prediction/ledger results must remain byte-equivalent as JSON.
    def non_statistics(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                k: non_statistics(v)
                for k, v in cast(dict[str, Any], value).items()
                if k not in ("time_blocks", "economic_holm_p", "matched_brier_vs_constant")
            }
        if isinstance(value, list):
            return [non_statistics(v) for v in cast(list[Any], value)]
        return value

    if non_statistics(revised) != non_statistics(old):
        raise ValueError("A non-statistical result changed")
    audit = threshold_audit(items, old, decisions)
    output.mkdir(parents=True, exist_ok=False)
    write_json(output / "report.json", revised)
    write_json(output / "statistical-changes.json", changes)
    write_json(output / "threshold-audit.json", audit)
    write_json(
        output / "holm-comparison.json",
        {
            key: {
                "old": old["economic_holm_p"][key],
                "new": revised["economic_holm_p"][key],
                "raw": p_values[key],
            }
            for key in p_values
        },
    )
    usage = resource.getrusage(resource.RUSAGE_SELF)
    write_json(
        output / "revision.json",
        {
            "method": statistics_spec(),
            "computed_at": iso(int(time.time() * 1000)),
            "inputs": checks,
            "core_sha256": digest(core_path),
            "model_sha256": MODEL_SHA,
            "source_hashes": {
                path.name: digest(path)
                for path in (Path(__file__), Path(__file__).with_name("analysis.py"))
            },
            "non_statistical_values_identical": True,
            "retrained": False,
            "intervals_recomputed": len(changes),
            "paired_brier_models": len(brier),
            "original_runtime_preserved_in_report": True,
            "resources": {
                "elapsed_seconds": time.perf_counter() - begin,
                "user_cpu_seconds": usage.ru_utime - cpu.ru_utime,
                "system_cpu_seconds": usage.ru_stime - cpu.ru_stime,
                "peak_rss_bytes": usage.ru_maxrss * (1 if sys.platform == "darwin" else 1024),
            },
        },
    )
    seal(output)


def main() -> None:
    parser = argparse.ArgumentParser(description="只修订统计与审计阈值顺序；不训练或改变冻结模型")
    for name in ("archive", "core", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    revise(args.archive, args.core, args.output)


if __name__ == "__main__":
    main()
