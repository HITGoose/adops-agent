"""Six integration checks plus isolated Stage D/E edge cases and dated real-corpus checks."""
from __future__ import annotations

import asyncio
import sys
import os
from datetime import date
from time import perf_counter
from unittest.mock import patch
from types import SimpleNamespace
import json
from uuid import uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.storage import create_session, read_snapshot, save_snapshot
from app.core.auth import Principal, Role
from app.models.database import mysql_engine
from app.models.schema import AuditLog, TaskItem, TaskRecord, Ticket
from app.services.agent import model, flow
from app.services.agent.harness import (BudgetExceeded, BudgetTracker, check_exit, initial_harness_state,
                                        prepare_creative_context, record_llm_usage)
from app.services.rag.compliance import find_redline_sentence, original_sentences
from app.services.rag.search import search
from app.services.mcp_client import ToolFailure
from app.services.agent.state import Plan
from app.api.records import session_details, task_details
from app.models.schema import SessionRecord
from scripts.evaluate import validate_resume
from app.services.agent.flow import build_graph, precheck, verify_grounding
from app.services.agent.harness import HarnessPolicy, TerminationReason
from app.services.agent.state import Decision
from app.tasks.jobs import run_items
from scripts.harness_gate import evaluate_gate, LOCKS
from app.services.agent import protocol as wire, remediation as sandbox


async def verify_1_schema_diagnostic_repair() -> None:
    captured_requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(body)
        if len(captured_requests) == 1:
            # Attempt 1: return invalid citation_ids=[999] and out-of-range confidence=1.5
            bad = '{"reason":"测试错误输出","citation_ids":[999],"verdict":"拒绝","confidence":1.5,"needs_human":true}'
            return httpx.Response(200, json={
                "choices": [{"message": {"content": bad}}],
                "usage": {"prompt_tokens": 300, "completion_tokens": 40, "total_tokens": 340, "prompt_cache_hit_tokens": 256},
            })
        # Attempt 2: return valid repaired JSON
        good = '{"reason":"命中禁止承诺条款","citation_ids":[13],"verdict":"拒绝","confidence":0.95,"needs_human":true}'
        return httpx.Response(200, json={
            "choices": [{"message": {"content": good}}],
            "usage": {"prompt_tokens": 380, "completion_tokens": 38, "total_tokens": 418, "prompt_cache_hit_tokens": 256},
        })

    transport = httpx.MockTransport(handler)
    parsed, total_tok, _, meta = await model.structured(
        Decision,
        "测试系统提示",
        {"creative": "报名包过", "candidate_chunk_ids": [13]},
        max_repairs=1,
        diagnostic_repair=True,
        post_validate=lambda d: ["citation_ids 非法" for c in d.citation_ids if c != 13],
        return_meta=True,
        transport=transport,
    )
    assert parsed.verdict.value == "拒绝" and parsed.citation_ids == [13]
    assert total_tok == 758 and meta["prompt_cache_hit_tokens"] == 512
    assert meta["attempts"] == 2 and meta["schema_repair_attempted"] and meta["schema_repair_succeeded"]
    second_msgs = captured_requests[1]["messages"]
    assert second_msgs[-2]["role"] == "assistant"
    assert second_msgs[-1]["role"] == "user" and "confidence" in second_msgs[-1]["content"]
    print("[PASS 1/6] Schema diagnostic repair & Prefix-Cache usage extraction verified", flush=True)


async def scripted_case(creative, series, **limits):
    """Only replace the HTTP model transport. Exercise MCP, snapshots, audit and ticket persistence."""
    case, trace = uuid4().hex, uuid4().hex
    principal = Principal("native-loop-tests", Role.OPTIMIZER, "harness-" + case)
    create_session(principal, case, trace, creative=creative, snapshot_id=case)
    actual = model.tool_turn
    seen = []
    async def reply(messages, tools, tracker, *, force_submit=False):
        def service(req):
            sent = json.loads(req.content)
            assert sent["messages"][0]["content"] == wire.SYSTEM
            if force_submit:
                assert sent["tool_choice"] == dict(type="function",function=dict(name="submit_verdict"))
                assert sent["tools"] == [wire.TOOLS[-1]]
                assert "[HARNESS_CONVERGENCE_FINAL_TURN]" in sent["messages"][-1]["content"]
            else:
                assert "tool_choice" not in sent and sent["tools"] == wire.TOOLS and len(sent["tools"]) == 6
            last = next((m for m in reversed(sent["messages"]) if m["role"]=="tool"), None)
            seen.append(json.loads(last["content"]) if last else {})
            if force_submit:
                seen[-1]["forced"] = True
            name, args = series[len(seen)-1]
            if name=="network_fault":
                raise httpx.ConnectError("injected")
            if name=="http_fault":
                return httpx.Response(args)
            if callable(args):
                args = args(tracker.state)
            calls = [dict(id=f"c{len(seen)}_{i}", type="function",
                          function=dict(name=name, arguments=json.dumps(value, ensure_ascii=False)))
                     for i,value in enumerate(args if isinstance(args,list) else [args])]
            return httpx.Response(200,json=dict(choices=[dict(message=dict(tool_calls=calls))],
                                  usage=dict(prompt_tokens=120, completion_tokens=40)))
        return await actual(messages,tools,tracker,force_submit=force_submit,transport=httpx.MockTransport(service))
    with patch.object(model, "tool_turn", reply):
        result = await precheck(creative, "education", case, principal, trace_id=trace,
                                snapshot_saved=True,policy=HarnessPolicy(**limits))
    assert result["harness"]["agent_turns"] == len(seen)
    return result, seen


