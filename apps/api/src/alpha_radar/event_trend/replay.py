from __future__ import annotations

import argparse
import gzip
import json
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal
from heapq import heappop, heappush
from math import sqrt
from pathlib import Path
from typing import Literal, TextIO

from alpha_radar.event_simulator.rules import cash_result
from alpha_radar.event_trend.data import SYMBOLS, VERSION, coverage, inputs, research_months
from alpha_radar.event_trend.pricing import FIDELITY, Label, Result, proxy_label
from alpha_radar.event_trend.strategy import HORIZONS, THRESHOLDS, Candidate, Study

Variant = Literal["pullback", "breakout", "combined"]
Mode = Literal["unfiltered", "bankroll", "shadow"]
MULTIPLIERS = tuple(map(Decimal, ("1.70", "1.75", "1.80", "1.85", "1.90")))
INITIAL = Decimal("10000")
CENT = Decimal(".01")
DAY = 86_400_000


def millis(date: str) -> int:
    return int(datetime.fromisoformat(date).replace(tzinfo=UTC).timestamp() * 1000)


SPLITS = {
    "development": (millis("2026-07-08"), millis("2026-09-15")),
    "selection": (millis("2026-09-15"), millis("2026-10-15")),
    "holdout": (millis("2026-10-15"), millis("2026-12-01")),
}


@dataclass(frozen=True, slots=True)
class Opportunity:
    signal: Candidate
    label: Label


@dataclass(frozen=True, slots=True)
class Bet:
    opportunity: Opportunity
    stake: Decimal
    shadow: bool
    recovery: int | None


def select(
    candidates: list[Opportunity],
    start: int,
    end: int,
    threshold: int,
    shape: Variant,
) -> list[Opportunity]:
    chosen: list[Opportunity] = []
    seen: set[str] = set()
    for item in candidates:
        signal = item.signal
        if (
            signal.score < threshold
            or (shape != "combined" and signal.shape != shape)
            or signal.id in seen
        ):
            continue
        seen.add(signal.id)
        if start <= signal.generated < end and item.label.known < end:
            chosen.append(item)
    return chosen


def wilson(wins: int, losses: int) -> tuple[float, float] | None:
    n = wins + losses
    if n == 0:
        return None
    z = 1.95996398454
    p = wins / n
    denominator = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denominator
    half = z * sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denominator
    return max(0.0, center - half), min(1.0, center + half)


def pnl_for(stake: Decimal, multiplier: Decimal, outcome: Result) -> Decimal:
    return cash_result(stake, multiplier, outcome if outcome in ("win", "loss") else "void")[1]


