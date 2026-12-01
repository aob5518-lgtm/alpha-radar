"""Opt existing push subscriptions out of preparation alerts by default."""

import sqlalchemy as sa
from alembic import op

revision = "20261201_0016"
down_revision = "20261130_0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "event_push_devices",
        sa.Column("early_warning", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("event_push_devices", "early_warning")
