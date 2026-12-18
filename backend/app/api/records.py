import json
from datetime import datetime, timedelta, timezone

import jwt
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException

from app.api.contracts import BatchRequest, DecideRequest, VersionRequest
from app.api.storage import Claim, digest, save_snapshot
from app.core.auth import ISSUER, Principal, Role, signing_key
from app.models.database import mysql_engine
from app.models.schema import AuditLog, Notification, Policy, SessionRecord, TaskItem, TaskRecord, Ticket, TicketStatus, TicketType, Verdict
from app.services.agent.store import policy_refs, scope_audit
from app.tasks.persistence import notify, schedule_inspections


def envelope(trace_id: str, policy_version: str | None = None, **data) -> dict:
    return {"trace_id": trace_id, "policy_version": policy_version, **data}


def finish_question(case_id: str, principal: Principal, answer: str, version: str | None, evidence: list[dict], trace_id: str) -> None:
    with Session(mysql_engine()) as db, db.begin():
        case = db.scalar(select(SessionRecord).where(SessionRecord.id == case_id,
                         SessionRecord.advertiser_id == principal.advertiser_id))
        case.answer, case.citations, case.policy_version = answer, evidence, version
        record_audit(db, principal, trace_id, "policy_ask", case.question or "", version, [item["chunk_id"] for item in evidence], session_id=case_id)


def record_audit(db: Session, principal: Principal, trace_id: str, action: str, raw: str, version: str | None,
                 evidence_ids: list[int], latency_ms: int = 0, *, session_id: str | None = None) -> None:
    db.add(AuditLog(trace_id=trace_id, actor=principal.subject, action=action, input_digest=digest(raw),
                    evidence_ids=evidence_ids, policy_version=version, latency_ms=latency_ms, token_cost=0,
                    details={"advertiser_id": principal.advertiser_id, "session_id": session_id}))


def make_batch(body: BatchRequest, principal: Principal, claim: Claim) -> dict:
    task_id = claim.identifier("batch")
    with Session(mysql_engine()) as db, db.begin():
        task = db.scalar(select(TaskRecord).where(TaskRecord.id == task_id, TaskRecord.advertiser_id == principal.advertiser_id))
        if task is None:
            task = TaskRecord(id=task_id, advertiser_id=principal.advertiser_id, submitted_by=principal.subject,
                              type="batch", total=len(body.items), status="pending", trace_id=claim.trace_id)
            db.add(task)
            db.flush()
            for ordinal, item in enumerate(body.items, 1):
                snapshot = save_snapshot(db, principal, claim.identifier(f"snapshot:{ordinal}"), item.content)
                db.add(TaskItem(id=claim.identifier(f"item:{ordinal}"), task_id=task_id, snapshot_id=snapshot.id,
                               category=item.category, ordinal=ordinal, status="pending"))
        return envelope(claim.trace_id, task.policy_version, task_id=task.id, status=task.status, total=task.total)


def task_details(task_id: str, principal: Principal, trace_id: str) -> dict:
    with Session(mysql_engine()) as db:
        task = db.scalar(select(TaskRecord).where(TaskRecord.id == task_id, TaskRecord.advertiser_id == principal.advertiser_id))
        if task is None:
            raise HTTPException(403)
        rows = db.scalars(select(TaskItem).join(TaskRecord).where(
            TaskItem.task_id == task_id, TaskRecord.advertiser_id == principal.advertiser_id).order_by(TaskItem.ordinal)).all()
        results = [{"id": row.id, "ordinal": row.ordinal, "status": row.status, "error": row.error, "result": row.result,
                    "attempts": row.attempts} for row in rows]
        completed = task.total if task.type == "evaluation" and task.status == "completed" else sum(
            row.status in {"succeeded", "failed"} for row in rows)
        output = envelope(trace_id, task.policy_version, task_id=task_id, type=task.type, status=task.status,
                          total=task.total, completed=completed, items=results,
                          harness_summary=(task.params or {}).get("harness_summary"))
        if task.type == "evaluation":
            output["run_score"] = (task.params or {}).get("run_score")
        return output


def ticket_view(ticket: Ticket, record: SessionRecord) -> dict:
    return {"id": ticket.id, "session_id": record.id, "type": ticket.type, "status": ticket.status,
            "assignee": ticket.assignee, "human_decision": ticket.human_decision, "reason": ticket.reason,
            "policy_version": record.policy_version, "trace_id": record.trace_id}


def list_tickets(principal: Principal, trace_id: str, page: int, limit: int) -> dict:
    with Session(mysql_engine()) as db:
        statement = select(Ticket, SessionRecord).join(SessionRecord).where(
            Ticket.advertiser_id == principal.advertiser_id, SessionRecord.advertiser_id == principal.advertiser_id)
        rows = db.execute(statement.order_by(Ticket.created_at.desc(), Ticket.id).offset((page - 1) * limit).limit(limit)).all()
        results = [ticket_view(ticket, record) for ticket, record in rows]
        if principal.role is Role.ADVERTISER:
            for item in results:
                item.pop("assignee")
        return envelope(trace_id, page=page, limit=limit, items=results)