def simulate(
    opportunities: list[Opportunity],
    mode: Mode,
    multiplier: Decimal,
    trace: TextIO | None = None,
    *,
    scenario: str = "",
) -> dict[str, object]:
    balance = peak = day_start = INITIAL
    day = -1
    drawdown = Decimal(0)
    losses_in_row = longest = 0
    blocked = False
    shadow_after = -1
    recovery_start = -1
    recovered: dict[int, list[str]] = {}
    orders: list[tuple[int, int, Bet]] = []
    counts: Counter[str] = Counter()
    shadow_counts: Counter[str] = Counter()
    decisions: Counter[str] = Counter()
    age_in_market = 0
    exposure_start: int | None = None
    normal_open = 0
    won = lost = turnover = Decimal(0)

    def emit(bet: Bet | None, item: Opportunity, at: int, action: str) -> None:
        if trace:
            trace.write(
                json.dumps(
                    {
                        "scenario": scenario,
                        "at": at,
                        "action": action,
                        "id": item.signal.id,
                        "balance": str(balance),
                        "stake": str(bet.stake) if bet else None,
                        "shadow": bet.shadow if bet else None,
                        "outcome": (item.label.result if action == "settled" else None),
                        "recovery_blocked": blocked,
                        "recovery_started_at": (recovery_start if recovery_start >= 0 else None),
                        "normal_loss_streak": losses_in_row,
                        "reserved": str(
                            sum(pending.stake for _, _, pending in orders if not pending.shadow)
                        ),
                    }
                )
                + "\n"
            )

    def roll(at: int) -> None:
        nonlocal day, day_start
        if day != at // DAY:
            day, day_start = at // DAY, balance

    def settle(up_to: int) -> None:
        nonlocal balance, peak, drawdown, losses_in_row, longest, blocked, shadow_after
        nonlocal recovery_start, won, lost, turnover, normal_open, exposure_start, age_in_market
        while orders and orders[0][0] <= up_to:
            known, _, bet = heappop(orders)
            roll(known)
            outcome = bet.opportunity.label.result
            if bet.shadow:
                shadow_counts[outcome] += 1
                if outcome == "win":
                    blocked = False
                    losses_in_row = 0
                    recovery_start = known
                    recovered[known] = []
            else:
                normal_open -= 1
                if normal_open == 0 and exposure_start is not None:
                    age_in_market += known - exposure_start
                    exposure_start = None
                counts[outcome] += 1
                if outcome != "unverified":
                    turnover += bet.stake
                pnl = pnl_for(bet.stake, multiplier, outcome)
                balance += pnl
                won += max(pnl, Decimal(0))
                lost -= min(pnl, Decimal(0))
                peak = max(peak, balance)
                drawdown = max(drawdown, (peak - balance) / peak)
                if bet.recovery is not None and len(recovered[bet.recovery]) < 3:
                    recovered[bet.recovery].append(outcome)
                if outcome == "win":
                    losses_in_row = 0
                elif outcome == "loss":
                    losses_in_row += 1
                    longest = max(longest, losses_in_row)
                    if mode == "shadow" and losses_in_row >= 2:
                        blocked = True
                        recovery_start = -1
                if blocked and normal_open == 0:
                    shadow_after = known
            emit(bet, bet.opportunity, known, "settled")

    for index, item in enumerate(opportunities):
        signal = item.signal
        now = signal.generated
        settle(now)
        roll(now)
        stake = CENT * 100 if mode == "unfiltered" else (balance / 100).quantize(CENT, ROUND_DOWN)
        reserved = sum((bet.stake for _, _, bet in orders if not bet.shadow), Decimal(0))
        budget = day_start * Decimal(".05") + min(Decimal(0), balance - day_start)
        reason: str | None = None
        if mode != "unfiltered":
            if mode == "shadow" and blocked and (normal_open or signal.generated <= shadow_after):
                reason = "draining_or_predates_shadow"
            elif mode == "shadow" and not blocked and signal.generated <= recovery_start:
                reason = "predates_recovery"
            elif mode == "shadow" and blocked and orders:
                reason = "shadow_pending"
            elif not blocked and any(
                bet.opportunity.signal.symbol == signal.symbol
                and bet.opportunity.signal.horizon == signal.horizon
                for _, _, bet in orders
            ):
                reason = "market_horizon_pending"
            elif normal_open >= 4:
                reason = "max_active"
            elif stake < CENT or stake + reserved > balance:
                reason = "bankroll"
            elif not blocked and budget < stake + reserved:
                reason = "daily_loss"
        if reason:
            decisions[reason] += 1
            emit(None, item, now, reason)
            continue
        is_shadow = mode == "shadow" and blocked
        bet = Bet(item, stake, is_shadow, recovery_start if recovery_start >= 0 else None)
        heappush(orders, (item.label.known, index, bet))
        if not is_shadow:
            if normal_open == 0:
                exposure_start = now
            normal_open += 1
        decisions["shadow" if is_shadow else "normal"] += 1
        emit(bet, item, now, "accepted")

    settle(2**63 - 1)
    wins, losses = counts["win"], counts["loss"]
    valid = wins + losses + counts["tie"]
    ordered = sum(counts.values())
    net = balance - INITIAL
    first = [rows[0] for rows in recovered.values() if rows]
    return {
        "signals": len(opportunities),
        "decisions": dict(decisions),
        "normal": dict(counts),
        "shadow": dict(shadow_counts),
        "valid": valid,
        "coverage": valid / ordered if ordered else None,
        "hit_rate": wins / (wins + losses) if wins + losses else None,
        "wilson95": wilson(wins, losses),
        "net": net,
        "return": net / INITIAL,
        "stake_roi": net / turnover if turnover else None,
        "profit_factor": won / lost if lost else None,
        "drawdown": drawdown,
        "longest_losses": longest,
        "average": net / valid if valid else None,
        "exposure_ms": age_in_market,
        "recovered": len(recovered),
        "first_recovery_outcomes": dict(Counter(first)),
        "first_three_recovery_outcomes": dict(
            Counter(outcome for rows in recovered.values() for outcome in rows)
        ),
        "complete_recovery_triples": sum(len(rows) == 3 for rows in recovered.values()),
    }


