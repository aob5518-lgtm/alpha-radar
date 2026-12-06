"""Persist automatic shadow settings and per-episode win streaks."""

import sqlalchemy as sa
from alembic import op

revision = "20261206_0022"
down_revision = "20261206_0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    switches = "event_simulation_risk_switches"
    episodes = "event_shadow_recovery_episodes"
    op.add_column(
        switches, sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true())
    )
    op.add_column(
        switches, sa.Column("loss_limit", sa.Integer(), nullable=False, server_default="2")
    )
    op.add_column(
        switches, sa.Column("win_target", sa.Integer(), nullable=False, server_default="1")
    )
    op.add_column(
        episodes, sa.Column("shadow_win_streak", sa.Integer(), nullable=False, server_default="0")
    )
    op.create_check_constraint("ck_recovery_loss_limit", switches, "loss_limit BETWEEN 1 AND 10")
    op.create_check_constraint("ck_recovery_win_target", switches, "win_target BETWEEN 1 AND 10")
    op.create_check_constraint("ck_recovery_win_streak", episodes, "shadow_win_streak >= 0")


def downgrade() -> None:
    raise RuntimeError("Preserve the configured recovery thresholds and streaks.")
