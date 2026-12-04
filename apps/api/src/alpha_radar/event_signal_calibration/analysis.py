from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from math import log, sqrt
from random import Random
from statistics import mean

from alpha_radar.event_adaptive.replay import Opportunity, calendar, day_name, resolution_counts
from alpha_radar.event_precision.metrics import summarize
from alpha_radar.event_precision_v3.analysis import interval, week

from .config import CONTINUOUS, DAY, EVIDENCE
from .models import clamp

STATISTICS_VERSION = "event-signal-calibration-statistics-v1.1"
STATISTICS_DECLARED_AT = "2026-12-04T03:15:27+00:00"
BOOTSTRAP_DRAWS = 20_000
BOOTSTRAP_SEED = 20261204
COMPARISON_FAMILY = 112


def statistics_spec() -> dict[str, object]:
    return {
        "version": STATISTICS_VERSION,
        "declared_at": STATISTICS_DECLARED_AT,
        "draws": BOOTSTRAP_DRAWS,
        "seed": BOOTSTRAP_SEED,
        "family_size": COMPARISON_FAMILY,
        "null": "non_tie_hit_probability <= 1/1.80 (unit_return <= 0)",
        "alternative": "non_tie_hit_probability > 1/1.80",
        "blocks": "nonempty Monday 00:00 UTC seven-day blocks, ordered by time",
        "resampling": "sample K entire blocks with replacement from K observed blocks",
        "statistic": "sum(wins)/sum(non_ties), not unweighted mean of block hit rates",
        "test": "centered bootstrap: 1 + count(p_star - p_hat >= p_hat - 1/1.80), divided by B+1",
        "interval": "percentile 2.5/97.5, with the same block resamples",
        "minimum_blocks": 4,
        "minimum_raw_p": 1 / (BOOTSTRAP_DRAWS + 1),
        "minimum_first_holm_p": COMPARISON_FAMILY / (BOOTSTRAP_DRAWS + 1),
        "limitations": (
            "approximate block bootstrap; few/nonstationary blocks and Monte Carlo error remain"
        ),
    }


@lru_cache(maxsize=128)
def _block_rates(pool: tuple[tuple[int, int], ...]) -> tuple[float, ...]:
    rng = Random(BOOTSTRAP_SEED)
    rates: list[float] = []
    for _ in range(BOOTSTRAP_DRAWS):
        sample = rng.choices(pool, k=len(pool))
        rates.append(sum(w for w, _ in sample) / sum(n for _, n in sample))
    return tuple(rates)


def month_bounds(month: str, start: int, end: int) -> tuple[int, int]:
    first = datetime.fromisoformat(month + "-01").replace(tzinfo=UTC)
    following = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    return max(start, int(first.timestamp() * 1000) - 8 * 60 * 60_000), min(
        end, int(following.timestamp() * 1000) - 8 * 60 * 60_000
    )


def paired_brier(rows: list[tuple[int, float]]) -> dict[str, object]:
    blocks: dict[int, list[float]] = defaultdict(list)
    for at, difference in rows:
        blocks[week(at)].append(difference)
    ci = None
    if len(blocks) >= 4:
        rng = Random(BOOTSTRAP_SEED)
        pool = [(sum(blocks[key]), len(blocks[key])) for key in sorted(blocks)]
        draws: list[float] = []
        for _ in range(BOOTSTRAP_DRAWS):
            sample = rng.choices(pool, k=len(pool))
            draws.append(sum(total for total, _ in sample) / sum(n for _, n in sample))
        ci = interval(draws)
    return {
        "n": len(rows),
        "mean_brier_difference": mean(value for _, value in rows) if rows else None,
        "seven_day_ci": ci,
        "negative_is_better": True,
        "statistics_version": STATISTICS_VERSION,
        "draws": BOOTSTRAP_DRAWS,
    }


