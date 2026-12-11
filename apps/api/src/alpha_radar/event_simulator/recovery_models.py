from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    text,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column

from alpha_radar.assets.models import json_type, uuid_type
from alpha_radar.db.base import Base
from alpha_radar.event_simulator.models import cash, ratio
from alpha_radar.event_simulator.schemas import BetStatus
from alpha_radar.market_data.models import financial_numeric

FIXED_COOLDOWN = "fixed-cooldown-v1"
HORIZON_SHADOW = "horizon-shadow-v1"
SHADOW_RECOVERY = "shadow-recovery-v1"
LOSS_LIMIT = 2
WIN_TARGET = 1
Trigger = Literal["loss_streak", "legacy_cooldown"]
EndReason = Literal["shadow_win", "session_archived", "manual_resume"]


class RecoverySwitch(Base):
    __tablename__ = "event_simulation_risk_switches"
    __table_args__ = (
        CheckConstraint("loss_limit BETWEEN 1 AND 10", name="ck_recovery_loss_limit"),
        CheckConstraint("win_target BETWEEN 1 AND 10", name="ck_recovery_win_target"),
    )

    simulation_session_id: Mapped[UUID] = mapped_column(
        uuid_type, ForeignKey("event_simulation_sessions.id"), primary_key=True
    )
    activated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    previous_version: Mapped[str] = mapped_column(String(32))
    version: Mapped[str] = mapped_column(String(32))
    opening_bankroll: Mapped[Decimal] = mapped_column(cash)
    opening_bet_count: Mapped[int]
    opening_active_bets: Mapped[list[str]] = mapped_column(json_type)
    opening_loss_count: Mapped[int]
    opening_cooldown_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rollback_checkpoint: Mapped[dict[str, int] | None] = mapped_column(json_type)
    enabled: Mapped[bool] = mapped_column(default=True, server_default=true())
    loss_limit: Mapped[int] = mapped_column(default=LOSS_LIMIT, server_default="2")
    win_target: Mapped[int] = mapped_column(default=WIN_TARGET, server_default="1")


class RecoveryEpisode(Base):
    __tablename__ = "event_shadow_recovery_episodes"
    __table_args__ = (
        CheckConstraint("shadow_win_streak >= 0", name="ck_recovery_win_streak"),
        Index(
            "uq_recovery_active",
            "simulation_session_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
            sqlite_where=text("ended_at IS NULL"),
        ),
        Index("ix_recovery_trigger", "simulation_session_id", "triggered_at"),
    )

    id: Mapped[UUID] = mapped_column(uuid_type, primary_key=True, default=uuid4)
    simulation_session_id: Mapped[UUID] = mapped_column(
        uuid_type, ForeignKey("event_simulation_risk_switches.simulation_session_id")
    )
    version: Mapped[str] = mapped_column(String(32))
    triggered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    trigger_reason: Mapped[Trigger] = mapped_column(String(24))
    trigger_loss_count: Mapped[int]
    trigger_bet_id: Mapped[UUID | None] = mapped_column(
        uuid_type, ForeignKey("event_paper_bets.id")
    )
    shadow_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    end_reason: Mapped[EndReason | None] = mapped_column(String(24))
    recovery_bet_id: Mapped[UUID | None] = mapped_column(uuid_type)
    shadow_win_streak: Mapped[int] = mapped_column(default=0, server_default="0")


class RecoveryBet(Base):
    __tablename__ = "event_recovery_shadow_bets"
    __table_args__ = (
        UniqueConstraint("simulation_session_id", "event_signal_id", name="uq_recovery_signal"),
        CheckConstraint("status IN ('active','win','loss','void')", name="ck_recovery_bet_status"),
        CheckConstraint(
            "hypothetical_stake > 0 AND payout_multiplier > 1", name="ck_recovery_stake"
        ),
        Index(
            "uq_recovery_pending",
            "simulation_session_id",
            unique=True,
            postgresql_where=text("status = 'active' AND version <> 'horizon-shadow-v1'"),
            sqlite_where=text("status = 'active' AND version <> 'horizon-shadow-v1'"),
        ),
        Index("ix_recovery_bet_history", "simulation_session_id", "created_at", "id"),
        Index("ix_recovery_bet_due", "expiry_at", postgresql_where=text("status = 'active'")),
    )

    id: Mapped[UUID] = mapped_column(uuid_type, primary_key=True, default=uuid4)
    simulation_session_id: Mapped[UUID] = mapped_column(
        uuid_type, ForeignKey("event_simulation_sessions.id", name="fk_recovery_bet_session")
    )
    episode_id: Mapped[UUID | None] = mapped_column(
        uuid_type, ForeignKey("event_shadow_recovery_episodes.id")
    )
    event_signal_id: Mapped[UUID] = mapped_column(uuid_type, ForeignKey("event_shadow_signals.id"))
    version: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expiry_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    hypothetical_stake: Mapped[Decimal] = mapped_column(cash)
    payout_multiplier: Mapped[Decimal] = mapped_column(ratio)
    status: Mapped[BetStatus] = mapped_column(String(12))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    settlement_price: Mapped[Decimal | None] = mapped_column(financial_numeric)
    hypothetical_pnl: Mapped[Decimal | None] = mapped_column(cash)
