"""Persist scheduled and manual paper review reports."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261206_0021"
down_revision = "20261206_0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "event_paper_ai_reviews",
        sa.Column("session_id", sa.Uuid(), sa.ForeignKey("event_simulation_sessions.id")),
        sa.Column("period", sa.String(8)),
        sa.Column("period_start", sa.Date()),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column("report", JSONB(), nullable=True),
        sa.PrimaryKeyConstraint("session_id", "period", "period_start"),
        sa.CheckConstraint("period IN ('daily','weekly','monthly')", name="ck_paper_ai_period"),
        sa.CheckConstraint("state IN ('running','ready','failed')", name="ck_paper_ai_state"),
    )


def downgrade() -> None:
    raise RuntimeError("Retain the persisted paper review reports.")
