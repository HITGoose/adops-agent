import os
import asyncio
from time import perf_counter
from datetime import datetime, timedelta, timezone

import httpx
import jwt
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from app.core.auth import AUDIENCE, ISSUER, Principal, signing_key


class ToolFailure(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def internal_token(principal: Principal, trace_id: str | None = None) -> str:
    now = datetime.now(timezone.utc)
    return jwt.encode({
        "sub": principal.subject, "role": principal.role.value, "advertiser_id": principal.advertiser_id,
        "iss": ISSUER, "aud": AUDIENCE, "iat": now, "exp": now + timedelta(minutes=5), "trace_id": trace_id,
    }, signing_key(), algorithm="HS256")


async def _call(name: str, payload: dict, principal: Principal, trace_id: str | None) -> dict:
    url = os.getenv("MCP_SERVER_URL", "http://mcp_server:8001/mcp")
    headers = {"Authorization": f"Bearer {internal_token(principal, trace_id)}"}
    async with httpx.AsyncClient(headers=headers, timeout=12, trust_env=False) as client:
        async with streamable_http_client(url, http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                response = await session.call_tool(name, {"request": payload})
    if response.isError:
        message = " ".join(block.text for block in response.content if block.type == "text")
        for code in ("FORBIDDEN", "INVALID_ARGUMENT", "NO_EVIDENCE", "SYSTEM_BUSY"):
            if code in message:
                raise ToolFailure(code)
        raise ToolFailure("INVALID_ARGUMENT" if "validation error" in message.lower() else "PROTOCOL_ERROR")
    if response.structuredContent is None:
        raise ToolFailure("PROTOCOL_ERROR")
    return response.structuredContent


def _failure_code(exc: Exception) -> str:
    # MCP's async task group may wrap a transport/authentication error.
    if isinstance(exc, ExceptionGroup):
        codes = {_failure_code(error) for error in exc.exceptions}
        return next(code for code in ("FORBIDDEN", "INVALID_ARGUMENT", "PROTOCOL_ERROR", "SYSTEM_BUSY")
                    if code in codes)
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status in {401, 403}:
            return "FORBIDDEN"
        if status in {400, 422}:
            return "INVALID_ARGUMENT"
    if isinstance(exc, (httpx.NetworkError, httpx.TimeoutException, ConnectionError, TimeoutError)):
        return "SYSTEM_BUSY"
    return "PROTOCOL_ERROR"


async def call_tool(name: str, payload: dict, principal: Principal, *, trace_id: str | None = None,
                    timeout_seconds: float = 12) -> dict:
    deadline = perf_counter() + timeout_seconds
    for attempt in range(2):
        try:
            remaining = deadline - perf_counter()
            if remaining <= 0:
                raise ToolFailure("SYSTEM_BUSY")
            params = dict(payload)
            if name == "search_ad_policy":
                params["timeout_ms"] = max(1, int(remaining * 1000))
            return await asyncio.wait_for(_call(name, params, principal, trace_id), remaining)
        except ToolFailure:
            raise
        except Exception as exc:
            code = _failure_code(exc)
            if code != "SYSTEM_BUSY" or attempt == 1:
                raise ToolFailure(code) from None
    raise AssertionError("MCP retry limit exceeded")
