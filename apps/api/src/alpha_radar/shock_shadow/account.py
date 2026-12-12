from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.config import get_settings
from alpha_radar.errors import AppError
from alpha_radar.event_simulator.models import SimulationBet, SimulationSession
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.schemas import ProfitProtectionSettings

from .protection import LOCAL_ZONE, DailyProtection, Ticket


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
        if (
            baseline > 0
            and state.settings.enabled
            and max(peak or equity, equity)
            >= baseline * (1 + state.settings.profit_percent / Decimal(100))
        ):
            state = replace(state, mode="protected_paper", change="profit_reached")
    else:
        state = current(run, now)
    run.shock_protection = dict(state.report())


async def save_settings(
    db: AsyncSession,
    expected: UUID,
    settings: ProfitProtectionSettings,
    *,
    at: datetime | None = None,
) -> ProfitProtectionSettings:
    if not get_settings().event_shock_paper_enabled:
        raise AppError(
            status_code=404, code="profit_protection_unavailable", message="Unavailable."
        )
    repo = SimulatorRepository(db)
    await repo.lock()
    now = at or datetime.now(UTC)
    run = await repo.current()
    if run is None or run.id != expected:
        raise AppError(
            status_code=409, code="stale_simulation", message="Reload the current simulation."
        )
    await initialize(db, run, now)
    state = current(run, now)
    if state.settings != settings or state.settings_updated_at is None:
        updated = replace(state, settings=settings, settings_updated_at=now.isoformat())
        if not settings.enabled:
            # An explicit switch-off only ends profit protection, never manual/loss recovery.
            updated = replace(
                updated,
                mode="normal",
                shadow_wins=0,
                cycle=state.cycle + int(state.mode != "normal"),
                change="profit_disabled",
            )
        run.shock_protection = dict(updated.report())
    await db.commit()
    return settings


def settled(run: SimulationSession, now: datetime, outcome: str, ticket: Ticket) -> None:
    state = current(run, now)
    updated = state.settle(ticket, "tie" if outcome == "void" else outcome)
    if updated.equity != run.current_bankroll:
        raise ValueError("shock_paper_equity_mismatch")
    if state.mode == "recovery_shadow" and updated.mode == "protected_paper":
        run.risk_loss_count = 0
    run.shock_protection = dict(updated.report())
