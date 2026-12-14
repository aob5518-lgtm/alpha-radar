from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.errors import AppError
from alpha_radar.event_contracts.horizons import PAPER_HORIZONS
from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_contracts.shadow_schemas import ShadowAssessment
from alpha_radar.event_contracts.strategy import utc
from alpha_radar.event_simulator.models import SimulationBet, SimulationSession
from alpha_radar.event_simulator.recovery_models import (
    FIXED_COOLDOWN,
    HORIZON_SHADOW,
    SHADOW_RECOVERY,
    RecoveryBet,
    RecoveryEpisode,
    RecoverySwitch,
    Trigger,
)
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.rules import (
    SimulationStats,
    admission_settings,
    cash_result,
    eligibility,
    settled_outcome,
    stake_for,
)
from alpha_radar.event_simulator.schemas import DecisionReason, RecoverySettings, SimulationSettings
from alpha_radar.shock_shadow import account as shock_account
from alpha_radar.shock_shadow.protection import Ticket

MANUAL_SHADOW = "manual-shadow-v1"


async def active_episode(db: AsyncSession, run_id: UUID) -> RecoveryEpisode | None:
    return await db.scalar(
        select(RecoveryEpisode).where(
            RecoveryEpisode.simulation_session_id == run_id, RecoveryEpisode.ended_at.is_(None)
        )
    )


def trigger(
    db: AsyncSession,
    run: SimulationSession,
    now: datetime,
    reason: Trigger,
    bet_id: UUID | None,
    *,
    draining: bool = True,
) -> RecoveryEpisode:
    episode = RecoveryEpisode(
        simulation_session_id=run.id,
        version=SHADOW_RECOVERY,
        triggered_at=now,
        trigger_reason=reason,
        trigger_loss_count=run.risk_loss_count,
        trigger_bet_id=bet_id,
        shadow_started_at=None if draining else now,
    )
    db.add(episode)
    return episode


async def activate(
    db: AsyncSession, expected: UUID, *, at: datetime | None = None
) -> RecoverySwitch:
    repo = SimulatorRepository(db)
    await repo.lock()
    now = at or datetime.now(UTC)
    run = await repo.current()
    if run is None or run.id != expected:
        raise AppError(
            status_code=409, code="stale_simulation", message="Reload the current simulation."
        )
    previous = await db.get(RecoverySwitch, run.id)
    if previous is not None:
        await db.commit()
        return previous
    outstanding = await repo.active(run.id)
    switch = await configure(db, run, now, RecoverySettings(), outstanding)
    still_cooling = (
        switch.opening_cooldown_until is not None and utc(switch.opening_cooldown_until) > now
    )
    if run.risk_loss_count >= switch.loss_limit or still_cooling:
        last_loss_id = await db.scalar(
            select(SimulationBet.id)
            .where(SimulationBet.simulation_session_id == run.id, SimulationBet.status == "loss")
            .order_by(SimulationBet.settlement_sequence.desc())
            .limit(1)
        )
        trigger(
            db,
            run,
            now,
            "legacy_cooldown" if still_cooling else "loss_streak",
            last_loss_id,
            draining=bool(outstanding),
        )
    await db.commit()
    return switch


async def configure(
    db: AsyncSession,
    run: SimulationSession,
    now: datetime,
    settings: RecoverySettings,
    outstanding: list[SimulationBet],
) -> RecoverySwitch:
    actual_losses = SimulationStats.model_validate(run.stats).overall.current_losing_streak
    switch = RecoverySwitch(
        simulation_session_id=run.id,
        activated_at=now,
        previous_version=FIXED_COOLDOWN,
        version=SHADOW_RECOVERY,
        opening_bankroll=run.current_bankroll,
        opening_bet_count=run.total_bets,
        opening_active_bets=[str(bet.id) for bet in outstanding],
        opening_loss_count=actual_losses,
        opening_cooldown_until=run.cooldown_until,
        **settings.model_dump(),
    )
    db.add(switch)
    await db.flush()
    run.risk_loss_count = actual_losses
    run.cooldown_until = None
    return switch


async def save_settings(
    db: AsyncSession, expected: UUID, settings: RecoverySettings, *, at: datetime | None = None
) -> RecoverySettings:
    repo = SimulatorRepository(db)
    await repo.lock()
    run = await repo.current()
    if run is None or run.id != expected:
        raise AppError(
            status_code=409, code="stale_simulation", message="Reload the current simulation."
        )
    switch = await db.get(RecoverySwitch, run.id)
    if switch is None:
        await configure(db, run, at or datetime.now(UTC), settings, await repo.active(run.id))
    elif switch.rollback_checkpoint is not None:
        raise reconciliation_required()
    else:
        switch.enabled = settings.enabled
        switch.loss_limit = settings.loss_limit
        switch.win_target = settings.win_target
    await db.commit()
    return settings