def uncertainty(items: list[Opportunity]) -> dict[str, object]:
    blocks: dict[int, list[int]] = defaultdict(lambda: [0, 0])
    for item in items:
        if item.label.result in ("win", "loss"):
            b = blocks[week(item.candidate.request)]
            b[0] += item.label.result == "win"
            b[1] += 1
    n = sum(b[1] for b in blocks.values())
    hit = sum(b[0] for b in blocks.values()) / n if n else None
    output: dict[str, object] = {
        "week_blocks": len(blocks),
        "hit_ci": None,
        "roi_180_ci": None,
        "economic_p": None,
        "statistics_version": STATISTICS_VERSION,
        "draws": BOOTSTRAP_DRAWS,
        "monte_carlo": None,
    }
    if len(blocks) < 4 or hit is None:
        return output
    rates = list(_block_rates(tuple((blocks[key][0], blocks[key][1]) for key in sorted(blocks))))
    lo, hi = interval(rates)
    exceedances = sum(rate - hit >= hit - 1 / 1.8 for rate in rates)
    p_value = (1 + exceedances) / (len(rates) + 1)
    # This is simulation precision conditional on the empirical blocks, not a sample CI.
    z2, q, draws = 1.959963984540054**2, exceedances / len(rates), len(rates)
    center = (q + z2 / (2 * draws)) / (1 + z2 / draws)
    half = sqrt(z2 * (q * (1 - q) / draws + z2 / (4 * draws**2))) / (1 + z2 / draws)
    output.update(
        hit_ci=(lo, hi),
        roi_180_ci=(1.8 * lo - 1, 1.8 * hi - 1),
        economic_p=p_value,
        monte_carlo={
            "exceedances": exceedances,
            "draws": draws,
            "p_grid": 1 / (draws + 1),
            "conditional_tail_probability_wilson": (
                max(0.0, center - half),
                min(1.0, center + half),
            ),
            "approximate_se_plus_one": sqrt(p_value * (1 - p_value) / draws),
        },
    )
    return output


def stats(
    items: list[Opportunity], start: int, end: int, *, blocks: bool = False
) -> dict[str, object]:
    observed = [item.observed_by(end) for item in items]
    rows = [item.row() for item in observed]
    active: list[Opportunity] = []
    overlap = 0
    for item in sorted(items, key=lambda row: row.candidate.request):
        active = [other for other in active if other.label.expires > item.candidate.request]
        overlap += len(active)
        active.append(item)
    return {
        **summarize(rows, len(items)),
        "resolution": resolution_counts(items, end),
        "calendar": calendar(start, end, [item.candidate.request for item in items]),
        "per_24h": len(items) * DAY / (end - start),
        "overlap_pairs": overlap,
        "time_blocks": uncertainty(observed) if blocks else None,
    }


def probability_quality(probabilities: list[float], outcomes: list[int]) -> dict[str, object]:
    if len(probabilities) != len(outcomes):
        raise ValueError("Probability labels mismatch")
    if not outcomes:
        return {"n": 0, "brier": None, "log_loss": None, "bins": [], "ece": None}
    groups: dict[int, list[tuple[float, int]]] = defaultdict(list)
    for p, y in zip(probabilities, outcomes, strict=True):
        groups[min(9, int(p * 10))].append((clamp(p), y))
    bins = [
        {
            "lower": i / 10,
            "upper": (i + 1) / 10,
            "n": len(values),
            "prediction": mean(p for p, _ in values),
            "hit": mean(y for _, y in values),
            "coverage": len(values) / len(outcomes),
        }
        for i, values in sorted(groups.items())
    ]
    return {
        "n": len(outcomes),
        "brier": mean((p - y) ** 2 for p, y in zip(probabilities, outcomes, strict=True)),
        "log_loss": -mean(
            y * log(clamp(p)) + (1 - y) * log(1 - clamp(p))
            for p, y in zip(probabilities, outcomes, strict=True)
        ),
        "bins": bins,
        "ece": sum(
            abs(mean(p for p, _ in values) - mean(y for _, y in values))
            * len(values)
            / len(outcomes)
            for values in groups.values()
        ),
        "nonempty_bins": len(groups),
        "sample_warning": len(outcomes) < 100
        or any(len(values) < 30 for values in groups.values()),
        "monotonic_observed_rates": all(
            mean(y for _, y in groups[a]) <= mean(y for _, y in groups[b])
            for a, b in zip(sorted(groups), sorted(groups)[1:], strict=False)
        )
        if len(groups) > 1
        else None,
    }


def correlation(x: list[float], y: list[float]) -> float | None:
    if len(x) < 2:
        return None
    a, b = mean(x), mean(y)
    den = sqrt(sum((v - a) ** 2 for v in x) * sum((v - b) ** 2 for v in y))
    return sum((u - a) * (v - b) for u, v in zip(x, y, strict=True)) / den if den else None