def decide(ticket_id: str, body: DecideRequest, principal: Principal, claim: Claim) -> dict:
    with Session(mysql_engine()) as db, db.begin():
        row = db.execute(select(Ticket, SessionRecord).join(SessionRecord).where(
            Ticket.id == ticket_id, Ticket.advertiser_id == principal.advertiser_id,
            SessionRecord.advertiser_id == principal.advertiser_id).with_for_update()).one_or_none()
        if row is None:
            raise HTTPException(403)
        ticket, case = row
        target = TicketStatus(body.status)
        if target is not TicketStatus.DECIDED:
            source = TicketStatus.PENDING if target is TicketStatus.IN_PROGRESS else TicketStatus.DECIDED
            if ticket.status not in {source, target}:
                raise HTTPException(422, "工单状态不允许此操作")
            if ticket.status != target:
                ticket.status = target
                if target is TicketStatus.IN_PROGRESS:
                    ticket.assignee = principal.subject
                record_audit(db, principal, case.trace_id, "ticket_transition", target.value, case.policy_version, [], session_id=case.id)
            return envelope(claim.trace_id, case.policy_version, ticket=ticket_view(ticket, case))
        if ticket.status in {TicketStatus.DECIDED, TicketStatus.CLOSED}:
            if ticket.human_decision != body.human_decision or ticket.reason != body.reason or ticket.assignee != principal.subject:
                raise HTTPException(422, "工单已有人工结论")
            return envelope(claim.trace_id, case.policy_version, ticket=ticket_view(ticket, case))
        automated = db.get(Verdict, case.id)
        if automated is not None and automated.verdict != body.human_decision and not body.reason:
            raise HTTPException(422, "推翻系统裁决时必须填写理由")
        ticket.status, ticket.assignee = TicketStatus.DECIDED, principal.subject
        ticket.human_decision, ticket.reason = body.human_decision, body.reason
        record_audit(db, principal, case.trace_id, "human_decision", body.human_decision + (body.reason or ""),
                     case.policy_version, automated.evidence_ids if automated else [], session_id=case.id)
        if ticket.type is TicketType.APPEAL:
            record = db.scalar(scope_audit(select(AuditLog.actor), case).where(
                AuditLog.action == f"appeal:{ticket.id}").order_by(AuditLog.id).limit(1))
            notify(db, principal.advertiser_id, record or case.submitted_by, "appeal_decided", ticket.id, "申诉已完成人工裁决。")
        return envelope(claim.trace_id, case.policy_version, ticket=ticket_view(ticket, case))


def session_details(session_id: str, principal: Principal, trace_id: str) -> dict:
    with Session(mysql_engine()) as db:
        case = db.scalar(select(SessionRecord).where(SessionRecord.id == session_id,
                         SessionRecord.advertiser_id == principal.advertiser_id))
        if case is None:
            raise HTTPException(403)
        decision = db.get(Verdict, case.id)
        advice = {"verdict": decision.verdict, "risk_level": decision.risk_level,
                  "confidence": decision.confidence} if decision else None
        payload = {"id": case.id, "question": case.question, "answer": case.answer, "citations": case.citations,
                   "decision_trace_id": case.trace_id, "recommendation": advice, "policy_refs": policy_refs(case.citations)}
        if principal.role is not Role.ADVERTISER:
            audit = db.scalars(scope_audit(select(AuditLog), case).order_by(AuditLog.id)).all()
            payload["audit"] = [{"action": row.action, "actor": row.actor, "latency_ms": row.latency_ms,
                                 "token_cost": row.token_cost, "model_version": row.model_version} for row in audit]
        return envelope(trace_id, case.policy_version, session=payload)


def list_versions(trace_id: str, page: int, limit: int) -> dict:
    with Session(mysql_engine()) as db:
        rows = db.scalars(select(Policy).order_by(Policy.policy_code, Policy.effective_from.desc()).offset((page - 1) * limit).limit(limit)).all()
        results = [{"policy_code": item.policy_code, "version": item.version, "category": item.category,
                    "effective_from": item.effective_from.isoformat(), "effective_to": item.effective_to.isoformat() if item.effective_to else None}
                   for item in rows]
        return envelope(trace_id, page=page, limit=limit, items=results)