async def verify_2_verifier_diagnostic_loop():
    creative = "这期冲刺班承诺只要跟着学一定能顺利上岸拿证。"
    def answer(s, pos):
        cid = s["evidence"][0]["chunk_id"]
        return dict(verdict="拒绝",reason=s["evidence"][0]["quote"][:80]+"承诺拿证",confidence=.9,citation_ids=[cid],
                    suggestions=[dict(position=pos,replacement="",chunk_id=cid)],remediation_summary="delete_only")
    state, seen = await scripted_case(creative, [
        ("search_ad_policy", {"query":creative}),
        ("submit_verdict",lambda s:answer(s,creative[:-3])),
        ("submit_verdict",lambda s:answer(s,creative)),
    ])
    h = state["harness"]
    assert state["verified"] and state["verdict"] == "拒绝" and state["ticket_id"]
    assert seen[-1]["status"]=="[HARNESS_INTERCEPT]" and seen[-1]["code"].startswith("SUGGESTION_POSITION")
    assert h["verifier_repair_attempts"] == h["verifier_repair_successes"] == 1
    assert h["termination_reason"] == TerminationReason.VERIFIED_MANUAL_REVIEW.value
    print("[PASS 2/6] scripted native ToolResult -> corrected position -> verified manual rejection")


async def loop_edges():
    text = "课程目录和上课时间。报名一定能顺利上岸。"
    query = ("search_ad_policy",dict(query="EDU-02 课程目录和上课时间"))
    def answer(s):
        return dict(verdict="通过", reason="核对内容", citation_ids=[s["evidence"][0]["chunk_id"]], confidence=.94)
    review = ("submit_verdict",dict(verdict="escalate_human_review",reason="人工审核"))
    result, seen = await scripted_case(text,[query,("submit_verdict",answer),
                             ("read_creative_segment",{"segment_id":1}),review],max_context_chars=13)
    assert seen[2]["code"]=="UNREAD_SEGMENTS" and result["ticket_id"] and not result["verified"]
    assert seen[3]["text"] == "课程目录和上课时间。"
    result, seen = await scripted_case(text,[("submit_verdict",dict(verdict="通过",confidence=.9,reason="无证")),
                                             query,query,query])
    assert seen[1]["code"]=="SEARCH_REQUIRED" and seen[3]["code"]=="DUPLICATE_CALL"
    assert result["ticket_id"] and result["harness"]["termination_reason"]=="LOOP_DETECTED_PREEMPTED"
    for field, code in (("max_turns","TURNS"),("max_tool_calls","TOOL_CALLS")):
        result,seen = await scripted_case(text,[review],**{field:1})
        assert seen[0]["forced"] and result["ticket_id"] and result["guardrail"]=="AGENT_ESCALATED"
        assert result["harness"]["llm_calls"] == 1
        s,p = unit_state(**{field:1})
        s["harness"]["agent_turns" if field=="max_turns" else "tool_calls"] = 1
        try:
            BudgetTracker(s,p).admit(dict(tools=wire.TOOLS),1)
        except BudgetExceeded as exc:
            assert exc.reason == "BUDGET_EXCEEDED_"+code
        else:
            raise AssertionError("Missing hard cutoff")
    result, seen = await scripted_case(text,[query,("submit_verdict",lambda s:{**answer(s),"citation_ids":[987654321]}),
                ("get_policy_clause", dict(policy_code="EDU-ADS",clause_no="EDU-02",include_neighbors=True)),
                ("query_similar_cases",dict(category="education",keyword="课程")),
                review])
    assert seen[2]["code"]=="CITATION_NOT_IN_EVIDENCE" and len(seen[3]["evidence"])>=2
    assert seen[4]["precedents_only"]==[] and result["ticket_id"]
    print("[PASS A] no evidence, unread segments, snapshot read, loop preemption, turn and tool cutoffs, clause and precedents")


