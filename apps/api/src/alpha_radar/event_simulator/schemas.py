from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from alpha_radar.event_contracts.horizons import PaperHorizon
from alpha_radar.event_contracts.shadow_rules import Direction, State
from alpha_radar.event_contracts.shadow_schemas import ShadowAssessment
from alpha_radar.shock_shadow.monitor import ShockBoard

Market = Literal["BTCUSDT", "ETHUSDT"]
SessionStatus = Literal["running", "paused", "archived"]
SimulationCohort = Literal["strong", "ordinary"]
BetStatus = Literal["active", "win", "loss", "void"]
DecisionReason = Literal[
    "opened",
    "eligible",
    "no_session",
    "signal_unavailable",
    "invalid_signal",
    "signal_expired",
    "signal_not_strong",
    "score_below_threshold",
    "existing_active_bet",
    "daily_loss_limit",
    "cooldown",
    "market_disabled",
    "horizon_disabled",
    "simulation_paused",
    "duplicate_signal",
    "max_active_bets",
    "insufficient_bankroll",
    "recovery_draining",
    "recovery_pending",
    "shadow_opened",
    "before_recovery",
    "before_shadow",
    "position_busy",
    "before_position_closed",
]

VERSION = "event-paper-simulator-v1"
PAYOUT_SOURCE = "simulation_assumption"


class HorizonSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    horizons: tuple[PaperHorizon, ...] = Field(default=(10, 30), max_length=4)
    payout_10m: Decimal = Field(default=Decimal("1.80"), gt=1, le=10, decimal_places=2)
    payout_30m: Decimal = Field(default=Decimal("1.80"), gt=1, le=10, decimal_places=2)
    payout_60m: Decimal = Field(default=Decimal("1.80"), gt=1, le=10, decimal_places=2)
    payout_1440m: Decimal = Field(default=Decimal("1.80"), gt=1, le=10, decimal_places=2)

    @field_validator("horizons")
    @classmethod
    def unique_horizons(cls, value: tuple[PaperHorizon, ...]) -> tuple[PaperHorizon, ...]:
        if len(set(value)) != len(value):
            raise ValueError("Selections must be unique")
        return value

    def payout(self, horizon: PaperHorizon) -> Decimal:
        return {
            10: self.payout_10m,
            30: self.payout_30m,
            60: self.payout_60m,
            1440: self.payout_1440m,
        }[horizon]


class SaveHorizonSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: UUID
    settings: HorizonSettings

    @field_validator("settings")
    @classmethod
    def explicit_settings(cls, settings: HorizonSettings) -> HorizonSettings:
        if settings.model_fields_set != set(HorizonSettings.model_fields):
            raise ValueError("Provide all horizon settings.")
        return settings


class DoublingSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = Field(default=False, strict=True)
    initial_stake: Decimal = Field(
        default=Decimal("1"), ge=Decimal("0.01"), le=200_000, decimal_places=2
    )
    multiplier: Decimal = Field(default=Decimal("2"), gt=1, le=10, decimal_places=2)
    max_doubles: int = Field(default=6, ge=1, le=6, strict=True)


class MoneyManagementSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    markets: tuple[Market, ...] = Field(min_length=1, max_length=2)
    stake_mode: Literal["fixed", "percentage"]
    fixed_stake: Decimal = Field(ge=Decimal("0.01"), le=200_000, decimal_places=2)
    stake_percent: Decimal = Field(ge=Decimal("0.01"), le=2, decimal_places=2)
    max_daily_loss_percent: Decimal = Field(ge=Decimal("0.01"), le=100, decimal_places=2)
    doubling: DoublingSettings

    @field_validator("markets")
    @classmethod
    def unique_markets(cls, value: tuple[Market, ...]) -> tuple[Market, ...]:
        if len(set(value)) != len(value):
            raise ValueError("Selections must be unique")
        return value


class SaveMoneyManagementSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: UUID
    settings: MoneyManagementSettings