def evidence_analysis(items: list[Opportunity], train_end: int, end: int) -> dict[str, object]:
    start = min(item.candidate.request for item in items)
    scopes: dict[str, list[Opportunity]] = {"all": items}
    scopes.update(
        {
            "strong": [o for o in items if o.candidate.evidence.get("strong")],
            "ordinary": [o for o in items if not o.candidate.evidence.get("strong")],
            "training_period": [o for o in items if o.candidate.request < train_end],
            "later_period": [o for o in items if o.candidate.request >= train_end],
        }
    )
    for market in ("BTCUSDT/10", "BTCUSDT/30", "ETHUSDT/10", "ETHUSDT/30"):
        scopes[market] = [
            o for o in items if f"{o.candidate.symbol}/{o.candidate.horizon}" == market
        ]
    for month in sorted({day_name(o.candidate.request)[:7] for o in items}):
        scopes[month] = [o for o in items if day_name(o.candidate.request).startswith(month)]
    for regime in sorted({str(o.candidate.regime) for o in items}):
        scopes[f"regime/{regime}"] = [o for o in items if str(o.candidate.regime) == regime]
    score_groups: dict[str, object] = {}
    for low, high in ((75, 79), (80, 84), (85, 89), (90, 94), (95, 100)):
        group = [
            o for o in items if o.candidate.score is not None and low <= o.candidate.score <= high
        ]
        score_groups[f"{low}-{high}"] = {
            "all": stats(group, start, end, blocks=True),
            "scopes": {
                name: summarize(
                    [o.observed_by(end).row() for o in rows if o in group],
                    sum(o in group for o in rows),
                )
                for name, rows in scopes.items()
                if name != "all"
            },
            "regimes": {
                str(regime): summarize(
                    [o.observed_by(end).row() for o in group if o.candidate.regime == regime],
                    sum(o.candidate.regime == regime for o in group),
                )
                for regime in sorted({str(o.candidate.regime) for o in items})
            },
        }
    evidence: dict[str, object] = {}
    for key in EVIDENCE:
        evidence[key] = {
            name: {
                str(value): summarize(
                    [
                        o.observed_by(end).row()
                        for o in rows
                        if o.candidate.evidence.get(key) == value
                    ],
                    sum(o.candidate.evidence.get(key) == value for o in rows),
                )
                for value in (True, False, None)
            }
            for name, rows in scopes.items()
        }
    continuous: dict[str, object] = {}
    for key in CONTINUOUS:
        values = sorted(
            o.candidate.features[key]
            for o in items
            if o.candidate.request < train_end and key in o.candidate.features
        )
        cuts = [values[int((len(values) - 1) * q)] for q in (0.25, 0.5, 0.75)] if values else []
        continuous[key] = {
            "training_quartile_cuts": cuts,
            "missing": {
                name: summarize(
                    [o.observed_by(end).row() for o in rows if key not in o.candidate.features],
                    sum(key not in o.candidate.features for o in rows),
                )
                for name, rows in scopes.items()
            },
            "scopes": {
                name: {
                    str(bucket): summarize(
                        [
                            o.observed_by(end).row()
                            for o in rows
                            if key in o.candidate.features
                            and sum(o.candidate.features[key] > cut for cut in cuts) == bucket
                        ],
                        sum(
                            key in o.candidate.features
                            and sum(o.candidate.features[key] > cut for cut in cuts) == bucket
                            for o in rows
                        ),
                    )
                    for bucket in range(4)
                }
                for name, rows in scopes.items()
            },
        }
    associations: list[dict[str, object]] = []
    names = (*EVIDENCE, *CONTINUOUS)
    for i, first in enumerate(names):
        for second in names[i + 1 :]:
            pairs = [
                (a, b)
                for o in items
                if (a := o.candidate.evidence.get(first, o.candidate.features.get(first)))
                is not None
                and (b := o.candidate.evidence.get(second, o.candidate.features.get(second)))
                is not None
            ]
            associations.append(
                {
                    "a": first,
                    "b": second,
                    "n": len(pairs),
                    "pearson": correlation(
                        [float(a) for a, _ in pairs], [float(b) for _, b in pairs]
                    ),
                }
            )
    directional = [o for o in items if o.label.result in ("win", "loss")]
    return {
        "scores": score_groups,
        "evidence": evidence,
        "continuous": continuous,
        "feature_correlations": associations,
        "score_result_correlation": correlation(
            [float(o.candidate.score or 0) for o in directional],
            [float(o.label.result == "win") for o in directional],
        ),
        "scope_counts": dict(Counter({name: len(rows) for name, rows in scopes.items()})),
        "causal_effect": "univariate_associations_only_not_confirmed_incremental_value",
    }
