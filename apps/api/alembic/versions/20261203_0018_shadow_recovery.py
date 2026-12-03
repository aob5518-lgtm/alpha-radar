"""Add opt-in recovery state without changing existing simulation settings."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261203_0018"
down_revision = "20261202_0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "event_paper_bets",
        sa.Column(
            "risk_version", sa.String(32), nullable=False, server_default="fixed-cooldown-v1"
        ),
    )
    op.create_table(
        "event_simulation_risk_switches",
        sa.Column(
            "simulation_session_id",
            sa.Uuid(),
            sa.ForeignKey("event_simulation_sessions.id"),
            primary_key=True,
        ),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("previous_version", sa.String(32), nullable=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("opening_bankroll", sa.Numeric(28, 2), nullable=False),
        sa.Column("opening_bet_count", sa.Integer(), nullable=False),
        sa.Column("opening_active_bets", JSONB(), nullable=False),
        sa.Column("opening_loss_count", sa.Integer(), nullable=False),
        sa.Column("opening_cooldown_until", sa.DateTime(timezone=True)),
        sa.Column("recovered_at", sa.DateTime(timezone=True)),
        sa.Column("rollback_checkpoint", JSONB()),
    )
    op.create_table(
        "event_shadow_recovery_episodes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "simulation_session_id",
            sa.Uuid(),
            sa.ForeignKey("event_simulation_risk_switches.simulation_session_id"),
            nullable=False,
        ),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("triggered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("trigger_reason", sa.String(24), nullable=False),
        sa.Column("trigger_loss_count", sa.Integer(), nullable=False),
        sa.Column("trigger_bet_id", sa.Uuid(), sa.ForeignKey("event_paper_bets.id")),
        sa.Column("shadow_started_at", sa.DateTime(timezone=True)),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
        sa.Column("end_reason", sa.String(24)),
        sa.Column("recovery_bet_id", sa.Uuid()),
    )
    op.create_index(
        "uq_recovery_active",
        "event_shadow_recovery_episodes",
        ["simulation_session_id"],
        unique=True,
        postgresql_where=sa.text("ended_at IS NULL"),
    )
    op.create_index(
        "ix_recovery_trigger",
        "event_shadow_recovery_episodes",
        ["simulation_session_id", "triggered_at"],
    )
    op.create_table(
        "event_recovery_shadow_bets",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "simulation_session_id",
            sa.Uuid(),
            sa.ForeignKey("event_simulation_risk_switches.simulation_session_id"),
            nullable=False,
        ),
        sa.Column(
            "episode_id",
            sa.Uuid(),
            sa.ForeignKey("event_shadow_recovery_episodes.id"),
            nullable=False,
        ),
        sa.Column(
            "event_signal_id", sa.Uuid(), sa.ForeignKey("event_shadow_signals.id"), nullable=False
        ),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expiry_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("hypothetical_stake", sa.Numeric(28, 2), nullable=False),
        sa.Column("payout_multiplier", sa.Numeric(20, 10), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True)),
        sa.Column("settlement_price", sa.Numeric(38, 18)),
        sa.Column("hypothetical_pnl", sa.Numeric(28, 2)),
        sa.UniqueConstraint("simulation_session_id", "event_signal_id", name="uq_recovery_signal"),
        sa.CheckConstraint(
            "status IN ('active','win','loss','void')", name="ck_recovery_bet_status"
        ),
        sa.CheckConstraint(
            "hypothetical_stake > 0 AND payout_multiplier > 1", name="ck_recovery_stake"
        ),
    )
    op.create_index(
        "uq_recovery_pending",
        "event_recovery_shadow_bets",
        ["simulation_session_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_index(
        "ix_recovery_bet_history",
        "event_recovery_shadow_bets",
        ["simulation_session_id", "created_at", "id"],
    )
    op.create_index(
        "ix_recovery_bet_due",
        "event_recovery_shadow_bets",
        ["expiry_at"],
        postgresql_where=sa.text("status = 'active'"),
    )


def downgrade() -> None:
    raise RuntimeError(
        "Preserve recovery data and revision. Roll back the application with new bets paused."
    )