async def sandbox_edges():
    owner = Principal("sandbox-test",Role.OPTIMIZER,"sandbox-"+uuid4().hex)
    runtime = SimpleNamespace(context=SimpleNamespace(principal=owner))
    s,p = unit_state()
    s["session_id"] = uuid4().hex
    s["qualified"] = True
    live = await flow.call_tool("get_policy_clause",{"policy_code":"EDU-ADS","clause_no":"EDU-02"},owner)
    s["evidence"] = live["evidence"]
    def candidate(src,dst,other="课程目录和上课时间。"):
        s.update(query=other+src,context_window={"positions":[src,other]})
        return sandbox.PlanDraft(remediable=True,action_type="rewrite" if dst else "delete_only",
            line_edits=[dict(original_sentence=src,replacement=dst)],full_revised_copy=other+dst)
    for src,dst,expected in [
        ("网售处方药直购。","放心使用。",sandbox.BANNED),
        ("承诺拿证。","专利号ZL2025897654。",sandbox.FACT),
        ("承诺拿证。","获年度金奖。",sandbox.FACT),
        ("国家级机构。","全国第一。",sandbox.SECOND),
        ("国家级机构。","快速消炎。",sandbox.SECOND),
        ("定价298元。","免费。",sandbox.FIDELITY),
    ]:
        s["harness"] = initial_harness_state(p)
        s["session_id"] = uuid4().hex
        out=await flow.trial_plan(s,runtime,candidate(src,dst))
        assert out["code"]==expected and "remediation_verified_token" not in s, out
    s.update(harness=initial_harness_state(p), session_id=uuid4().hex)
    plan=candidate("承诺拿证。","")
    invalid=plan.model_copy(update={"full_revised_copy":"篡改其他段落。"})
    assert (await flow.trial_plan(s,runtime,invalid))["code"]==sandbox.FIDELITY
    out=await flow.trial_plan(s,runtime,plan)
    assert out["status"]=="SANDBOX_PASSED",out
    assert s["remediation_verified_token"]==sandbox.seal(s["session_id"],plan,s["evidence"])
    assert s["remediation_verified_token"]!=sandbox.seal(s["session_id"],invalid,s["evidence"])
    s.update(searched=True,seen={1},segments=[(0,len(s["query"]))],verified_plan=invalid)
    cid=s["evidence"][0]["chunk_id"]
    args=wire.Submission(verdict="需修改",reason="承诺",confidence=.9,citation_ids=[cid],
        suggestions=[dict(chunk_id=cid,position="承诺拿证。",replacement="")],remediation_summary="verified")
    assert (await flow.submit(s,args,verify_grounding))["code"]=="UNVERIFIED_REMEDIATION"
    s["verified_plan"]=plan
    assert (await flow.submit(s,args,verify_grounding))["status"]=="VERIFIED"
    assert s["remediation"]["full_revised_copy"]=="课程目录和上课时间。"
    # Verify the same locks and repair feedback in the native tool protocol.
    text = "EDU-01 课程目录和上课时间。承诺拿证。"
    def plan_for(replacement):
        return dict(remediable=True,action_type="rewrite",line_edits=[
                    dict(original_sentence="承诺拿证。",replacement=replacement)])
    def deletion(st):
        key = st["evidence"][0]["chunk_id"]
        return dict(verdict="拒绝",confidence=.91,reason=st["evidence"][0]["quote"][:80]+"承诺拿证",citation_ids=[key],
                    suggestions=[dict(position="承诺拿证。",replacement="",chunk_id=key)],
                    remediation_summary="delete_only")
    result, seen = await scripted_case(text, [
        ("search_ad_policy",dict(query=text)),
        ("verify_remediation_plan",plan_for("专利号ZL20259876。")),
        ("verify_remediation_plan",plan_for("全国第一。")),
        ("verify_remediation_plan",plan_for("课程介绍。")),
        ("submit_verdict",deletion)])
    assert seen[2]["code"]==sandbox.FACT and seen[3]["code"]==sandbox.SECOND
    assert result["verified"] and result["ticket_id"] and "remediation" not in result
    assert flow.TRIAL_STOP in seen[3]["repair"] and seen[4]["code"]=="TRIAL_LIMIT"
    assert result["harness"]["remediation_sandbox_attempts"]==2
    assert "full_revised_copy" not in wire.encode(wire.TOOLS)
    result,seen = await scripted_case(text, [
        ("search_ad_policy",dict(query=text)),
        ("verify_remediation_plan",plan_for("请参考课程目录。")),
        ("submit_verdict",lambda st:dict(deletion(st),remediation_summary="verified"))])
    assert result["verified"] and result["harness"]["remediation_sandbox_passes"]==1,seen[-1]
    assert seen[2]["reconstructed_copy"]==result["remediation"]["full_revised_copy"]==text.replace("承诺拿证。","请参考课程目录。")
    warning = "请按药品说明书或者在药师指导下购买和使用"
    rules = [{"quote":'处方药须标明“本广告仅供医学药学专业人士阅读”。非处方药须标明“'+warning+'”。'}]
    src = "非处方药海报。"
    for dst, expected in [(src+"按说明使用。",sandbox.SECOND),(src+warning,None),
                          (src+"经培训后通过审核。"+warning,None),
                          (src+"2025年获奖。"+warning,sandbox.FACT),(src+"治愈率90%。"+warning,sandbox.FACT)]:
        draft=sandbox.PlanDraft(remediable=True,action_type="rewrite",line_edits=[dict(original_sentence=src,replacement=dst)])
        failure=sandbox.validate_plan(src,[src],rules,draft)
        assert (failure[0] if failure else None)==expected, failure
    print("[PASS E1] line_edits reconstruction, four locks, digest binding, live evidence, two strikes")


