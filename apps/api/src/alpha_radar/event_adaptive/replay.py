from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from heapq import heappop, heappush
from statistics import median
from typing import Literal

from alpha_radar.event_contracts.shadow_rules import MISSING_AFTER
from alpha_radar.event_precision.metrics import ResultRow, summarize
from alpha_radar.event_precision_v3.analysis import absolute_interval
from alpha_radar.event_simulator.rules import CENT, cash_result, stake_for
from alpha_radar.event_simulator.schemas import SimulationSettings
from alpha_radar.event_trend.data import Candle
from alpha_radar.event_trend.pricing import Label, proxy_label
from alpha_radar.event_trend.strategy import Direction

MINUTE = 60_000
DAY = 1_440 * MINUTE
MISSING_AFTER_MS = MISSING_AFTER // timedelta(milliseconds=1)
ZERO = Decimal(0)
PRIORITY = {"signal": 0, "pullback": 1, "range": 2, "core": 3}
Risk = Literal["original", "one_direction", "cross_symbol", "direction_budget"]
Recovery = Literal["off", "fixed", "shared", "independent"]
Horizon = Literal[10, 30]


@dataclass(frozen=True, slots=True)
class Candidate:
    identity: str
    strategy: str
    symbol: str
    horizon: Horizon
    side: Direction
    confirmed: int
    request: int
    valid_until: int
    source: str
    score: int | None = None
    regime: str | None = None
    evidence: dict[str, bool] = field(default_factory=dict[str, bool])
    features: dict[str, float] = field(default_factory=dict[str, float])
    production_reason: str | None = None
    generated: int | None = None


@dataclass(frozen=True, slots=True)
class Opportunity:
    candidate: Candidate
    label: Label
    missing_at: int | None = None
    pending_at_snapshot: bool = False
    expired_proxy_entry: bool = False

    def observed_by(self, cutoff: int) -> Opportunity:
        if self.label.known < cutoff:
            return self
        return replace(
            self,
            label=replace(self.label, result="unverified", opening=None, ending=None),
            missing_at=None,
        )

    def resolution(self, cutoff: int) -> str:
        if self.expired_proxy_entry:
            return "expired_proxy_entry"
        if self.pending_at_snapshot:
            return "pending"
        if self.label.known >= cutoff:
            return "right_censored"
        if self.missing_at is not None:
            return "research_void" if self.missing_at < cutoff else "right_censored"
        return "unverifiable" if self.label.result == "unverified" else self.label.result

    def row(self) -> ResultRow:
        c = self.candidate
        return ResultRow(
            c.identity, c.request, c.valid_until, c.symbol, c.horizon, c.side, self.label
        )


def common_label(c: Candidate, index: dict[int, Candle], cutoff: int) -> Opportunity:
    label = proxy_label(index, c.request, c.horizon, c.side)
    if label.opened >= c.valid_until:
        return Opportunity(
            c,
            replace(label, result="unverified", opening=None, ending=None),
            expired_proxy_entry=True,
        )
    missing_at = label.expires + MISSING_AFTER_MS if label.result == "unverified" else None
    return Opportunity(c, label, missing_at=missing_at).observed_by(cutoff)


def resolution_counts(items: list[Opportunity], cutoff: int) -> dict[str, int]:
    census: Counter[str] = Counter(item.resolution(cutoff) for item in items)
    return {
        status: census[status]
        for status in (
            "win",
            "loss",
            "tie",
            "research_void",
            "unverifiable",
            "pending",
            "right_censored",
            "expired_proxy_entry",
        )
    } | {
        "observed_equal_prices": sum(
            item.label.known < cutoff
            and item.label.opening is not None
            and item.label.opening == item.label.ending
            for item in items
        ),
    }


