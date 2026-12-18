import os
import re
from hashlib import sha256
from time import time
from uuid import uuid4

import jwt
from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.auth import Role, authenticate

PRECHECK = {Role.OPERATOR, Role.OPTIMIZER, Role.REVIEWER, Role.ADVERTISER}
TICKET_READ = {Role.OPTIMIZER, Role.REVIEWER, Role.ADVERTISER}
RULES = [
    ("POST", r"policy/ask", set(Role)),
    ("POST", r"creative/precheck(?:/batch)?", PRECHECK),
    ("GET", r"tasks/[0-9a-f]{32}", PRECHECK),
    ("POST", r"tasks/[0-9a-f]{32}/items/[0-9a-f]{32}/retry", PRECHECK),
    ("POST", r"tickets/appeals", {Role.OPERATOR, Role.OPTIMIZER, Role.ADVERTISER}),
    ("GET", r"notifications", set(Role)),
    ("GET", r"tickets", TICKET_READ),
    ("POST", r"tickets/[0-9a-f]{32}/decide", {Role.REVIEWER}),
    ("POST", r"policy/versions", {Role.LEGAL}),
    ("GET", r"policy/versions", {Role.LEGAL, Role.REVIEWER}),
    ("GET", r"sessions/[0-9a-f]{32}", set(Role)),
]
REQUEST_ID = re.compile(r"[a-zA-Z0-9._:-]{8,128}")


class ApiAccess:
    def __init__(self, app: ASGIApp):
        self.app = app
        self.redis = Redis.from_url(os.environ["API_REDIS_URL"], socket_timeout=1, socket_connect_timeout=1)
        self.rate = int(os.environ["API_RATE_PER_MINUTE"])

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope)
        request.state.trace_id = uuid4().hex
        if request.url.path == "/health":
            return await self.app(scope, receive, send)

        async def deny(status: int, code: str, message: str):
            response = JSONResponse({"trace_id": request.state.trace_id, "policy_version": None,
                                     "error": {"code": code, "message": message}}, status_code=status)
            await response(scope, receive, send)

        try:
            principal = authenticate(request.headers.get("authorization", ""))
        except jwt.InvalidTokenError:
            return await deny(401, "FORBIDDEN", "需要有效的 Bearer 凭据")
        if not request.url.path.startswith("/api/v1/"):
            return await deny(404, "INVALID_ARGUMENT", "接口不存在")
        path = request.url.path.removeprefix("/api/v1/")
        allowed = next((roles for method, route, roles in RULES if method == request.method and re.fullmatch(route, path)), set())
        if principal.role not in allowed:
            return await deny(403, "FORBIDDEN", "当前角色无权执行此操作")
        if request.method == "POST":
            request_id = request.headers.get("x-request-id", "")
            if not REQUEST_ID.fullmatch(request_id):
                return await deny(422, "INVALID_ARGUMENT", "写操作需要有效的 X-Request-ID")
            request.state.request_id = request_id
        owner = sha256(f"{principal.advertiser_id}:{principal.subject}".encode()).hexdigest()
        key = f"adops:api:rate:{owner}:{int(time()) // 60}"
        try:
            async with self.redis.pipeline(transaction=True) as batch:
                count, _ = await batch.incr(key).expire(key, 120, nx=True).execute()
        except RedisError:
            return await deny(503, "SYSTEM_BUSY", "限流服务暂时不可用")
        if count > self.rate:
            return await deny(429, "SYSTEM_BUSY", "请求过多，请稍后再试")
        request.state.principal = principal
        return await self.app(scope, receive, send)