def reconciliation_required() -> AppError:
    return AppError(
        status_code=409,
        code="recovery_reconciliation_required",
        message="Keep paper simulation paused and reconcile the rollback settlements first.",
    )


async def require_reconciled(db: AsyncSession, run_id: UUID) -> None:
    switch = await db.get(RecoverySwitch, run_id)
    if switch and switch.rollback_checkpoint is not None:
        raise reconciliation_required()


async def rollback(
    db: AsyncSession, expected: UUID, *, reconcile: bool, at: datetime | None = None
) -> None:
    repo = SimulatorRepository(db)
    await repo.lock()
    now = at or datetime.now(UTC)
    run = await repo.current()
    if run is None or run.id != expected:
        raise AppError(
            status_code=409, code="stale_simulation", message="Reload the current simulation."
        )
    switch = await db.get(RecoverySwitch, run.id)
    if reconcile:
        if run.status != "paused":
            raise reconciliation_required()
        if switch and switch.rollback_checkpoint is not None:
            await reconcile_settlements(db, run, switch)
    else:
        run.status = "paused"
        run.stopped_at = run.stopped_at or now
        run.manual_shadow_at = None
        if switch and switch.rollback_checkpoint is None:
            switch.rollback_checkpoint = {
                "settled": run.settled_bets,
                "opened": run.total_bets,
                "losses": run.risk_loss_count,
            }
    await db.commit()


async def reconcile_settlements(
    db: AsyncSession, run: SimulationSession, switch: RecoverySwitch
) -> None:
    checkpoint = switch.rollback_checkpoint
    assert checkpoint is not None
    if run.total_bets != checkpoint["opened"] or run.settled_bets < checkpoint["settled"]:
        raise reconciliation_required()
    rows = await db.scalars(
        select(SimulationBet)
        .where(
            SimulationBet.simulation_session_id == run.id,
            SimulationBet.settlement_sequence > checkpoint["settled"],
        )
        .order_by(SimulationBet.settlement_sequence)
    )
    settlements = list(rows)
    expected = range(checkpoint["settled"] + 1, run.settled_bets + 1)
    if [bet.settlement_sequence for bet in settlements] != list(expected):
        raise reconciliation_required()
    episode = await active_episode(db, run.id)
    run.risk_loss_count = checkpoint["losses"]
    for bet in settlements:
        if bet.settled_at is None or bet.status not in ("win", "loss", "void"):
            raise reconciliation_required()
        if bet.status == "win":
            run.risk_loss_count = 0
        elif bet.status == "loss":
            run.risk_loss_count += 1
            if switch.enabled and episode is None and run.risk_loss_count >= switch.loss_limit:
                episode = trigger(db, run, utc(bet.settled_at), "loss_streak", bet.id)
    run.cooldown_until = None
    switch.rollback_checkpoint = None


def decision(
    run: SimulationSession,
    settings: SimulationSettings,
    signal: EventShadowSignal,
    assessment: ShadowAssessment,
    active: list[SimulationBet],
    now: datetime,
    switch: RecoverySwitch | None,
    episode: RecoveryEpisode | None,
    pending: bool,
    *,
    unified: bool = False,
) -> DecisionReason:
    passive = horizon_shadow(settings, signal.horizon_minutes)
    if passive:
        if (
            run.status == "paused"
            and run.manual_shadow_at is not None
            and (
                utc(signal.confirmed_at) < utc(run.manual_shadow_at)
                or utc(signal.generated_at) <= utc(run.manual_shadow_at)
            )
        ):
            return "before_shadow"
        reason = eligibility(
            run,
            settings,
            signal,
            assessment,
            [],
            now,
            shadow=True,
            unified=unified,
            manual_shadow=run.status == "paused" and run.manual_shadow_at is not None,
        )
        return "shadow_opened" if reason == "opened" else reason
    if run.status == "paused" and run.manual_shadow_at is not None:
        if utc(signal.confirmed_at) < utc(run.manual_shadow_at) or utc(signal.generated_at) <= utc(
            run.manual_shadow_at
        ):
            return "before_shadow"
        reason = eligibility(
            run,
            admission_settings(run.settings_snapshot, True),
            signal,
            assessment,
            [],
            now,
            shadow=True,
            unified=True,
            manual_shadow=True,
        )
        return (
            ("recovery_pending" if pending else "shadow_opened") if reason == "opened" else reason
        )
    shadow = episode is not None
    reason = eligibility(
        run, settings, signal, assessment, active, now, shadow=shadow, unified=unified
    )
    if reason != "opened" or switch is None:
        return reason
    if utc(signal.generated_at) <= utc(switch.recovered_at or switch.activated_at):
        return "before_recovery"
    if episode is None:
        return "opened"
    if active or episode.shadow_started_at is None:
        return "recovery_draining"
    if utc(signal.generated_at) <= utc(episode.shadow_started_at):
        return "before_shadow"
    return "recovery_pending" if pending else "shadow_opened"


