from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from alpha_radar.assets.models import json_type, uuid_type
from alpha_radar.db.base import Base


class ShockRequest(Base):
    __tablename__ = "event_shock_requests"
    __table_args__ = (Index("ix_shock_status_due", "status", "expiry"),)

    id: Mapped[UUID] = mapped_column(uuid_type, primary_key=True)
    session_id: Mapped[UUID] = mapped_column(uuid_type, ForeignKey("event_simulation_sessions.id"))
    asset_id: Mapped[UUID] = mapped_column(uuid_type, ForeignKey("assets.id"))
    symbol: Mapped[str] = mapped_column(String(16))
    horizon: Mapped[int]
    status: Mapped[str] = mapped_column(String(32))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    target: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expiry: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    evidence: Mapped[dict[str, object]] = mapped_column(json_type)
