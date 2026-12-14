import json
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.config import get_settings
from alpha_radar.errors import AppError
from alpha_radar.event_contracts.horizons import PAPER_HORIZONS, PaperHorizon, paper_snapshot_key
from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_contracts.shadow_repository import ShadowRepository
from alpha_radar.event_contracts.shadow_rules import (
    ORDINARY_MIN,
    STRONG_MIN,
)
from alpha_radar.event_contracts.shadow_schemas import ShadowAssessment, ShadowResponse
from alpha_radar.event_contracts.strategy import utc
from alpha_radar.event_simulator import recovery
from alpha_radar.event_simulator.models import SimulationBet, SimulationDecision, SimulationSession
from alpha_radar.event_simulator.recovery_models import RecoveryEpisode, RecoverySwitch
from alpha_radar.event_simulator.recovery_views import recovery_view
from alpha_radar.event_simulator.repository import SimulatorRepository
from alpha_radar.event_simulator.rules import (
    SimulationStats,
    admission_settings,
    day_budget,
    formal_stake,
    frozen_assessment,
    is_ordinary,
    performance,
    stake_block,
)
from alpha_radar.event_simulator.schemas import (
    CurrentSignal,
    Decision,
    DecisionReason,
    EquityPoint,
    Market,
    PaperBet,
    ProfitProtectionSettings,
    RecoverySettings,
    SessionSummary,
    SessionView,
    SignalClassPerformance,
    SimulationSettings,
    SimulatorState,
    Stats,
)
from alpha_radar.shock_shadow import account as shock_account
from alpha_radar.shock_shadow.monitor import board
from alpha_radar.shock_shadow.rules import instant

LAST_TICK_KEY = "alpha-radar:event-simulator-v1:last-tick"
MARKETS: tuple[Market, ...] = ("BTCUSDT", "ETHUSDT")


async def snapshot(
    redis: Redis,
    shadow: ShadowRepository,
    symbol: Market,
    horizon: PaperHorizon,
    now: datetime,
    run: SimulationSession | None,
    active: list[SimulationBet],
    switch: RecoverySwitch | None = None,
    episode: RecoveryEpisode | None = None,
    shadow_pending: bool = False,
    *,
    unified: bool = False,
) -> CurrentSignal:
    fallback = CurrentSignal(
        symbol=symbol,
        horizon_minutes=horizon,
        assessment=ShadowAssessment(reason="warming_up"),
        eligibility="signal_unavailable",
    )
    instrument = await shadow.instrument(symbol=symbol)
    if instrument is None:
        return fallback
    try:
        raw = await redis.get(paper_snapshot_key(instrument.id, horizon))
        sample = ShadowResponse.model_validate_json(raw) if isinstance(raw, str | bytes) else None
    except (RedisError, ValidationError):
        return fallback
    if (
        sample is None
        or sample.asset_id != instrument.asset_id
        or sample.market_instrument_id != instrument.id
        or sample.symbol != instrument.base_currency
        or sample.horizon_minutes != horizon
        or sample.valid_until is None
        or utc(sample.valid_until) <= now
    ):
        return fallback
    reference_price = sample.signal.reference_price if sample.signal else None
    if reference_price is None and sample.reference_instrument_id and sample.assessment.as_of:
        reference_price = await shadow.index_close(
            sample.reference_instrument_id, utc(sample.assessment.as_of)
        )
    reason: DecisionReason = "no_session" if run is None else "signal_unavailable"
    if run and run.status != "running":
        reason = "simulation_paused"
    if run and sample.signal:
        decision = await shadow.session.get(SimulationDecision, (run.id, sample.signal.id))
        if decision is not None:
            reason = decision.reason
        elif run.status == "running" or run.manual_shadow_at is not None:
            signal = await shadow.session.get(EventShadowSignal, sample.signal.id)
            assembly = frozen_assessment(signal) if signal else None
            if signal and assembly:
                reason = recovery.decision(
                    run,
                    admission_settings(run.settings_snapshot, unified),
                    signal,
                    assembly,
                    active,
                    now,
                    switch,
                    episode,
                    shadow_pending,
                    unified=unified,
                )
                if (
                    (unified or run.manual_shadow_at is not None)
                    and is_ordinary(signal)
                    and reason in ("opened", "shadow_opened")
                    and await SimulatorRepository(shadow.session).has_experimental_bet(signal.id)
                ):
                    reason = "duplicate_signal"
                if reason in ("opened", "shadow_opened"):
                    reason = "eligible"
    return CurrentSignal(
        symbol=symbol,
        horizon_minutes=horizon,
        assessment=sample.assessment,
        reference_price=reference_price,
        eligibility=reason,
    )


