import asyncio
import json
import logging
from dataclasses import asdict
from time import time
from uuid import uuid4

from mcp.server.fastmcp.exceptions import ToolError
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import OperationalError

from app.core.auth import Principal, Role
from tools.operations import WorkflowInput, workflow_submit

QUEUE = "adops:mcp:workflow-retries"
LOGGER = logging.getLogger("adops.mcp")


async def enqueue(redis: Redis, request: WorkflowInput, principal: Principal) -> None:
    payload = json.dumps({"request": request.model_dump(mode="json"), "principal": asdict(principal)}, sort_keys=True)
    await redis.zadd(QUEUE, {payload: time() + 5}, nx=True)


async def replay(redis: Redis) -> None:
    while True:
        try:
            entries = await redis.zrangebyscore(QUEUE, "-inf", time(), start=0, num=10)
            for entry in entries:
                data = json.loads(entry)
                owner = data["principal"]
                principal = Principal(owner["subject"], Role(owner["role"]), owner["advertiser_id"])
                request = WorkflowInput.model_validate(data["request"])
                try:
                    result = await asyncio.to_thread(workflow_submit, request, principal, uuid4().hex)
                except (TimeoutError, OperationalError):
                    await redis.zadd(QUEUE, {entry: time() + 30}, xx=True)
                    continue
                except ToolError:
                    LOGGER.warning("Deferred workflow is no longer authorized or valid")
                else:
                    LOGGER.info("Deferred workflow completed trace_id=%s", result.trace_id)
                await redis.zrem(QUEUE, entry)
        except RedisError:
            LOGGER.warning("Workflow retry queue temporarily unavailable")
        await asyncio.sleep(5)
