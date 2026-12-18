import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import suppress

from fastapi import APIRouter, HTTPException, Query, Request
from starlette.responses import StreamingResponse

from app.api import records, storage
from app.api.contracts import AppealRequest, AskRequest, BatchRequest, DecideRequest, PrecheckRequest, ResourceId, VersionRequest
from app.core.auth import Role
from app.services.agent.flow import precheck
from app.services.agent.store import queue_local
from app.services.mcp_client import ToolFailure, call_tool
from app.services.rag.search import search
from app.tasks.dispatch import dispatch

router = APIRouter(prefix="/api/v1")
LOGGER = logging.getLogger(__name__)


def claim(request: Request, body, operation: str) -> storage.Claim:
    return storage.claim_request(operation, request.state.principal, request.state.request_id,
                                 request.state.trace_id, body.model_dump(mode="json"))


def write(request: Request, body, operation: str, handle):
    lock = claim(request, body, operation)
    if lock.response is not None:
        return lock.response
    try:
        response = handle(request.state.principal, lock)
        storage.finish_claim(lock, response)
        return response
    except Exception:
        storage.finish_claim(lock, None)
        raise


def event(name: str, data: dict) -> str:
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def streaming(events: AsyncIterator[str]) -> StreamingResponse:
    return StreamingResponse(events, media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/policy/ask")
async def ask(request: Request, body: AskRequest):
    lock = await asyncio.to_thread(claim, request, body, "policy_ask")
    principal = request.state.principal

    async def events():
        complete = lock.response is not None
        try:
            yield event("progress", records.envelope(lock.trace_id, step="retrieval"))
            if lock.response is not None:
                result = lock.response
            else:
                session_id = lock.identifier("session")
                await asyncio.to_thread(storage.create_session, principal, session_id, lock.trace_id, question=body.question)
                found = await asyncio.to_thread(search, body.question, body.category, trace_id=lock.trace_id)
                evidence = [item.model_dump(mode="json") for item in found.evidence]
                version = evidence[0]["policy_version"] if evidence else None
                answer = "\n".join(f"{item['clause_no']}：{item['quote']}" for item in evidence) if evidence else "未找到足够的政策依据。请补充投放类目或条款编号，也可交由人工核对。"
                await asyncio.to_thread(records.finish_question, session_id, principal, answer, version, evidence, lock.trace_id)
                ticket_id = None if evidence else await asyncio.to_thread(queue_local, {"session_id": session_id}, principal)
                result = records.envelope(lock.trace_id, version, session_id=session_id, evidence=evidence,
                                          answer=answer, error_code=found.error_code, ticket_id=ticket_id)
                await asyncio.to_thread(storage.finish_claim, lock, result)
                complete = True
            yield event("evidence", records.envelope(lock.trace_id, result["policy_version"], evidence=result["evidence"]))
            yield event("conclusion", result)
        except Exception:
            LOGGER.exception("Policy question failed trace_id=%s", lock.trace_id)
            yield event("error", records.envelope(lock.trace_id, error={"code": "SYSTEM_BUSY"}))
        finally:
            if not complete:
                await asyncio.to_thread(storage.finish_claim, lock, None)

    return streaming(events())


def precheck_output(state: dict, role: Role) -> dict:
    verified = state.get("verified", False)
    output = records.envelope(state["trace_id"], state.get("policy_version"), session_id=state["session_id"],
        verdict=state.get("verdict") if verified else None, risk_level=state.get("risk_level") if verified else None,
        confidence=state.get("confidence") if verified else None, suggestions=(state.get("draft") or {}).get("suggestions", []) if verified else [],
        citations=state.get("citations", []) if verified else [], evidence=state.get("evidence", []),
        verified=verified, human_required=state.get("human_required", False), ticket_id=state.get("ticket_id"), guardrail=state.get("guardrail"))
    if verified and state.get("remediation"):
        output["remediation"] = state["remediation"]
    if role is not Role.ADVERTISER:
        output["steps"] = state.get("steps", [])
    return output


@router.post("/creative/precheck")
async def creative_precheck(request: Request, body: PrecheckRequest):
    lock = await asyncio.to_thread(claim, request, body, "precheck")
    principal = request.state.principal

    async def events():
        yield event("progress", records.envelope(lock.trace_id, step="retrieval"))
        if lock.response is not None:
            output = lock.response
            yield event("evidence", records.envelope(lock.trace_id, output["policy_version"], evidence=output["evidence"]))
            yield event("conclusion" if output["verified"] else "review", output)
            return
        queue: asyncio.Queue = asyncio.Queue()

        async def progress(name: str, payload: dict):
            await queue.put((name, records.envelope(lock.trace_id, **payload)))

        async def run():
            complete = False
            try:
                session_id = lock.identifier("session")
                await asyncio.to_thread(storage.create_session, principal, session_id, lock.trace_id,
                                        creative=body.content, snapshot_id=lock.identifier("snapshot"))
                state = await precheck(body.content, body.category, session_id, principal, trace_id=lock.trace_id, progress=progress, snapshot_saved=True)
                output = precheck_output(state, principal.role)
                await asyncio.to_thread(storage.finish_claim, lock, output)
                complete = True
                await queue.put(("conclusion" if output["verified"] else "review", output))
            except Exception:
                LOGGER.exception("Precheck failed trace_id=%s", lock.trace_id)
                await queue.put(("error", records.envelope(lock.trace_id, error={"code": "SYSTEM_BUSY"})))
            finally:
                if not complete:
                    await asyncio.to_thread(storage.finish_claim, lock, None)

        task = asyncio.create_task(run())
        try:
            while True:
                try:
                    name, data = await asyncio.wait_for(queue.get(), 12)
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield event(name, data)
                if name in {"conclusion", "review", "error"}:
                    break
        finally:
            if not task.done():
                task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    return streaming(events())


@router.post("/creative/precheck/batch", status_code=202)
def batch(request: Request, body: BatchRequest):
    def handle(principal, lock):
        result = records.make_batch(body, principal, lock)
        dispatch("batch", result["task_id"])
        return result
    return write(request, body, "batch", handle)


@router.get("/tasks/{id}")
def task(request: Request, id: ResourceId):
    return records.task_details(id, request.state.principal, request.state.trace_id)


@router.post("/tasks/{id}/items/{item_id}/retry", status_code=202)
def retry(request: Request, id: ResourceId, item_id: ResourceId):
    def handle(principal, lock):
        result = records.retry_item(id, item_id, principal, lock)
        dispatch(result["type"], id)
        return result
    return write(request, storage.EmptyRequest(), f"retry:{id}:{item_id}", handle)


@router.get("/tickets")
def tickets(request: Request, page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100)):
    return records.list_tickets(request.state.principal, request.state.trace_id, page, limit)


