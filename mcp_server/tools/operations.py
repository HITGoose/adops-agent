from time import perf_counter
from datetime import date, datetime
from typing import Annotated
from unicodedata import normalize
from uuid import uuid4

from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.orm import Session

from app.core.auth import Principal, Role
from app.models.database import mysql_engine
from app.models.schema import (
    AuditLog, CreativeSnapshot, Policy, PolicyChunk, RiskLevel, SessionRecord,
    Ticket, TicketStatus, TicketType, VerdictValue,
)
from app.services.agent.store import scope_audit
from app.services.rag.search import Evidence, search
from app.services.rag.compliance import assessed_clause, cjk_words

Identifier = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
AdText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12000)]


class ToolModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchInput(ToolModel):
    keyword: str = Field(min_length=1, max_length=1000, pattern=r"\S")
    category: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{1,63}$")
    timeout_ms: int | None = Field(default=None, gt=0)
    expansion_keyword: str | None = Field(default=None, max_length=1000)


class PolicyReference(ToolModel):
    chunk_id: int = Field(gt=0)
    policy_version: str = Field(pattern=r"^v[1-9][0-9]*$")


class Citation(PolicyReference):
    policy_code: str
    clause_no: str
    quote: str
    source_path: str
    effective_from: date
    effective_to: date | None


class ToolOutput(ToolModel):
    trace_id: Identifier
    policy_version: str | None


class SearchOutput(ToolOutput):
    evidence: list[Evidence]
    degraded: str | None


class CheckInput(ToolModel):
    creative_text: AdText | None = None
    image_description: AdText | None = None
    evidence: list[PolicyReference] = Field(max_length=5)


class CheckOutput(ToolOutput):
    verdict: VerdictValue
    risk_level: RiskLevel
    confidence: float = Field(ge=0, le=1)
    evidence: list[Citation]


class WorkflowInput(ToolModel):
    session_id: Identifier
    type: TicketType
    idempotency_key: str = Field(min_length=8, max_length=128, pattern=r"^[a-zA-Z0-9._:-]+$")


class WorkflowOutput(ToolOutput):
    ticket_id: Identifier
    status: TicketStatus


class AppealInput(ToolModel):
    ticket_id: Identifier


class AppealSnapshot(ToolModel):
    id: Identifier
    content_hash: str
    storage_url: str | None


class AuditStep(ToolModel):
    action: str
    created_at: datetime
    latency_ms: int
    token_cost: int


class AppealOutput(ToolOutput):
    ticket_id: Identifier
    snapshot: AppealSnapshot | None
    citations: list[Citation]
    audit: list[AuditStep]
    decision_trace_id: Identifier
    missing: list[str]


def policy_search(request: SearchInput, principal: Principal, trace_id: str) -> SearchOutput:
    found = search(request.keyword, request.category, expansion_query=request.expansion_keyword, trace_id=trace_id,
                   deadline=perf_counter() + request.timeout_ms / 1000 if request.timeout_ms else None)
    return SearchOutput(
        trace_id=trace_id, policy_version=found.evidence[0].policy_version if found.evidence else None,
        evidence=found.evidence, degraded=found.degraded,
    )


class ClauseInput(ToolModel):
    policy_code: str = Field(min_length=1, max_length=64)
    clause_no: str = Field(min_length=1, max_length=64)
    include_neighbors: bool = False


class CasesInput(ToolModel):
    category: str = Field(min_length=1, max_length=64)
    keyword: str = Field(min_length=1, max_length=100)
    limit: int = Field(default=3, ge=1, le=3)


class CasesOutput(ToolOutput):
    decisions: list[dict]


