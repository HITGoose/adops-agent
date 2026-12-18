"""Idempotent reconciliation of timed-out Stage D evaluation handoffs. No EvalRun writes."""
import argparse
import asyncio
import json
import re
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.auth import Principal, Role
from app.models.database import mysql_engine
from app.models.schema import AuditLog, EvalRun, SessionRecord, Ticket, TicketType
from app.services.agent.store import queue_key, scope_audit
from app.services.mcp_client import call_tool


def check_ticket(tenant, case_id, key):
    with Session(mysql_engine()) as db:
        row = db.scalars(select(Ticket).where(Ticket.advertiser_id == tenant,
                                             Ticket.session_id == case_id,
                                             Ticket.type == TicketType.HUMAN_REVIEW)).one_or_none()
        if row and row.idempotency_key != key:
            raise ValueError("Existing ticket bound to a different key")
        return row.id if row else None


async def reconcile(run_id, apply=False):
    if not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError("Invalid run ID")
    tenant = "eval-" + run_id
    principal = Principal("adops-human-review", Role.OPERATOR, tenant)
    with Session(mysql_engine()) as db:
        record = db.get(EvalRun, run_id)
        if not record or record.run_score["meta"].get("architecture") != "native-six-tool-v1":
            raise ValueError("Expected a native Stage D evaluation")
        rows = record.run_score["rows"]
    results = []
    for r in rows:
        h = r["harness"]
        if not r["human_required"] or r["ticket_id"]:
            continue
        if h.get("handoff_error") != "HANDOFF_TIMEOUT" or h.get("handoff_tool_error") != "SYSTEM_BUSY":
            raise ValueError("Only authorized, timed-out SYSTEM_BUSY handoffs can be retried")
        with Session(mysql_engine()) as db:
            case = db.scalars(select(SessionRecord).where(
                SessionRecord.advertiser_id == tenant, SessionRecord.trace_id == r["trace_id"],
                SessionRecord.submitted_by == r["case_id"])).one()
            event = db.scalars(scope_audit(select(AuditLog), case).where(AuditLog.action == "queue_review")).one()
            summary = event.details["harness_summary"]
            if summary.get("handoff_error") != "HANDOFF_TIMEOUT" or summary.get("handoff_tool_error") != "SYSTEM_BUSY":
                raise ValueError("Audit does not authorize replay")
            case_id = case.id
        key = queue_key({"session_id": case_id})
        before = check_ticket(tenant, case_id, key)
        after = before
        if apply and not before:
            value = await call_tool("submit_workflow", {"session_id": case_id, "type": "人工审核",
                                    "idempotency_key": key}, principal, trace_id=r["trace_id"])
            after = check_ticket(tenant, case_id, key)
            if not after or value["ticket_id"] != after:
                raise ValueError("Ticket reconciliation failed")
        results.append(dict(case_id=r["case_id"], trace_id=r["trace_id"], session_id=case_id,
                            existing_ticket=before, current_ticket=after))
    return dict(run_id=run_id, apply=apply, checked_at=datetime.now(timezone.utc).isoformat(), rows=results)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--run-id", required=True)
    cli.add_argument("--apply", action="store_true", help="Reissue only missing timed-out evaluation tickets")
    options = cli.parse_args()
    output = json.dumps(asyncio.run(reconcile(options.run_id, options.apply)), ensure_ascii=False)
    assert ("s" + "k-") not in output
    print(output)
