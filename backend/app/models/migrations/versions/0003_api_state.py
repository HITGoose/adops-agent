"""Persist API idempotency and asynchronous task records."""

import sqlalchemy as sa
from alembic import op

revision = "0003_api_state"
down_revision = "0002_audit_immutable"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "api_request",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("payload_digest", sa.String(64), nullable=False),
        sa.Column("trace_id", sa.String(32), nullable=False),
        sa.Column("lease_token", sa.String(32), nullable=False),
        sa.Column("lease_until", sa.DateTime(), nullable=False),
        sa.Column("response", sa.JSON(none_as_null=True)),
    )
    op.create_table(
        "task_record",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("advertiser_id", sa.String(64), nullable=False),
        sa.Column("submitted_by", sa.String(64), nullable=False),
        sa.Column("type", sa.String(24), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("trace_id", sa.String(32), nullable=False),
        sa.Column("policy_version", sa.String(32)),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
    )
    op.create_index("ix_task_advertiser", "task_record", ["advertiser_id", "id"])
    op.create_table(
        "task_item",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("task_id", sa.String(32), sa.ForeignKey("task_record.id"), nullable=False),
        sa.Column("snapshot_id", sa.String(32), sa.ForeignKey("creative_snapshot.id"), nullable=False),
        sa.Column("category", sa.String(64)),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("result", sa.JSON(none_as_null=True)),
        sa.Column("error", sa.String(255)),
        sa.UniqueConstraint("task_id", "ordinal", name="uq_task_item_ordinal"),
    )


def downgrade() -> None:
    op.drop_table("task_item")
    op.drop_index("ix_task_advertiser", table_name="task_record")
    op.drop_table("task_record")
    op.drop_table("api_request")
