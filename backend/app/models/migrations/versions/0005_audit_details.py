"""Persist raw model outputs and verifier rejection reasons in append-only audit logs."""

import sqlalchemy as sa
from alembic import op

revision = "0005_audit_details"
down_revision = "0004_async"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("audit_log", sa.Column("details", sa.JSON(none_as_null=True), nullable=True))


def downgrade() -> None:
    op.drop_column("audit_log", "details")
