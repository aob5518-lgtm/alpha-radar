"""Preserve first observed early warnings for read-only strategy review."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_0017"
down_revision = "20261201_0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "event_early_warning_facts",
        sa.Column("warning_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "market_instrument_id",
            sa.Uuid(),
            sa.ForeignKey("market_instruments.id"),
            nullable=False,
        ),
        sa.Column("symbol", sa.String(16), nullable=False),
        sa.Column("horizon_minutes", sa.Integer(), nullable=False),
        sa.Column("direction", sa.String(12), nullable=False),
        sa.Column("episode_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("score", sa.Integer(), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("first_observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("strategy_version", sa.String(32), nullable=False),
        sa.CheckConstraint("horizon_minutes IN (10,30)", name="ck_warning_fact_horizon"),
        sa.CheckConstraint("direction IN ('higher','lower')", name="ck_warning_fact_direction"),
    )
    op.create_index(
        "ix_warning_fact_version_observed",
        "event_early_warning_facts",
        ["strategy_version", "first_observed_at"],
    )


def downgrade() -> None:
    op.drop_table("event_early_warning_facts")
