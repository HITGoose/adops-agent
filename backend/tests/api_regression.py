import json
import sys
from uuid import uuid4

import httpx

from app.core.auth import Principal, Role
from app.services.mcp_client import internal_token

tenant = 'phase5-' + uuid4().hex[:12]
client = httpx.Client(base_url='http://127.0.0.1:8000/api/v1/', timeout=150, trust_env=False)


def call(method, route, role, body=None, *, actor_tenant=tenant, request_id=None, expected=200):
    principal = Principal('acceptance-' + role.value, role, actor_tenant)
    headers = {'Authorization': 'Bearer ' + internal_token(principal), 'X-Request-ID': request_id or uuid4().hex}
    response = client.request(method, route, headers=headers, json=body)
    assert response.status_code == expected, (route, role, response.status_code, response.text)
    if response.headers['content-type'].startswith('text/event-stream'):
        items = []
        for frame in response.text.strip().split('\n\n'):
            if frame.startswith('event: '):
                name, data = frame.split('\n', 1)
                event = json.loads(data.removeprefix('data: '))
                assert {'trace_id', 'policy_version'} <= event.keys()
                items.append((name[7:], event))
        assert items[0][0] == 'progress' and items[-1][0] in {'conclusion', 'review'}, items
        assert len([1 for name, _ in items if name == 'conclusion']) <= 1
        assert items[-2][0] == 'evidence', items
        print(f'{role} {route} -> HTTP {expected}, SSE {[name for name, _ in items]}', flush=True)
        return items[-1][1]
    data = response.json()
    assert {'trace_id', 'policy_version'} <= data.keys()
    print(f'{role} {route} -> HTTP {expected} {data.get("error", {}).get("code", data.get("state", ""))}', flush=True)
    return data


if len(sys.argv) > 1 and sys.argv[1] == 'outage':
    state = call('POST', 'creative/precheck', Role.OPERATOR, {'creative_text': 'EDU-01 包过。', 'category': 'education'})
    assert state['guardrail'] == 'MODEL_UNAVAILABLE' and state['ticket_id'] and not state['verdict']
    answer = call('POST', 'policy/ask', Role.OPERATOR, {'question': 'EDU-01', 'category': 'education'})
    assert answer['evidence'][0]['clause_no'] == 'EDU-01' and answer['answer']
    none = call('POST', 'policy/ask', Role.OPERATOR, {'question': '量子纠缠如何影响木星卫星的轨道周期'})
    assert not none['evidence'] and none['error_code'] == 'NO_EVIDENCE' and none['ticket_id']
    print('Model outage -> human queue for precheck, original policy still served', flush=True)
    sys.exit(0)

creative = {'creative_text': 'EDU-01 报名包过，考不过包赔。', 'category': 'education'}
publication = {'source_path': 'retail/updates/RETAIL-ADS-v2.md'}
request_id = uuid4().hex
for role in Role:
    status = 403 if role is Role.LEGAL else 200
    result = call('POST', 'creative/precheck', role, creative, expected=status,
                  request_id=request_id if role is Role.OPERATOR else None)
    if role is Role.OPERATOR:
        verdict = result
    preview = call('POST', 'policy/versions', role, publication, expected=200 if role is Role.LEGAL else 403)
    if role is Role.LEGAL:
        confirmation = preview['confirmation_token']
        assert preview['state'] == 'confirmation_required' and preview['impact']['previous_version'] in {'v1', 'v2'}

assert verdict['verdict'] == '拒绝' and verdict['verified'] and verdict['ticket_id']
replay = call('POST', 'creative/precheck', Role.OPERATOR, creative, request_id=request_id)
assert replay == verdict
conflict = call('POST', 'creative/precheck', Role.OPERATOR, {'creative_text': '不同内容'}, request_id=request_id, expected=422)
assert conflict['error']['code'] == 'INVALID_ARGUMENT'
version = call('POST', 'policy/versions', Role.LEGAL, {**publication, 'confirmation_token': confirmation})
assert version['state'] == 'published' and version['policy_version'] == 'v2'
versions = call('GET', 'policy/versions', Role.LEGAL)
assert {x['version'] for x in versions['items'] if x['policy_code'] == 'RETAIL-ADS'} == {'v1', 'v2'}

listed = call('GET', 'tickets', Role.REVIEWER)
assert verdict['ticket_id'] in {item['id'] for item in listed['items']}
path = f'tickets/{verdict["ticket_id"]}/decide'
missing = call('POST', path, Role.REVIEWER, {'human_decision': '通过'}, expected=422)
assert '理由' in missing['error']['message']
working = call('POST', path, Role.REVIEWER, {'status': '处理中'})
assert working['ticket']['status'] == '处理中'
done = call('POST', path, Role.REVIEWER, {'human_decision': '通过', 'reason': '用于验收人工覆核记录。'})
assert done['ticket']['status'] == '已裁决'
closed = call('POST', path, Role.REVIEWER, {'status': '已关闭'})
assert closed['ticket']['status'] == '已关闭'
history = call('GET', f'sessions/{verdict["session_id"]}', Role.REVIEWER)['session']
assert history['decision_trace_id'] == verdict['trace_id']
assert {'l1_search', 'l1_verifier', 'queue_review', 'human_decision'} <= {item['action'] for item in history['audit']}
assert not any(item['token_cost'] for item in history['audit'])
print('Trace audit:', verdict['trace_id'], json.dumps(history['audit'], ensure_ascii=False), flush=True)
assert 'audit' not in call('GET', f'sessions/{verdict["session_id"]}', Role.ADVERTISER)['session']
call('GET', f'sessions/{verdict["session_id"]}', Role.ADVERTISER, actor_tenant=tenant+'-another', expected=403)

l2_case = call('POST', 'creative/precheck', Role.OPERATOR,
               {'creative_text': 'EDU-03 宣传时想匿名展示学员的个体提分情况，具体数据待核实。', 'category': 'education'})
l2_history = call('GET', f'sessions/{l2_case["session_id"]}', Role.REVIEWER)['session']
assert {'planner', 'search_ad_policy', 'agent', 'submit_verdict'} <= {item['action'] for item in l2_history['audit']}
assert any(i['token_cost'] and i['model_version'] for i in l2_history['audit'])

question = call('POST', 'policy/ask', Role.OPERATOR, {'question': 'EDU-01', 'category': 'education'})
assert question['evidence'] and question['answer']
queued = call('POST', 'creative/precheck/batch', Role.OPTIMIZER, {'items': [creative]}, expected=202)
batch = call('GET', f'tasks/{queued["task_id"]}', Role.OPTIMIZER)
assert batch['total'] == 1
call('GET', f'tasks/{queued["task_id"]}', Role.ADVERTISER, actor_tenant=tenant+'-another', expected=403)
print('Phase 5 API assertions passed', flush=True)
