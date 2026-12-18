from datetime import date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON, CheckConstraint, DateTime, Enum, Float, ForeignKey, Index, String,
    Text, UniqueConstraint, func,
)
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class VerdictValue(StrEnum):
    PASS = "通过"
    REVISE = "需修改"
    REJECT = "拒绝"


class RiskLevel(StrEnum):
    LOW = "低"
    MEDIUM = "中"
    HIGH = "高"


class TicketType(StrEnum):
    HUMAN_REVIEW = "人工审核"
    APPEAL = "申诉"
    INSPECTION = "巡检预警"


class TicketStatus(StrEnum):
    PENDING = "待处理"
    IN_PROGRESS = "处理中"
    DECIDED = "已裁决"
    CLOSED = "已关闭"


class Base(DeclarativeBase):
    type_annotation_map = {
        VerdictValue: Enum(VerdictValue, values_callable=lambda members: [item.value for item in members]),
        RiskLevel: Enum(RiskLevel, values_callable=lambda members: [item.value for item in members]),
        TicketType: Enum(TicketType, values_callable=lambda members: [item.value for item in members]),
        TicketStatus: Enum(TicketStatus, values_callable=lambda members: [item.value for item in members]),
    }


class Policy(Base):
    __tablename__ = "policy"
    __table_args__ = (
        UniqueConstraint("policy_code", "version", name="uq_policy_code_version"),
        UniqueConstraint("policy_code", "effective_from", name="uq_policy_code_start"),
        CheckConstraint("effective_to IS NULL OR effective_to > effective_from", name="ck_policy_dates"),
        Index("ix_policy_current", "category", "effective_from", "effective_to"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    policy_code: Mapped[str] = mapped_column(String(64))
    version: Mapped[str] = mapped_column(String(32))
    category: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(255))
    effective_from: Mapped[date]
    effective_to: Mapped[date | None]
    risk_level: Mapped[RiskLevel]
    source_path: Mapped[str] = mapped_column(String(255))
    source_text: Mapped[str] = mapped_column(LONGTEXT)
    source_digest: Mapped[str] = mapped_column(String(64))
    frozen_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class PolicyChunk(Base):
    __tablename__ = "policy_chunk"
    __table_args__ = (
        UniqueConstraint("policy_id", "clause_no", name="uq_policy_chunk_clause"),
        CheckConstraint("end_offset > start_offset", name="ck_policy_chunk_offsets"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    policy_id: Mapped[int] = mapped_column(ForeignKey("policy.id"))
    clause_no: Mapped[str] = mapped_column(String(64))
    heading_path: Mapped[list[str]] = mapped_column(JSON)
    category: Mapped[str] = mapped_column(String(64))
    risk_level: Mapped[RiskLevel]
    effective_from: Mapped[date]
    effective_to: Mapped[date | None]
    start_offset: Mapped[int]
    end_offset: Mapped[int]
    content: Mapped[str] = mapped_column(Text)
    token_count: Mapped[int]
    embedding_id: Mapped[str] = mapped_column(String(36), unique=True)


class PolicyChunkTerm(Base):
    __tablename__ = "policy_chunk_term"

    term: Mapped[str] = mapped_column(String(96), primary_key=True)
    chunk_id: Mapped[int] = mapped_column(ForeignKey("policy_chunk.id", ondelete="CASCADE"), primary_key=True)
    frequency: Mapped[int]


class CreativeSnapshot(Base):
    __tablename__ = "creative_snapshot"
    __table_args__ = (Index("ix_creative_advertiser", "advertiser_id", "id"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    advertiser_id: Mapped[str] = mapped_column(String(64))
    content_hash: Mapped[str] = mapped_column(String(64))
    storage_url: Mapped[str] = mapped_column(String(1024))
    submitted_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class SessionRecord(Base):
    __tablename__ = "session"
    __table_args__ = (Index("ix_session_advertiser", "advertiser_id", "id"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    advertiser_id: Mapped[str] = mapped_column(String(64))
    snapshot_id: Mapped[str | None] = mapped_column(ForeignKey("creative_snapshot.id"))
    submitted_by: Mapped[str] = mapped_column(String(64))
    question: Mapped[str | None] = mapped_column(Text)
    answer: Mapped[str | None] = mapped_column(Text)
    citations: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    trace_id: Mapped[str] = mapped_column(String(32), index=True)
    policy_version: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class Verdict(Base):
    __tablename__ = "verdict"
    __table_args__ = (CheckConstraint("confidence BETWEEN 0 AND 1", name="ck_verdict_confidence"),)

    session_id: Mapped[str] = mapped_column(ForeignKey("session.id"), primary_key=True)
    verdict: Mapped[VerdictValue]
    risk_level: Mapped[RiskLevel]
    confidence: Mapped[float] = mapped_column(Float)
    policy_version: Mapped[str] = mapped_column(String(32))
    evidence_ids: Mapped[list[int]] = mapped_column(JSON, default=list)


class Ticket(Base):
    __tablename__ = "ticket"
    __table_args__ = (UniqueConstraint("advertiser_id", "idempotency_key", name="uq_ticket_idempotency"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    advertiser_id: Mapped[str] = mapped_column(String(64), index=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("session.id"))
    type: Mapped[TicketType]
    status: Mapped[TicketStatus] = mapped_column(default=TicketStatus.PENDING)
    assignee: Mapped[str | None] = mapped_column(String(64))
    human_decision: Mapped[VerdictValue | None]
    reason: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    trace_id: Mapped[str] = mapped_column(String(32), index=True)
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64))
    input_digest: Mapped[str] = mapped_column(String(64))
    evidence_ids: Mapped[list[int]] = mapped_column(JSON, default=list)
    policy_version: Mapped[str | None] = mapped_column(String(32))
    model_version: Mapped[str | None] = mapped_column(String(128))
    latency_ms: Mapped[int]
    token_cost: Mapped[int]
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class EvalCase(Base):
    __tablename__ = "eval_case"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    dataset_version: Mapped[str] = mapped_column(String(32), index=True)
    question: Mapped[str] = mapped_column(Text)
    gold_verdict: Mapped[VerdictValue | None]
    gold_evidence: Mapped[list[str]] = mapped_column(JSON)
    badcase_type: Mapped[str | None] = mapped_column(String(64))


class EvalRun(Base):
    __tablename__ = "eval_run"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    dataset_version: Mapped[str] = mapped_column(String(32), index=True)
    system_version: Mapped[str] = mapped_column(String(64))
    run_score: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class ApiRequest(Base):
    __tablename__ = "api_request"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    payload_digest: Mapped[str] = mapped_column(String(64))
    trace_id: Mapped[str] = mapped_column(String(32))
    lease_token: Mapped[str] = mapped_column(String(32))
    lease_until: Mapped[datetime] = mapped_column(DateTime)
    response: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))


class TaskRecord(Base):
    __tablename__ = "task_record"
    __table_args__ = (Index("ix_task_advertiser", "advertiser_id", "id"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    advertiser_id: Mapped[str] = mapped_column(String(64))
    submitted_by: Mapped[str] = mapped_column(String(64))
    type: Mapped[str] = mapped_column(String(24))
    status: Mapped[str] = mapped_column(String(24))
    trace_id: Mapped[str] = mapped_column(String(32))
    policy_version: Mapped[str | None] = mapped_column(String(32))
    total: Mapped[int]
    params: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class TaskItem(Base):
    __tablename__ = "task_item"
    __table_args__ = (UniqueConstraint("task_id", "ordinal", name="uq_task_item_ordinal"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("task_record.id"))
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("creative_snapshot.id"))
    category: Mapped[str | None] = mapped_column(String(64))
    ordinal: Mapped[int]
    status: Mapped[str] = mapped_column(String(24))
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    error: Mapped[str | None] = mapped_column(String(255))


class DeliveryRecord(Base):
    __tablename__ = "delivery_record"

    snapshot_id: Mapped[str] = mapped_column(ForeignKey("creative_snapshot.id"), primary_key=True)
    advertiser_id: Mapped[str] = mapped_column(String(64), index=True)
    category: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(24))


class Notification(Base):
    __tablename__ = "notification"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    advertiser_id: Mapped[str] = mapped_column(String(64), index=True)
    recipient: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(32))
    reference_id: Mapped[str] = mapped_column(String(32))
    message: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
