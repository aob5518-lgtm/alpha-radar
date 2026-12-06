"""Persist manual shadow mode and reuse the isolated shadow ledger."""

import sqlalchemy as sa
from alembic import op

revision = "20261206_0020"
down_revision = "20261205_0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "event_simulation_sessions",
        sa.Column("manual_shadow_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        "ck_sim_manual_shadow_paused",
        "event_simulation_sessions",
        "manual_shadow_at IS NULL OR status = 'paused'",
    )
    op.create_foreign_key(
        "fk_recovery_bet_session",
        "event_recovery_shadow_bets",
        "event_simulation_sessions",
        ["simulation_session_id"],
        ["id"],
    )
    op.drop_constraint(
        "event_recovery_shadow_bets_simulation_session_id_fkey",
        "event_recovery_shadow_bets",
        type_="foreignkey",
    )
    op.alter_column(
        "event_recovery_shadow_bets", "episode_id", existing_type=sa.Uuid(), nullable=True
    )


def downgrade() -> None:
    raise RuntimeError("Retain the persisted simulation control state and shadow ledger.")