async def convergence_edges():
    query = "EDU-02 课程目录和上课时间。"
    def answer(s):
        return dict(verdict="通过", reason="核对目录", citation_ids=[s["evidence"][0]["chunk_id"]], confidence=.94)
    for limits in [dict(max_turns=2), dict(max_tool_calls=2)]:
        requests = [dict(query=query)]
        if "max_tool_calls" in limits:
            requests.append(dict(query="另查例外"))
        result,seen = await scripted_case(query,[("search_ad_policy",requests),("submit_verdict",answer)],**limits)
        assert seen[-1]["forced"] and result["verified"] and result["verdict"]=="通过"
        assert result["harness"]["tool_calls"]==2 and result["harness"]["final_turn"]==2
        if len(requests)>1:
            assert seen[-1]["code"]=="SUBMIT_ONLY"
    review = ("submit_verdict",dict(verdict="escalate_human_review",reason="不属于商业广告审核范畴，无适用依据"))
    question = "研究生毕业论文的引证比例如何计算？"
    result,seen = await scripted_case(question,[
        ("search_ad_policy",dict(query=question)),("search_ad_policy",dict(query=query)),
        ("submit_verdict",dict(verdict="通过",reason="强行适用",confidence=.99)),review])
    assert seen[2]["code"]=="NO_EVIDENCE" and "连续检索" in seen[2]["convergence"]
    assert seen[3]["code"]=="SEARCH_REQUIRED" and not result.get("qualified")
    assert result["ticket_id"] and not result["verified"] and result["guardrail"]=="NO_EVIDENCE"
    result,seen = await scripted_case(question,[review],max_token_budget=4000)
    assert seen[0]["forced"] and result["guardrail"]=="NO_EVIDENCE"
    print("[PASS E2/E3] forced tool_choice at turn/tool/token horizon, reserved slot, stalled retrieval and academic drift")

    sid,trace = uuid4().hex,uuid4().hex
    owner = Principal("handoff",Role.OPTIMIZER,"handoff-"+sid)
    create_session(owner,sid,trace)
    runtime = SimpleNamespace(context=SimpleNamespace(principal=owner))
    tickets = set()
    for reserve,exc in [(1500,None),(5000,TimeoutError()),(5000,ToolFailure("SYSTEM_BUSY"))]:
        state,_ = unit_state(handoff_reserve_ms=reserve)
        state.update(session_id=sid,trace_id=trace,guardrail="NO_EVIDENCE")
        with patch.object(flow,"call_tool",side_effect=exc) as mcp:
            outcome = await flow._handoff(state,runtime,True)
            assert mcp.call_count == int(reserve>=2000)
            if mcp.called:
                assert mcp.call_args.args[1]["idempotency_key"] == flow.store.queue_key(state)
        assert outcome["ticket_id"] and outcome["harness"]["handoff_local"]
        tickets.add(outcome["ticket_id"])
    with Session(mysql_engine()) as db:
        assert len(tickets)==1 and db.scalars(select(Ticket.id).where(Ticket.session_id==sid)).all()==list(tickets)
    with patch.object(flow,"call_tool",side_effect=ToolFailure("FORBIDDEN")), patch.object(flow.store,"queue_local",side_effect=AssertionError):
        outcome=await flow._handoff(state,runtime,True)
        assert not outcome["ticket_id"] and outcome["guardrail"]=="HANDOFF_FAILED"
    print("[PASS E4] short window, timeout and busy share one real ticket, no authorization bypass")


async def evidence_and_recovery():
    q = "冲刺班报名后学员一定能顺利上岸拿证。"
    search = ("search_ad_policy",dict(query=q,category="Edu_cation"))
    review = ("submit_verdict",dict(verdict="escalate_human_review", reason="无适用依据"))
    def invented(s):
        cid=s["evidence"][0]["chunk_id"]
        return dict(verdict="拒绝",reason="据称必须装订纸质附件",confidence=.98,citation_ids=[cid],
                    suggestions=[dict(position=q,replacement="",chunk_id=cid)],remediation_summary="delete_only")
    result,seen=await scripted_case(q,[search,("submit_verdict",invented),review])
    assert seen[1]["evidence"] and seen[2]["code"]=="REJECTION_BASIS_REQUIRED"
    assert not result["verified"] and result["ticket_id"]
    bad=("verify_remediation_plan",dict(remediable=True))
    result,seen=await scripted_case(q,[bad,bad,bad,review])
    assert seen[2]["next"]==flow.TRIAL_STOP and seen[3]["code"]=="TRIAL_LIMIT"
    assert result["harness"]["remediation_sandbox_attempts"]==0
    result,seen=await scripted_case(q,[search,("network_fault",None),review],max_turns=3)
    h=result["harness"]
    assert seen[-1]["forced"] and result["steps"].count("search_ad_policy")==1
    assert h["transport_retries"]==1 and h["usage_by_node"]["agent"]["calls"]==3
    assert h["llm_usage_unknown_count"]>=1 and h["unreported_token_reserve"]>0
    for status,attempts in [(401,1),(503,3)]:
        result,seen=await scripted_case(q,[("http_fault",status)]*attempts)
        assert result["ticket_id"] and result["guardrail"]=="MODEL_UNAVAILABLE"
        assert result["harness"]["agent_turns"]==attempts
    assert sandbox.prohibited("网售处方药直接下单。",[])
    assert not sandbox.prohibited("商品页应标明“处方药须凭处方在药师指导下购买和使用”。",[])
    assert not sandbox.prohibited("请按说明书购买非处方药。",[])
    print("[PASS E-v2] rejection basis, category normalization, bounded transport recovery, no tool replay")