class SimulationSettings(HorizonSettings):
    starting_bankroll: Decimal = Field(
        default=Decimal("10000"), ge=1, le=10_000_000, decimal_places=2
    )
    markets: tuple[Market, ...] = Field(default=("BTCUSDT", "ETHUSDT"), min_length=1, max_length=2)
    allow_regular_signals: bool = False
    minimum_score: int = Field(default=85, ge=75, le=100)
    stake_mode: Literal["fixed", "percentage"] = "percentage"
    fixed_stake: Decimal = Field(
        default=Decimal("100"), ge=Decimal("0.01"), le=200_000, decimal_places=2
    )
    stake_percent: Decimal = Field(default=Decimal("1"), ge=Decimal("0.01"), le=2, decimal_places=2)
    max_daily_loss_percent: Decimal = Field(
        default=Decimal("5"), ge=Decimal("0.01"), le=100, decimal_places=2
    )
    max_consecutive_losses: int = Field(default=5, ge=1, le=50)
    cooldown_minutes: int = Field(default=60, ge=1, le=1440)
    max_active_bets: int = Field(default=4, ge=1, le=4)
    doubling: DoublingSettings = Field(default_factory=DoublingSettings)

    @field_validator("markets")
    @classmethod
    def unique_values(cls, value: tuple[object, ...]) -> tuple[object, ...]:
        if len(set(value)) != len(value):
            raise ValueError("Selections must be unique")
        return value


class Stats(BaseModel):
    bets: int = 0
    wins: int = 0
    losses: int = 0
    voids: int = 0
    winning_pnl: Decimal = Decimal(0)
    losing_pnl: Decimal = Decimal(0)
    current_losing_streak: int = 0
    max_losing_streak: int = 0


class Performance(Stats):
    win_rate: Decimal | None
    net_pnl: Decimal
    return_percent: Decimal
    profit_factor: Decimal | None
    average_win: Decimal | None
    average_loss: Decimal | None


class SessionSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    created_at: datetime
    started_at: datetime
    stopped_at: datetime | None
    status: SessionStatus
    cohort: SimulationCohort = "strong"
    manual_shadow_at: datetime | None = None


class SessionView(SessionSummary):
    strategy_version: str
    signal_version: str
    settlement_version: str
    settings_snapshot: SimulationSettings
    current_bankroll: Decimal
    available_bankroll: Decimal
    max_bankroll: Decimal
    max_drawdown: Decimal
    cooldown_until: datetime | None
    daily_limit_reached: bool
    total_bets: int
    settled_bets: int
    active_bets: int
    net_pnl: Decimal
    doubling_step: int = 0
    next_stake: Decimal | None = None
    next_stake_block: Literal["insufficient_bankroll", "daily_loss_limit"] | None = None


