from datetime import date as Date
from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from alpha_radar.event_reviews.periods import Period
from alpha_radar.event_reviews.recovery import RecoveryReview
from alpha_radar.event_simulator.schemas import SimulationSettings


class Group(BaseModel):
    key: str
    samples: int
    wins: int
    losses: int
    win_rate: Decimal | None
    net_pnl: Decimal | None
    stake: Decimal | None
    stake_return: Decimal | None
    mean_pnl: Decimal | None
    longest_loss: int | None
    wilson_95: tuple[Decimal, Decimal] | None


class Performance(BaseModel):
    opening: Decimal | None
    closing: Decimal | None
    net_pnl: Decimal | None
    period_return: Decimal | None
    opened: int
    settled: int
    voids: int
    pending: int
    valid: Group
    mean_win: Decimal | None
    mean_loss: Decimal | None
    profit_factor: Decimal | None
    profit_factor_reason: Literal["no_losses", "no_samples"] | None
    max_drawdown: Decimal | None
    drawdown_at: datetime | None
    carried_loss: int | None
    cross_period_loss: int | None
    loss_streak_at_end: int | None
    fixed_payout: Decimal | None
    breakeven: Decimal | None
    observed_ev: Decimal | None


class Point(BaseModel):
    at: datetime
    bankroll: Decimal


class CalendarRow(BaseModel):
    start: Date
    end: Date
    settled: int
    net_pnl: Decimal
    period_return: Decimal | None


class Calendar(BaseModel):
    daily: list[CalendarRow]
    weekly: list[CalendarRow]
    winning_days: int
    losing_days: int
    flat_days: int
    no_settlement_days: int
    active_win_share: Decimal | None


class Session(BaseModel):
    id: UUID
    started_at: datetime
    stopped_at: datetime | None
    strategy_version: str
    signal_version: str
    settlement_version: str
    settings: SimulationSettings
    sources: list[str]


class SignalQuality(BaseModel):
    total: int
    resolved: int
    wins: int
    losses: int
    pending: int
    missing: int
    win_rate: Decimal | None
    accepted: int
    skipped: int
    unknown: int
    acceptance: Decimal | None
    paper_wins: int
    paper_losses: int
    paper_win_rate: Decimal | None
    skip_reasons: dict[str, int]


class Latency(BaseModel):
    samples: int
    median_seconds: Decimal | None
    p90_seconds: Decimal | None
    max_seconds: Decimal | None


class Warnings(BaseModel):
    first_recorded_at: datetime | None
    observed_through: datetime
    count: int | None
    converted: int | None
    unconverted: int | None
    observing: int | None
    truncated: int | None
    strong_without_recorded_warning: int | None
    conversion_rate: Decimal | None
    recorded_strong_coverage: Decimal | None
    mean_lead_seconds: Decimal | None
    lead: Latency
    lead_buckets: dict[str, int] | None


class Alerts(BaseModel):
    queued: int
    attempts: int | None
    accepted: int
    failed: int
    expired: int
    without_delivery_rows: int
    to_queue: Latency
    to_provider: Latency


class Comparison(BaseModel):
    start: datetime
    cutoff: datetime
    same_elapsed: bool
    performance: Performance


class Review(BaseModel):
    session: Session
    period: Period
    timezone: Literal["Asia/Kuala_Lumpur"] = "Asia/Kuala_Lumpur"
    start: datetime
    end: datetime
    cutoff: datetime
    signal_scope_until: datetime
    observed_through: datetime
    in_progress: bool
    date: Date
    previous_date: Date
    current_date: Date
    next_date: Date | None
    performance: Performance
    equity: list[Point]
    calendar: Calendar
    groups: dict[str, list[Group]]
    signal_quality: SignalQuality
    warnings: Warnings
    alerts: Alerts
    recovery: RecoveryReview | None = None
    comparison: Comparison | None
    sample_level: Literal["insufficient", "initial", "research", "extended"]
    fingerprint: str = ""