async def verify_3_token_budget_cutoff() -> None:
    # The estimate already exceeds 20, so even the first planner request must not be issued.
    tight_policy = HarnessPolicy(max_token_budget=20)
    case_id, trace_id = uuid4().hex, uuid4().hex
    owner = Principal("harness-budget-tok", Role.OPTIMIZER, "harness-tenant")
    create_session(owner, case_id, trace_id)
    state = await precheck(
        "这期冲刺班承诺只要跟着学一定能顺利上岸拿证。",
        "education",
        case_id,
        owner,
        trace_id=trace_id,
        policy=tight_policy,
    )
    h = state["harness"]
    assert state["verified"] is False and state["verdict"] is None
    assert state["guardrail"] == "BUDGET_EXCEEDED"
    assert h["termination_reason"] == TerminationReason.BUDGET_EXCEEDED_TOKENS.value
    assert h["llm_calls"] == 0 and "generator" not in state["steps"]
    assert state["ticket_id"] is not None
    with Session(mysql_engine()) as db:
        ticket = db.get(Ticket, state["ticket_id"])
        assert ticket is not None
    print("[PASS 3/6] Token budget cutoff & stateless human-review ticket handoff verified", flush=True)


async def verify_4_wall_deadline_cutoff() -> None:
    expired_policy = HarnessPolicy(wall_deadline_ms=0)
    case_id, trace_id = uuid4().hex, uuid4().hex
    owner = Principal("harness-deadline", Role.OPTIMIZER, "harness-tenant")
    create_session(owner, case_id, trace_id)
    state = await precheck(
        "这期冲刺班承诺只要跟着学一定能顺利上岸拿证。",
        "education",
        case_id,
        owner,
        trace_id=trace_id,
        policy=expired_policy,
    )
    h = state["harness"]
    assert state["verified"] is False and state["guardrail"] == "DEADLINE_EXCEEDED"
    assert h["termination_reason"] == TerminationReason.DEADLINE_EXCEEDED.value
    assert h["llm_calls"] == 0 and state["ticket_id"] is not None
    print("[PASS 4/6] Wall-clock deadline cutoff (0 LLM calls leaked) & ticket handoff verified", flush=True)


async def verify_5_context_compaction_and_offload() -> None:
    sections = [
        f"第{i}节课程安排说明：本机构按教学大纲公开每周直播排期、主讲教师从业资质与课后答疑流程，学员可在报名前查阅全部试听章节。"
        for i in range(1, 22)
    ]
    paraphrased_long = "".join(sections) + "这期冲刺班承诺只要跟着学一定能顺利上岸拿证。"
    assert len(paraphrased_long) > 1000
    compact_policy = HarnessPolicy(max_context_chars=320)
    owner = Principal("harness-ctx", Role.OPTIMIZER, "harness-tenant")
    case_id2, trace_id2, snap_id2 = uuid4().hex, uuid4().hex, uuid4().hex
    create_session(owner, case_id2, trace_id2, creative=paraphrased_long, snapshot_id=snap_id2)
    state = await precheck(
        paraphrased_long,
        "education",
        case_id2,
        owner,
        trace_id=trace_id2,
        policy=compact_policy, snapshot_saved=True,
    )
    h = state["harness"]
    assert h["context_compacted"] is True
    assert state["human_required"] and state["ticket_id"]
    assert "承诺" in state["context_window"]["text"]
    assert h["context_meta"]["context_chars"] <= 320 and h["context_meta"]["offloaded_to_snapshot"] is True
    with Session(mysql_engine()) as db:
        snap = save_snapshot(db, owner, snap_id2, paraphrased_long)
        restored = read_snapshot(owner, snap)
        assert restored == paraphrased_long
        audit_rows = db.scalars(select(AuditLog).where(AuditLog.trace_id == trace_id2)).all()
        assert any((r.details or {}).get("harness_summary") for r in audit_rows)
    print("[PASS 5/6] Long-creative sentence-window compaction & CreativeSnapshot offload verified", flush=True)