def get_clause(request: ClauseInput, principal: Principal, trace_id: str) -> SearchOutput:
    today = date.today()
    with Session(mysql_engine()) as db:
        rows = db.execute(select(Policy, PolicyChunk).join(PolicyChunk).where(
            Policy.policy_code == request.policy_code, Policy.effective_from <= today,
            (Policy.effective_to.is_(None) | (Policy.effective_to > today)),
            PolicyChunk.effective_from <= today,
            (PolicyChunk.effective_to.is_(None) | (PolicyChunk.effective_to > today)),
        ).order_by(Policy.effective_from.desc(), PolicyChunk.start_offset)).all()
        for i, (policy, chunk) in enumerate(rows):
            if chunk.clause_no != request.clause_no:
                continue
            result = []
            for j in ([i, i-1, i+1] if request.include_neighbors else [i]):
                if j < 0 or j >= len(rows) or rows[j][0].id != policy.id:
                    continue
                c = rows[j][1]
                result.append(Evidence(**citation(policy, c).model_dump(), category=c.category,
                    heading_path=c.heading_path, risk_level=c.risk_level, start_offset=c.start_offset,
                    end_offset=c.end_offset, bm25_score=0, vector_score=None, rerank_score=1,
                    routes=["exact"]))
            return SearchOutput(trace_id=trace_id, policy_version=policy.version, evidence=result, degraded=None)
    raise ToolError("NO_EVIDENCE: no active clause")


def similar_cases(request: CasesInput, principal: Principal, trace_id: str) -> CasesOutput:
    # Match the terms of historical citations, disclose neither free-form human notes nor creatives.
    tenant = principal.advertiser_id
    decisions = []
    with Session(mysql_engine()) as db:
        records = db.execute(select(Ticket.human_decision, SessionRecord.citations)
            .join(SessionRecord, SessionRecord.id == Ticket.session_id)
            .where(Ticket.advertiser_id == tenant, SessionRecord.advertiser_id == tenant,
                   Ticket.human_decision.is_not(None)).order_by(Ticket.created_at.desc()).limit(100))
        for decision, refs in records:
            ids = [r["chunk_id"] for r in refs if r.get("chunk_id")]
            match = db.scalar(select(PolicyChunk).where(PolicyChunk.id.in_(ids),
                PolicyChunk.category == request.category,
                PolicyChunk.content.contains(request.keyword, autoescape=True)).limit(1))
            if match:
                decisions.append(dict(verdict=decision.value, historical_clause=match.clause_no))
                if len(decisions) == request.limit:
                    break
    return CasesOutput(trace_id=trace_id, policy_version=None, decisions=decisions)


def load_citations(session: Session, references: list[PolicyReference]) -> list[tuple[Policy, PolicyChunk]]:
    expected = {item.chunk_id: item.policy_version for item in references}
    rows = session.execute(select(Policy, PolicyChunk).join(PolicyChunk).where(PolicyChunk.id.in_(expected))).all()
    return [(policy, chunk) for policy, chunk in rows if expected[chunk.id] == policy.version]


def citation(policy: Policy, chunk: PolicyChunk) -> Citation:
    return Citation(
        chunk_id=chunk.id, policy_version=policy.version, policy_code=policy.policy_code,
        clause_no=chunk.clause_no, quote=chunk.content, source_path=policy.source_path,
        effective_from=chunk.effective_from, effective_to=chunk.effective_to,
    )


def compliance_check(request: CheckInput, principal: Principal, trace_id: str) -> CheckOutput:
    if (request.creative_text is None) == (request.image_description is None):
        raise ToolError("INVALID_ARGUMENT: provide one creative modality")
    if not request.evidence:
        raise ToolError("NO_EVIDENCE: policy evidence is required")
    text = normalize("NFKC", request.creative_text or request.image_description)
    with Session(mysql_engine()) as session:
        rows = load_citations(session, request.evidence)
        active = [(policy, chunk) for policy, chunk in rows if
                  chunk.effective_from <= date.today() and (chunk.effective_to is None or chunk.effective_to > date.today())]
        assessments = [(policy, chunk, assessed_clause(text, chunk)) for policy, chunk in active]
        matches = [(policy, chunk, result) for policy, chunk, result in assessments if result is not None]
        if not matches:
            raise ToolError("NO_EVIDENCE: no applicable clause supports a verdict")
        priority = {VerdictValue.PASS: 0, VerdictValue.REVISE: 1, VerdictValue.REJECT: 2}
        ad_terms = cjk_words(text)
        policy, chunk, (verdict, confidence) = max(matches, key=lambda item: (
            priority[item[2][0]], len(ad_terms & cjk_words(item[1].content)), item[2][1],
        ))
        return CheckOutput(
            trace_id=trace_id, policy_version=policy.version, verdict=verdict,
            risk_level=chunk.risk_level, confidence=confidence, evidence=[citation(policy, chunk)],
        )


