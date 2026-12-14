import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.config import get_settings
from alpha_radar.errors import AppError
from alpha_radar.event_contracts.horizons import PAPER_HORIZONS
from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_contracts.shadow_rules import SETTLEMENT_VERSION
from alpha_radar.event_contracts.shadow_rules import VERSION as SIGNAL_VERSION
from alpha_radar.event_contracts.shadow_schemas import ShadowAssessment
from alpha_radar.event_contracts.strategy import utc
from alpha_radar.event_simulator import recovery
from alpha_radar.event_simulator.models import SimulationBet, SimulationDecision, SimulationSession
from alpha_radar.event_simulator.recovery_models import RecoverySwitch
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.rules import (
    RATIO,
    SimulationStats,
    admission_settings,
    cash_result,
    formal_stake,
    frozen_assessment,
    is_ordinary,
    roll_day,
    settled_outcome,
)
from alpha_radar.event_simulator.schemas import (
    PAYOUT_SOURCE,
    VERSION,
    DecisionReason,
    HorizonSettings,
    MoneyManagementSettings,
    RecoverySettings,
    SimulationCohort,
    SimulationSettings,
)
from alpha_radar.shock_shadow import account as shock_account
from alpha_radar.shock_shadow.models import ShockRequest
from alpha_radar.shock_shadow.protection import Ticket
from alpha_radar.signal_broadcast.publisher import OpenedSignal, prepare_opened, publish_qualified
from alpha_radar.signal_broadcast.schemas import BroadcastEvent

logger = structlog.get_logger(__name__)


async def commit_with_broadcast(session: AsyncSession, events: tuple[BroadcastEvent, ...]) -> None:
    if not events:
        await session.commit()
        return
    # Only commit touches the session. Both branches finish within this worker's event loop.
    commit = asyncio.create_task(session.commit(), name="paper-opening-commit")
    publish = asyncio.create_task(publish_qualified(events), name="signal-broadcast-publish")
    try:
        committed, published = await asyncio.gather(commit, publish, return_exceptions=True)
    finally:
        for task in (commit, publish):
            if not task.done():
                task.cancel()
        await asyncio.gather(commit, publish, return_exceptions=True)
    if isinstance(committed, BaseException):
        await logger.awarning(
            "signal_broadcast_opening_commit_failed",
            signal_ids=[event.message.data.id for event in events],
            error_type=type(committed).__name__,
        )
        # V1 cannot retract a message already delivered by the parallel branch.
        raise committed
    if isinstance(published, asyncio.CancelledError):
        raise published
    if isinstance(published, BaseException):
        # An unexpected relay failure must not undo a successful paper opening.
        await logger.awarning(
            "signal_broadcast_publish_failed", error_type=type(published).__name__
        )


async def save_horizons(
    session: AsyncSession, run_id: UUID, settings: HorizonSettings
) -> HorizonSettings:
    if get_settings().event_shock_paper_enabled and any(h > 30 for h in settings.horizons):
        raise AppError("observation_only", "Only 10m and 30m accept funded paper orders.", 422)
    repo = SimulatorRepository(session)
    await repo.lock()
    run = await repo.current()
    if run is None or run.id != run_id:
        raise AppError("stale_simulation", "Reload the current simulation.", 409)
    config = SimulationSettings.model_validate(
        {**run.settings_snapshot, **settings.model_dump(mode="json")}
    )
    run.settings_snapshot = config.model_dump(mode="json")
    await session.commit()
    return settings


async def save_money_management(
    session: AsyncSession, run_id: UUID, settings: MoneyManagementSettings
) -> MoneyManagementSettings:
    repo = SimulatorRepository(session)
    await repo.lock()
    run = await repo.current()
    if run is None or run.id != run_id:
        raise AppError("stale_simulation", "Reload the current simulation.", 409)
    before = SimulationSettings.model_validate(run.settings_snapshot)
    config = SimulationSettings.model_validate(
        {**run.settings_snapshot, **settings.model_dump(mode="json")}
    )
    if before.doubling != config.doubling:
        stats = SimulationStats.model_validate(run.stats)
        stats.doubling_step = 0
        stats.doubling_revision = uuid4()
        run.stats = stats.model_dump(mode="json")
    run.settings_snapshot = config.model_dump(mode="json")
    await session.commit()
    return settings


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
    initialize_recovery: bool = False,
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
        if current.status == "paused":
            raise AppError(
                status_code=409,
                code="simulation_resume_required",
                message="Resume the current simulation before opening a new session.",
            )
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
    if initialize_recovery:
        await session.flush()
        await recovery.configure(session, run, now, RecoverySettings(), [])
    await session.commit()
    return run


