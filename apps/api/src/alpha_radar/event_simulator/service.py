from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.errors import AppError
from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_contracts.shadow_rules import ORDINARY_MIN, SETTLEMENT_VERSION
from alpha_radar.event_contracts.shadow_rules import VERSION as SIGNAL_VERSION
from alpha_radar.event_contracts.shadow_schemas import ShadowAssessment
from alpha_radar.event_contracts.strategy import utc
from alpha_radar.event_simulator import recovery
from alpha_radar.event_simulator.models import SimulationBet, SimulationDecision, SimulationSession
from alpha_radar.event_simulator.recovery_models import LOSS_LIMIT, RecoverySwitch
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.rules import (
    RATIO,
    SimulationStats,
    cash_result,
    eligibility,
    frozen_assessment,
    is_ordinary,
    roll_day,
    settled_outcome,
    stake_for,
)
from alpha_radar.event_simulator.schemas import (
    PAYOUT_SOURCE,
    VERSION,
    DecisionReason,
    SimulationCohort,
    SimulationSettings,
)


def build_run(
    settings: SimulationSettings, now: datetime, cohort: SimulationCohort
) -> SimulationSession:
    amount = settings.starting_bankroll
    return SimulationSession(
        cohort=cohort,
        created_at=now,
        started_at=now,
        accept_after=now,
        status="running",
        starting_bankroll=amount,
        current_bankroll=amount,
        max_bankroll=amount,
        max_drawdown=Decimal(0),
        day=now.date(),
        day_start_bankroll=amount,
        risk_loss_count=0,
        cooldown_until=None,
        strategy_version=VERSION,
        signal_version=SIGNAL_VERSION,
        settlement_version=SETTLEMENT_VERSION,
        settings_snapshot=settings.model_dump(mode="json"),
        stats=SimulationStats().model_dump(mode="json"),
        total_bets=0,
        settled_bets=0,
    )


async def new_run(
    session: AsyncSession,
    settings: SimulationSettings,
    expected: UUID | None,
    *,
    at: datetime | None = None,
) -> SimulationSession:
    repo = SimulatorRepository(session)
    await repo.lock()
    now = at or datetime.now(UTC)
    current = await repo.current()
    if expected != (current.id if current else None):
        raise AppError(
            status_code=409, code="stale_simulation", message="Reload the current simulation."
        )
    if current:
        await recovery.require_reconciled(session, current.id)
        current.status = "archived"
        current.stopped_at = current.stopped_at or now
        episode = await recovery.active_episode(session, current.id)
        if episode:
            episode.ended_at = now
            episode.end_reason = "session_archived"
        await session.flush()
    run = build_run(settings, now, "strong")
    session.add(run)
    await session.commit()
    return run


async def control_run(
    session: AsyncSession,
    expected: UUID,
    *,
    running: bool,
    at: datetime | None = None,
) -> SimulationSession:
    repo = SimulatorRepository(session)
    await repo.lock()
    now = at or datetime.now(UTC)
    current = await repo.current()
    if current is None or current.id != expected:
        raise AppError(
            status_code=409, code="stale_simulation", message="Reload the current simulation."
        )
    if running and current.status == "paused":
        await recovery.require_reconciled(session, current.id)
        current.status = "running"
        current.stopped_at = None
        current.accept_after = now
    elif not running and current.status == "running":
        current.status = "paused"
        current.stopped_at = now
    await session.commit()
    return current


