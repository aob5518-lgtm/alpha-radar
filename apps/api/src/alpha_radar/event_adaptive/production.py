from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from alpha_radar.event_contracts.shadow_rules import MISSING_AFTER
from alpha_radar.event_simulator.rules import RATIO, cash_result
from alpha_radar.event_simulator.schemas import SimulationSettings
from alpha_radar.event_trend.pricing import Label, Result
from alpha_radar.event_trend.strategy import Direction

from .replay import Candidate, Horizon, Opportunity, day_name


def ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


class Assessment(BaseModel):
    state: str
    direction: Direction
    score: int
    regime: str | None = None
    evidence: dict[str, bool]
    features: dict[str, float]


class Signal(BaseModel):
    id: str
    symbol: str
    horizon_minutes: Horizon
    direction: Direction
    score: int
    confirmed_at: datetime
    generated_at: datetime
    expires_at: datetime
    reference_price: Decimal
    settled_at: datetime | None
    settled_price: Decimal | None
    result: Literal["win", "loss", "missing", "pending"]
    assessment: Assessment


class Session(BaseModel):
    id: str
    status: str
    started_at: datetime
    current_bankroll: Decimal
    starting_bankroll: Decimal
    max_bankroll: Decimal
    max_drawdown: Decimal
    risk_loss_count: int
    day_start_bankroll: Decimal
    total_bets: int
    settled_bets: int
    settings_snapshot: SimulationSettings


class Bet(BaseModel):
    id: str
    simulation_session_id: str
    event_signal_id: str
    bet_created_at: datetime
    settled_at: datetime | None
    settlement_sequence: int | None
    status: Literal["active", "win", "loss", "void"]
    risk_version: str
    virtual_stake: Decimal
    payout_multiplier: Decimal
    gross_return: Decimal | None
    net_pnl: Decimal | None
    bankroll_before: Decimal | None
    bankroll_after: Decimal | None


class Decision(BaseModel):
    simulation_session_id: str
    event_signal_id: str
    decided_at: datetime
    reason: str


class Shadow(BaseModel):
    simulation_session_id: str
    event_signal_id: str
    created_at: datetime
    settled_at: datetime | None
    status: Literal["active", "win", "loss", "void"]
    hypothetical_stake: Decimal
    payout_multiplier: Decimal
    hypothetical_pnl: Decimal | None


class Episode(BaseModel):
    simulation_session_id: str
    triggered_at: datetime
    trigger_loss_count: int
    ended_at: datetime | None


class Snapshot(BaseModel):
    as_of: datetime
    sessions: list[Session]
    signals: list[Signal]
    bets: list[Bet]
    decisions: list[Decision]
    shadows: list[Shadow]
    episodes: list[Episode]


def signal_candidate(
    identity: str,
    symbol: str,
    horizon: Horizon,
    assessment: Assessment,
    confirmed: int,
    request: int,
    source: str,
    reason: str | None = None,
    generated: int | None = None,
) -> Candidate:
    return Candidate(
        identity,
        "signal",
        symbol,
        horizon,
        assessment.direction,
        confirmed,
        request,
        confirmed + 90_000,
        source,
        assessment.score,
        assessment.regime,
        {**assessment.evidence, "strong": assessment.state.startswith("STRONG_")},
        assessment.features,
        reason,
        generated,
    )


