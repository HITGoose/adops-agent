"""Step 4 local 10-20 concurrency verification suite (no mocks, real services).

Runs against the live isolated adops-stage-b stack (870 real PRC law chunks):
  1. Write-endpoint concurrent idempotency & dedup (16-conc in-flight race, 16-conc replay,
     10-conc payload-tamper HTTP 422, MySQL row-count assertion).
  2. Redis sliding-minute rate-limiter burst (20-conc burst > API_RATE_PER_MINUTE -> HTTP 429
     + live Redis counter/TTL inspection).
  3. Real fault-injected pgvector pause -> RAG_TIMEOUT_MS auto-degradation to BM25 under
     10-concurrency HTTP load + recovery probe after unpause.
  4. Real single-call MCP handshake overhead measurement (direct search vs reused MCP session
     vs fresh per-call MCP session, sequential n=30 + 16-concurrency wave).

NOTE: All measurements are strictly local single-machine verification results and must NOT
be extrapolated to production QPS.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections import Counter
from hashlib import sha256
from math import ceil
from statistics import mean, median
from time import perf_counter, time
from uuid import uuid4

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.storage import digest
from app.core.auth import Principal, Role
from app.models.database import mysql_engine
from app.models.schema import ApiRequest, SessionRecord
from app.services.mcp_client import call_tool, internal_token
from app.services.rag.search import search

API_BASE = os.getenv("VERIFY_API_BASE", "http://127.0.0.1:8000/api/v1/")
MCP_URL = os.getenv("MCP_SERVER_URL", "http://mcp_server:8001/mcp")


def pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, ceil(q * len(ordered)) - 1))
    return round(ordered[idx], 2)


def stats(values: list[float]) -> dict:
    return {
        "n": len(values),
        "min_ms": round(min(values), 2),
        "p50_ms": round(median(values), 2),
        "mean_ms": round(mean(values), 2),
        "p95_ms": pct(values, 0.95),
        "max_ms": round(max(values), 2),
    }


def parse_sse_final(text: str) -> dict:
    frames = []
    for block in text.strip().split("\n\n"):
        if block.startswith("event: "):
            head, body = block.split("\n", 1)
            frames.append((head[7:].strip(), json.loads(body.removeprefix("data: "))))
    if not frames:
        raise ValueError(f"Empty SSE response: {text[:120]}")
    return frames[-1][1]


async def test_idempotency(concurrency: int = 16, tamper_conc: int = 10) -> dict:
    tenant = f"step4-idem-{uuid4().hex[:10]}"
    principal = Principal("step4-idem-user", Role.OPERATOR, tenant)
    token = internal_token(principal)
    req_id = f"idem-{uuid4().hex[:16]}"
    payload = {"question": "医美广告制造容貌焦虑和面向未成年人推广有哪些处罚依据？", "category": "medical"}
    tampered = {"question": "篡改后的不同请求内容：房地产广告可以承诺升值吗？", "category": "realestate"}
    headers = {"Authorization": f"Bearer {token}", "X-Request-ID": req_id}

    async with httpx.AsyncClient(base_url=API_BASE, timeout=30, trust_env=False) as client:
        # Phase 1A: 16 concurrent simultaneous first-time writes with identical X-Request-ID
        async def fire(body: dict) -> tuple[int, dict | None, float]:
            t0 = perf_counter()
            resp = await client.post("policy/ask", headers=headers, json=body)
            dt = round((perf_counter() - t0) * 1000, 2)
            if resp.status_code == 200 and resp.headers.get("content-type", "").startswith("text/event-stream"):
                return resp.status_code, parse_sse_final(resp.text), dt
            return resp.status_code, resp.json(), dt

        race_res = await asyncio.gather(*(fire(payload) for _ in range(concurrency)))
        race_statuses = Counter(code for code, _, _ in race_res)
        race_ok = [body for code, body, _ in race_res if code == 200]
        race_503 = [body for code, body, _ in race_res if code == 503]
        assert len(race_ok) >= 1, f"Expected >=1 HTTP 200 in race, got {race_statuses}"
        assert set(race_statuses) <= {200, 503}, f"Unexpected statuses in race: {race_statuses}"
        primary_session = race_ok[0]["session_id"]
        primary_trace = race_ok[0]["trace_id"]
        assert all(b["session_id"] == primary_session and b["trace_id"] == primary_trace for b in race_ok)

        # Phase 1B: 16 concurrent replays after completion (same X-Request-ID, same payload)
        replay_res = await asyncio.gather(*(fire(payload) for _ in range(concurrency)))
        replay_statuses = Counter(code for code, _, _ in replay_res)
        assert replay_statuses == {200: concurrency}, f"Replay expected all 200, got {replay_statuses}"
        assert all(
            body["session_id"] == primary_session and body["trace_id"] == primary_trace
            for _, body, _ in replay_res
        ), "Replay returned inconsistent session_id or trace_id"

        # Phase 1C: 10 concurrent tampered-payload requests reusing the same X-Request-ID -> HTTP 422
        tamper_res = await asyncio.gather(*(fire(tampered) for _ in range(tamper_conc)))
        tamper_statuses = Counter(code for code, _, _ in tamper_res)
        assert tamper_statuses == {422: tamper_conc}, f"Tamper expected all 422, got {tamper_statuses}"
        sample_422 = tamper_res[0][1]
        assert sample_422["error"]["code"] == "INVALID_ARGUMENT", sample_422

    # Verify exact MySQL row counts (strictly 1 api_request, strictly 1 session_record)
    req_key = digest(json.dumps(("policy_ask", tenant, principal.subject, req_id)))
    with Session(mysql_engine()) as db:
        api_req_rows = db.scalar(select(func.count(ApiRequest.id)).where(ApiRequest.id == req_key))
        session_rows = db.scalar(select(func.count(SessionRecord.id)).where(SessionRecord.advertiser_id == tenant))
    assert api_req_rows == 1 and session_rows == 1, f"Duplicate rows detected: api_req={api_req_rows}, session={session_rows}"

    return {
        "endpoint": "POST /api/v1/policy/ask",
        "concurrency_race": concurrency,
        "concurrency_replay": concurrency,
        "concurrency_tamper": tamper_conc,
        "request_id": req_id,
        "phase_1a_inflight_race_statuses": dict(race_statuses),
        "phase_1a_sample_503": race_503[0] if race_503 else None,
        "phase_1b_replay_statuses": dict(replay_statuses),
        "phase_1b_consistent_session_id": primary_session,
        "phase_1b_consistent_trace_id": primary_trace,
        "phase_1c_tamper_statuses": dict(tamper_statuses),
        "phase_1c_sample_422": sample_422,
        "mysql_api_request_rows": int(api_req_rows),
        "mysql_session_record_rows": int(session_rows),
        "passed": True,
    }


async def test_rate_limit(concurrency: int = 20, extra_over_limit: int = 30) -> dict:
    limit = int(os.environ["API_RATE_PER_MINUTE"])
    total = limit + extra_over_limit
    # Align away from a minute boundary if <5s left so all requests land in one Redis minute bucket
    sec_in_min = int(time()) % 60
    if sec_in_min >= 54:
        await asyncio.sleep(61 - sec_in_min)

    tenant = f"step4-rl-{uuid4().hex[:10]}"
    principal = Principal("step4-rl-user", Role.LEGAL, tenant)
    token = internal_token(principal)
    headers = {"Authorization": f"Bearer {token}"}
    sem = asyncio.Semaphore(concurrency)
    bucket_start = int(time()) // 60

    async with httpx.AsyncClient(base_url=API_BASE, timeout=15, trust_env=False) as client:
        async def one() -> tuple[int, dict, float]:
            async with sem:
                t0 = perf_counter()
                resp = await client.get("policy/versions", headers=headers)
                dt = round((perf_counter() - t0) * 1000, 2)
                return resp.status_code, resp.json(), dt

        t_all = perf_counter()
        results = await asyncio.gather(*(one() for _ in range(total)))
        wall_ms = round((perf_counter() - t_all) * 1000, 2)

    statuses = Counter(code for code, _, _ in results)
    lats = [dt for _, _, dt in results]
    sample_429 = next((body for code, body, _ in results if code == 429), None)
    assert statuses[200] == limit and statuses[429] == extra_over_limit, f"Unexpected 429 split: {statuses} (limit={limit})"
    assert sample_429 is not None and sample_429["error"]["code"] == "SYSTEM_BUSY"

    owner = sha256(f"{tenant}:{principal.subject}".encode()).hexdigest()
    redis_key = f"adops:api:rate:{owner}:{bucket_start}"
    redis_client = Redis.from_url(os.environ["API_REDIS_URL"], decode_responses=True)
    try:
        counter_val = await redis_client.get(redis_key)
        ttl_val = await redis_client.ttl(redis_key)
    finally:
        await redis_client.aclose()

    return {
        "endpoint": "GET /api/v1/policy/versions",
        "concurrency": concurrency,
        "configured_api_rate_per_minute": limit,
        "total_requests_sent": total,
        "status_counts": dict(statuses),
        "wall_time_ms": wall_ms,
        "latency_stats": stats(lats),
        "sample_429_body": sample_429,
        "redis_key": redis_key,
        "redis_counter_value": int(counter_val) if counter_val is not None else None,
        "redis_key_ttl_seconds": int(ttl_val),
        "passed": True,
    }


async def test_vector_fallback_wave(phase: str, concurrency: int = 10) -> dict:
    """Run a real 10-concurrency wave against POST /api/v1/policy/ask.

    Used before, during (with pgvector container paused externally), and after recovery.
    """
    tenant = f"step4-deg-{phase}-{uuid4().hex[:8]}"
    principal = Principal(f"step4-deg-{phase}", Role.OPERATOR, tenant)
    token = internal_token(principal)
    queries = [
        ("medical", "医美广告制造容貌焦虑和面向未成年人推广有哪些处罚依据？"),
        ("retail", "经营者折价减价前临时提高标示价格属于什么违法行为？"),
        ("beauty", "儿童化妆品包装标签不得标注食品级可食用以及需要什么标志？"),
        ("realestate", "房地产预售广告必须载明开发企业名称和预售许可证书号吗？"),
        ("general", "开屏弹窗广告没有关闭标志或需要两次点击才能关闭违法吗？"),
        ("food", "预包装食品的生产日期和保质期到期日应当如何设置独立区域标注？"),
        ("education", "非学科类校外培训机构超出办学许可范围开展学科类培训如何处罚？"),
        ("finance", "银行保险机构贷款类产品应当显著披露年化利率和哪些关键信息？"),
        ("retail", "抽奖式有奖销售最高奖金额上限是多少以及需要提前公布哪些信息？"),
        ("general", "保健食品广告不得涉及疾病治疗功能且应当显著标明什么警示语？"),
    ][:concurrency]

    async with httpx.AsyncClient(base_url=API_BASE, timeout=30, trust_env=False) as client:
        async def one(idx: int, cat: str, q: str) -> dict:
            headers = {"Authorization": f"Bearer {token}", "X-Request-ID": f"deg-{phase}-{idx}-{uuid4().hex[:10]}"}
            t0 = perf_counter()
            resp = await client.post("policy/ask", headers=headers, json={"question": q, "category": cat})
            dt = round((perf_counter() - t0) * 1000, 2)
            assert resp.status_code == 200, (phase, idx, resp.status_code, resp.text)
            final = parse_sse_final(resp.text)
            ev = final.get("evidence") or []
            return {
                "idx": idx,
                "category": cat,
                "trace_id": final["trace_id"],
                "latency_ms": dt,
                "evidence_count": len(ev),
                "top1_clause": f"{ev[0]['policy_code']}/{ev[0]['clause_no']}" if ev else None,
                "all_bm25_only": bool(ev) and all(e["vector_score"] is None and e["routes"] == ["bm25"] for e in ev),
                "any_vector_route": any(e["vector_score"] is not None and "vector" in e["routes"] for e in ev),
            }

        rows = await asyncio.gather(*(one(i, c, q) for i, (c, q) in enumerate(queries)))

    lats = [r["latency_ms"] for r in rows]
    return {
        "phase": phase,
        "concurrency": concurrency,
        "rag_timeout_ms_configured": int(os.environ["RAG_TIMEOUT_MS"]),
        "http_200_count": len(rows),
        "non_empty_evidence_count": sum(r["evidence_count"] > 0 for r in rows),
        "bm25_only_degraded_count": sum(r["all_bm25_only"] for r in rows),
        "vector_active_count": sum(r["any_vector_route"] for r in rows),
        "latency_stats": stats(lats),
        "trace_ids": [r["trace_id"] for r in rows],
        "rows": rows,
    }


async def test_mcp_handshake(seq_n: int = 30, conc_n: int = 16) -> dict:
    query = "医美广告制造容貌焦虑和面向未成年人推广有哪些处罚依据？"
    category = "medical"
    payload = {"keyword": query, "category": category}

    # Warm up both in-process embedding model and mcp_server embedding model
    search(query, category)
    warm_p = Principal("step4-mcp-warm", Role.OPERATOR, f"step4-mcp-{uuid4().hex[:8]}")
    await call_tool("search_ad_policy", payload, warm_p, trace_id=uuid4().hex)

    # (A) Direct in-process search (sequential n=seq_n)
    direct_lats: list[float] = []
    for _ in range(seq_n):
        t0 = perf_counter()
        res = search(query, category)
        direct_lats.append((perf_counter() - t0) * 1000)
        assert res.evidence

    # (B) Reused MCP ClientSession (sequential n=seq_n, 1 handshake amortized)
    reused_p = Principal("step4-mcp-reused", Role.OPERATOR, f"step4-mcp-{uuid4().hex[:8]}")
    reused_headers = {"Authorization": f"Bearer {internal_token(reused_p, uuid4().hex)}"}
    reused_lats: list[float] = []
    t_open = perf_counter()
    async with httpx.AsyncClient(headers=reused_headers, timeout=12, trust_env=False) as client:
        async with streamable_http_client(MCP_URL, http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                single_init_ms = round((perf_counter() - t_open) * 1000, 2)
                for _ in range(seq_n):
                    t0 = perf_counter()
                    resp = await session.call_tool("search_ad_policy", {"request": payload})
                    reused_lats.append((perf_counter() - t0) * 1000)
                    assert not resp.isError and resp.structuredContent["evidence"]

    # (C) Fresh MCP ClientSession per call (exact current mcp_client.py behavior, sequential n=seq_n)
    fresh_p = Principal("step4-mcp-fresh", Role.OPERATOR, f"step4-mcp-{uuid4().hex[:8]}")
    fresh_total_lats: list[float] = []
    fresh_init_lats: list[float] = []
    fresh_call_lats: list[float] = []
    fresh_close_lats: list[float] = []
    for _ in range(seq_n):
        tid = uuid4().hex
        headers = {"Authorization": f"Bearer {internal_token(fresh_p, tid)}"}
        t0 = perf_counter()
        async with httpx.AsyncClient(headers=headers, timeout=12, trust_env=False) as client:
            async with streamable_http_client(MCP_URL, http_client=client) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    t1 = perf_counter()
                    resp = await session.call_tool("search_ad_policy", {"request": payload})
                    t2 = perf_counter()
                    assert not resp.isError and resp.structuredContent["evidence"]
        t3 = perf_counter()
        fresh_init_lats.append((t1 - t0) * 1000)
        fresh_call_lats.append((t2 - t1) * 1000)
        fresh_close_lats.append((t3 - t2) * 1000)
        fresh_total_lats.append((t3 - t0) * 1000)

    # (D) Concurrent 16x fresh production call_tool()
    conc_p = Principal("step4-mcp-conc", Role.OPERATOR, f"step4-mcp-{uuid4().hex[:8]}")

    async def conc_one() -> float:
        t0 = perf_counter()
        res = await call_tool("search_ad_policy", payload, conc_p, trace_id=uuid4().hex)
        assert res["evidence"]
        return (perf_counter() - t0) * 1000

    conc_fresh_lats = list(await asyncio.gather(*(conc_one() for _ in range(conc_n))))

    handshake_extra_mean = round(mean(fresh_total_lats) - mean(reused_lats), 2)
    handshake_extra_p50 = round(median(fresh_total_lats) - median(reused_lats), 2)
    handshake_measured_mean = round(mean(fresh_init_lats) + mean(fresh_close_lats), 2)
    handshake_measured_p50 = round(median([i + c for i, c in zip(fresh_init_lats, fresh_close_lats)]), 2)
    handshake_measured_p95 = pct([i + c for i, c in zip(fresh_init_lats, fresh_close_lats)], 0.95)

    return {
        "tool": "search_ad_policy",
        "corpus_chunks": 870,
        "sequential_n": seq_n,
        "concurrent_n": conc_n,
        "direct_in_process_search": stats(direct_lats),
        "reused_mcp_session_call": stats(reused_lats),
        "reused_session_initial_handshake_ms": single_init_ms,
        "fresh_mcp_session_total": stats(fresh_total_lats),
        "fresh_mcp_init_only": stats(fresh_init_lats),
        "fresh_mcp_tool_call_only": stats(fresh_call_lats),
        "fresh_mcp_teardown_only": stats(fresh_close_lats),
        "handshake_overhead_fresh_minus_reused_ms": {
            "p50_ms": handshake_extra_p50,
            "mean_ms": handshake_extra_mean,
        },
        "handshake_overhead_init_plus_teardown_ms": {
            "p50_ms": handshake_measured_p50,
            "mean_ms": handshake_measured_mean,
            "p95_ms": handshake_measured_p95,
            "share_of_fresh_total_mean_pct": round(handshake_measured_mean / mean(fresh_total_lats) * 100, 1),
        },
        "concurrent_16_fresh_call_tool": stats(conc_fresh_lats),
        "passed": True,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="AdOps Step 4 本地 10-20 并发与 MCP 握手验证")
    parser.add_argument("suite", choices=["idempotency", "ratelimit", "fallback_wave", "mcp_handshake"])
    parser.add_argument("--phase", default="healthy", help="fallback_wave 阶段标记: baseline / paused / recovered")
    parser.add_argument("--concurrency", type=int, default=10)
    args = parser.parse_args()

    if args.suite == "idempotency":
        out = asyncio.run(test_idempotency(concurrency=16, tamper_conc=10))
    elif args.suite == "ratelimit":
        out = asyncio.run(test_rate_limit(concurrency=20, extra_over_limit=30))
    elif args.suite == "fallback_wave":
        out = asyncio.run(test_vector_fallback_wave(phase=args.phase, concurrency=args.concurrency))
    else:
        out = asyncio.run(test_mcp_handshake(seq_n=30, conc_n=16))
    print(json.dumps(out, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
