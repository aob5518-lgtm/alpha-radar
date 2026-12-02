from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from alpha_radar.assets.models import uuid_type
from alpha_radar.db.base import Base


class WarningFact(Base):
    __tablename__ = "event_early_warning_facts"
    __table_args__ = (
        Index("ix_warning_fact_version_observed", "strategy_version", "first_observed_at"),
        CheckConstraint("horizon_minutes IN (10,30)", name="ck_warning_fact_horizon"),
        CheckConstraint("direction IN ('higher','lower')", name="ck_warning_fact_direction"),
    )

    warning_id: Mapped[UUID] = mapped_column(uuid_type, primary_key=True)
    market_instrument_id: Mapped[UUID] = mapped_column(
        uuid_type, ForeignKey("market_instruments.id")
    )
    symbol: Mapped[str] = mapped_column(String(16))
    horizon_minutes: Mapped[int]
    direction: Mapped[str] = mapped_column(String(12))
    episode_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    score: Mapped[int]
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    first_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    strategy_version: Mapped[str] = mapped_column(String(32))
