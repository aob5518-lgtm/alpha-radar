"""Add 60m and 1440m paper-only signal and ledger horizons."""

import sqlalchemy as sa
from alembic import op

revision = "20261207_0023"
down_revision = "20261206_0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "event_paper_review_model",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("configured", sa.Boolean(), nullable=False),
        sa.Column("automatic", sa.Boolean(), nullable=False),
        sa.Column("encrypted_config", sa.String(12000), nullable=False),
    )
    for table, constraint in (
        ("event_shadow_signals", "ck_shadow_horizon"),
        ("event_paper_bets", "ck_paper_horizon"),
    ):
        op.drop_constraint(constraint, table, type_="check")
        op.create_check_constraint(constraint, table, "horizon_minutes IN (10, 30, 60, 1440)")
    op.drop_constraint("ck_shadow_result", "event_shadow_signals", type_="check")
    op.create_check_constraint(
        "ck_shadow_result",
        "event_shadow_signals",
        "result IN ('pending', 'win', 'loss', 'missing', 'tie')",
    )


def downgrade() -> None:
    raise RuntimeError("Preserve existing paper and signal evidence. Roll back application images.")