async def control_run(
    session: AsyncSession,
    expected: UUID,
    *,
    running: bool,
    shadow: bool = False,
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
    if shadow:
        await recovery.require_reconciled(session, current.id)
        if current.manual_shadow_at is None:
            current.status = "paused"
            current.stopped_at = current.stopped_at or now
            current.manual_shadow_at = now
    elif running:
        await recovery.require_reconciled(session, current.id)
        episode = await recovery.active_episode(session, current.id)
        profit = (
            shock_account.current(current, now) if current.shock_protection is not None else None
        )
        profit_shadow = profit is not None and profit.mode == "recovery_shadow"
        if current.status == "paused" or episode is not None or profit_shadow:
            if episode:
                episode.ended_at, episode.end_reason = now, "manual_resume"
            if profit_shadow and profit is not None:
                current.shock_protection = dict(
                    replace(
                        profit,
                        mode="protected_paper",
                        cycle=profit.cycle + 1,
                        shadow_wins=0,
                        change="manual_resume",
                    ).report()
                )
            current.status = "running"
            current.stopped_at = None
            current.accept_after = now
            current.manual_shadow_at = None
            current.risk_loss_count = 0
    elif not running:
        if current.status == "running":
            current.status = "paused"
            current.stopped_at = now
        current.manual_shadow_at = None
    await session.commit()
    return current


def open_bet(
    run: SimulationSession,
    settings: SimulationSettings,
    signal: EventShadowSignal,
    assessment: ShadowAssessment,
    now: datetime,
) -> SimulationBet:
    if signal.symbol not in ("BTCUSDT", "ETHUSDT") or signal.horizon_minutes not in PAPER_HORIZONS:
        raise ValueError("Unsupported frozen signal")
    payout = settings.payout(signal.horizon_minutes)
    if signal.direction not in ("higher", "lower"):
        raise ValueError("Unsupported frozen direction")
    stats = SimulationStats.model_validate(run.stats)
    evidence = assessment.model_dump(mode="json")
    if settings.doubling.enabled:
        evidence["doubling_ticket"] = stats.doubling_ticket(run)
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
        virtual_stake=formal_stake(settings, run.current_bankroll, stats.doubling_step),
        payout_multiplier=payout,
        payout_source=PAYOUT_SOURCE,
        breakeven_probability=(Decimal(1) / payout).quantize(RATIO),
        assessment=evidence,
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
    if run.shock_protection is not None:
        state = shock_account.current(run, now)
        shock_account.settled(
            run,
            now,
            result,
            Ticket(
                route="paper",
                day=state.day,
                cycle=state.cycle,
                stake=bet.virtual_stake,
                payout=bet.payout_multiplier,
            ),
        )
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
    bet.settlement_source = signal.settlement_source
    bet.settlement_sequence = run.settled_bets
    bet.gross_return, bet.net_pnl = gross, pnl
    stats = SimulationStats.model_validate(run.stats)
    stats.settled(bet, result, pnl)
    stats.settle_doubling(run, bet, result)
    stats.close_position(now)
    run.stats = stats.model_dump(mode="json")
    return True


async def process_tick(
    session: AsyncSession, *, at: datetime | None = None, ordinary_enabled: bool = False
) -> dict[str, int]:
    repo = SimulatorRepository(session)
    await repo.lock()
    now = at or datetime.now(UTC)
    settled = opened = skipped = shadow_opened = 0
    opened_signals: list[OpenedSignal] = []
    current = await repo.current()
    experimental = await repo.current("ordinary")
    shock_enabled = get_settings().event_shock_paper_enabled
    if shock_enabled and current:
        await shock_account.initialize(session, current, now)
    if experimental is not None:
        experimental.status = "archived"
        experimental.stopped_at = experimental.stopped_at or now
    switch = await session.get(RecoverySwitch, current.id) if current else None
    checkpoint = switch is not None and switch.rollback_checkpoint is not None
    episode = (
        await recovery.active_episode(session, switch.simulation_session_id)
        if switch and not checkpoint
        else None
    )
    for bet, signal in await repo.due(now):
        owner = await session.get(SimulationSession, bet.simulation_session_id)
        if owner is None:
            continue
        if checkpoint and owner.cohort != "ordinary":
            continue
        dynamic = switch is not None and owner.id == switch.simulation_session_id
        if settle_bet(owner, bet, signal, now, dynamic=dynamic):
            settled += 1
            if (
                dynamic
                and switch
                and switch.enabled
                and (owner.shock_protection or {}).get("mode", "normal") == "normal"
                and episode is None
                and owner.risk_loss_count >= switch.loss_limit
            ):
                episode = recovery.trigger(session, owner, now, "loss_streak", bet.id)
    shadow_settled = 0 if checkpoint else await recovery.settle_shadows(session, now)
    await session.flush()
    run = None if checkpoint else current
    if run is not None:
        roll_day(run, now)
        settings = admission_settings(run.settings_snapshot, ordinary_enabled)
        stats = SimulationStats.model_validate(run.stats)
        active = await repo.active(run.id)
        if episode and episode.ended_at is not None:
            episode = None
        if (
            not episode
            and switch
            and switch.enabled
            and run.status == "running"
            and run.risk_loss_count >= switch.loss_limit
            and (run.shock_protection or {}).get("mode", "normal") == "normal"
        ):
            episode = recovery.trigger(session, run, now, "loss_streak", None)
            await session.flush()
        if episode and not active and episode.shadow_started_at is None:
            episode.shadow_started_at = now
        manual_shadow = run.status == "paused" and run.manual_shadow_at is not None
        pending_shadow = bool(
            (episode or manual_shadow) and await recovery.pending_shadow(session, run.id)
        )
        candidates = [] if shock_enabled else await repo.undecided(run, now)
        position_busy = bool(active)
        if candidates and not position_busy:
            position_busy = bool(
                await recovery.pending_shadow(session, run.id, include_passive=True)
                or await session.scalar(
                    select(ShockRequest.id)
                    .where(
                        ShockRequest.session_id == run.id,
                        ShockRequest.status.in_(("requested", "opened")),
                    )
                    .limit(1)
                )
            )
        for signal in candidates:
            assessment = frozen_assessment(signal)
            reason: DecisionReason = "invalid_signal"
            if assessment:
                reason = recovery.decision(
                    run,
                    settings,
                    signal,
                    assessment,
                    active,
                    now,
                    switch,
                    episode,
                    pending_shadow,
                    unified=ordinary_enabled,
                )
                if (
                    (ordinary_enabled or manual_shadow)
                    and is_ordinary(signal)
                    and reason in ("opened", "shadow_opened")
                    and await repo.has_experimental_bet(signal.id)
                ):
                    reason = "duplicate_signal"
            if reason in ("opened", "shadow_opened") and not await repo.has_closed_trigger(signal):
                reason = "invalid_signal"
            if reason in ("opened", "shadow_opened"):
                if position_busy:
                    reason = "position_busy"
                elif not stats.after_position(signal.confirmed_at):
                    reason = "before_position_closed"
            if reason == "opened" and assessment:
                bet = open_bet(run, settings, signal, assessment, now)
                if switch:
                    bet.risk_version = switch.version
                session.add(bet)
                active.append(bet)
                run.total_bets += 1
                stats.opened(bet)
                opened += 1
                opened_signals.append((signal, settings.doubling))
                position_busy = True
            elif reason == "shadow_opened":
                passive = recovery.horizon_shadow(settings, signal.horizon_minutes)
                session.add(
                    recovery.open_shadow(
                        run, settings, None if manual_shadow or passive else episode, signal, now
                    )
                )
                if not passive:
                    pending_shadow = True
                shadow_opened += 1
                position_busy = True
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
    events = prepare_opened(opened_signals, at or datetime.now(UTC))
    await commit_with_broadcast(session, events)
    return {
        "opened": opened,
        "settled": settled,
        "skipped": skipped,
        "shadow_opened": shadow_opened,
        "shadow_settled": shadow_settled,
    }
