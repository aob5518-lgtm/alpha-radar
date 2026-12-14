from datetime import datetime, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, ValidationError

from alpha_radar.event_contracts.horizons import (
    EXTENDED_SETTLEMENT_VERSION,
    PAPER_HORIZONS,
    freshness,
    paper_signal_version,
)
from alpha_radar.event_contracts.shadow_models import EventShadowSignal
from alpha_radar.event_contracts.shadow_rules import (
    ORDINARY_MIN,
    PROXY,
    SETTLEMENT_VERSION,
    STRONG_MIN,
)
from alpha_radar.event_contracts.shadow_schemas import ShadowAssessment
from alpha_radar.event_contracts.shadow_strategy import proxy_result
from alpha_radar.event_contracts.strategy import utc
from alpha_radar.event_simulator.models import SimulationBet, SimulationSession
from alpha_radar.event_simulator.schemas import (
    DecisionReason,
    Performance,
    SimulationSettings,
    Stats,
)
from alpha_radar.shock_shadow.settlement import MINUTE_BOUND_SOURCE, bounded_result

CENT = Decimal(".01")
RATIO = Decimal(".0000000001")
PERCENT = Decimal(100)


def admission_settings(snapshot: object, unified: bool) -> SimulationSettings:
    settings = SimulationSettings.model_validate(snapshot)
    if unified:
        return settings.model_copy(
            update={"allow_regular_signals": True, "minimum_score": ORDINARY_MIN}
        )
    return settings


def is_ordinary(signal: EventShadowSignal) -> bool:
    return (
        ORDINARY_MIN <= signal.score < STRONG_MIN
        and signal.direction in ("higher", "lower")
        and signal.assessment.get("state") == signal.direction.upper()
    )


class SimulationStats(BaseModel):
    overall: Stats = Field(default_factory=Stats)
    markets: dict[str, Stats] = Field(default_factory=dict)
    score_buckets: dict[str, Stats] = Field(default_factory=dict)
    directions: dict[str, Stats] = Field(default_factory=dict)
    doubling_step: int = Field(default=0, ge=0, le=6)
    doubling_revision: UUID | None = None
    position_closed_at: datetime | None = None

    def close_position(self, now: datetime) -> None:
        if self.position_closed_at is None or now > self.position_closed_at:
            self.position_closed_at = now

    def after_position(self, confirmed: datetime) -> bool:
        return self.position_closed_at is None or utc(confirmed) > self.position_closed_at

    def doubling_ticket(self, run: SimulationSession) -> dict[str, str | int]:
        return {"revision": str(self.doubling_revision or run.id), "step": self.doubling_step}

    def settle_doubling(
        self, run: SimulationSession, bet: SimulationBet, result: Literal["win", "loss", "void"]
    ) -> None:
        if result == "void" or bet.assessment.get("doubling_ticket") != self.doubling_ticket(run):
            return
        ladder = SimulationSettings.model_validate(bet.settings_snapshot).doubling
        if ladder.enabled:
            self.doubling_step = (
                self.doubling_step + 1
                if result == "loss" and self.doubling_step < ladder.max_doubles
                else 0
            )

    def groups(self, bet: SimulationBet) -> list[Stats]:
        score = bet.signal_score
        bucket = (
            "shock"
            if score == 0
            else "<85"
            if score < 85
            else "85–89"
            if score < 90
            else "90–94"
            if score < 95
            else "95–100"
        )
        return [
            self.overall,
            self.markets.setdefault(f"{bet.symbol}:{bet.horizon_minutes}", Stats()),
            self.score_buckets.setdefault(bucket, Stats()),
            self.directions.setdefault(bet.direction, Stats()),
        ]

    def opened(self, bet: SimulationBet) -> None:
        for group in self.groups(bet):
            group.bets += 1

    def settled(
        self, bet: SimulationBet, result: Literal["win", "loss", "void"], pnl: Decimal
    ) -> None:
        for group in self.groups(bet):
            if result == "win":
                group.wins += 1
                group.winning_pnl += pnl
                group.current_losing_streak = 0
            elif result == "loss":
                group.losses += 1
                group.losing_pnl -= pnl
                group.current_losing_streak += 1
                group.max_losing_streak = max(group.max_losing_streak, group.current_losing_streak)
            else:
                group.voids += 1