def workflow_submit(request: WorkflowInput, principal: Principal, trace_id: str) -> WorkflowOutput:
    if principal.role is Role.ADVERTISER and request.type is not TicketType.APPEAL:
        raise ToolError("FORBIDDEN: advertiser workflow scope is appeal")
    with Session(mysql_engine()) as session, session.begin():
        decision = session.scalar(select(SessionRecord).where(
            SessionRecord.id == request.session_id, SessionRecord.advertiser_id == principal.advertiser_id,
        ))
        if decision is None:
            raise ToolError("FORBIDDEN: session unavailable in advertiser scope")
        statement = insert(Ticket).values(
            id=uuid4().hex, advertiser_id=principal.advertiser_id, session_id=decision.id,
            type=request.type, status=TicketStatus.PENDING, idempotency_key=request.idempotency_key,
        ).on_duplicate_key_update(id=Ticket.id)
        session.execute(statement)
        existing = session.scalar(select(Ticket).where(
            Ticket.advertiser_id == principal.advertiser_id, Ticket.idempotency_key == request.idempotency_key,
        ).with_for_update())
        if existing.session_id != request.session_id or existing.type != request.type:
            raise ToolError("INVALID_ARGUMENT: idempotency key is bound to another request")
        return WorkflowOutput(trace_id=trace_id, policy_version=decision.policy_version, ticket_id=existing.id, status=existing.status)


def appeal_pack(request: AppealInput, principal: Principal, trace_id: str) -> AppealOutput:
    with Session(mysql_engine()) as session:
        row = session.execute(select(Ticket, SessionRecord).join(SessionRecord).where(
            Ticket.id == request.ticket_id, Ticket.advertiser_id == principal.advertiser_id,
            SessionRecord.advertiser_id == principal.advertiser_id,
        )).one_or_none()
        if row is None:
            raise ToolError("FORBIDDEN: ticket unavailable in advertiser scope")
        ticket, decision = row
        if ticket.type is not TicketType.APPEAL:
            raise ToolError("INVALID_ARGUMENT: ticket is not an appeal")
        snapshot_row = session.scalar(select(CreativeSnapshot).where(
            CreativeSnapshot.id == decision.snapshot_id, CreativeSnapshot.advertiser_id == principal.advertiser_id,
        ))
        snapshot = AppealSnapshot(id=snapshot_row.id, content_hash=snapshot_row.content_hash,
                                  storage_url=None if principal.role is Role.ADVERTISER else snapshot_row.storage_url) if snapshot_row else None
        references = [PolicyReference(chunk_id=item["chunk_id"], policy_version=item["policy_version"])
                      for item in decision.citations if "chunk_id" in item and "policy_version" in item]
        evidence = [citation(policy, chunk) for policy, chunk in load_citations(session, references)] if references else []
        logs = session.scalars(scope_audit(select(AuditLog), decision).order_by(AuditLog.id)).all()
        steps = [AuditStep(action=entry.action, created_at=entry.created_at, latency_ms=entry.latency_ms, token_cost=entry.token_cost) for entry in logs]
        missing = [name for name, value in (("snapshot", snapshot), ("policy_version", decision.policy_version),
                                            ("citations", evidence), ("audit", steps)) if not value]
        return AppealOutput(trace_id=trace_id, policy_version=decision.policy_version, ticket_id=ticket.id,
                            snapshot=snapshot, citations=evidence, audit=steps, decision_trace_id=decision.trace_id, missing=missing)