def horizon_shadow(settings: SimulationSettings, horizon: int) -> bool:
    return horizon in (30, 60, 1440) and horizon not in settings.horizons


def open_shadow(
    run: SimulationSession,
    settings: SimulationSettings,
    episode: RecoveryEpisode | None,
    signal: EventShadowSignal,
    now: datetime,
) -> RecoveryBet:
    if signal.horizon_minutes not in PAPER_HORIZONS:
        raise ValueError("Unsupported frozen horizon")
    return RecoveryBet(
        simulation_session_id=run.id,
        episode_id=episode.id if episode else None,
        event_signal_id=signal.id,
        version=HORIZON_SHADOW
        if horizon_shadow(settings, signal.horizon_minutes)
        else (episode.version if episode else MANUAL_SHADOW),
        created_at=now,
        expiry_at=utc(signal.expires_at),
        hypothetical_stake=stake_for(settings, run.current_bankroll),
        payout_multiplier=settings.payout(signal.horizon_minutes),
        status="active",
    )


async def pending_shadow(
    db: AsyncSession, run_id: UUID, *, include_passive: bool = False
) -> RecoveryBet | None:
    query = select(RecoveryBet).where(
        RecoveryBet.simulation_session_id == run_id,
        RecoveryBet.status == "active",
    )
    if not include_passive:
        query = query.where(RecoveryBet.version != HORIZON_SHADOW)
    return await db.scalar(query.limit(1))


async def settle_shadows(db: AsyncSession, now: datetime) -> int:
    rows = await db.execute(
        select(RecoveryBet, EventShadowSignal)
        .join(EventShadowSignal, EventShadowSignal.id == RecoveryBet.event_signal_id)
        .where(
            RecoveryBet.status == "active",
            RecoveryBet.expiry_at <= now,
            EventShadowSignal.result.in_(("win", "loss", "missing", "tie")),
            EventShadowSignal.settled_at <= now,
        )
        .order_by(RecoveryBet.expiry_at, RecoveryBet.id)
        .limit(100)
    )
    count = 0
    for bet, signal in rows.tuples():
        if signal.direction not in ("higher", "lower"):
            continue
        result = settled_outcome(
            signal.direction, signal.reference_price, bet.expiry_at, signal, now
        )
        if result is None:
            continue
        _, pnl = cash_result(bet.hypothetical_stake, bet.payout_multiplier, result)
        bet.status = result
        bet.settled_at = now
        bet.settlement_price = signal.settled_price
        bet.hypothetical_pnl = pnl
        count += 1
        owner = await db.get(SimulationSession, bet.simulation_session_id)
        if owner:
            stats = SimulationStats.model_validate(owner.stats)
            stats.close_position(now)
            owner.stats = stats.model_dump(mode="json")
        if bet.version == "shock-profit-shadow-v1":
            if owner and owner.shock_protection:
                shock_account.settled(
                    owner, now, result, Ticket.model_validate(signal.assessment["profit_ticket"])
                )
        if result == "void" or bet.episode_id is None:
            continue
        episode = await db.get(RecoveryEpisode, bet.episode_id)
        if episode is None or episode.ended_at is not None:
            continue
        if result == "loss":
            episode.shadow_win_streak = 0
            continue
        episode.shadow_win_streak += 1
        switch = await db.get(RecoverySwitch, bet.simulation_session_id)
        if (
            switch
            and owner
            and owner.status != "archived"
            and (episode.shadow_win_streak >= switch.win_target)
        ):
            owner.risk_loss_count = 0
            episode.ended_at = switch.recovered_at = now
            episode.end_reason = "shadow_win"
            episode.recovery_bet_id = bet.id
    return count