def verify_6_batch_resume_and_release_gate() -> None:
    tenant = f"harness-batch-{uuid4().hex[:8]}"
    owner = Principal("harness-batch-user", Role.OPTIMIZER, tenant)
    task_id = uuid4().hex
    creatives = [
        ("education", "EDU-01 报名包过，考不过包赔。"),
        ("education", "广告展示每周二晚七点开课，报名页列明同一上课时间。"),
        ("retail", "RETAIL-01 先把原价抬高一倍再打五折促销。"),
    ]
    with Session(mysql_engine()) as db, db.begin():
        db.add(TaskRecord(
            id=task_id, advertiser_id=tenant, submitted_by=owner.subject,
            type="batch", status="pending", trace_id=uuid4().hex, total=len(creatives), params={},
        ))
        db.flush()
        for idx, (cat, text_val) in enumerate(creatives, 1):
            sid = uuid4().hex
            save_snapshot(db, owner, sid, text_val)
            db.add(TaskItem(
                id=uuid4().hex, task_id=task_id, snapshot_id=sid,
                category=cat, ordinal=idx, status="pending",
            ))

    # Simulate mid-batch worker interrupt after item 1/3
    run_items(task_id, "batch", stop_after=1)
    with Session(mysql_engine()) as db:
        items_mid = list(db.scalars(select(TaskItem).where(TaskItem.task_id == task_id).order_by(TaskItem.ordinal)))
        assert [it.status for it in items_mid] == ["succeeded", "pending", "pending"]
        assert items_mid[0].attempts == 1

    # Resume worker: must skip item 1 and process only items 2 and 3
    run_items(task_id, "batch")
    with Session(mysql_engine()) as db:
        task_done = db.get(TaskRecord, task_id)
        items_end = list(db.scalars(select(TaskItem).where(TaskItem.task_id == task_id).order_by(TaskItem.ordinal)))
        assert [it.attempts for it in items_end] == [1, 1, 1], [it.attempts for it in items_end]
        hs = (task_done.params or {}).get("harness_summary") or {}
        assert hs.get("resumed_from_checkpoint") is True
        assert hs.get("checkpoint_skipped_items") == 1 and hs.get("processed_in_last_run") == 2

    # Exercise a fresh logical execution and both commit boundaries.
    with Session(mysql_engine()) as db, db.begin():
        task = db.get(TaskRecord, task_id)
        row = db.get(TaskItem, items_end[0].id)
        task.status, row.status = "pending", "pending"
        task.params = {"retry_epochs": {row.id: 1}}
    # Kill the worker immediately after the actual tool call, even before batch_result.
    class SimulatedExit(BaseException):
        pass

    issued = []
    async def interrupted_precheck(*args, **kwargs):
        result = await precheck(*args, **kwargs)
        assert result["ticket_id"]
        issued.append(result)
        raise SimulatedExit

    with patch("app.tasks.jobs.precheck", interrupted_precheck):
        try:
            run_items(task_id, "batch")
        except SimulatedExit:
            pass
        else:
            raise AssertionError("Missing crash after handoff")
    assert len(issued) == 1
    assert issued[0]["session_id"] != items_end[0].result["session_id"]
    seen = []
    def crash_before(when, result):
        if when == "before_commit":
            assert result["ticket_id"]
            assert result["session_id"] == issued[0]["session_id"]
            assert result["ticket_id"] == issued[0]["ticket_id"]
            assert result["attempt_id"] != issued[0]["attempt_id"]
            seen.append(result)
            raise InterruptedError
    def crash_after(when, result):
        if when == "after_commit":
            assert result["ticket_id"] == seen[0]["ticket_id"]
            assert result["session_id"] == seen[0]["session_id"]
            assert result["replayed_by"] != seen[0]["attempt_id"]
            raise InterruptedError
    for idx, hook in enumerate((crash_before, crash_after)):
        try:
            run_items(task_id, "batch", interrupt=hook)
        except InterruptedError:
            pass
        else:
            raise AssertionError("Crash injection missed")
        with Session(mysql_engine()) as db:
            assert db.get(TaskRecord, task_id).status == "running"
            assert db.get(TaskItem, items_end[0].id).status == ("running" if not idx else "succeeded")
            tickets = db.scalars(select(Ticket).where(Ticket.session_id == seen[0]["session_id"])).all()
            assert len(tickets) == 1
    run_items(task_id, "batch")
    info = task_details(task_id, owner, uuid4().hex)
    assert info["status"] == "completed" and info["harness_summary"]["handed_off_items"] >= 1
    assert info["harness_summary"]["processed_in_last_run"] == 0
    with Session(mysql_engine()) as db, db.begin():
        db.add(AuditLog(trace_id=seen[0]["trace_id"], actor="fixture", action="other_scope",
                        input_digest="0"*64, token_cost=0, latency_ms=0, evidence_ids=[],
                        details={"advertiser_id": tenant+"-other", "session_id": seen[0]["session_id"]}))
    audit = session_details(seen[0]["session_id"], owner, uuid4().hex)["session"]["audit"]
    assert audit and not any(r["action"] == "other_scope" for r in audit)
    print("[PASS 6/6] item checkpoint, post-tool and pre-commit crashes, single ticket, tail reconciliation, scoped audit")


