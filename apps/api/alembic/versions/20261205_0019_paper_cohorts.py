"""Allow a separate current account for ordinary paper signals."""

import sqlalchemy as sa
from alembic import op

revision = "20261205_0019"
down_revision = "20261203_0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "event_simulation_sessions",
        sa.Column("cohort", sa.String(12), nullable=False, server_default="strong"),
    )
    op.create_check_constraint(
        "ck_sim_cohort", "event_simulation_sessions", "cohort IN ('strong','ordinary')"
    )
    op.create_index(
        "uq_sim_current_cohort",
        "event_simulation_sessions",
        ["cohort"],
        unique=True,
        postgresql_where=sa.text("status <> 'archived'"),
    )
    op.drop_index("uq_sim_current", table_name="event_simulation_sessions")


def downgrade() -> None:
    raise RuntimeError("Retain the ordinary paper ledger and its cohort metadata.")