def performance(stats: Stats, starting_bankroll: Decimal) -> Performance:
    resolved = stats.wins + stats.losses
    net = stats.winning_pnl - stats.losing_pnl
    return Performance(
        **stats.model_dump(),
        win_rate=(stats.wins * PERCENT / resolved).quantize(RATIO) if resolved else None,
        net_pnl=net,
        return_percent=(net * PERCENT / starting_bankroll).quantize(RATIO),
        profit_factor=(stats.winning_pnl / stats.losing_pnl).quantize(RATIO)
        if stats.losing_pnl
        else None,
        average_win=(stats.winning_pnl / stats.wins).quantize(CENT) if stats.wins else None,
        average_loss=(stats.losing_pnl / stats.losses).quantize(CENT) if stats.losses else None,
    )


def roll_day(run: SimulationSession, now: datetime) -> None:
    if run.day < now.date():
        run.day = now.date()
        run.day_start_bankroll = run.current_bankroll


def day_budget(run: SimulationSession, settings: SimulationSettings, now: datetime) -> Decimal:
    baseline = run.day_start_bankroll if run.day == now.date() else run.current_bankroll
    return baseline * settings.max_daily_loss_percent / PERCENT + min(
        Decimal(0), run.current_bankroll - baseline
    )


def stake_for(settings: SimulationSettings, bankroll: Decimal) -> Decimal:
    requested = (
        settings.fixed_stake
        if settings.stake_mode == "fixed"
        else (bankroll * settings.stake_percent / PERCENT)
    )
    return min(requested, bankroll * Decimal(".02")).quantize(CENT, rounding=ROUND_DOWN)


def formal_stake(settings: SimulationSettings, bankroll: Decimal, step: int) -> Decimal:
    ladder = settings.doubling
    if not ladder.enabled:
        return stake_for(settings, bankroll)
    return (ladder.initial_stake * ladder.multiplier**step).quantize(CENT, rounding=ROUND_DOWN)


def stake_block(
    run: SimulationSession, settings: SimulationSettings, now: datetime, stake: Decimal
) -> Literal["insufficient_bankroll", "daily_loss_limit"] | None:
    if stake < CENT or stake > run.current_bankroll:
        return "insufficient_bankroll"
    if stake > day_budget(run, settings, now):
        return "daily_loss_limit"
    return None


def frozen_assessment(signal: EventShadowSignal) -> ShadowAssessment | None:
    try:
        assessment = ShadowAssessment.model_validate(signal.assessment)
    except ValidationError:
        return None
    confirmed = utc(signal.confirmed_at)
    generated = utc(signal.generated_at)
    if (
        signal.version != paper_signal_version(signal.horizon_minutes)
        or signal.settlement_version
        != (EXTENDED_SETTLEMENT_VERSION if signal.horizon_minutes > 30 else SETTLEMENT_VERSION)
        or signal.reference_source != PROXY
        or signal.settlement_source != PROXY
        or signal.reference_instrument_id == signal.market_instrument_id
        or signal.reference_price <= 0
        or signal.horizon_minutes not in PAPER_HORIZONS
        or signal.direction not in ("higher", "lower")
        or assessment.state not in (signal.direction.upper(), f"STRONG_{signal.direction.upper()}")
        or assessment.direction != signal.direction
        or assessment.score != signal.score
        or assessment.as_of is None
        or utc(assessment.as_of) != confirmed
        or assessment.episode_at is None
        or utc(assessment.episode_at) != utc(signal.episode_at)
        or not confirmed <= generated < confirmed + freshness(signal.horizon_minutes)
        or utc(signal.expires_at) != confirmed + timedelta(minutes=signal.horizon_minutes)
    ):
        return None
    return assessment