async def state(
    db: AsyncSession,
    run_id: UUID | None,
    before: UUID | None,
    sessions_before: UUID | None,
    *,
    include_history: bool = True,
) -> SimulatorState:
    now = datetime.now(UTC)
    repo = SimulatorRepository(db)
    current = await repo.current()
    run = await db.get(SimulationSession, run_id) if run_id else current
    if run_id is not None and run is None:
        raise AppError(
            status_code=404, code="simulation_not_found", message="Simulation was not found."
        )
    sessions, next_session = await repo.sessions_page(sessions_before)
    unified = get_settings().event_ordinary_signals_enabled
    shock = bool(get_settings().event_shock_paper_enabled and (run is None or run == current))
    protection = shock_account.current(run, now) if shock and run and run.shock_protection else None
    scan_at = None
    defaults = admission_settings(SimulationSettings(), unified)
    stats = SimulationStats.model_validate(run.stats) if run else SimulationStats()
    session_view = None
    equity: list[EquityPoint] = []
    active: list[SimulationBet] = []
    history: list[SimulationBet] = []
    decisions: list[SimulationDecision] = []
    next_cursor = None
    starting = run.starting_bankroll if run else defaults.starting_bankroll
    if run:
        active = await repo.active(run.id)
        settings = SimulationSettings.model_validate(run.settings_snapshot)
        reserved = sum((bet.virtual_stake for bet in active), Decimal(0))
        next_stake = formal_stake(settings, run.current_bankroll, stats.doubling_step)
        session_view = SessionView(
            **SessionSummary.model_validate(run).model_dump(),
            strategy_version=run.strategy_version,
            signal_version=run.signal_version,
            settlement_version=run.settlement_version,
            settings_snapshot=settings,
            current_bankroll=run.current_bankroll,
            available_bankroll=run.current_bankroll - reserved,
            max_bankroll=run.max_bankroll,
            max_drawdown=run.max_drawdown,
            cooldown_until=run.cooldown_until
            if run.cooldown_until and utc(run.cooldown_until) > now
            else None,
            daily_limit_reached=day_budget(run, settings, now) <= reserved,
            total_bets=run.total_bets,
            settled_bets=run.settled_bets,
            active_bets=len(active),
            net_pnl=run.current_bankroll - starting,
            doubling_step=stats.doubling_step,
            next_stake=next_stake,
            next_stake_block=stake_block(run, settings, now, next_stake),
        )
        if include_history:
            history, next_cursor = await repo.history(run.id, before)
        decisions = await repo.decisions(run.id)
        equity = [EquityPoint(at=run.started_at, bankroll=starting)]
        for trade in await repo.equity(run):
            if trade.settled_at is not None and trade.bankroll_after is not None:
                equity.append(EquityPoint(at=trade.settled_at, bankroll=trade.bankroll_after))
    current_active = (
        active
        if current is not None and run is not None and current.id == run.id
        else await repo.active(current.id)
        if current is not None
        else []
    )
    shadow = ShadowRepository(db)
    current_switch = await db.get(RecoverySwitch, current.id) if current else None
    episode = await recovery.active_episode(db, current.id) if current and current_switch else None
    shadow_pending = bool(
        current
        and (episode or current.manual_shadow_at is not None)
        and await recovery.pending_shadow(db, current.id)
    )
    switch = (
        current_switch
        if run and current and current.id == run.id
        else (await db.get(RecoverySwitch, run.id) if run else None)
    )
    async with Redis.from_url(get_settings().redis_url, socket_timeout=1) as redis:  # pyright: ignore[reportUnknownMemberType]
        shock_board = await board(db, redis, now, run.id if run else None) if shock else None
        signals = (
            []
            if shock
            else [
                await snapshot(
                    redis,
                    shadow,
                    symbol,
                    horizon,
                    now,
                    current,
                    current_active,
                    current_switch,
                    episode,
                    shadow_pending,
                    unified=unified,
                )
                for symbol in MARKETS
                for horizon in PAPER_HORIZONS
                if horizon <= 30 or current is not None
            ]
        )
        last_tick = None
        try:
            if shock:
                raw_scan = await redis.get("alpha-radar:shock-paper:scan")
                if isinstance(raw_scan, bytes):
                    scan_at = instant(int(json.loads(raw_scan)["scan_ms"]))
            raw = await redis.get(LAST_TICK_KEY)
            if isinstance(raw, bytes):
                last_tick = datetime.fromisoformat(raw.decode())
        except (RedisError, ValueError):
            pass
    classes: dict[str, SignalClassPerformance] = {}
    if run and run.cohort == "strong":
        for key, low, high in (
            ("ordinary", ORDINARY_MIN, STRONG_MIN - 1),
            ("strong", STRONG_MIN, 100),
        ):
            bets, wins, losses, pnl = await repo.class_totals(run.id, low, high)
            classes[key] = SignalClassPerformance(
                bets=bets,
                wins=wins,
                losses=losses,
                net_pnl=pnl,
                win_rate=Decimal(wins) * 100 / (wins + losses) if wins + losses else None,
            )
    return SimulatorState(
        shock_board=shock_board,
        shock_enabled=shock,
        shock_mode=protection.mode if protection else "normal",
        shock_streak=protection.shadow_wins if protection else 0,
        shock_scan_at=scan_at,
        profit_protection_settings=(
            protection.settings if protection else ProfitProtectionSettings() if shock else None
        ),
        shock_day_pnl=protection.equity - protection.day_start if protection else None,
        last_tick_at=last_tick,
        current_session_id=current.id if current else None,
        session=session_view,
        defaults=defaults,
        sessions=[SessionSummary.model_validate(item) for item in sessions],
        next_session_cursor=next_session,
        signals=signals,
        active_bets=[PaperBet.model_validate(item) for item in active],
        history=[PaperBet.model_validate(item) for item in history],
        next_cursor=next_cursor,
        performance=performance(stats.overall, starting),
        markets={
            key: performance(stats.markets.get(key, Stats()), starting)
            for key in (f"{symbol}:{horizon}" for symbol in MARKETS for horizon in PAPER_HORIZONS)
        },
        score_buckets={
            key: performance(stats.score_buckets.get(key, Stats()), starting)
            for key in ("<85", "85–89", "90–94", "95–100")
        },
        directions={
            key: performance(stats.directions.get(key, Stats()), starting)
            for key in ("higher", "lower")
        },
        equity=equity,
        decisions=[Decision.model_validate(item) for item in decisions],
        recovery=await recovery_view(db, run, switch, include_history=include_history)
        if run
        else None,
        recovery_settings=(
            RecoverySettings(
                enabled=switch.enabled, loss_limit=switch.loss_limit, win_target=switch.win_target
            )
            if switch
            else RecoverySettings(enabled=False)
            if run and run.cohort == "strong"
            else None
        ),
        unified_admission=unified,
        signal_classes=classes,
    )
