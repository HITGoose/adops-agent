import asyncio
import json
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.auth import Principal, Role
from app.models.database import mysql_engine
from app.models.schema import AuditLog, SessionRecord, Ticket, Verdict
from app.services.agent.flow import build_graph, precheck, verify_grounding
from app.services.rag.telemetry import tracing_client

owner = Principal('phase4-smoke', Role.OPERATOR, 'phase4-' + uuid4().hex[:12])


async def scenario(label, creative, category, graph=None):
    case_id, trace_id = uuid4().hex, uuid4().hex
    with Session(mysql_engine()) as db, db.begin():
        db.add(SessionRecord(id=case_id, advertiser_id=owner.advertiser_id, submitted_by=owner.subject,
                             citations=[], trace_id=trace_id))
    args = {'trace_id': trace_id}
    if graph is not None:
        args['graph'] = graph
    result = await precheck(creative, category, case_id, owner, **args)
    with Session(mysql_engine()) as db:
        audit = db.scalars(select(AuditLog).where(AuditLog.trace_id == trace_id).order_by(AuditLog.id)).all()
        usage = {item.action: item.token_cost for item in audit if item.token_cost}
        details = {item.action: item.details for item in audit if item.details}
        case = db.get(SessionRecord, case_id)
        ticket = db.get(Ticket, result['ticket_id']) if result.get('ticket_id') else None
        if ticket is not None:
            assert ticket.session_id == case_id and ticket.advertiser_id == owner.advertiser_id
            assert ticket.status == '待处理'
            # Stateless handoff: no in-process LangGraph interrupt checkpoint.
            assert not result.get('__interrupt__')
        if result['verified']:
            assert db.get(Verdict, case_id).policy_version == case.policy_version
    print(json.dumps({
        'case': label,
        'trace_id': trace_id,
        'steps': result['steps'],
        'decision_layer': result.get('decision_layer'),
        'verdict': result.get('verdict'),
        'risk_level': result.get('risk_level'),
        'verified': result['verified'],
        'guardrail': result.get('guardrail'),
        'retry_count': result['retry_count'],
        'ticket_id': result.get('ticket_id'),
        'stateless': not result.get('__interrupt__'),
        'model_tokens': usage,
        'verifier_rejections': result.get('verifier_rejections'),
        'keyword': result.get('keyword'),
        'draft': result.get('draft'),
    }, ensure_ascii=False), flush=True)
    return result, usage, details


async def run():
    # L1 hard-redline fast-path: skips checker & generator LLM, still verified with valid citations.
    clear = 'EDU-01 报名包过，考不过包赔。'
    result, usage, details = await scenario('l1_clearly_rejected', clear, 'education')
    assert result['decision_layer'] == 'L1_RULE'
    assert result['verdict'] == '拒绝' and result['verified'] and result.get('ticket_id')
    assert result['citations'] and result['citations'][0]['clause_no'] == 'EDU-01'
    assert 'checker' not in usage and 'generator' not in usage, usage

    # L2 paraphrased violation: bypasses L1 keywords, caught semantically by LLM.
    paraphrased = '这期冲刺班承诺只要跟着学一定能顺利上岸拿证。'
    semantic, semantic_usage, semantic_details = await scenario('l2_paraphrased_violation', paraphrased, 'education')
    assert semantic['decision_layer'] == 'AGENT_TOOL'
    assert semantic['verdict'] == '拒绝' and semantic['verified']
    assert {'planner', 'agent'}.issubset(semantic_usage), semantic_usage
    assert semantic_details['submit_verdict']['result'] == 'VERIFIED'
    assert all(o['tool_calls'] for o in semantic['model_raw_outputs'] if o['node']=='agent')

    # L2 borderline case: needs revision + human ticket (stateless).
    borderline, border_usage, _ = await scenario('l2_borderline', 'EDU-03 宣传时想匿名展示学员的个体提分情况，具体数据待核实。', 'education')
    assert borderline['decision_layer'] == 'AGENT_TOOL'
    assert borderline.get('ticket_id') and not borderline.get('__interrupt__')
    assert borderline['citations'] and borderline['citations'][0]['clause_no'] == 'EDU-03'
    assert 'agent' in border_usage

    # Out-of-domain: no evidence, no verdict output.
    no_evidence, _, _ = await scenario('no_evidence', '如何用四元数旋转天文望远镜的云台？', None)
    assert 'submit_verdict' in no_evidence['steps'] and not no_evidence['verified'] and not no_evidence['evidence']
    assert no_evidence['guardrail'] == 'NO_EVIDENCE' and no_evidence.get('ticket_id') and no_evidence.get('verdict') is None

    # Change only the rejection reason on the second submission: an exact replay must be blocked.
    from unittest.mock import patch
    from app.services.agent import model
    from app.services.agent.flow import wire
    import httpx

    original_turn = model.tool_turn
    async def scripted(messages, tools, tracker, **kwargs):
        n = tracker.state["harness"]["agent_turns"]
        if n == 0:
            name, args = 'search_ad_policy', dict(query=paraphrased, category='education')
        else:
            found = tracker.state["evidence"][0]["chunk_id"]
            name = 'submit_verdict'
            args = dict(verdict='拒绝', reason=tracker.state["evidence"][0]["quote"][:80]+f'保证拿证，复核第{n}次', confidence=.95, citation_ids=[found],
                        suggestions=[dict(position=paraphrased, replacement='', chunk_id=found)],
                        remediation_summary='delete_only')
        def reply(req):
            assert json.loads(req.content)["tools"] == wire.TOOLS
            call = dict(id=f'call{n}', type='function', function=dict(name=name,arguments=json.dumps(args)))
            return httpx.Response(200, json=dict(choices=[dict(message=dict(tool_calls=[call]))],
                                                 usage=dict(prompt_tokens=30,completion_tokens=20)))
        return await original_turn(messages, tools, tracker, **kwargs, transport=httpx.MockTransport(reply))

    def first_rejected(state):
        return ['INJECTED_FIRST_ATTEMPT_REJECT'] if not state['verifier_rejections'] else verify_grounding(state)

    with patch.object(model, "tool_turn", scripted):
        rewritten, _, _ = await scenario('verifier_first_reject', paraphrased, 'education', build_graph(first_rejected))
        assert rewritten['steps'].count('submit_verdict') == 2
        assert rewritten['retry_count']['generation'] == 1 and rewritten['verified']
        assert rewritten['verifier_rejections'][0]['reasons'] == ['INJECTED_FIRST_ATTEMPT_REJECT']
        stopped, _, _ = await scenario('verifier_always_reject', paraphrased, 'education',
                                       build_graph(lambda state: ['INJECTED_ALWAYS_REJECT']))
        assert stopped['steps'].count('submit_verdict') == 2
        assert stopped['guardrail'] == 'VERIFIER_REJECTED' and stopped.get('ticket_id') and not stopped['verified']
        assert len(stopped['verifier_rejections']) == 2
        assert stopped['verifier_rejections'][1]['reasons'] == ['INJECTED_ALWAYS_REJECT']

    client = tracing_client()
    if client:
        client.flush()
    print('Phase 4 stateless L1/L2/L3 native tool loop assertions passed', flush=True)


asyncio.run(run())
