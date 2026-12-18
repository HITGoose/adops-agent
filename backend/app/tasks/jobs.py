import asyncio
import logging
from contextlib import contextmanager
from uuid import NAMESPACE_URL, uuid5

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import select, text
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.api.storage import create_session, read_snapshot, digest
from app.services.agent.store import scope_audit, policy_refs
from app.core.auth import Principal, Role
from app.models.database import mysql_engine
from app.models.schema import AuditLog, CreativeSnapshot, DeliveryRecord, Policy, PolicyChunk, SessionRecord, TaskItem, TaskRecord, Ticket, TicketStatus, TicketType, VerdictValue
from app.services.agent.flow import build_graph, precheck
from app.services.rag.compliance import assessed_clause
from app.tasks.persistence import notify
from app.tasks.worker import app

LOGGER = logging.getLogger(__name__)


@contextmanager
def task_lock(task_id: str):
    name = f"adops_task:{task_id}"
    with mysql_engine().connect() as connection:
        granted = connection.scalar(text("SELECT GET_LOCK(:name, 0)"), {"name": name}) == 1
        connection.commit()
        try:
            yield granted
        finally:
            if granted:
                connection.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": name})


def load_item(task_id: str, item_id: str) -> tuple[TaskRecord, TaskItem, CreativeSnapshot]:
    with Session(mysql_engine(), expire_on_commit=False) as db, db.begin():
        task, item, snapshot = db.execute(select(TaskRecord, TaskItem, CreativeSnapshot).join(
            TaskItem, TaskItem.task_id == TaskRecord.id).join(CreativeSnapshot, CreativeSnapshot.id == TaskItem.snapshot_id).where(
            TaskRecord.id == task_id, TaskItem.id == item_id, CreativeSnapshot.advertiser_id == TaskRecord.advertiser_id,
        ).with_for_update()).one()
        item.attempts += 1
        item.status = "running"
        return task, item, snapshot


def batch_item(task: TaskRecord, item: TaskItem, snapshot: CreativeSnapshot, creative: str, graph) -> tuple[dict, str | None]:
    owner = Principal(task.submitted_by, Role.OPTIMIZER, task.advertiser_id)
    epoch = (task.params or {}).get("retry_epochs", {}).get(item.id, 0)
    key = f"{item.id}:{epoch}"
    case_id = uuid5(NAMESPACE_URL, f"adops:batch-session:{key}").hex
    trace_id = uuid5(NAMESPACE_URL, f"adops:batch-execution:{key}").hex
    attempt_id = uuid5(NAMESPACE_URL, f"adops:batch-attempt:{key}:{item.attempts}").hex
    create_session(owner, case_id, trace_id, snapshot_id=snapshot.id)
    # Recover a committed execution even if the worker died before updating task_item.
    with Session(mysql_engine()) as db, db.begin():
        case = db.get(SessionRecord, case_id)
        if case is None or case.advertiser_id != task.advertiser_id:
            raise ValueError("Batch scope mismatch")
        completed = db.scalar(scope_audit(select(AuditLog), case).where(
            AuditLog.action == "batch_result").order_by(AuditLog.id.desc()).limit(1))
        if completed:
            restored = {**completed.details["result"], "replayed_by": attempt_id}
            db.add(AuditLog(trace_id=trace_id, actor=owner.subject, action="batch_replay",
                            latency_ms=0, token_cost=0, evidence_ids=[], input_digest=digest(creative),
                            details={"advertiser_id": task.advertiser_id, "session_id": case_id,
                                     "attempt_id": attempt_id}))
            return restored, None
    state = asyncio.run(precheck(creative, item.category, case_id, owner, trace_id=trace_id,
                                graph=graph, snapshot_saved=True, attempt_id=attempt_id))
    h = state.get("harness") or {}
    result = {key: state.get(key) for key in ("trace_id", "session_id", "policy_version", "ticket_id", "guardrail")}
    result.update(
        termination_reason=h.get("termination_reason"), attempt_id=attempt_id, retry_epoch=epoch,
        policy_refs=policy_refs(state.get("citations") or state.get("evidence", [])),
        tokens_used=int(h.get("tokens_used", 0)),
        llm_calls=int(h.get("llm_calls", 0)),
        repaired=bool(h.get("schema_repair_successes", 0) or h.get("verifier_repair_successes", 0)),
    )
    if state.get("verified"):
        result.update(verdict=state["verdict"], risk_level=state["risk_level"])
    if state.get("human_required") and not state.get("ticket_id"):
        return result, "HANDOFF_FAILED"
    with Session(mysql_engine()) as db, db.begin():
        db.add(AuditLog(trace_id=trace_id, actor=owner.subject, action="batch_result",
                        latency_ms=0, token_cost=0, input_digest=digest(creative), evidence_ids=[],
                        details={"advertiser_id": task.advertiser_id, "session_id": case_id,
                                 "attempt_id": attempt_id, "result": result}))
    return result, None


