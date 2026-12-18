"""Track active demo creatives, asynchronous checks and notifications."""

import sqlalchemy as sa
from alembic import op

revision = "0004_async"
down_revision = "0003_api_state"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("task_record", sa.Column("params", sa.JSON(none_as_null=True)))
    op.add_column("task_item", sa.Column("attempts", sa.Integer(), server_default="0", nullable=False))
    op.create_table("delivery_record",
        sa.Column("snapshot_id", sa.String(32), sa.ForeignKey("creative_snapshot.id"), primary_key=True),
        sa.Column("advertiser_id", sa.String(64), nullable=False),
        sa.Column("category", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
    )
    op.create_index("ix_delivery_record_advertiser_id", "delivery_record", ["advertiser_id"])
    op.create_index("ix_delivery_record_category", "delivery_record", ["category"])
    op.create_table("notification",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("advertiser_id", sa.String(64), nullable=False),
        sa.Column("recipient", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("reference_id", sa.String(32), nullable=False),
        sa.Column("message", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
    )
    op.create_index("ix_notification_advertiser_id", "notification", ["advertiser_id"])


def downgrade() -> None:
    op.drop_table("notification")
    op.drop_table("delivery_record")
    op.drop_column("task_item", "attempts")
    op.drop_column("task_record", "params")