def open_bet(
    run: SimulationSession,
    settings: SimulationSettings,
    signal: EventShadowSignal,
    assessment: ShadowAssessment,
    now: datetime,
) -> SimulationBet:
    if signal.symbol not in ("BTCUSDT", "ETHUSDT") or signal.horizon_minutes not in (10, 30):
        raise ValueError("Unsupported frozen signal")
    payout = settings.payout(signal.horizon_minutes)
    if signal.direction not in ("higher", "lower"):
        raise ValueError("Unsupported frozen direction")
    return SimulationBet(
        simulation_session_id=run.id,
        event_signal_id=signal.id,
        market_instrument_id=signal.market_instrument_id,
        symbol=signal.symbol,
        horizon_minutes=signal.horizon_minutes,
        direction=signal.direction,
        signal_state=assessment.state,
        signal_score=signal.score,
        signal_version=signal.version,
        signal_generated_at=utc(signal.generated_at),
        bet_created_at=now,
        reference_price=signal.reference_price,
        reference_source=signal.reference_source,
        expiry_at=utc(signal.expires_at),
        virtual_stake=stake_for(settings, run.current_bankroll),
        payout_multiplier=payout,
        payout_source=PAYOUT_SOURCE,
        breakeven_probability=(Decimal(1) / payout).quantize(RATIO),
        assessment=assessment.model_dump(mode="json"),
        settings_snapshot=settings.model_dump(mode="json"),
        status="active",
        settlement_source=signal.settlement_source,
    )


def settle_bet(
    run: SimulationSession,
    bet: SimulationBet,
    signal: EventShadowSignal,
    now: datetime,
    *,
    dynamic: bool = False,
) -> bool:
    if bet.status != "active":
        return False
    result = settled_outcome(bet.direction, bet.reference_price, bet.expiry_at, signal, now)
    if result is None:
        return False

    settings = SimulationSettings.model_validate(bet.settings_snapshot)
    roll_day(run, now)
    gross, pnl = cash_result(bet.virtual_stake, bet.payout_multiplier, result)
    bet.bankroll_before = run.current_bankroll
    run.current_bankroll += pnl
    bet.bankroll_after = run.current_bankroll
    run.max_bankroll = max(run.max_bankroll, run.current_bankroll)
    run.max_drawdown = max(
        run.max_drawdown,
        ((run.max_bankroll - run.current_bankroll) / run.max_bankroll).quantize(RATIO),
    )
    if result == "win":
        run.risk_loss_count = 0
    elif result == "loss" and dynamic:
        run.risk_loss_count += 1
    elif result == "loss" and not (run.cooldown_until and now < utc(run.cooldown_until)):
        run.risk_loss_count += 1
        if run.risk_loss_count >= settings.max_consecutive_losses:
            run.cooldown_until = now + timedelta(minutes=settings.cooldown_minutes)
            run.risk_loss_count = 0
    run.settled_bets += 1
    bet.status, bet.settlement_price, bet.settled_at = result, signal.settled_price, now
    bet.settlement_sequence = run.settled_bets
    bet.gross_return, bet.net_pnl = gross, pnl
    stats = SimulationStats.model_validate(run.stats)
    stats.settled(bet, result, pnl)
    run.stats = stats.model_dump(mode="json")
    return True


async def process_ordinary(
    repo: SimulatorRepository, strong: SimulationSession, now: datetime
) -> int:
    run = await repo.current("ordinary")
    if run is None:
        settings = SimulationSettings.model_validate(strong.settings_snapshot).model_copy(
            update={"allow_regular_signals": True, "minimum_score": ORDINARY_MIN}
        )
        repo.session.add(build_run(settings, now, "ordinary"))
        return 0
    if run.status != "running":
        return 0
    roll_day(run, now)
    settings = SimulationSettings.model_validate(run.settings_snapshot)
    stats = SimulationStats.model_validate(run.stats)
    active = await repo.active(run.id)
    opened = 0
    for signal in await repo.undecided(run, now):
        assessment = frozen_assessment(signal)
        reason: DecisionReason = "invalid_signal"
        if assessment and is_ordinary(signal):
            reason = eligibility(run, settings, signal, assessment, active, now)
            if reason == "opened":
                if await repo.has_closed_trigger(signal):
                    bet = open_bet(run, settings, signal, assessment, now)
                    repo.session.add(bet)
                    active.append(bet)
                    run.total_bets += 1
                    stats.opened(bet)
                    opened += 1
                else:
                    reason = "invalid_signal"
        if signal.symbol in ("BTCUSDT", "ETHUSDT"):
            repo.session.add(
                SimulationDecision(
                    simulation_session_id=run.id,
                    event_signal_id=signal.id,
                    symbol=signal.symbol,
                    horizon_minutes=signal.horizon_minutes,
                    reason=reason,
                    decided_at=now,
                )
            )
    run.stats = stats.model_dump(mode="json")
    return opened