def inspection_item(task: TaskRecord, item: TaskItem, snapshot: CreativeSnapshot, creative: str) -> tuple[dict, None]:
    with Session(mysql_engine()) as db, db.begin():
        policy = db.get(Policy, task.params["policy_id"])
        previous = db.scalar(select(Policy).where(Policy.policy_code == policy.policy_code,
            Policy.effective_from < policy.effective_from).order_by(Policy.effective_from.desc()).limit(1))
        old = dict(db.execute(select(PolicyChunk.clause_no, PolicyChunk.content).where(PolicyChunk.policy_id == previous.id)).all()) if previous else {}
        candidates = db.scalars(select(PolicyChunk).where(PolicyChunk.policy_id == policy.id)).all()
        hits = []
        for chunk in candidates:
            if old.get(chunk.clause_no) == chunk.content:
                continue
            decision = assessed_clause(creative, chunk)
            if decision and decision[0] != VerdictValue.PASS:
                hits.append({"chunk_id": chunk.id, "policy_version": policy.version, "clause_no": chunk.clause_no,
                             "policy_code": policy.policy_code, "quote": chunk.content, "source_path": policy.source_path})
        result = {"policy_version": policy.version, "evidence": hits, "ticket_id": None}
        active = db.scalar(select(DeliveryRecord).where(DeliveryRecord.snapshot_id == snapshot.id,
                          DeliveryRecord.advertiser_id == task.advertiser_id))
        if not hits or active is None or active.status != "active":
            return result, None
        case_id = uuid5(NAMESPACE_URL, f"adops:inspection:case:{item.id}").hex
        ticket_id = uuid5(NAMESPACE_URL, f"adops:inspection:ticket:{item.id}").hex
        if db.get(SessionRecord, case_id) is None:
            trace = uuid5(NAMESPACE_URL, f"adops:inspection:trace:{case_id}").hex
            db.add(SessionRecord(id=case_id, trace_id=trace, advertiser_id=task.advertiser_id,
                submitted_by=snapshot.submitted_by, snapshot_id=snapshot.id, policy_version=policy.version, citations=hits))
            db.flush()
            db.add(AuditLog(trace_id=trace, actor=task.submitted_by, action="inspection",
                            latency_ms=0, token_cost=0, input_digest=digest(creative),
                            policy_version=policy.version, evidence_ids=[x["chunk_id"] for x in hits],
                            details={"advertiser_id": task.advertiser_id, "session_id": case_id,
                                     "parent_trace_id": task.params.get("parent_trace_id"),
                                     "task_trace_id": task.trace_id, "policy_refs": policy_refs(hits)}))
        statement = insert(Ticket).values(id=ticket_id, advertiser_id=task.advertiser_id, session_id=case_id,
            type=TicketType.INSPECTION, status=TicketStatus.PENDING, idempotency_key=f"inspection:{item.id}").on_duplicate_key_update(id=Ticket.id)
        db.execute(statement)
        notify(db, task.advertiser_id, snapshot.submitted_by, "inspection_warning", ticket_id, "政策更新后发现投放素材需要人工复核。")
        result["ticket_id"] = ticket_id
        return result, None


