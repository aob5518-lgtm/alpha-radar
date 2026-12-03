from __future__ import annotations

from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal
from random import Random
from typing import Literal

from alpha_radar.event_precision.config import DAY
from alpha_radar.event_precision.metrics import ResultRow, summarize
from alpha_radar.event_trend.pricing import Result
from alpha_radar.event_trend.replay import CENT, INITIAL, pnl_for

Mode = Literal["A", "B", "C", "D", "E"]
MODES: tuple[Mode, ...] = ("A", "B", "C", "D", "E")
BASE = Decimal("1.80")
SEED = 20261204


@dataclass(frozen=True, slots=True)
class Environment:
    available_at: int
    side: str


@dataclass(slots=True)
class Run:
    normal: list[ResultRow] = field(default_factory=list[ResultRow])
    shadow: list[ResultRow] = field(default_factory=list[ResultRow])
    skipped: list[ResultRow] = field(default_factory=list[ResultRow])
    decisions: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    episodes: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    followups: list[list[ResultRow]] = field(default_factory=list[list[ResultRow]])
    balance: Decimal = INITIAL
    stake_total: Decimal = Decimal(0)
    drawdown: Decimal = Decimal(0)
    longest_losses: int = 0
    blocked_ms: int = 0
    known_exposure_ms: int = 0
    price_exposure_ms: int = 0

    def report(self, total: int) -> dict[str, object]:
        net = self.balance - INITIAL
        return {
            "normal": summarize(self.normal, total, bootstrap=True),
            "shadow": summarize(self.shadow, total),
            "skipped": summarize(self.skipped, total),
            "net": net,
            "stake_total": self.stake_total,
            "stake_roi": net / self.stake_total if self.stake_total else None,
            "drawdown": self.drawdown,
            "longest_normal_losses": self.longest_losses,
            "blocked_ms": self.blocked_ms,
            "known_exposure_ms": self.known_exposure_ms,
            "price_exposure_ms": self.price_exposure_ms,
            "first": summarize([rows[0] for rows in self.followups if rows], len(self.followups)),
            "first_three": summarize(
                [row for rows in self.followups for row in rows], len(self.followups) * 3
            ),
            "complete_followups": sum(len(rows) == 3 for rows in self.followups),
            "recoveries": len(self.followups),
            "episodes": self.episodes,
            "skip_reasons": dict(
                Counter(str(item["action"]) for item in self.decisions if item["kind"] == "skip")
            ),
        }


def shadow_recovers(mode: Mode, results: deque[Result]) -> bool:
    if mode == "B":
        return list(results)[-1:] == ["win"]
    if mode == "C":
        return list(results)[-2:] == ["win", "win"]
    return mode == "D" and len(results) == 3 and results.count("win") >= 2


