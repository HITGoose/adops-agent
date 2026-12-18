from hashlib import sha256
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.orm import Session

from app.core.auth import Principal
from app.models.database import mysql_engine
from app.models.schema import AuditLog, SessionRecord, Ticket, TicketStatus, TicketType, Verdict
from app.services.agent.state import State


def queue_key(state: State) -> str:
    return f"human-review:{state['session_id']}"


def pin_result(state: State, principal: Principal) -> None:
    with Session(mysql_engine()) as session, session.begin():
        case = session.scalar(select(SessionRecord).where(
            SessionRecord.id == state["session_id"], SessionRecord.advertiser_id == principal.advertiser_id,
        ).with_for_update())
        if case is None:
            raise ValueError("Session unavailable in advertiser scope")
        case.policy_version = state.get("policy_version")
        case.citations = state.get("citations", []) if state.get("verified") else state.get("evidence", [])
        case.trace_id = state["trace_id"]
        if state.get("verified") and state.get("verdict") and session.get(Verdict, case.id) is None:
            session.add(Verdict(
                session_id=case.id, verdict=state["verdict"], risk_level=state["risk_level"],
                confidence=state["confidence"], policy_version=state["policy_version"],
                evidence_ids=[item["chunk_id"] for item in case.citations],
            ))


def queue_local(state: State, principal: Principal) -> str:
    with Session(mysql_engine()) as session, session.begin():
        record = session.scalar(select(SessionRecord).where(
            SessionRecord.id == state["session_id"], SessionRecord.advertiser_id == principal.advertiser_id,
        ))
        if record is None:
            raise ValueError("Session unavailable in advertiser scope")
        statement = insert(Ticket).values(
            id=uuid4().hex, type=TicketType.HUMAN_REVIEW, status=TicketStatus.PENDING,
            advertiser_id=principal.advertiser_id, session_id=record.id, idempotency_key=queue_key(state),
        ).on_duplicate_key_update(id=Ticket.id)
        session.execute(statement)
        row = session.scalar(select(Ticket).where(
            Ticket.advertiser_id == principal.advertiser_id, Ticket.idempotency_key == queue_key(state),
        ).with_for_update())
        if row.session_id != record.id or row.type != TicketType.HUMAN_REVIEW:
            raise ValueError("Workflow key conflict")
        return row.id


def scope_audit(statement, case):
    return statement.where(AuditLog.trace_id == case.trace_id,
                           AuditLog.details["advertiser_id"].as_string() == case.advertiser_id,
                           AuditLog.details["session_id"].as_string() == case.id)


def policy_refs(citations):
    keys = dict.fromkeys((c["policy_code"], c["policy_version"]) for c in citations
                         if c.get("policy_code") and c.get("policy_version"))
    return [{"policy_code": code, "policy_version": version} for code, version in keys]


def audit_node(
    state: State,
    principal: Principal,
    action: str,
    latency_ms: int,
    tokens: int,
    model: str | None,
    details: dict | None = None,
) -> None:
    evidence = state.get("citations") or state.get("evidence", [])
    with Session(mysql_engine()) as session, session.begin():
        session.add(AuditLog(
            trace_id=state["trace_id"], actor=principal.subject, action=action,
            latency_ms=latency_ms, token_cost=tokens, model_version=model,
            input_digest=sha256(state["query"].encode()).hexdigest(),
            policy_version=state.get("policy_version"), evidence_ids=[item["chunk_id"] for item in evidence],
            details={**(details or {}), "advertiser_id": principal.advertiser_id,
                     "session_id": state["session_id"], "attempt_id": state.get("attempt_id"),
                     "policy_refs": policy_refs(evidence)},
        ))