def policy_version(body: VersionRequest, principal: Principal, claim: Claim) -> dict:
    from scripts.ingest import POLICY_ROOT, parse, publication_lock, publish

    try:
        source = parse(POLICY_ROOT / body.source_path)
    except (OSError, ValueError) as exc:
        raise HTTPException(422, "找不到有效的政策版本文件") from exc
    audience = "adops-policy-confirmation"
    if not body.confirmation_token:
        now = datetime.now(timezone.utc)
        token = jwt.encode({"aud": audience, "iss": ISSUER, "sub": principal.subject, "tenant": principal.advertiser_id,
                            "exp": now + timedelta(minutes=10), "digest": source.digest}, signing_key(), algorithm="HS256")
        with Session(mysql_engine()) as db:
            previous = db.scalar(select(Policy).where(Policy.policy_code == source.metadata.policy_code).order_by(Policy.effective_from.desc()).limit(1))
            count = db.scalar(select(func.count()).select_from(SessionRecord).where(SessionRecord.advertiser_id == principal.advertiser_id,
                              SessionRecord.policy_version == previous.version)) if previous else 0
        return envelope(claim.trace_id, source.metadata.version, state="confirmation_required", confirmation_token=token,
                        impact={"previous_version": previous.version if previous else None, "sessions_in_scope": count})
    try:
        token = jwt.decode(body.confirmation_token, signing_key(), algorithms=["HS256"], issuer=ISSUER, audience=audience,
                           options={"require": ["exp", "sub", "tenant", "digest"]})
        if (token["sub"], token["tenant"], token["digest"]) != (principal.subject, principal.advertiser_id, source.digest):
            raise jwt.InvalidTokenError
    except jwt.InvalidTokenError as exc:
        raise HTTPException(422, "发布确认无效或已过期") from exc
    with publication_lock() as connection, Session(connection) as db, db.begin():
        try:
            result = publish(db, source)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if result["outcome"] == "frozen":
            record_audit(db, principal, claim.trace_id, "policy_publish", json.dumps(result), source.metadata.version, [])
        policy = db.scalar(select(Policy).where(Policy.policy_code == source.metadata.policy_code, Policy.version == source.metadata.version))
        inspections = schedule_inspections(db, policy, claim.trace_id)
    return envelope(claim.trace_id, source.metadata.version, state="published", scheduled=inspections, **result)


def retry_item(task_id: str, item_id: str, principal: Principal, claim: Claim) -> dict:
    with Session(mysql_engine()) as db, db.begin():
        row = db.execute(select(TaskRecord, TaskItem).join(TaskItem).where(
            TaskRecord.id == task_id, TaskItem.id == item_id, TaskRecord.advertiser_id == principal.advertiser_id,
        ).with_for_update()).one_or_none()
        if row is None:
            raise HTTPException(403)
        task, item = row
        if task.type not in {"batch", "inspection"} or item.status not in {"failed", "pending"} or item.attempts == 0:
            raise HTTPException(422, "仅已失败的条目支持单独重试")
        if item.status == "failed":
            params = dict(task.params or {})
            epochs = dict(params.get("retry_epochs", {}))
            epochs[item.id] = epochs.get(item.id, 0) + 1
            params.pop("harness_summary", None)
            task.params = {**params, "retry_epochs": epochs}
            item.result = None
        item.status, item.error, task.status = "pending", None, "pending"
        return envelope(claim.trace_id, task.policy_version, task_id=task.id, item_id=item.id, type=task.type, status=item.status)


def notifications(principal: Principal, trace_id: str, page: int, limit: int) -> dict:
    with Session(mysql_engine()) as db:
        rows = db.scalars(select(Notification).where(Notification.advertiser_id == principal.advertiser_id,
            Notification.recipient == principal.subject).order_by(Notification.created_at.desc(), Notification.id)
            .offset((page - 1) * limit).limit(limit)).all()
        return envelope(trace_id, page=page, limit=limit, items=[{
            "id": row.id, "kind": row.kind, "reference_id": row.reference_id, "message": row.message,
            "created_at": row.created_at.isoformat(),
        } for row in rows])


def appeal_context(session_id: str, principal: Principal, claim: Claim, ticket_id: str) -> list[dict]:
    with Session(mysql_engine()) as db, db.begin():
        case = db.scalar(select(SessionRecord).where(SessionRecord.id == session_id, SessionRecord.advertiser_id == principal.advertiser_id))
        if case is None:
            raise HTTPException(403)
        current = db.scalar(scope_audit(select(AuditLog.id), case).where( AuditLog.action == f"appeal:{ticket_id}").limit(1))
        if current is None:
            record_audit(db, principal, case.trace_id, f"appeal:{ticket_id}", session_id, case.policy_version, [], session_id=case.id)
        rows = db.execute(select(Verdict, SessionRecord).join(SessionRecord).where(
            SessionRecord.advertiser_id == principal.advertiser_id, SessionRecord.policy_version == case.policy_version,
            SessionRecord.id != session_id, Verdict.verdict == "通过").order_by(SessionRecord.created_at.desc()).limit(20)).all()
        relevant = {item.get("policy_code") for item in case.citations if item.get("policy_code")}
        matches = [{"policy_version": other.policy_version, "risk_level": verdict.risk_level,
                    "clause_ids": [item.get("clause_no") for item in other.citations if item.get("policy_code") in relevant]}
                   for verdict, other in rows if relevant.intersection(item.get("policy_code") for item in other.citations)]
        return matches[:3]
