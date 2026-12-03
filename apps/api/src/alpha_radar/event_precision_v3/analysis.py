from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from random import Random
from statistics import quantiles

from alpha_radar.event_precision.config import DAY, SPLITS
from alpha_radar.event_precision.metrics import ResultRow, summarize
from alpha_radar.event_precision.replay import overlap_counts
from alpha_radar.event_trend.data import iso

from .archive import INDEX, TRADE
from .features import MODELS, REGIMES, FlowEvidence, Regime

DRAWS = 2_000
WEEK = 7 * DAY


@dataclass(frozen=True, slots=True)
class Cue:
    identity: str
    source: str
    at: int
    direction: str
    split: str
    row: ResultRow | None
    issue: str | None
    v3: bool
    context: bool
    regime: Regime
    flow: FlowEvidence


def agreement(cues: list[Cue]) -> dict[int, str]:
    by_time: dict[int, dict[str, str]] = defaultdict(dict)
    for cue in cues:
        if cue.context:
            group = by_time[cue.at]
            if cue.source in group:
                raise ValueError("Duplicate same-source TD9 confirmation")
            group[cue.source] = cue.direction
    result: dict[int, str] = {}
    for at, group in sorted(by_time.items()):
        if len(group) == 2:
            result[at] = "confirmed" if group[INDEX] == group[TRADE] else "conflict"
        else:
            result[at] = "index_only" if INDEX in group else "trade_only"
    return result


def measurements(cues: list[Cue], total: int) -> dict[str, object]:
    rows = [cue.row for cue in cues if cue.row is not None]
    overlap, _ = overlap_counts(rows)
    return {
        **summarize(rows, total),
        "weekly_bootstrap": absolute_interval(rows),
        "qualified_before_label": len(cues),
        "qualified_fraction": len(cues) / total if total else None,
        "overlap": len(overlap),
        "issues": dict(Counter(cue.issue for cue in cues if cue.issue)),
    }


def interval(values: list[float]) -> tuple[float, float]:
    values.sort()
    return values[int(0.025 * len(values))], values[int(0.975 * len(values))]


def week(at: int) -> int:
    return (at + 3 * DAY) // WEEK


def absolute_interval(rows: list[ResultRow]) -> tuple[float, float] | None:
    blocks: dict[int, Counter[str]] = defaultdict(Counter)
    for row in rows:
        if row.label.result in ("win", "loss"):
            blocks[week(row.request)][row.label.result] += 1
    if len(blocks) < 4:
        return None
    pool = [(c["win"], c["win"] + c["loss"]) for c in blocks.values()]
    rng = Random(20261204)
    rates: list[float] = []
    for _ in range(DRAWS):
        sample = rng.choices(pool, k=len(pool))
        rates.append(sum(w for w, _ in sample) / sum(n for _, n in sample))
    return interval(rates)