def eligibility(
    run: SimulationSession,
    settings: SimulationSettings,
    signal: EventShadowSignal,
    assessment: ShadowAssessment,
    active: list[SimulationBet],
    now: datetime,
    *,
    shadow: bool = False,
    unified: bool = False,
    manual_shadow: bool = False,
) -> DecisionReason:
    if not manual_shadow and (
        run.status != "running" or utc(signal.confirmed_at) < utc(run.accept_after)
    ):
        return "simulation_paused"
    if (
        not utc(signal.generated_at)
        <= now
        < utc(signal.confirmed_at) + freshness(signal.horizon_minutes)
        or signal.result != "pending"
    ):
        return "signal_expired"
    if signal.symbol not in settings.markets:
        return "market_disabled"
    if signal.horizon_minutes not in settings.horizons and not (
        shadow and signal.horizon_minutes in (30, 60, 1440)
    ):
        return "horizon_disabled"
    if unified and (
        not ORDINARY_MIN <= signal.score <= 100
        or (
            not is_ordinary(signal)
            and not (
                signal.score >= STRONG_MIN and assessment.state in ("STRONG_HIGHER", "STRONG_LOWER")
            )
        )
    ):
        return "score_below_threshold" if signal.score < ORDINARY_MIN else "invalid_signal"
    if assessment.state == "WAIT" or (
        assessment.state not in ("STRONG_HIGHER", "STRONG_LOWER")
        and ((shadow and not unified) or not settings.allow_regular_signals)
    ):
        return "signal_not_strong"
    if signal.score < (
        max(settings.minimum_score, STRONG_MIN)
        if shadow and not unified
        else settings.minimum_score
    ):
        return "score_below_threshold"
    if not manual_shadow and run.cooldown_until and now < utc(run.cooldown_until):
        return "cooldown"
    if any(
        bet.market_instrument_id == signal.market_instrument_id
        and bet.horizon_minutes == signal.horizon_minutes
        for bet in active
    ):
        return "existing_active_bet"
    extended = signal.horizon_minutes > 30
    slot_count = sum((bet.horizon_minutes > 30) == extended for bet in active)
    if slot_count >= (1 if extended else settings.max_active_bets):
        return "max_active_bets"
    stats = SimulationStats.model_validate(run.stats or {})
    stake = (
        stake_for(settings, run.current_bankroll)
        if shadow
        else formal_stake(settings, run.current_bankroll, stats.doubling_step)
    )
    reserved = sum((bet.virtual_stake for bet in active), Decimal(0))
    if stake < CENT or stake > run.current_bankroll - reserved:
        return "insufficient_bankroll"
    if not shadow and day_budget(run, settings, now) < stake + reserved:
        return "daily_loss_limit"
    return "opened"


def settled_outcome(
    direction: Literal["higher", "lower"],
    reference: Decimal,
    expiry_at: datetime,
    signal: EventShadowSignal,
    now: datetime,
) -> Literal["win", "loss", "void"] | None:
    if (
        utc(expiry_at) > now
        or signal.settled_at is None
        or not utc(expiry_at) <= utc(signal.settled_at) <= now
    ):
        return None
    price = signal.settled_price
    if signal.settlement_source == MINUTE_BOUND_SOURCE:
        if signal.version != "event-shock-tip-shadow-v1" or price is not None:
            return None
        bound = bounded_result(
            signal.assessment.get("settlement_minute"),
            direction,
            reference,
            expiry_at,
            signal.settled_at,
        )
        return bound if bound == signal.result else None
    if signal.result == "missing" and price is None:
        return "void"
    if (
        signal.result == "tie"
        and (signal.version == "event-shock-tip-shadow-v1" or signal.horizon_minutes in (60, 1440))
        and price == reference
    ):
        return "void"
    if signal.result in ("win", "loss") and price is not None and price > 0:
        outcome = proxy_result(direction, reference, price)
        if outcome in ("win", "loss"):
            return outcome
    return None


def cash_result(
    stake: Decimal, multiplier: Decimal, result: Literal["win", "loss", "void"]
) -> tuple[Decimal, Decimal]:
    gross = (
        (stake * multiplier).quantize(CENT, rounding=ROUND_HALF_UP)
        if result == "win"
        else stake
        if result == "void"
        else Decimal("0.00")
    )
    return gross, gross - stake
