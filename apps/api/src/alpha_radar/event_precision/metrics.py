from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from random import Random

from alpha_radar.event_precision.config import BLOCK_DAYS, BOOTSTRAP_DRAWS, DAY, MINUTE
from alpha_radar.event_trend.data import Candle
from alpha_radar.event_trend.pricing import Label
from alpha_radar.event_trend.replay import INITIAL, MULTIPLIERS, wilson


@dataclass(frozen=True, slots=True)
class ResultRow:
    identity: str
    request: int
    reference_expires: int
    symbol: str
    horizon: int
    side: str
    label: Label


def block_interval(rows: list[ResultRow]) -> tuple[float, float] | None:
    blocks: dict[int, Counter[str]] = defaultdict(Counter)
    for row in rows:
        if row.label.result in ("win", "loss"):
            blocks[row.request // (BLOCK_DAYS * DAY)][row.label.result] += 1
    if len(blocks) < 4:
        return None
    samples = [(count["win"], count["win"] + count["loss"]) for count in blocks.values()]
    generator = Random(904)
    estimates: list[float] = []
    for _ in range(BOOTSTRAP_DRAWS):
        selected = generator.choices(samples, k=len(samples))
        estimates.append(sum(win for win, _ in selected) / sum(n for _, n in selected))
    estimates.sort()
    return estimates[int(0.025 * BOOTSTRAP_DRAWS)], estimates[int(0.975 * BOOTSTRAP_DRAWS)]


def summarize(rows: list[ResultRow], total: int, *, bootstrap: bool = False) -> dict[str, object]:
    counts = Counter(row.label.result for row in rows)
    wins, losses, tie = counts["win"], counts["loss"], counts["tie"]
    directional = wins + losses
    valid = directional + tie
    unit_return = {
        str(multiplier): (wins * (multiplier - 1) - losses) / valid if valid else None
        for multiplier in MULTIPLIERS
    }
    balance = peak = INITIAL
    drawdown = Decimal(0)
    streak = longest = 0
    outcomes = {"win": Decimal(".80"), "loss": Decimal(-1)}
    for row in sorted(rows, key=lambda item: (item.label.known, item.request, item.identity)):
        balance += outcomes.get(row.label.result, Decimal(0))
        peak = max(peak, balance)
        drawdown = max(drawdown, (peak - balance) / peak)
        if row.label.result == "win":
            streak = 0
        elif row.label.result == "loss":
            streak += 1
            longest = max(streak, longest)
    return {
        "raw": total,
        "accepted": len(rows),
        "not_in_result_cohort": total - len(rows),
        "participation": len(rows) / total if total else None,
        "win": wins,
        "loss": losses,
        "tie": tie,
        "unverified": counts["unverified"],
        "settled": valid,
        "hit": wins / directional if directional else None,
        "settlement_coverage": valid / len(rows) if rows else None,
        "effective_coverage": valid / total if total else None,
        "tie_rate": tie / valid if valid else None,
        "unverified_rate": counts["unverified"] / len(rows) if rows else None,
        "wilson": wilson(wins, losses),
        "weekly_bootstrap": block_interval(rows) if bootstrap else None,
        "roi": unit_return,
        "profit_factor": Decimal(".80") * wins / losses if losses else None,
        "longest_losses": longest,
        "max_drawdown": drawdown,
        "proxy_at_or_after_reference_expiry": sum(
            row.label.opened >= row.reference_expires for row in rows
        ),
        "request_at_or_after_reference_expiry": sum(
            row.request >= row.reference_expires for row in rows
        ),
    }


def diagnostic(
    row: ResultRow, minute: dict[int, Candle], confirmed: int
) -> dict[str, float | None]:
    label = row.label
    sign = 1 if row.side == "higher" else -1
    before = minute.get(confirmed - MINUTE)
    opening = label.opening

    def bps(price: Decimal | None, baseline: Decimal | None) -> float | None:
        return float((price / baseline - 1) * 10_000 * sign) if baseline and price else None

    def opening_at(at: int) -> Decimal | None:
        candle = minute.get(at)
        return candle.open if candle else None

    path = [minute.get(at) for at in range(label.opened, label.expires, MINUTE)]
    highest, lowest = None, None
    if path and all(path) and label.ending is not None:
        highest = max(label.ending, max(candle.high for candle in path if candle))
        lowest = min(label.ending, min(candle.low for candle in path if candle))
    close = before.close if before else None
    return {
        "prior_5m_bps": bps(close, opening_at(confirmed - 5 * MINUTE)),
        "prior_30m_bps": bps(close, opening_at(confirmed - 30 * MINUTE)),
        "confirmation_to_proxy_bps": bps(opening, close),
        "after_1m_bps": bps(opening_at(label.opened + MINUTE), opening),
        "halfway_bps": bps(opening_at(label.opened + (row.horizon // 2) * MINUTE), opening),
        "expiry_bps": bps(label.ending, opening),
        "max_favorable_bps": bps(highest if sign == 1 else lowest, opening),
        "max_adverse_bps": bps(lowest if sign == 1 else highest, opening),
    }