def eligibility(c: Candidate, name: str) -> str:
    if not c.confirmed <= c.request < c.valid_until:
        return "expired"
    if c.strategy != "signal":
        return "eligible"
    if c.score is None:
        return "unknown_score"
    if name in ("regular", "regular_structure"):
        if not 75 <= c.score < 85:
            return "not_regular"
        if name == "regular_structure" and not all(
            c.evidence.get(flag) is True for flag in ("failed_breakout", "momentum_deceleration")
        ):
            return "regular_structure"
        return "eligible"
    if c.score < 85 or c.evidence.get("strong") is not True:
        return "not_strong"
    if name == "F1":
        side = 1 if c.side == "higher" else -1
        slope = c.features.get("context_ema_slope_atr")
        spread = c.features.get("context_ema_spread_atr")
        if slope is None or spread is None or "acceleration" not in c.evidence:
            return "unknown_evidence"
        if c.evidence["acceleration"] or (slope * side <= -0.35 and spread * side <= -0.75):
            return "acceleration"
    if name == "F2" and not (c.evidence.get("near_structure") or c.evidence.get("failed_breakout")):
        return "structure"
    if name == "F3":
        vwap = c.features.get("vwap_distance_atr")
        impulse = c.features.get("impulse_atr")
        if vwap is None or impulse is None:
            return "unknown_evidence"
        if vwap > 3 or impulse > 4:
            return "entry_location"
    return "eligible"


def order(c: Candidate) -> tuple[int, int, str, int, int, str]:
    return c.request, PRIORITY[c.strategy], c.symbol, c.horizon, c.confirmed, c.identity


def pool(
    items: list[Opportunity], name: str = "F0", *, route: bool = False, dedup: bool = True
) -> tuple[list[Opportunity], dict[str, str]]:
    accepted: list[Opportunity] = []
    decisions: dict[str, str] = {}
    previous: dict[tuple[str, int], Candidate] = {}
    for item in sorted(items, key=lambda item: order(item.candidate)):
        c = item.candidate
        reason = eligibility(c, name)
        if (
            reason == "eligible"
            and route
            and c.strategy == "signal"
            and c.regime not in ("reversal", "ranging")
        ):
            reason = "regime_route"
        key = (c.symbol, c.horizon)
        prior = previous.get(key)
        if reason == "eligible" and dedup and prior and c.request < prior.valid_until:
            reason = "duplicate" if c.side == prior.side else "direction_conflict"
        decisions[c.identity] = reason
        if reason == "eligible":
            accepted.append(item)
            previous[key] = c
    return accepted, decisions


@dataclass(slots=True)
class Block:
    losses: int = 0
    blocked: bool = False
    started: int | None = None
    restored: int | None = None
    shadow: bool = False


@dataclass(slots=True)
class Position:
    item: Opportunity
    opened: int
    stake: Decimal
    shadow: bool
    scope: str


def day_name(at: int) -> str:
    return (datetime.fromtimestamp(at / 1000, UTC) + timedelta(hours=8)).date().isoformat()


def calendar(start: int, end: int, times: list[int]) -> dict[str, object]:
    first = (start + 8 * 60 * MINUTE) // DAY
    last = (end - 1 + 8 * 60 * MINUTE) // DAY
    daily = {day_name(day * DAY - 8 * 60 * MINUTE): 0 for day in range(first, last + 1)}
    for at in times:
        if start <= at < end:
            daily[day_name(at)] += 1
    n = len(daily)
    complete = {
        day_name(left): daily[day_name(left)]
        for day in range(first, last + 1)
        if start <= (left := day * DAY - 8 * 60 * MINUTE) and left + DAY <= end
    }
    return {
        "days": n,
        "per_day": sum(daily.values()) / n,
        "median_per_day": median(daily.values()),
        "coverage": sum(value > 0 for value in daily.values()) / n,
        "zero_dates": [key for key, value in daily.items() if value == 0],
        "at_least": {i: sum(value >= i for value in daily.values()) / n for i in (3, 5, 8)},
        "per_week_equivalent": 7 * sum(daily.values()) / n,
        "per_month_equivalent": 30 * sum(daily.values()) / n,
        "daily": daily,
        "complete_days": len(complete),
        "complete_day_coverage": (
            sum(value > 0 for value in complete.values()) / len(complete) if complete else None
        ),
        "complete_day_per_day": sum(complete.values()) / len(complete) if complete else None,
    }