def audit(snapshot: Snapshot) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    reports: list[dict[str, object]] = []
    path: list[dict[str, object]] = []
    signals = {signal.id: signal for signal in snapshot.signals}
    for session in snapshot.sessions:
        bets = [bet for bet in snapshot.bets if bet.simulation_session_id == session.id]
        closed = sorted(
            (bet for bet in bets if bet.status != "active"),
            key=lambda bet: bet.settlement_sequence or 0,
        )
        balance = peak = session.starting_bankroll
        drawdown = Decimal(0)
        counts: Counter[str] = Counter()
        equal_price = 0
        dates: dict[str, Counter[str]] = defaultdict(Counter)
        streak = longest = 0
        for sequence, bet in enumerate(closed, 1):
            if bet.status == "active" or bet.settled_at is None:
                raise ValueError("Incomplete settlement")
            signal = signals[bet.event_signal_id]
            expected_outcome = "void" if signal.result == "missing" else signal.result
            gross, pnl = cash_result(bet.virtual_stake, bet.payout_multiplier, bet.status)
            if (
                expected_outcome != bet.status
                or bet.settlement_sequence != sequence
                or bet.gross_return != gross
                or bet.net_pnl != pnl
                or bet.bankroll_before != balance
                or bet.bankroll_after != balance + pnl
                or signal.settled_at is None
                or not signal.expires_at <= signal.settled_at <= bet.settled_at
                or (
                    bet.status == "void"
                    and (
                        signal.settled_price is not None
                        or signal.settled_at < signal.expires_at + MISSING_AFTER
                    )
                )
            ):
                raise ValueError(f"Invalid settlement at sequence {sequence}")
            balance += pnl
            peak = max(peak, balance)
            drawdown = max(drawdown, ((peak - balance) / peak).quantize(RATIO))
            counts[bet.status] += 1
            equal_price += signal.settled_price == signal.reference_price
            dates[day_name(ms(bet.bet_created_at))][bet.status] += 1
            if bet.status == "win":
                streak = 0
            if bet.status == "loss":
                streak += 1
                longest = max(longest, streak)
            path.append(
                {
                    "sequence": sequence,
                    "opened": bet.bet_created_at,
                    "settled": bet.settled_at,
                    "pnl": pnl,
                    "outcome": bet.status,
                    "signal_result": signal.result,
                    "observed_equal_prices": signal.settled_price == signal.reference_price,
                    "equity": balance,
                    "risk_version": bet.risk_version,
                }
            )
        if (balance, peak, drawdown, len(bets), len(closed)) != (
            session.current_bankroll,
            session.max_bankroll,
            session.max_drawdown,
            session.total_bets,
            session.settled_bets,
        ):
            raise ValueError("Replayed ledger differs from stored session totals")
        shadows = [bet for bet in snapshot.shadows if bet.simulation_session_id == session.id]
        if {bet.event_signal_id for bet in bets} & {bet.event_signal_id for bet in shadows}:
            raise ValueError("Shadow signal overlaps the normal ledger")
        for shadow in shadows:
            signal = signals[shadow.event_signal_id]
            if shadow.status != "active":
                _, pnl = cash_result(
                    shadow.hypothetical_stake, shadow.payout_multiplier, shadow.status
                )
                if pnl != shadow.hypothetical_pnl or shadow.status != (
                    "void" if signal.result == "missing" else signal.result
                ):
                    raise ValueError("Inconsistent shadow settlement")
        reports.append(
            {
                "status": session.status,
                "opening_balance": session.starting_bankroll,
                "balance": balance,
                "drawdown": drawdown,
                "settled": dict(counts),
                "ledger_missing_voids": counts["void"],
                "ledger_equal_prices": equal_price,
                "pending": len(bets) - len(closed),
                "dates": dict(dates),
                "streak": streak,
                "longest": longest,
                "risk_loss_count": session.risk_loss_count,
                "day_start_bankroll": session.day_start_bankroll,
                "shadow": dict(Counter(shadow.status for shadow in shadows)),
                "active_episodes": sum(
                    ep.ended_at is None
                    for ep in snapshot.episodes
                    if ep.simulation_session_id == session.id
                ),
            }
        )
    return reports, path


def load_production(path: Path) -> Snapshot:
    return Snapshot.model_validate_json(path.read_bytes())


def production_opportunities(snapshot: Snapshot, session: Session) -> list[Opportunity]:
    decisions = {
        d.event_signal_id: d for d in snapshot.decisions if d.simulation_session_id == session.id
    }
    bet_clocks = {
        b.event_signal_id: b.settled_at
        for b in snapshot.bets
        if b.simulation_session_id == session.id and b.settled_at
    }
    bet_clocks.update(
        {
            b.event_signal_id: b.settled_at
            for b in snapshot.shadows
            if b.simulation_session_id == session.id and b.settled_at
        }
    )
    items: list[Opportunity] = []
    for signal in snapshot.signals:
        if signal.confirmed_at < session.started_at:
            continue
        decision = decisions.get(signal.id)
        c = signal_candidate(
            signal.id,
            signal.symbol,
            signal.horizon_minutes,
            signal.assessment,
            ms(signal.confirmed_at),
            ms(decision.decided_at if decision else signal.generated_at),
            "production_bybit",
            decision.reason if decision else None,
            ms(signal.generated_at),
        )
        available = bet_clocks.get(signal.id) or (
            signal.settled_at + timedelta(seconds=20) if signal.settled_at else None
        )
        outcome: Result = "unverified"
        if signal.result in ("win", "loss") and available and signal.settled_price is not None:
            outcome = signal.result
        if signal.result == "missing" and (
            signal.settled_price is not None
            or signal.settled_at is None
            or signal.settled_at < signal.expires_at + MISSING_AFTER
            or (available is not None and available < signal.settled_at)
        ):
            raise ValueError("Invalid production missing-price settlement")
        items.append(
            Opportunity(
                c,
                Label(
                    ms(signal.confirmed_at),
                    ms(signal.expires_at),
                    ms(available) if available else ms(signal.expires_at),
                    signal.reference_price,
                    signal.settled_price if outcome != "unverified" else None,
                    outcome,
                ),
                missing_at=ms(available) if signal.result == "missing" and available else None,
                pending_at_snapshot=signal.result == "pending",
            ).observed_by(ms(snapshot.as_of))
        )
    return items