def run(archive: Path, output: Path) -> None:
    data = inputs(archive, research_months())
    output.mkdir(parents=True, exist_ok=True)
    start, end = SPLITS["development"][0], SPLITS["holdout"][1]
    candidates: list[Opportunity] = []
    for symbol in SYMBOLS:
        study = Study(symbol, data)
        minute = {row.start: row for row in data["indexPriceKlines", symbol, "1m"].candles}
        for horizon in HORIZONS:
            candidates.extend(
                Opportunity(
                    signal, proxy_label(minute, signal.generated, horizon, signal.direction)
                )
                for signal in study.candidates(horizon, start, end)
            )
    candidates.sort(
        key=lambda item: (
            item.signal.generated,
            item.signal.symbol,
            item.signal.horizon,
            -item.signal.score,
            item.signal.shape,
        )
    )
    groups = {
        f"{symbol}:{horizon}": [
            item
            for item in candidates
            if item.signal.symbol == symbol and item.signal.horizon == horizon
        ]
        for symbol in SYMBOLS
        for horizon in HORIZONS
    }
    groups["combined"] = candidates
    with gzip.open(output / "candidates.ndjson.gz", "wt", encoding="utf-8") as stream:
        for item in candidates:
            stream.write(json.dumps({"id": item.signal.id, **asdict(item)}, default=str) + "\n")
    results: list[dict[str, object]] = []
    variants: tuple[Variant, ...] = ("pullback", "breakout", "combined")
    modes: tuple[Mode, ...] = ("unfiltered", "bankroll", "shadow")
    with gzip.open(output / "decisions.ndjson.gz", "wt", encoding="utf-8") as stream:
        for split, (a, b) in SPLITS.items():
            for group, items in groups.items():
                for threshold in THRESHOLDS:
                    for variant in variants:
                        opportunities = select(items, a, b, threshold, variant)
                        for mode in modes:
                            for multiplier in MULTIPLIERS:
                                name = f"{split}:{group}:{threshold}:{variant}:{mode}:{multiplier}"
                                results.append(
                                    {
                                        "scenario": name,
                                        "split": split,
                                        "group": group,
                                        "threshold": threshold,
                                        "shape": variant,
                                        "mode": mode,
                                        "multiplier": multiplier,
                                        **simulate(
                                            opportunities,
                                            mode,
                                            multiplier,
                                            stream if multiplier == Decimal("1.80") else None,
                                            scenario=name,
                                        ),
                                    }
                                )
    (output / "report.json").write_text(
        json.dumps(
            {
                "version": VERSION,
                "fidelity": FIDELITY,
                "grade": "C",
                "macro_history": "unavailable_to_replay",
                "splits_ms": SPLITS,
                "coverage": [coverage(series) for series in data.values()],
                "results": results,
            },
            default=str,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Read-only Event Trend V1 Grade C causal replay")
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    run(args.archive, args.output)
