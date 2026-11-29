"""Add signal-keyed alert queues while retaining prior records and subscriptions."""

import sqlalchemy as sa
from alembic import op

revision = "20261130_0015"
down_revision = "20261129_0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    timestamp = sa.DateTime(timezone=True)
    op.create_table(
        "event_signal_alert_activation",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("activated_at", timestamp, nullable=False),
        sa.CheckConstraint("id = 1", name="ck_signal_alert_activation"),
    )
    op.create_table(
        "event_signal_alerts",
        sa.Column(
            "signal_id",
            sa.Uuid(),
            sa.ForeignKey("event_shadow_signals.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("queued_at", timestamp, nullable=False),
        sa.Column("expires_at", timestamp, nullable=False),
    )
    op.create_index("ix_event_signal_alerts_queued_at", "event_signal_alerts", ["queued_at"])
    op.create_index(
        "ix_shadow_signal_alert_scan", "event_shadow_signals", ["version", "generated_at"]
    )
    op.create_table(
        "event_signal_push_deliveries",
        sa.Column(
            "signal_id",
            sa.Uuid(),
            sa.ForeignKey("event_signal_alerts.signal_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "device_id",
            sa.Uuid(),
            sa.ForeignKey("event_push_devices.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("retry_at", timestamp, nullable=False),
        sa.Column("attempted_at", timestamp),
        sa.Column("accepted_at", timestamp),
        sa.Column("failure_code", sa.String(32)),
    )
    op.create_index(
        "ix_event_signal_push_pending", "event_signal_push_deliveries", ["status", "retry_at"]
    )


def downgrade() -> None:
    # Release rollback works without a schema downgrade. A downgrade is only for
    # disposable environments or after taking a separate verified backup.
    op.drop_table("event_signal_push_deliveries")
    op.drop_index("ix_shadow_signal_alert_scan", table_name="event_shadow_signals")
    op.drop_table("event_signal_alerts")
    op.drop_table("event_signal_alert_activation")