async def process_tick(
    session: AsyncSession, *, at: datetime | None = None, ordinary_enabled: bool = False
) -> dict[str, int]:
    repo = SimulatorRepository(session)
    await repo.lock()
    now = at or datetime.now(UTC)
    settled = opened = skipped = shadow_opened = 0
    current = await repo.current()
    switch = await session.get(RecoverySwitch, current.id) if current else None
    if switch and switch.rollback_checkpoint is not None:
        # Freeze the checkpoint until the old worker's settlements are reconciled.
        await session.commit()
        return {"opened": 0, "settled": 0, "skipped": 0, "shadow_opened": 0, "shadow_settled": 0}
    episode = (
        await recovery.active_episode(session, switch.simulation_session_id) if switch else None
    )
    for bet, signal in await repo.due(now):
        owner = await session.get(SimulationSession, bet.simulation_session_id)
        if owner is None:
            continue
        dynamic = switch is not None and owner.id == switch.simulation_session_id
        if settle_bet(owner, bet, signal, now, dynamic=dynamic):
            settled += 1
            if dynamic and episode is None and owner.risk_loss_count >= LOSS_LIMIT:
                episode = recovery.trigger(session, owner, now, "loss_streak", bet.id)
    shadow_settled = await recovery.settle_shadows(session, now)
    await session.flush()
    run = current
    if run is not None:
        roll_day(run, now)
        settings = SimulationSettings.model_validate(run.settings_snapshot)
        stats = SimulationStats.model_validate(run.stats)
        active = await repo.active(run.id)
        if episode and episode.ended_at is not None:
            episode = None
        if episode and not active and episode.shadow_started_at is None:
            episode.shadow_started_at = now
        pending_shadow = bool(episode and await recovery.pending_shadow(session, run.id))
        for signal in await repo.undecided(run, now):
            assessment = frozen_assessment(signal)
            reason: DecisionReason = "invalid_signal"
            if assessment:
                reason = recovery.decision(
                    run, settings, signal, assessment, active, now, switch, episode, pending_shadow
                )
                if (
                    ordinary_enabled
                    and is_ordinary(signal)
                    and reason in ("opened", "shadow_opened")
                ):
                    reason = "signal_not_strong"
            if reason in ("opened", "shadow_opened") and not await repo.has_closed_trigger(signal):
                reason = "invalid_signal"
            if reason == "opened" and assessment:
                bet = open_bet(run, settings, signal, assessment, now)
                if switch:
                    bet.risk_version = switch.version
                session.add(bet)
                active.append(bet)
                run.total_bets += 1
                stats.opened(bet)
                opened += 1
            elif reason == "shadow_opened" and episode is not None:
                session.add(recovery.open_shadow(run, settings, episode, signal, now))
                pending_shadow = True
                shadow_opened += 1
            else:
                skipped += 1
            if signal.symbol in ("BTCUSDT", "ETHUSDT"):
                session.add(
                    SimulationDecision(
                        simulation_session_id=run.id,
                        event_signal_id=signal.id,
                        symbol=signal.symbol,
                        horizon_minutes=signal.horizon_minutes,
                        reason=reason,
                        decided_at=now,
                    )
                )
        run.stats = stats.model_dump(mode="json")
    ordinary_opened = await process_ordinary(repo, run, now) if run and ordinary_enabled else 0
    await session.commit()
    result = {
        "opened": opened,
        "settled": settled,
        "skipped": skipped,
        "shadow_opened": shadow_opened,
        "shadow_settled": shadow_settled,
    }
    if ordinary_enabled:
        result["ordinary_opened"] = ordinary_opened
    return result
