from decimal import Decimal
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_simulator.models import SimulationDecision, SimulationSession
from alpha_radar.event_simulator.recovery import MANUAL_SHADOW, active_episode
from alpha_radar.event_simulator.recovery_models import (
    HORIZON_SHADOW,
    LOSS_LIMIT,
    RecoveryBet,
    RecoveryEpisode,
    RecoverySwitch,
)
from alpha_radar.event_simulator.schemas import (
    DecisionReason,
    RecoveryView,
    ShadowBetView,
    ShadowTotals,
)

LiveRecoveryMode = Literal["normal", "draining", "shadow", "paused"]


async def live_status(
    db: AsyncSession,
    signal_ids: list[UUID],
) -> tuple[LiveRecoveryMode | None, dict[UUID, DecisionReason]]:
    current = (
        await db.execute(
            select(
                SimulationSession.id,
                SimulationSession.status,
                RecoveryEpisode.shadow_started_at,
                RecoveryEpisode.id,
            )
            .join(RecoverySwitch, RecoverySwitch.simulation_session_id == SimulationSession.id)
            .outerjoin(
                RecoveryEpisode,
                (RecoveryEpisode.simulation_session_id == SimulationSession.id)
                & RecoveryEpisode.ended_at.is_(None),
            )
            .where(SimulationSession.cohort == "strong", SimulationSession.status != "archived")
        )
    ).one_or_none()
    if current is None:
        return None, {}
    run_id, status, started, episode_id = current
    mode: LiveRecoveryMode = (
        "paused"
        if status == "paused"
        else "normal"
        if not episode_id
        else "draining"
        if started is None
        else "shadow"
    )
    if not signal_ids:
        return mode, {}
    result = await db.execute(
        select(SimulationDecision.event_signal_id, SimulationDecision.reason).where(
            SimulationDecision.simulation_session_id == run_id,
            SimulationDecision.event_signal_id.in_(signal_ids),
        )
    )
    return mode, {signal_id: reason for signal_id, reason in result.tuples()}


def bet_view(bet: RecoveryBet, signal: EventShadowSignal) -> ShadowBetView:
    return ShadowBetView(
        id=bet.id,
        event_signal_id=signal.id,
        market_instrument_id=signal.market_instrument_id,
        symbol=signal.symbol,
        horizon_minutes=signal.horizon_minutes,
        direction=signal.direction,
        score=signal.score,
        reference_price=signal.reference_price,
        created_at=bet.created_at,
        expiry_at=bet.expiry_at,
        status=bet.status,
        hypothetical_stake=bet.hypothetical_stake,
        hypothetical_pnl=bet.hypothetical_pnl,
        manual=bet.version == MANUAL_SHADOW,
    )


async def recovery_view(
    db: AsyncSession,
    run: SimulationSession,
    switch: RecoverySwitch | None,
    *,
    include_history: bool = True,
) -> RecoveryView | None:
    episode = await active_episode(db, run.id) if switch else None
    counts = await db.execute(
        select(RecoveryBet.status, func.count(), func.sum(RecoveryBet.hypothetical_pnl))
        .where(RecoveryBet.simulation_session_id == run.id, RecoveryBet.version != HORIZON_SHADOW)
        .group_by(RecoveryBet.status)
    )
    grouped = list(counts.tuples())
    if switch is None and run.manual_shadow_at is None and not grouped:
        return None
    by_status = {status: n for status, n, _ in grouped}
    totals = ShadowTotals(
        wins=by_status.get("win", 0),
        losses=by_status.get("loss", 0),
        voids=by_status.get("void", 0),
        pending=by_status.get("active", 0),
        hypothetical_pnl=sum((pnl or Decimal(0) for _, _, pnl in grouped), Decimal(0)),
    )
    recoveries = await db.scalar(
        select(func.count())
        .select_from(RecoveryEpisode)
        .where(
            RecoveryEpisode.simulation_session_id == run.id,
            RecoveryEpisode.end_reason == "shadow_win",
        )
    )
    query = (
        select(RecoveryBet, EventShadowSignal)
        .join(EventShadowSignal, EventShadowSignal.id == RecoveryBet.event_signal_id)
        .where(RecoveryBet.simulation_session_id == run.id, RecoveryBet.version != HORIZON_SHADOW)
    )
    history: list[ShadowBetView] = []
    if include_history:
        rows = await db.execute(
            query.where(RecoveryBet.status != "active")
            .order_by(RecoveryBet.created_at.desc(), RecoveryBet.id.desc())
            .limit(25)
        )
        history = [bet_view(bet, signal) for bet, signal in rows.tuples()]
    active = (
        (await db.execute(query.where(RecoveryBet.status == "active"))).tuples().one_or_none()
        if totals.pending
        else None
    )
    return RecoveryView(
        version=switch.version if switch else MANUAL_SHADOW,
        state="archived"
        if run.status == "archived"
        else "normal"
        if not episode
        else "shadow"
        if episode.shadow_started_at
        else "draining",
        loss_count=run.risk_loss_count,
        loss_limit=switch.loss_limit if switch else LOSS_LIMIT,
        win_target=switch.win_target if switch else 1,
        shadow_win_streak=episode.shadow_win_streak if episode else 0,
        triggered_at=episode.triggered_at if episode else None,
        trigger_reason=episode.trigger_reason if episode else None,
        recovered_at=switch.recovered_at if switch else None,
        recovery_count=recoveries or 0,
        totals=totals,
        active_bet=bet_view(*active) if active else None,
        history=history,
    )