class PaperBet(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    simulation_session_id: UUID
    event_signal_id: UUID
    market_instrument_id: UUID
    symbol: Market
    horizon_minutes: PaperHorizon
    direction: Direction
    signal_state: State
    signal_score: int
    signal_version: str
    risk_version: str
    signal_generated_at: datetime
    bet_created_at: datetime
    reference_price: Decimal
    reference_source: str
    expiry_at: datetime
    virtual_stake: Decimal
    payout_multiplier: Decimal
    payout_source: Literal["simulation_assumption"]
    breakeven_probability: Decimal
    assessment: ShadowAssessment
    settings_snapshot: SimulationSettings
    status: BetStatus
    settled_at: datetime | None
    settlement_price: Decimal | None
    settlement_source: str
    gross_return: Decimal | None
    net_pnl: Decimal | None
    bankroll_before: Decimal | None
    bankroll_after: Decimal | None


class Decision(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    event_signal_id: UUID
    reason: DecisionReason
    decided_at: datetime
    symbol: Market
    horizon_minutes: PaperHorizon


class CurrentSignal(BaseModel):
    symbol: Market
    horizon_minutes: PaperHorizon
    assessment: ShadowAssessment
    reference_price: Decimal | None = None
    eligibility: DecisionReason


class EquityPoint(BaseModel):
    at: datetime
    bankroll: Decimal


class ShadowBetView(BaseModel):
    id: UUID
    event_signal_id: UUID
    market_instrument_id: UUID
    symbol: str
    horizon_minutes: int
    direction: str
    score: int
    reference_price: Decimal
    created_at: datetime
    expiry_at: datetime
    status: BetStatus
    hypothetical_stake: Decimal
    hypothetical_pnl: Decimal | None
    manual: bool = False


class ShadowTotals(BaseModel):
    wins: int = 0
    losses: int = 0
    voids: int = 0
    pending: int = 0
    hypothetical_pnl: Decimal = Decimal(0)


class RecoverySettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = Field(default=True, strict=True)
    loss_limit: int = Field(default=2, ge=1, le=10, strict=True)
    win_target: int = Field(default=1, ge=1, le=10, strict=True)


class ProfitProtectionSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = Field(default=True, strict=True)
    profit_percent: Decimal = Field(
        default=Decimal("3"), ge=Decimal("0.01"), le=100, max_digits=5, decimal_places=2
    )
    win_target: int = Field(default=3, ge=1, le=100, strict=True)


class SaveProfitProtectionSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: UUID
    settings: ProfitProtectionSettings

    @field_validator("settings")
    @classmethod
    def require_explicit_settings(
        cls, settings: ProfitProtectionSettings
    ) -> ProfitProtectionSettings:
        if settings.model_fields_set != set(ProfitProtectionSettings.model_fields):
            raise ValueError("Provide all three profit protection settings.")
        return settings


class SaveRecoverySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: UUID
    settings: RecoverySettings

    @field_validator("settings")
    @classmethod
    def require_explicit_settings(cls, settings: RecoverySettings) -> RecoverySettings:
        if settings.model_fields_set != set(RecoverySettings.model_fields):
            raise ValueError("Provide all three automatic shadow settings.")
        return settings


class RecoveryView(BaseModel):
    version: str
    state: Literal["normal", "draining", "shadow", "archived"]
    loss_count: int
    loss_limit: int
    win_target: int = 1
    shadow_win_streak: int = 0
    triggered_at: datetime | None
    trigger_reason: Literal["loss_streak", "legacy_cooldown"] | None
    recovered_at: datetime | None
    recovery_count: int
    totals: ShadowTotals
    active_bet: ShadowBetView | None
    history: list[ShadowBetView]


class SignalClassPerformance(BaseModel):
    bets: int
    wins: int
    losses: int
    win_rate: Decimal | None
    net_pnl: Decimal


class SimulatorState(BaseModel):
    shock_board: ShockBoard | None = None
    shock_enabled: bool = False
    shock_mode: Literal["normal", "protected_paper", "recovery_shadow"] = "normal"
    shock_streak: int = 0
    shock_day_pnl: Decimal | None = None
    shock_scan_at: datetime | None = None
    profit_protection_settings: ProfitProtectionSettings | None = None
    last_tick_at: datetime | None = None
    current_session_id: UUID | None
    session: SessionView | None
    defaults: SimulationSettings
    sessions: list[SessionSummary]
    next_session_cursor: UUID | None = None
    signals: list[CurrentSignal]
    active_bets: list[PaperBet]
    history: list[PaperBet]
    next_cursor: UUID | None = None
    performance: Performance
    markets: dict[str, Performance]
    score_buckets: dict[str, Performance]
    directions: dict[str, Performance]
    equity: list[EquityPoint]
    decisions: list[Decision]
    recovery: RecoveryView | None = None
    recovery_settings: RecoverySettings | None = None
    unified_admission: bool = False
    signal_classes: dict[str, SignalClassPerformance] = Field(default_factory=dict)


class NewSimulation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_session_id: UUID | None
    settings: SimulationSettings


class ControlSimulation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: UUID
    action: Literal["start", "pause", "shadow"]
