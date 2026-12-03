from __future__ import annotations

import json
from bisect import bisect_left
from collections import Counter
from dataclasses import asdict, dataclass, fields
from decimal import Decimal
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING

from alpha_radar.event_trend.data import Candle
from alpha_radar.event_trend.pricing import Label, Result, proxy_label
from alpha_radar.event_trend.strategy import HORIZONS, Study

if TYPE_CHECKING:
    from alpha_radar.event_trend.replay import Opportunity

MINUTE = 60_000
EXTRA_MINUTE_DELAYS = (1, 2)


@dataclass(frozen=True, slots=True)
class PathMetrics:
    prior_5m_bps: float | None
    prior_30m_bps: float | None
    confirmation_to_entry_bps: float | None
    first_minute_bps: float | None
    halfway_bps: float | None
    expiry_bps: float | None
    favorable_excursion_bps: float | None
    adverse_excursion_bps: float | None
    breakout_extension_atr: float | None
    pullback_depth_atr: float | None
    episode_age_minutes: float
    direction_agreement: float
    volume_ratio: float


@dataclass(frozen=True, slots=True)
class Diagnostic:
    id: str
    symbol: str
    horizon: int
    shape: str
    direction: str
    score: int
    confirmed_at: int
    requested_at: int
    reference_expires_at: int
    opened_at: int
    expires_at: int
    known_at: int
    outcome: Result
    delayed: tuple[Label, ...]
    metrics: PathMetrics


def signed_bps(price: Decimal, reference: Decimal, direction: int) -> float:
    return float((price - reference) * (10_000 * direction) / reference)


def diagnose(item: Opportunity, study: Study, minute: dict[int, Candle]) -> Diagnostic:
    signal, label = item.signal, item.label
    horizon = HORIZONS[signal.horizon]
    direction = 1 if signal.direction == "higher" else -1
    frames = dict(signal.frames)
    trigger = frames[horizon.trigger]
    confirmation = minute.get(signal.confirmed - MINUTE)
    close = confirmation.close if confirmation else None
    trigger_index = bisect_left(study.times[horizon.trigger], signal.confirmed)
    prior = study.frames[horizon.trigger][trigger_index - 12 : trigger_index]
    extension, depth = None, None
    if len(prior) == 12:
        if signal.shape == "breakout":
            boundary = max(row.high if direction == 1 else -row.low for row in prior)
            extension = (trigger.close * direction - boundary) / trigger.atr
        else:
            touch = min(row.low if direction == 1 else -row.high for row in prior[-4:])
            previous = prior[-1]
            depth = (previous.ema20 * direction - touch) / previous.atr

    def before(minutes: int) -> float | None:
        row = minute.get(signal.confirmed - minutes * MINUTE)
        return signed_bps(close, row.open, direction) if row and close is not None else None

    def after(minutes: int) -> float | None:
        row = minute.get(label.opened + minutes * MINUTE)
        return signed_bps(row.open, label.opening, direction) if row and label.opening else None

    favorable, adverse = None, None
    if label.opening is not None and label.ending is not None:
        path = [minute.get(at) for at in range(label.opened, label.expires, MINUTE)]
        if all(path):
            high = max([label.ending, *(row.high for row in path if row is not None)])
            low = min([label.ending, *(row.low for row in path if row is not None)])
            favorable = signed_bps(high if direction == 1 else low, label.opening, direction)
            adverse = signed_bps(low if direction == 1 else high, label.opening, direction)

    metrics = PathMetrics(
        before(5),
        before(30),
        signed_bps(label.opening, close, direction) if label.opening and close else None,
        after(1),
        after(signal.horizon // 2),
        signed_bps(label.ending, label.opening, direction)
        if label.opening and label.ending
        else None,
        favorable,
        adverse,
        extension,
        depth,
        (signal.confirmed - signal.episode) / MINUTE,
        sum(frames[tf].trend == direction for tf in horizon.direction) / len(horizon.direction),
        signal.volume_ratio,
    )
    return Diagnostic(
        signal.id,
        signal.symbol,
        signal.horizon,
        signal.shape,
        signal.direction,
        signal.score,
        signal.confirmed,
        signal.generated,
        signal.expires,
        label.opened,
        label.expires,
        label.known,
        label.result,
        tuple(
            proxy_label(minute, signal.generated + delay * MINUTE, signal.horizon, signal.direction)
            for delay in EXTRA_MINUTE_DELAYS
        ),
        metrics,
    )


def summarize(rows: list[Diagnostic], end: int) -> dict[str, object]:
    settled = [row for row in rows if row.outcome != "unverified"]
    medians: dict[str, object] = {}
    for outcome in ("win", "loss", "tie"):
        cohort = [row for row in settled if row.outcome == outcome]
        metric_summary: dict[str, object] = {}
        for key in fields(PathMetrics):
            values = [
                float(value)
                for row in cohort
                if (value := getattr(row.metrics, key.name)) is not None
            ]
            metric_summary[key.name] = {
                "n": len(values),
                "median": median(values) if values else None,
            }
        medians[outcome] = {"n": len(cohort), "metrics": metric_summary}

    paired: dict[int, object] = {}
    for index, delay in enumerate(EXTRA_MINUTE_DELAYS):
        pairs = [
            (row.outcome, row.delayed[index].result)
            for row in settled
            if row.delayed[index].known < end and row.delayed[index].result != "unverified"
        ]
        paired[delay] = {
            "matched": len(pairs),
            "excluded": len(settled) - len(pairs),
            "transitions": dict(Counter(f"{before}_to_{after}" for before, after in pairs)),
        }
    buckets: dict[str, Counter[str]] = {"positive": Counter(), "nonpositive": Counter()}
    for row in settled:
        drift = row.metrics.confirmation_to_entry_bps
        if drift is not None:
            buckets["positive" if drift > 0 else "nonpositive"][row.outcome] += 1
    return {
        "opportunities": len(rows),
        "settled": len(settled),
        "requested_within_window": sum(row.requested_at < row.reference_expires_at for row in rows),
        "proxy_entry_at_or_after_window": sum(
            row.opened_at >= row.reference_expires_at for row in rows
        ),
        "request_to_proxy_entry_ms": sorted({row.opened_at - row.requested_at for row in rows}),
        "medians": medians,
        "confirmation_to_entry_signed_move": buckets,
        "paired_whole_minute_delay": paired,
    }


def write_report(
    output: Path,
    cohorts: dict[tuple[str, str, int, str], tuple[list[Diagnostic], int]],
) -> None:
    report = {
        f"{split}:{group}:{threshold}:{shape}": {
            "observation_end_exclusive_at": end,
            **summarize(rows, end),
            "opportunities_detail": [asdict(row) for row in rows],
        }
        for (split, group, threshold, shape), (rows, end) in cohorts.items()
    }
    (output / "diagnostics.json").write_text(
        json.dumps(report, default=str, indent=2) + "\n",
        encoding="utf-8",
    )