def simulate(
    rows: list[ResultRow],
    environment: list[Environment],
    mode: Mode,
    cutoff: int,
    *,
    trace: bool = True,
) -> Run:
    if any(not row.request < row.label.known < cutoff for row in rows):
        raise ValueError("Bankroll cohort requires in-window result availability after the request")
    run = Run()
    pending: tuple[ResultRow, Decimal, bool] | None = None
    blocked_at: int | None = None
    blocked_side: str | None = None
    last_recovered = -1
    follows: list[ResultRow] | None = None
    recent: deque[Result] = deque(maxlen=3)
    ledger_streak = risk_streak = 0
    day, day_start, peak = -1, INITIAL, INITIAL

    def record(
        kind: str, action: str, at: int, row: ResultRow | None = None, **extra: object
    ) -> None:
        if trace:
            run.decisions.append(
                {
                    "kind": kind,
                    "action": action,
                    "at": at,
                    "id": row.identity if row else None,
                    "balance": run.balance,
                    "normal_loss_streak": ledger_streak,
                    "risk_loss_streak": risk_streak,
                    **extra,
                }
            )

    def recover(at: int, why: str) -> None:
        nonlocal blocked_at, blocked_side, last_recovered, risk_streak, follows
        assert blocked_at is not None
        run.blocked_ms += at - blocked_at
        run.episodes.append(
            {"blocked_at": blocked_at, "side": blocked_side, "recovered_at": at, "reason": why}
        )
        blocked_at, blocked_side, last_recovered, risk_streak = None, None, at, 0
        recent.clear()
        follows = []
        run.followups.append(follows)
        record("risk", why, at)

    requests = {row.request: row for row in rows}
    if len(requests) != len(rows):
        raise ValueError("Expected one signal per request in each BTC 30m price-source cohort")
    context = {item.available_at: item for item in environment if mode == "E"}
    timeline = sorted(set(requests) | set(context) | {row.label.known for row in rows})
    for now in timeline:
        if now >= cutoff:
            break
        if now // DAY != day:
            day, day_start = now // DAY, run.balance
        if pending is not None and pending[0].label.known == now:
            order, stake, is_shadow = pending
            pending = None
            outcome = order.label.result
            if is_shadow:
                if outcome in ("win", "loss"):
                    recent.append(outcome)
                record("settle", "shadow", now, order, outcome=outcome, stake=stake)
                if outcome in ("win", "loss") and shadow_recovers(mode, recent):
                    recover(now, "shadow_qualified")
            else:
                if outcome != "unverified":
                    run.stake_total += stake
                run.balance += pnl_for(stake, BASE, outcome)
                peak = max(peak, run.balance)
                run.drawdown = max(run.drawdown, (peak - run.balance) / peak)
                if outcome == "win":
                    ledger_streak = risk_streak = 0
                elif outcome == "loss":
                    ledger_streak += 1
                    risk_streak += 1
                    run.longest_losses = max(run.longest_losses, ledger_streak)
                record("settle", "normal", now, order, outcome=outcome, stake=stake)
                if mode != "A" and risk_streak >= 2:
                    blocked_at, blocked_side, follows = now, order.side, None
                    record("risk", "two_normal_losses", now, order)

        observation = context.get(now)
        if (
            observation
            and blocked_at is not None
            and now > blocked_at
            and observation.side == blocked_side
        ):
            recover(now, "new_15m_context")

        row = requests.get(now)
        if row is None:
            continue
        shadow = blocked_at is not None and mode != "E"
        stake = (run.balance / 100).quantize(CENT, ROUND_DOWN)
        budget = day_start * Decimal(".05") + min(Decimal(0), run.balance - day_start)
        reason = None
        if pending is not None:
            reason = "shadow_pending" if pending[2] else "normal_pending"
        elif blocked_at is not None and (mode == "E" or now <= blocked_at):
            reason = "await_context" if mode == "E" else "predates_shadow"
        elif now <= last_recovered:
            reason = "predates_recovery"
        elif stake < CENT or stake > run.balance:
            reason = "bankroll"
        elif not shadow and budget < stake:
            reason = "daily_loss"
        if reason:
            run.skipped.append(row)
            record("skip", reason, now, row)
            continue
        if shadow:
            run.shadow.append(row)
        else:
            run.normal.append(row)
            run.known_exposure_ms += min(row.label.known, cutoff) - now
            run.price_exposure_ms += max(0, min(row.label.expires, cutoff) - row.label.opened)
            if follows is not None and len(follows) < 3:
                follows.append(row)
        pending = row, stake, shadow
        record("accept", "shadow" if shadow else "normal", now, row, stake=stake)
    if blocked_at is not None:
        run.blocked_ms += cutoff - blocked_at
        run.episodes.append({"blocked_at": blocked_at, "side": blocked_side, "recovered_at": None})
    return run


def stratum(row: ResultRow) -> tuple[str, int]:
    utc = datetime.fromtimestamp(row.request / 1000, UTC)
    return utc.strftime("%Y-%m"), utc.hour // 6


def random_controls(
    rows: list[ResultRow], target: Run, cutoff: int, *, draws: int = 250
) -> tuple[list[dict[str, object]], int]:
    grouped: dict[tuple[str, int], list[ResultRow]] = defaultdict(list)
    for row in rows:
        grouped[stratum(row)].append(row)
    quota = Counter(map(stratum, target.normal))
    generator = Random(SEED)
    results: list[dict[str, object]] = []
    attempts = 0
    while len(results) < draws and attempts < draws * 10:
        attempts += 1
        selected = [
            row
            for group, count in sorted(quota.items())
            for row in generator.sample(grouped[group], count)
        ]
        run = simulate(selected, [], "A", cutoff, trace=False)
        if len(run.normal) != len(selected):
            continue
        counts = Counter(row.label.result for row in selected)
        wins, losses = counts["win"], counts["loss"]
        results.append(
            {
                "ids": sorted(row.identity for row in selected),
                "outcomes": dict(counts),
                "hit": wins / (wins + losses) if wins + losses else None,
                "stake_roi": (run.balance - INITIAL) / run.stake_total if run.stake_total else None,
                "net": run.balance - INITIAL,
                "drawdown": run.drawdown,
                "longest_normal_losses": run.longest_losses,
                "price_exposure_ms": run.price_exposure_ms,
            }
        )
    return results, attempts