def describe(items: list[Opportunity], start: int, end: int) -> dict[str, object]:
    rows = [item.observed_by(end).row() for item in items]
    months: dict[str, list[ResultRow]] = defaultdict(list)
    for row in rows:
        months[day_name(row.request)[:7]].append(row)
    return {
        **summarize(rows, len(items)),
        "resolution": resolution_counts(items, end),
        "weekly_bootstrap": absolute_interval(rows),
        "opportunity_days": calendar(start, end, [row.request for row in rows]),
        "months": {month: summarize(group, len(group)) for month, group in sorted(months.items())},
    }


def replay(
    items: list[Opportunity],
    start: int,
    end: int,
    settings: SimulationSettings,
    risk: Risk = "original",
    recovery: Recovery = "off",
    *,
    production_clock: bool = False,
    legacy_order: bool = False,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    balance = peak = day_start = settings.starting_bankroll
    utc_day = start // DAY
    active: dict[str, Position] = {}
    pending: list[tuple[int, int, str]] = []
    blocks: dict[str, Block] = defaultdict(Block)
    decisions: dict[str, dict[str, object]] = {}
    normal: list[Position] = []
    shadows: list[Opportunity] = []
    settled: Counter[str] = Counter()
    wins = losses = turnover = drawdown = ZERO
    streak = longest = pairs = same_side_cross_symbol = 0
    cooldown_until = -1

    def advance_day(at: int) -> None:
        nonlocal utc_day, day_start
        if at // DAY > utc_day:
            utc_day, day_start = at // DAY, balance

    def settle(through: int) -> None:
        nonlocal balance, peak, drawdown, wins, losses, turnover
        nonlocal streak, longest, cooldown_until
        while pending and pending[0][0] <= through:
            at, _, identity = heappop(pending)
            advance_day(at)
            pos = active.pop(identity)
            block = blocks[pos.scope]
            label = pos.item.label.result
            record = decisions[identity]
            if label == "unverified":
                if at != pos.item.missing_at:
                    raise ValueError("Unverified position released without a deadline")
                record.update(released_at=at, outcome="research_void", pnl=ZERO)
                outcome, pnl = "research_void", ZERO
            else:
                payout = (
                    settings.payout_10m if pos.item.candidate.horizon == 10 else settings.payout_30m
                )
                outcome = label
                _, pnl = cash_result(pos.stake, payout, "void" if label == "tie" else label)
                record.update(settled=at, outcome=outcome, pnl=pnl)
            if pos.shadow:
                block.shadow = False
                if outcome == "win":
                    block.blocked, block.started, block.losses, block.restored = False, None, 0, at
            else:
                balance += pnl
                peak = max(peak, balance)
                drawdown = max(drawdown, (peak - balance) / peak)
                if outcome != "research_void":
                    turnover += pos.stake
                wins += max(pnl, ZERO)
                losses += max(-pnl, ZERO)
                settled[outcome] += 1
                record["balance"] = balance
                if outcome == "win":
                    streak = block.losses = 0
                if outcome == "loss":
                    streak += 1
                    longest = max(longest, streak)
                    if recovery != "fixed" or at >= cooldown_until:
                        block.losses += 1
                    if recovery == "fixed" and block.losses >= settings.max_consecutive_losses:
                        cooldown_until = at + settings.cooldown_minutes * MINUTE
                        block.losses = 0
                    if recovery in ("shared", "independent") and block.losses >= 2:
                        block.blocked = True
                if (
                    block.blocked
                    and block.started is None
                    and not any(p.scope == pos.scope and not p.shadow for p in active.values())
                ):
                    block.started = at

    ordered = sorted(
        items,
        key=lambda item: (
            (item.candidate.request, 0, "", 0, 0, item.candidate.identity)
            if legacy_order
            else order(item.candidate)
        ),
    )
    for item in ordered:
        c = item.candidate
        if not start <= c.request < end:
            continue
        settle(c.request)
        advance_day(c.request)
        scope = c.strategy if recovery == "independent" else "all"
        block = blocks[scope]
        open_normal = [p for p in active.values() if not p.shadow]
        reserved = sum((p.stake for p in open_normal), ZERO)
        stake = stake_for(settings, balance)
        budget = day_start * settings.max_daily_loss_percent / 100 + min(ZERO, balance - day_start)
        same = [p for p in open_normal if p.item.candidate.side == c.side]
        generated = c.confirmed if c.generated is None else c.generated
        reason = "opened"
        if item.expired_proxy_entry:
            reason = "expired_proxy_entry"
        elif production_clock and c.production_reason in ("simulation_paused", "invalid_signal"):
            reason = c.production_reason
        elif c.symbol not in settings.markets or c.horizon not in settings.horizons:
            reason = "market_disabled"
        elif c.request < cooldown_until:
            reason = "cooldown"
        elif block.restored is not None and generated <= block.restored:
            reason = "predates_recovery"
        elif block.blocked:
            if block.started is None:
                reason = "draining"
            elif generated <= block.started:
                reason = "predates_shadow"
            elif block.shadow:
                reason = "shadow_busy"
            elif stake < CENT or stake > balance - reserved:
                reason = "insufficient_bankroll"
            else:
                reason = "shadow"
        elif any(
            (p.item.candidate.symbol, p.item.candidate.horizon) == (c.symbol, c.horizon)
            for p in open_normal
        ):
            reason = "existing_active_bet"
        elif len(open_normal) >= settings.max_active_bets:
            reason = "max_active"
        elif stake < CENT or stake > balance - reserved:
            reason = "insufficient_bankroll"
        elif stake + reserved > budget:
            reason = "daily_loss_limit"
        elif risk == "one_direction" and same:
            reason = "same_direction"
        elif risk == "cross_symbol" and any(p.item.candidate.symbol != c.symbol for p in same):
            reason = "cross_symbol_direction"
        elif risk == "direction_budget" and stake + sum(
            (p.stake for p in same), ZERO
        ) > balance * Decimal(".02"):
            reason = "direction_budget"
        record: dict[str, object] = {"identity": c.identity, "decision": reason, "at": c.request}
        decisions[c.identity] = record
        if reason not in ("opened", "shadow"):
            continue
        pos = Position(item, c.request, stake, reason == "shadow", scope)
        active[c.identity] = pos
        record["stake"] = stake
        release = item.missing_at if item.label.result == "unverified" else item.label.known
        if release is not None and c.request < release < end:
            heappush(pending, (release, item.label.expires, c.identity))
        if pos.shadow:
            shadows.append(item)
            block.shadow = True
        else:
            normal.append(pos)
            pairs += len(open_normal)
            same_side_cross_symbol += sum(p.item.candidate.symbol != c.symbol for p in same)
    settle(end - 1)
    for identity, pos in active.items():
        decisions[identity]["resolution"] = pos.item.resolution(end)
    counts = settled["win"] + settled["loss"]
    return {
        "normal": len(normal),
        "settled": dict(settled),
        "resolution": {
            "normal": resolution_counts([p.item for p in normal], end),
            "shadow": resolution_counts(shadows, end),
        },
        "pending": sum(not p.shadow for p in active.values()),
        "hit": settled["win"] / counts if counts else None,
        "equity": balance,
        "pnl": balance - settings.starting_bankroll,
        "unit_return": (wins - losses) / turnover if turnover else None,
        "pnl_per_day": (balance - settings.starting_bankroll) * DAY / (end - start),
        "profit_factor": wins / losses if losses else None,
        "drawdown": drawdown,
        "longest_loss": longest,
        "exposure_pairs": pairs,
        "cross_symbol_same_side_pairs": same_side_cross_symbol,
        "shadow": len(shadows),
        "pending_shadow": sum(p.shadow for p in active.values()),
        "reasons": dict(Counter(str(row["decision"]) for row in decisions.values())),
        "normal_days": calendar(start, end, [p.opened for p in normal]),
    }, list(decisions.values())