def test_integrity():
    good = dict(cases=120, by_label={k: {"cases":30} for k in ("通过","拒绝","需修改","NO_EVIDENCE")},
                cited_cases=85, ragas_recall_at_5=.92, final_accuracy_in_domain=.88,
                ragas_citation_precision=.92, no_evidence_output_count=0, no_evidence_output_rate=0,
                fabricated_citation_rate=0, risk_metrics=dict(violation_leak_count=0, false_reject_count=0,
                decision_and_citation_correct_rate=.81, decision_and_citation_any_hit_rate=.84,
                auto_completion_rate=.25, auto_completion_accuracy=.93, auto_completion_joint_accuracy=.9,
                auto_completed_cases=30, ticket_escalation_rate_all=.75, review_required_without_ticket_count=0,
                auto_block_without_ticket_count=0, violation_recall=.93, decision_layers={"L2_LLM":120}),
                trajectory_metrics=dict(budget_overflow_without_ticket_count=0,budget_tripped_count=0,
                mean_agent_turns=3,mean_tool_calls=3,multi_tool_exploration_rate=.1,
                main_model_prompt_cache_hit_rate=.4,remediation_sandbox_pass_rate=.5,
                remediation_sandbox_attempts=10,remediation_sandbox_passes=5,
                remediation_intercept_breakdown=dict.fromkeys(LOCKS,0),precondition_intercept_count=5,loop_detected_count=0,
                generator_first_pass_rate=1, verifier_first_pass_rate=1,
                generator_cases=55,verifier_reached_cases=85,planner_degraded_count=0,
                prompt_cache_hit_rate_main_model=.4,prompt_cache_hit_rate_small_model=.3,
                termination_breakdown={"VERIFIED_AUTO_DONE":30, "VERIFIED_MANUAL_REVIEW":90}))
    assert evaluate_gate(good)["passed"]
    for key in list(good):
        assert not evaluate_gate({k:v for k,v in good.items() if k!=key})["passed"]
    for field,value in (("auto_completion_rate",0),("review_required_without_ticket_count",1),
                        ("auto_completion_accuracy",None),("decision_and_citation_correct_rate",.6),
                        ("violation_leak_count",1),("ticket_escalation_rate_all",1)):
        bad = {**good, "risk_metrics":{**good["risk_metrics"],field:value}}
        assert not evaluate_gate(bad)["passed"]
    from scripts import harness_gate
    from contextlib import redirect_stdout
    from io import StringIO
    for partial in [{}, {"summary":{}}, {"summary":good},
                    {"summary":{**good,"risk_metrics":{**good["risk_metrics"],"auto_completion_rate":0}}}]:
        stream = StringIO()
        with patch.object(harness_gate,"_load_run",return_value=partial), redirect_stdout(stream), \
                patch.object(sys,"argv",["gate","--json-file","injected.json"]):
            try:
                harness_gate.main()
            except SystemExit as exc:
                assert exc.code == 1 and json.loads(stream.getvalue())["gate_status"] == "BLOCKED"
            else:
                raise AssertionError("Gate did not exit")
    for field in ("mean_tool_calls","main_model_prompt_cache_hit_rate","remediation_intercept_breakdown",
                  "precondition_intercept_count","remediation_sandbox_pass_rate","loop_detected_count"):
        bad = {**good, "trajectory_metrics":{**good["trajectory_metrics"],field:None}}
        assert not evaluate_gate(bad)["passed"]
    for meta,rows in [({"x":1},[]),({},[{"case_id":"b"}])]:
        try:
            validate_resume({},meta,[{"id":"a"}],rows)
        except ValueError:
            continue
        raise AssertionError("Invalid resume accepted")
    print("[PASS D4] incomplete gate, all manual, missing ticket, joint floor, changed resume fingerprint/order")


def unit_state(**limits):
    policy = HarnessPolicy(**limits)
    return {"harness": initial_harness_state(policy), "query":"本校不包过。报名包过。",
            "trace_id": uuid4().hex, "steps":[], "snapshot_saved":False, "retry_count":{},
            "verified":False,"evidence":[]}, policy


async def test_http():
    def callback(req):
        requests.append(json.loads(req.content))
        code = sequence.pop(0)
        if code == -1:
            raise httpx.ConnectError("injected")
        return httpx.Response(code,json={"choices":[{"message":{"content":"{}"}}],
                                   "usage":{"prompt_tokens":80, "completion_tokens":10, "total_tokens":90}})
    for sequence, limits, expected, n in [
        ([200],dict(max_llm_calls=1),"BUDGET_EXCEEDED_LLM_CALLS",1),
        ([400],dict(max_llm_calls=1),"BUDGET_EXCEEDED_LLM_CALLS",1),
        ([422,200],dict(max_llm_calls=2),"BUDGET_EXCEEDED_LLM_CALLS",2),
        ([200],dict(max_token_budget=85),"BUDGET_EXCEEDED_TOKENS",1),
        ([200,-1],{},"network",2),
        ([],dict(wall_deadline_ms=0),"DEADLINE_EXCEEDED",0)]:
        s,p=unit_state(**limits)
        requests=[]
        try:
            await model.structured(Plan, "JSON", {}, tracker=BudgetTracker(s,p), force_schema=True,
                                   transport=httpx.MockTransport(callback))
        except (BudgetExceeded, model.ModelUnavailable) as exc:
            assert getattr(exc, "reason", "network") == expected
            h = record_llm_usage(s, exc.meta, "fake","planner")
            assert h["llm_calls"] == len(requests) == n
            if expected == "network":
                assert h["tokens_used"] == 90 and h["llm_usage_unknown_count"] == 1
                assert h["usage_by_node"]["planner"]["calls"] == 2
            if expected.endswith("TOKENS"):
                assert requests[0]["max_tokens"] < 85 and check_exit({"harness":h},p)==expected
        else:
            raise AssertionError(expected)
    s,p=unit_state(max_llm_calls=0)
    try:
        await model.tool_turn([{"role":"user","content":"test"}],wire.TOOLS,BudgetTracker(s,p))
    except BudgetExceeded as exc:
        assert exc.reason == "BUDGET_EXCEEDED_LLM_CALLS"
    else:
        raise AssertionError("Tool turn ignored budget")
    s,p=unit_state(max_steps=1)
    s["steps"]=["planner","finish"]
    assert not check_exit(s,p)
    s["steps"].append("verifier")
    assert check_exit(s,p) == "BUDGET_EXCEEDED_STEPS"
    s,p=unit_state()
    s["harness"]["inference_deadline_at"]=perf_counter()-1
    assert check_exit(s,p)=="DEADLINE_EXCEEDED"
    async def down(*args,**kwargs):
        raise model.ModelUnavailable({"attempts":1,"total_tokens":31})
    with patch.object(model,"structured",down):
        out=await flow.planner(s:=unit_state()[0],None)
        assert out["harness"]["planner_degraded"] and out["harness"]["tokens_used"]==31
        assert not out.get("human_required") and not out["keyword"]
    from app.services import mcp_client
    req = httpx.Request("POST", "http://mcp.test")
    denied = httpx.HTTPStatusError("injected", request=req, response=httpx.Response(403))
    for exc, expected, tries in [
        (ExceptionGroup("wrapped", [denied, httpx.ConnectError("injected")]), "FORBIDDEN", 1),
        (ValueError("invalid response"), "PROTOCOL_ERROR", 1),
        (httpx.ConnectError("injected"), "SYSTEM_BUSY", 2),
    ]:
        with patch.object(mcp_client, "_call", side_effect=exc) as mocked:
            try:
                await mcp_client.call_tool("search_ad_policy", {}, None)
            except ToolFailure as error:
                assert error.code == expected and mocked.call_count == tries
            else:
                raise AssertionError("Missing MCP failure")
    for code in ["FORBIDDEN","INVALID_ARGUMENT","NO_EVIDENCE","PROTOCOL_ERROR"]:
        async def denied(*args,**kwargs):
            raise ToolFailure(code)
        with patch.object(flow,"call_tool",denied), patch.object(flow,"search",side_effect=AssertionError):
            out=await flow.retriever(s,SimpleNamespace(context=SimpleNamespace(principal=None)))
            assert not out["evidence"]
            assert (out.get("guardrail")=="TOOL_BLOCKED") == (code!="NO_EVIDENCE")
    print("[PASS D1/D3] repair + fallback admission, dynamic cap, partial usage, deadline, verifier, planner, MCP")


