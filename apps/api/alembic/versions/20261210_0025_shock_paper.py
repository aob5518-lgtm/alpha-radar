"""Persist real-time shock reservations and daily routing in the existing paper session."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261210_0025"
down_revision = "20261209_0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("event_simulation_sessions", sa.Column("shock_protection", JSONB()))
    op.create_table(
        "event_shock_requests",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "session_id", sa.Uuid(), sa.ForeignKey("event_simulation_sessions.id"), nullable=False
        ),
        sa.Column("asset_id", sa.Uuid(), sa.ForeignKey("assets.id"), nullable=False),
        sa.Column("symbol", sa.String(16), nullable=False),
        sa.Column("horizon", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        *(
            sa.Column(n, sa.DateTime(timezone=True), nullable=False)
            for n in ("at", "target", "expiry")
        ),
        sa.Column("evidence", JSONB(), nullable=False),
    )
    op.create_index("ix_shock_status_due", "event_shock_requests", ["status", "expiry"])
    op.drop_constraint("ck_shadow_score", "event_shadow_signals")
    op.create_check_constraint(
        "ck_shadow_score",
        "event_shadow_signals",
        "(version = 'event-shock-tip-shadow-v1' AND score = 0) OR "
        "(version <> 'event-shock-tip-shadow-v1' AND score BETWEEN 75 AND 100)",
    )


def downgrade() -> None:
    raise RuntimeError("Keep paper settlements and evidence when rolling back application images.")