def run_items(task_id: str, kind: str, *, stop_after=None, interrupt=None) -> None:
    with task_lock(task_id) as acquired:
        if not acquired:
            return
        graph = build_graph() if kind == "batch" else None
        processed = 0
        skipped = None
        while True:
            with Session(mysql_engine()) as db, db.begin():
                task = db.scalar(select(TaskRecord).where(TaskRecord.id == task_id).with_for_update())
                if not task or task.type != kind:
                    return
                rows = list(db.scalars(select(TaskItem).where(TaskItem.task_id == task_id)
                                       .order_by(TaskItem.ordinal).with_for_update()))
                if skipped is None:
                    skipped = sum(row.status == "succeeded" for row in rows)
                item_id = next((r.id for r in rows if r.status in {"pending", "running"}), None)
                if item_id is None:
                    if task.status in {"completed", "completed_with_errors"}:
                        return
                    results = [r.result or {} for r in rows]
                    failures = sum(r.status == "failed" for r in rows)
                    task.status = "completed_with_errors" if failures else "completed"
                    summary = dict(total_items=len(rows), succeeded_items=len(rows)-failures,
                                   technical_failures=failures,
                                   auto_completed_items=sum(r.get("termination_reason") == "VERIFIED_AUTO_DONE" for r in results),
                                   handed_off_items=sum(bool(r.get("ticket_id")) for r in results),
                                   resumed_from_checkpoint=bool(skipped or any(r.attempts > 1 for r in rows)),
                                   checkpoint_skipped_items=skipped, processed_in_last_run=processed,
                                   total_tokens=sum(r.get("tokens_used", 0) for r in results),
                                   repaired_items=sum(bool(r.get("repaired")) for r in results))
                    task.params = {**(task.params or {}), "harness_summary": summary}
                    return
                task.status = "running"
            if stop_after is not None and processed >= stop_after:
                return
            task, item, snapshot = load_item(task_id, item_id)
            owner = Principal(task.submitted_by, Role.OPTIMIZER, task.advertiser_id)
            try:
                creative = read_snapshot(owner, snapshot)
            except (OSError, ValueError):
                result, error = None, "SNAPSHOT_UNAVAILABLE"
            else:
                try:
                    if kind == "batch":
                        result, error = batch_item(task, item, snapshot, creative, graph)
                    else:
                        result, error = inspection_item(task, item, snapshot, creative)
                except (SoftTimeLimitExceeded, OperationalError):
                    raise
                except Exception as exc:
                    LOGGER.error("Item execution failed %s: %s", item_id, type(exc).__name__)
                    result, error = None, "EXECUTION_FAILED"
            if interrupt:
                interrupt("before_commit", result)
            with Session(mysql_engine()) as db, db.begin():
                current = db.get(TaskItem, item.id)
                current.result, current.error, current.status = result, error, "failed" if error else "succeeded"
                if kind == "batch" and result and result.get("policy_version"):
                    parent = db.get(TaskRecord, task_id)
                    parent.policy_version = parent.policy_version or result["policy_version"]
            processed += 1
            if interrupt:
                interrupt("after_commit", result)


def execute(task, task_id: str, kind: str):
    try:
        run_items(task_id, kind)
    except (SoftTimeLimitExceeded, OperationalError) as exc:
        try:
            with Session(mysql_engine()) as db, db.begin():
                row = db.get(TaskRecord, task_id)
                row.status = "retrying" if task.request.retries < task.max_retries else "failed"
                notify(db, row.advertiser_id, row.submitted_by, "task_timeout", task_id, "后台任务暂时未完成，请查看任务状态。")
        except OperationalError:
            LOGGER.warning("Unable to record timeout event for task %s", task_id)
        raise task.retry(exc=exc, countdown=5)


@app.task(name="adops.batch", bind=True, max_retries=1, soft_time_limit=600, time_limit=630)
def batch(task, task_id: str):
    execute(task, task_id, "batch")


@app.task(name="adops.inspection", bind=True, max_retries=1, soft_time_limit=180, time_limit=210)
def inspection(task, task_id: str):
    execute(task, task_id, "inspection")


@app.task(name="adops.evaluation", bind=True, max_retries=1, soft_time_limit=1800, time_limit=1860)
def evaluation(task, task_id: str):
    from app.tasks.evaluation import run_evaluation

    try:
        run_evaluation(task_id)
    except (SoftTimeLimitExceeded, OperationalError) as exc:
        raise task.retry(exc=exc, countdown=5)
