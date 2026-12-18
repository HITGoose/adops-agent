"""Create the six groups of AdOps business tables and the BM25 postings."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'audit_log',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('trace_id', sa.String(length=32), nullable=False),
        sa.Column('actor', sa.String(length=64), nullable=False),
        sa.Column('action', sa.String(length=64), nullable=False),
        sa.Column('input_digest', sa.String(length=64), nullable=False),
        sa.Column('evidence_ids', sa.JSON(), nullable=False),
        sa.Column('policy_version', sa.String(length=32), nullable=True),
        sa.Column('model_version', sa.String(length=128), nullable=True),
        sa.Column('latency_ms', sa.Integer(), nullable=False),
        sa.Column('token_cost', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_audit_log_trace_id'), 'audit_log', ['trace_id'], unique=False)
    op.create_table(
        'creative_snapshot',
        sa.Column('id', sa.String(length=32), nullable=False),
        sa.Column('advertiser_id', sa.String(length=64), nullable=False),
        sa.Column('content_hash', sa.String(length=64), nullable=False),
        sa.Column('storage_url', sa.String(length=1024), nullable=False),
        sa.Column('submitted_by', sa.String(length=64), nullable=False),
        sa.Column('created_at', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_creative_advertiser', 'creative_snapshot', ['advertiser_id', 'id'], unique=False)
    op.create_table(
        'eval_case',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('dataset_version', sa.String(length=32), nullable=False),
        sa.Column('question', sa.Text(), nullable=False),
        sa.Column('gold_verdict', sa.Enum('通过', '需修改', '拒绝', name='verdictvalue'), nullable=True),
        sa.Column('gold_evidence', sa.JSON(), nullable=False),
        sa.Column('badcase_type', sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_eval_case_dataset_version'), 'eval_case', ['dataset_version'], unique=False)
    op.create_table(
        'eval_run',
        sa.Column('id', sa.String(length=32), nullable=False),
        sa.Column('dataset_version', sa.String(length=32), nullable=False),
        sa.Column('system_version', sa.String(length=64), nullable=False),
        sa.Column('run_score', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_eval_run_dataset_version'), 'eval_run', ['dataset_version'], unique=False)
    op.create_table(
        'policy',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('policy_code', sa.String(length=64), nullable=False),
        sa.Column('version', sa.String(length=32), nullable=False),
        sa.Column('category', sa.String(length=64), nullable=False),
        sa.Column('title', sa.String(length=255), nullable=False),
        sa.Column('effective_from', sa.Date(), nullable=False),
        sa.Column('effective_to', sa.Date(), nullable=True),
        sa.Column('risk_level', sa.Enum('低', '中', '高', name='risklevel'), nullable=False),
        sa.Column('source_path', sa.String(length=255), nullable=False),
        sa.Column('source_text', mysql.LONGTEXT(), nullable=False),
        sa.Column('source_digest', sa.String(length=64), nullable=False),
        sa.Column('frozen_at', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint('effective_to IS NULL OR effective_to > effective_from', name='ck_policy_dates'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('policy_code', 'effective_from', name='uq_policy_code_start'),
        sa.UniqueConstraint('policy_code', 'version', name='uq_policy_code_version'),
    )
    op.create_index('ix_policy_current', 'policy', ['category', 'effective_from', 'effective_to'], unique=False)
    op.create_table(
        'policy_chunk',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('policy_id', sa.Integer(), nullable=False),
        sa.Column('clause_no', sa.String(length=64), nullable=False),
        sa.Column('heading_path', sa.JSON(), nullable=False),
        sa.Column('category', sa.String(length=64), nullable=False),
        sa.Column('risk_level', sa.Enum('低', '中', '高', name='risklevel'), nullable=False),
        sa.Column('effective_from', sa.Date(), nullable=False),
        sa.Column('effective_to', sa.Date(), nullable=True),
        sa.Column('start_offset', sa.Integer(), nullable=False),
        sa.Column('end_offset', sa.Integer(), nullable=False),
        sa.Column('content', sa.Text(), nullable=False),
        sa.Column('token_count', sa.Integer(), nullable=False),
        sa.Column('embedding_id', sa.String(length=36), nullable=False),
        sa.CheckConstraint('end_offset > start_offset', name='ck_policy_chunk_offsets'),
        sa.ForeignKeyConstraint(['policy_id'], ['policy.id'], ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('embedding_id'),
        sa.UniqueConstraint('policy_id', 'clause_no', name='uq_policy_chunk_clause'),
    )
    op.create_table(
        'session',
        sa.Column('id', sa.String(length=32), nullable=False),
        sa.Column('advertiser_id', sa.String(length=64), nullable=False),
        sa.Column('snapshot_id', sa.String(length=32), nullable=True),
        sa.Column('submitted_by', sa.String(length=64), nullable=False),
        sa.Column('question', sa.Text(), nullable=True),
        sa.Column('answer', sa.Text(), nullable=True),
        sa.Column('citations', sa.JSON(), nullable=False),
        sa.Column('trace_id', sa.String(length=32), nullable=False),
        sa.Column('policy_version', sa.String(length=32), nullable=True),
        sa.Column('created_at', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['snapshot_id'], ['creative_snapshot.id'], ),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_session_advertiser', 'session', ['advertiser_id', 'id'], unique=False)
    op.create_index(op.f('ix_session_trace_id'), 'session', ['trace_id'], unique=False)
    op.create_table(
        'policy_chunk_term',
        sa.Column('term', sa.String(length=96), nullable=False),
        sa.Column('chunk_id', sa.Integer(), nullable=False),
        sa.Column('frequency', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(['chunk_id'], ['policy_chunk.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('term', 'chunk_id'),
    )
    op.create_table(
        'ticket',
        sa.Column('id', sa.String(length=32), nullable=False),
        sa.Column('advertiser_id', sa.String(length=64), nullable=False),
        sa.Column('session_id', sa.String(length=32), nullable=False),
        sa.Column('type', sa.Enum('人工审核', '申诉', '巡检预警', name='tickettype'), nullable=False),
        sa.Column('status', sa.Enum('待处理', '处理中', '已裁决', '已关闭', name='ticketstatus'), nullable=False),
        sa.Column('assignee', sa.String(length=64), nullable=True),
        sa.Column('human_decision', sa.Enum('通过', '需修改', '拒绝', name='verdictvalue'), nullable=True),
        sa.Column('reason', sa.Text(), nullable=True),
        sa.Column('idempotency_key', sa.String(length=128), nullable=False),
        sa.Column('created_at', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['session_id'], ['session.id'], ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('advertiser_id', 'idempotency_key', name='uq_ticket_idempotency'),
    )
    op.create_index(op.f('ix_ticket_advertiser_id'), 'ticket', ['advertiser_id'], unique=False)
    op.create_table(
        'verdict',
        sa.Column('session_id', sa.String(length=32), nullable=False),
        sa.Column('verdict', sa.Enum('通过', '需修改', '拒绝', name='verdictvalue'), nullable=False),
        sa.Column('risk_level', sa.Enum('低', '中', '高', name='risklevel'), nullable=False),
        sa.Column('confidence', sa.Float(), nullable=False),
        sa.Column('policy_version', sa.String(length=32), nullable=False),
        sa.Column('evidence_ids', sa.JSON(), nullable=False),
        sa.CheckConstraint('confidence BETWEEN 0 AND 1', name='ck_verdict_confidence'),
        sa.ForeignKeyConstraint(['session_id'], ['session.id'], ),
        sa.PrimaryKeyConstraint('session_id'),
    )


def downgrade() -> None:
    op.drop_table('verdict')
    op.drop_index(op.f('ix_ticket_advertiser_id'), table_name='ticket')
    op.drop_table('ticket')
    op.drop_table('policy_chunk_term')
    op.drop_index(op.f('ix_session_trace_id'), table_name='session')
    op.drop_index('ix_session_advertiser', table_name='session')
    op.drop_table('session')
    op.drop_table('policy_chunk')
    op.drop_index('ix_policy_current', table_name='policy')
    op.drop_table('policy')
    op.drop_index(op.f('ix_eval_run_dataset_version'), table_name='eval_run')
    op.drop_table('eval_run')
    op.drop_index(op.f('ix_eval_case_dataset_version'), table_name='eval_case')
    op.drop_table('eval_case')
    op.drop_index('ix_creative_advertiser', table_name='creative_snapshot')
    op.drop_table('creative_snapshot')
    op.drop_index(op.f('ix_audit_log_trace_id'), table_name='audit_log')
    op.drop_table('audit_log')
