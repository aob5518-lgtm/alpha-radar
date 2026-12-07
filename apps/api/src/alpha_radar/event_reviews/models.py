from datetime import date, datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from alpha_radar.assets.models import json_type, uuid_type
from alpha_radar.db.base import Base
from alpha_radar.event_reviews.periods import Period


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


class PaperAIReview(Base):
    __tablename__ = "event_paper_ai_reviews"
    __table_args__ = (
        CheckConstraint("period IN ('daily','weekly','monthly')", name="ck_paper_ai_period"),
        CheckConstraint("state IN ('running','ready','failed')", name="ck_paper_ai_state"),
    )

    session_id: Mapped[UUID] = mapped_column(
        uuid_type, ForeignKey("event_simulation_sessions.id"), primary_key=True
    )
    period: Mapped[Period] = mapped_column(String(8), primary_key=True)
    period_start: Mapped[date] = mapped_column(primary_key=True)
    attempt: Mapped[int]
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[Literal["running", "ready", "failed"]] = mapped_column(String(12))
    report: Mapped[dict[str, object] | None] = mapped_column(json_type)


class PaperReviewModel(Base):
    __tablename__ = "event_paper_review_model"

    id: Mapped[int] = mapped_column(primary_key=True)
    configured: Mapped[bool]
    automatic: Mapped[bool]
    encrypted_config: Mapped[str] = mapped_column(String(12000))
