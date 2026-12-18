import asyncio
import hashlib
import logging
import os
from contextlib import asynccontextmanager, suppress
from time import time, perf_counter
from uuid import uuid4

import jwt
import redis.asyncio as redis
import uvicorn
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from redis.exceptions import RedisError
from sqlalchemy.exc import OperationalError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.auth import Role, authenticate, signing_key
from tools import operations as tool
from tools.retry_queue import enqueue, replay

LOGGER = logging.getLogger("adops.mcp")
mcp = FastMCP("AdOps", host="0.0.0.0", port=8001, stateless_http=True, json_response=True)
WORKFLOW_ROLES = frozenset({Role.OPERATOR, Role.OPTIMIZER, Role.REVIEWER, Role.ADVERTISER})
CHECK_ROLES = WORKFLOW_ROLES | {Role.LEGAL}
REDIS = redis.from_url(os.environ["MCP_REDIS_URL"], socket_timeout=1, socket_connect_timeout=1)
MAX_PER_MINUTE = int(os.environ["MCP_RATE_PER_MINUTE"])
TIMEOUT = float(os.environ["MCP_TIMEOUT_SECONDS"])


async def invoke(context: Context, name: str, roles: frozenset[Role], handler, request):
    http_request = context.request_context.request
    principal = getattr(http_request.state, "principal", None)
    trace_id = (principal.trace_id if principal else None) or uuid4().hex
    if principal is None or principal.role not in roles:
        LOGGER.warning("tool=%s trace_id=%s outcome=FORBIDDEN", name, trace_id)
        raise ToolError("FORBIDDEN: tool scope denied")
    owner = hashlib.sha256(f"{principal.advertiser_id}:{principal.subject}".encode()).hexdigest()
    window = int(time()) // 60
    key = f"adops:mcp:rate:{owner}:{window}"
    try:
        async with REDIS.pipeline(transaction=True) as batch:
            count, _ = await batch.incr(key).expire(key, 120, nx=True).execute()
    except RedisError as exc:
        raise ToolError("SYSTEM_BUSY: rate limiter unavailable") from exc
    if count > MAX_PER_MINUTE:
        LOGGER.warning("tool=%s trace_id=%s outcome=RATE_LIMIT", name, trace_id)
        raise ToolError("SYSTEM_BUSY: rate limit exceeded")

    deadline = perf_counter() + (getattr(request, "timeout_ms", None) or (TIMEOUT * 2000)) / 1000
    for attempt in range(2):
        try:
            remaining = min(TIMEOUT, deadline - perf_counter())
            if remaining <= 0:
                break
            if name == "search_ad_policy":
                request = request.model_copy(update={"timeout_ms": max(1, int(remaining * 1000))})
            result = await asyncio.wait_for(asyncio.to_thread(handler, request, principal, trace_id), timeout=remaining)
            LOGGER.info("tool=%s trace_id=%s outcome=ok attempts=%s", name, trace_id, attempt + 1)
            return result
        except ToolError as exc:
            LOGGER.info("tool=%s trace_id=%s outcome=%s", name, trace_id, str(exc).partition(":")[0])
            raise
        except (TimeoutError, OperationalError) as exc:
            LOGGER.warning("tool=%s trace_id=%s attempt=%s failure=%s", name, trace_id, attempt + 1, type(exc).__name__)
    if name == "submit_workflow":
        try:
            await enqueue(REDIS, request, principal)
        except RedisError:
            LOGGER.warning("tool=%s trace_id=%s outcome=QUEUE_UNAVAILABLE", name, trace_id)
        else:
            raise ToolError("SYSTEM_BUSY: workflow queued for retry")
    raise ToolError("SYSTEM_BUSY: tool did not complete after one retry")


@mcp.tool()
async def search_ad_policy(request: tool.SearchInput, ctx: Context) -> tool.SearchOutput:
    """Retrieve original clauses before answering or reviewing a creative. Return empty evidence when there is no match. This tool does not issue verdicts."""
    return await invoke(ctx, "search_ad_policy", CHECK_ROLES, tool.policy_search, request)


@mcp.tool()
async def get_policy_clause(request: tool.ClauseInput, ctx: Context) -> tool.SearchOutput:
    """Read an effective policy clause by exact identifier, optionally including adjacent clauses."""
    return await invoke(ctx, "get_policy_clause", CHECK_ROLES, tool.get_clause, request)


@mcp.tool()
async def query_similar_cases(request: tool.CasesInput, ctx: Context) -> tool.CasesOutput:
    """Return only the authenticated tenant's adjudicated precedents. Never use as legal citations."""
    return await invoke(ctx, "query_similar_cases", WORKFLOW_ROLES, tool.similar_cases, request)


@mcp.tool()
async def check_creative_compliance(request: tool.CheckInput, ctx: Context) -> tool.CheckOutput:
    """Precheck text or an image description after policy search. Empty or unrelated evidence blocks a recommendation. Human decisions are outside this tool's scope."""
    return await invoke(ctx, "check_creative_compliance", CHECK_ROLES, tool.compliance_check, request)


@mcp.tool()
async def submit_workflow(request: tool.WorkflowInput, ctx: Context) -> tool.WorkflowOutput:
    """Queue a scoped high-risk, low-confidence, appeal or warning case. Reuse the idempotency key on retry. Advertising delivery controls are outside the tool's scope."""
    return await invoke(ctx, "submit_workflow", WORKFLOW_ROLES, tool.workflow_submit, request)


@mcp.tool()
async def build_appeal_pack(request: tool.AppealInput, ctx: Context) -> tool.AppealOutput:
    """Read the historical snapshot, pinned policy and audit summary for an appeal ticket. Use it only for appeals. Missing materials are listed explicitly."""
    return await invoke(ctx, "build_appeal_pack", WORKFLOW_ROLES, tool.appeal_pack, request)


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


app = mcp.streamable_http_app()
transport_lifespan = app.router.lifespan_context


@asynccontextmanager
async def lifespan(application):
    async with transport_lifespan(application):
        queue_task = asyncio.create_task(replay(REDIS))
        try:
            yield
        finally:
            queue_task.cancel()
            with suppress(asyncio.CancelledError):
                await queue_task
            await REDIS.aclose()


app.router.lifespan_context = lifespan


class Authentication:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "http" and scope["path"] != "/health":
            request = Request(scope)
            try:
                request.state.principal = authenticate(request.headers.get("authorization", ""))
            except jwt.InvalidTokenError:
                LOGGER.warning("MCP request denied: invalid Bearer authentication")
                response = JSONResponse(
                    {"error": {"code": "FORBIDDEN", "message": "Valid Bearer token required"}}, status_code=401,
                )
                return await response(scope, receive, send)
        return await self.app(scope, receive, send)


app.add_middleware(Authentication)


if __name__ == "__main__":
    signing_key()
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(app, host="0.0.0.0", port=8001)