def compare(baseline: list[Cue], selected: list[Cue]) -> dict[str, object]:
    ids = {cue.identity for cue in selected}
    blocks: dict[int, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    for cue in baseline:
        if cue.row is None or cue.row.label.result not in ("win", "loss"):
            continue
        # UTC calendar blocks with Monday as week start.
        counts = blocks[week(cue.row.request)]
        won = cue.row.label.result == "win"
        counts[0] += won
        counts[1] += 1
        if cue.identity in ids:
            counts[2] += won
            counts[3] += 1
    pool = list(blocks.values())
    wins, n, kept_wins, kept_n = (
        [sum(column) for column in zip(*pool, strict=True)] if pool else [0, 0, 0, 0]
    )
    delta = kept_wins / kept_n - wins / n if kept_n else None
    effective_blocks = sum(block[3] > 0 for block in pool)
    estimates: list[float] = []
    if delta is not None and effective_blocks >= 4:
        rng = Random(20261204)
        for _ in range(DRAWS):
            sample = rng.choices(pool, k=len(pool))
            a, b, c, d = (sum(column) for column in zip(*sample, strict=True))
            if d:
                estimates.append(c / d - a / b)
    p = (
        (1 + sum(abs(value - delta) >= abs(delta) for value in estimates)) / (len(estimates) + 1)
        if delta is not None and estimates
        else None
    )
    return {
        "hit_delta": delta,
        "removed_wins": wins - kept_wins,
        "removed_losses": n - kept_n - (wins - kept_wins),
        "retained_blocks": effective_blocks,
        "valid_resamples": len(estimates),
        "paired_ci": interval(estimates) if estimates else None,
        "bootstrap_p": p,
    }


def holm(values: dict[str, float | None]) -> dict[str, float | None]:
    adjusted: dict[str, float | None] = dict.fromkeys(values)
    previous = 0.0
    known = sorted((p, name) for name, p in values.items() if p is not None)
    for rank, (p, name) in enumerate(known):
        previous = max(previous, min(1.0, (len(values) - rank) * p))
        adjusted[name] = previous
    return adjusted


def filters(cues: list[Cue], matches: dict[int, str]) -> dict[str, object]:
    total = len(cues)
    regime = [cue for cue in cues if cue.regime.allows(cue.direction) is True]
    flow = [cue for cue in cues if cue.flow.base_pass is True]
    quote = [cue for cue in cues if cue.flow.quote_pass is True]
    return {
        "all": measurements(cues, total),
        "V3": measurements([cue for cue in cues if cue.v3], total),
        "V3_CONTEXT": measurements([cue for cue in cues if cue.context], total),
        "regime_pass": measurements(regime, total),
        "regime_fail": measurements(
            [cue for cue in cues if cue.regime.allows(cue.direction) is False], total
        ),
        "flow_pass": measurements(flow, total),
        "flow_fail": measurements([cue for cue in cues if cue.flow.base_pass is False], total),
        "quote_flow_pass": measurements(quote, total),
        "flow_unknown": measurements([cue for cue in cues if cue.flow.base_pass is None], total),
        "regime_unknown": measurements(
            [cue for cue in cues if cue.regime.allows(cue.direction) is None], total
        ),
        "dual_context": measurements(
            [cue for cue in cues if cue.context and matches.get(cue.at) == "confirmed"], total
        ),
        "by_regime": {
            label: measurements([cue for cue in cues if cue.regime.category == label], total)
            for label in REGIMES
        },
        "feature_distribution": feature_distribution(cues),
    }


def feature_distribution(cues: list[Cue]) -> dict[str, object]:
    def describe(values: list[float | None]) -> dict[str, object]:
        present = sorted(value for value in values if value is not None)
        percentiles = None
        if len(present) == 1:
            percentiles = present * 3
        elif len(present) > 1:
            cuts = quantiles(present, n=10, method="inclusive")
            percentiles = [cuts[0], cuts[4], cuts[8]]
        return {
            "known": len(present),
            "unknown": len(values) - len(present),
            "p10_p50_p90": percentiles,
        }

    return {
        "atr_percentile": describe([cue.regime.atr_percentile for cue in cues]),
        "efficiency_ratio": describe([cue.regime.efficiency for cue in cues]),
        "ma99_slope_atr": describe([cue.regime.slope_atr for cue in cues]),
        "flow_td9_minus_td6": describe(
            [
                float(value) if (value := cue.flow.base_end_minus_start) is not None else None
                for cue in cues
            ]
        ),
        "flow_td9_minus_prior_mean": describe(
            [
                float(value) if (value := cue.flow.base_end_minus_prior_mean) is not None else None
                for cue in cues
            ]
        ),
    }


def analyze(
    cues: list[Cue], matches: dict[int, str], by_id: dict[str, tuple[str, ...]]
) -> dict[str, object]:
    months = tuple(sorted({iso(cue.at)[:7] for cue in cues}))
    scopes = {"year": cues}
    scopes.update({name: [cue for cue in cues if cue.split == name] for name in SPLITS})
    scopes.update({month: [cue for cue in cues if iso(cue.at)[:7] == month] for month in months})
    output: dict[str, object] = {}
    for name, group in scopes.items():
        index = [cue for cue in group if cue.source == INDEX]
        trade = [cue for cue in group if cue.source == TRADE]
        baseline = [cue for cue in index if cue.context]
        variants = {
            model: [cue for cue in baseline if model in by_id[cue.identity]] for model in MODELS
        }
        contrasts = {model: compare(baseline, variants[model]) for model in MODELS[1:]}
        p_values: dict[str, float | None] = {}
        for model, contrast in contrasts.items():
            p = contrast["bootstrap_p"]
            p_values[model] = p if isinstance(p, float) else None
        corrected = holm(p_values)
        for model, contrast in contrasts.items():
            contrast["holm_p"] = corrected[model]
        unique = {}
        for label in ("confirmed", "index_only", "trade_only", "conflict"):
            index_rows = [cue for cue in index if cue.context and matches[cue.at] == label]
            trade_rows = [cue for cue in trade if cue.context and matches[cue.at] == label]
            unique[label] = {
                "unique_confirmation_times": len({cue.at for cue in index_rows + trade_rows}),
                "index": measurements(index_rows, len(baseline)),
                "trade": measurements(trade_rows, sum(cue.context for cue in trade)),
            }
        output[name] = {
            "candidate_A": measurements([cue for cue in trade if cue.v3], len(trade)),
            "candidate_B": measurements(baseline, len(index)),
            "P0_by_regime": {
                label: measurements(
                    [cue for cue in baseline if cue.regime.category == label], len(baseline)
                )
                for label in REGIMES
            },
            "P0_by_direction": {
                label: measurements(
                    [cue for cue in baseline if cue.direction == label], len(baseline)
                )
                for label in ("higher", "lower")
            },
            "P0_feature_distribution": feature_distribution(baseline),
            "variants": {
                model: {
                    **measurements(variants[model], len(baseline)),
                    **contrasts.get(model, {}),
                }
                for model in MODELS
            },
            "raw_population": {
                INDEX: filters(index, matches),
                TRADE: filters(trade, matches),
            },
            "agreement": unique,
        }
    return output
