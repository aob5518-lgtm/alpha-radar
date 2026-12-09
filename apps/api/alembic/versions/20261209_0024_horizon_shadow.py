"""Keep one pending recovery probe independently of horizon observation orders."""

from alembic import op
from sqlalchemy import text

revision = "20261209_0024"
down_revision = "20261207_0023"
branch_labels = None
depends_on = None
table = "event_recovery_shadow_bets"


def replace_index(condition: str) -> None:
    op.drop_index("uq_recovery_pending", table_name=table)
    op.create_index(
        "uq_recovery_pending",
        table,
        ["simulation_session_id"],
        unique=True,
        postgresql_where=text(condition),
        sqlite_where=text(condition),
    )


def upgrade() -> None:
    replace_index("status = 'active' AND version <> 'horizon-shadow-v1'")


def downgrade() -> None:
    # PostgreSQL atomically rejects the old unique index if concurrent probes remain.
    replace_index("status = 'active'")
