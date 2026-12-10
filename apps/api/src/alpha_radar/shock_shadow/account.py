from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from pydantic import TypeAdapter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.event_simulator.models import SimulationBet, SimulationSession

from .protection import LOCAL_ZONE, TRIGGER, DailyProtection, Ticket


def current(run: SimulationSession, now: datetime) -> DailyProtection:
    state = TypeAdapter(DailyProtection).validate_python(run.shock_protection)
    return state.on_date(int(now.timestamp() * 1000))


async def initialize(db: AsyncSession, run: SimulationSession, now: datetime) -> None:
    if run.shock_protection is None:
        midnight = now.astimezone(LOCAL_ZONE).replace(hour=0, minute=0, second=0, microsecond=0)
        pnl, peak = (
            await db.execute(
                select(
                    func.sum(SimulationBet.net_pnl), func.max(SimulationBet.bankroll_after)
                ).where(
                    SimulationBet.simulation_session_id == run.id,
                    SimulationBet.settled_at >= midnight,
                    SimulationBet.settled_at <= now,
                )
            )
        ).one()
        equity = run.current_bankroll
        baseline = equity - (pnl or Decimal(0))
        state = DailyProtection(equity=equity, day_start=baseline, day=midnight.date().isoformat())
        if baseline > 0 and max(peak or equity, equity) >= baseline * (1 + TRIGGER):
            state = replace(state, mode="protected_paper", change="profit_reached")
    else:
        state = current(run, now)
    run.shock_protection = dict(state.report())


def settled(run: SimulationSession, now: datetime, outcome: str, ticket: Ticket) -> None:
    state = current(run, now)
    updated = state.settle(ticket, "tie" if outcome == "void" else outcome)
    if updated.equity != run.current_bankroll:
        raise ValueError("shock_paper_equity_mismatch")
    if state.mode == "recovery_shadow" and updated.mode == "protected_paper":
        run.risk_loss_count = 0
    run.shock_protection = dict(updated.report())