@router.post("/tickets/{id}/decide")
def decide(request: Request, id: ResourceId, body: DecideRequest):
    return write(request, body, f"decide:{id}", lambda principal, lock: records.decide(id, body, principal, lock))


@router.get("/policy/versions")
def versions(request: Request, page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100)):
    return records.list_versions(request.state.trace_id, page, limit)


@router.post("/policy/versions")
def publish(request: Request, body: VersionRequest):
    def handle(principal, lock):
        result = records.policy_version(body, principal, lock)
        scheduled = result.pop("scheduled", [])
        for _, task_id in scheduled:
            dispatch("inspection", task_id)
        if result["state"] == "published":
            result["inspection_task_ids"] = [task_id for tenant, task_id in scheduled if tenant == principal.advertiser_id]
        return result
    return write(request, body, "policy_version", handle)


@router.get("/sessions/{id}")
def session(request: Request, id: ResourceId):
    return records.session_details(id, request.state.principal, request.state.trace_id)


@router.post("/tickets/appeals", status_code=202)
async def appeal(request: Request, body: AppealRequest):
    lock = await asyncio.to_thread(claim, request, body, "appeal")
    if lock.response is not None:
        return lock.response
    principal = request.state.principal
    response = None
    try:
        ticket = await call_tool("submit_workflow", {"session_id": body.session_id, "type": "申诉",
                                 "idempotency_key": f"appeal:{lock.id}"}, principal, trace_id=lock.trace_id)
        pack = await call_tool("build_appeal_pack", {"ticket_id": ticket["ticket_id"]}, principal, trace_id=lock.trace_id)
        similar = await asyncio.to_thread(records.appeal_context, body.session_id, principal, lock, ticket["ticket_id"])
        response = records.envelope(lock.trace_id, pack["policy_version"], ticket_id=ticket["ticket_id"], status=ticket["status"],
                                    pack={**pack, "similar_cases": similar})
        return response
    except ToolFailure as exc:
        status = {"FORBIDDEN": 403, "INVALID_ARGUMENT": 422}.get(exc.code, 503)
        raise HTTPException(status, "申诉资料暂不可用") from exc
    finally:
        await asyncio.to_thread(storage.finish_claim, lock, response)


@router.get("/notifications")
def notices(request: Request, page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100)):
    return records.notifications(request.state.principal, request.state.trace_id, page, limit)