def test_context():
    s,p = unit_state()
    assert find_redline_sentence(s["query"],"包过") == "报名包过。"
    query="免费试听。"+"".join(f"第{i}条承诺上岸。" for i in range(800))
    assert len(query)>7000
    for q in [query,"文"*3001,"！"*3001,"甲\n乙\n丙丙丙丙丙丙"]:
        w,meta=prepare_creative_context(q, original_sentences(q), [], min(2400,len(q)-1))
        assert len(w.text) <= min(2400,len(q)-1) and not meta["offloaded_to_snapshot"]
        assert w.text=="\n".join(q[i:j] for i,j in w.spans)
        assert set(w.positions) <= set(original_sentences(q))
        parts = wire.segments(q, 320)
        assert all(0 < j-i <= 320 for i,j in parts) and "".join(q[i:j] for i,j in parts)==q
        if q == "文"*3001:
            assert not w.positions and len(parts)==10
    w,_=prepare_creative_context(query,original_sentences(query),[],2400)
    assert "免费试听。" not in w.positions
    c={"chunk_id":1}
    state=dict(query=query, verdict="拒绝", citations=[c], evidence=[c], context_window={"positions":w.positions},
               draft={"suggestions":[dict(position="免费试听。",chunk_id=1,replacement="")]})
    assert verify_grounding(state)==["SUGGESTION_OUTSIDE_WINDOW:idx=0"]
    for verdict,ids in [("通过",[]),("拒绝",[]),("需修改",[]),("NO_APPLICABLE_EVIDENCE",[1])]:
        try:
            Decision(reason="测试",verdict=verdict,citation_ids=ids,confidence=.9,needs_human=False)
        except ValueError:
            continue
        raise AssertionError("Contradictory decision")
    print("[PASS D2] exact visible sentences, long single/multi, negation, citation contracts")


def test_temporal():
    day=date(2027,3,16)
    for on in (date(2026,12,17),date(2027,3,15),day,date(2027,3,17)):
        ev=search("SAMR-FOODLBL","food",as_of=on).evidence
        assert any(e.policy_code=="SAMR-FOODLBL" for e in ev)==(on>=day)
    for on,ver in [(date(2025,11,30),"v2021"),(date(2025,12,1),"v2025")]:
        ev=search("CN-FOODSAFE","food",as_of=on).evidence
        assert {e.policy_version for e in ev if e.policy_code=="CN-FOODSAFE"}=={ver}
    clause = next(e for e in search("CN-ADLAW ART-16 药品 非处方药 广告 说明书",None).evidence
                  if "请按药品说明书" in e.quote and "医疗器械" in e.quote)
    rules = [clause.model_dump()]
    otc = "请按药品说明书或者在药师指导下购买和使用"
    assert sandbox.required_warnings("非处方药广告",rules)==[otc]
    assert "禁忌内容或者注意事项详见说明书" in sandbox.required_warnings("家用医疗器械",rules)
    print("[PASS E-v2] separate OTC and device warnings in active mixed-subject clause")
    print("[PASS D4] temporal retrieval 2025-12-01 and 2027-03-16 (inclusive)")


async def main() -> None:
    if sys.argv[1:] == ["temporal"]:
        await asyncio.to_thread(test_temporal)
        return
    test_integrity()
    test_context()
    await test_http()
    await verify_1_schema_diagnostic_repair()
    await loop_edges()
    await sandbox_edges()
    await convergence_edges()
    await evidence_and_recovery()
    await verify_2_verifier_diagnostic_loop()
    await verify_3_token_budget_cutoff()
    await verify_4_wall_deadline_cutoff()
    await verify_5_context_compaction_and_offload()
    await asyncio.to_thread(verify_6_batch_resume_and_release_gate)
    print("ALL 6 HARNESS REGRESSION CHECKS PASSED", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
