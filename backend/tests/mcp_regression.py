import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import jwt
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.auth import AUDIENCE, ISSUER, signing_key
from app.models.database import mysql_engine
from app.models.schema import AuditLog, CreativeSnapshot, SessionRecord, Ticket, VerdictValue, TicketStatus

URL = 'http://127.0.0.1:8001/mcp'
tenant = 'phase3-' + uuid4().hex[:12]


def bearer(role='operator', advertiser=tenant):
    now = datetime.now(timezone.utc)
    token = jwt.encode({'sub': 'phase3-test', 'advertiser_id': advertiser, 'role': role, 'iss': ISSUER,
                        'aud': AUDIENCE, 'iat': now, 'exp': now + timedelta(minutes=5)}, signing_key(), algorithm='HS256')
    return {'Authorization': 'Bearer ' + token}


async def call(session, name, parameters, error=None):
    response = await session.call_tool(name, {'request': parameters})
    if error:
        content = ' '.join(part.text for part in response.content if part.type == 'text')
        assert response.isError and error.lower() in content.lower(), (name, response)
        print(f'{name} failure -> {content[:240]}', flush=True)
        return None
    assert not response.isError and response.structuredContent, (name, response)
    data = response.structuredContent
    print(f'{name} success -> trace_id={data["trace_id"]} policy_version={data["policy_version"]}', flush=True)
    return data


async def run():
    async with httpx.AsyncClient() as client:
        response = await client.post(URL, headers={'Accept': 'application/json, text/event-stream'},
                                     json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        assert response.status_code == 401 and response.json()['error']['code'] == 'FORBIDDEN'
        print('anonymous direct POST tools/list -> HTTP 401 FORBIDDEN', flush=True)

    async with httpx.AsyncClient(headers=bearer()) as client, streamable_http_client(URL, http_client=client) as (read, write, _):
        async with ClientSession(read, write) as session:
            result = await session.initialize()
            assert result.serverInfo.name == 'AdOps'
            tools = (await session.list_tools()).tools
            assert {item.name for item in tools} == {'search_ad_policy', 'check_creative_compliance', 'submit_workflow', 'build_appeal_pack', 'get_policy_clause', 'query_similar_cases'}
            assert all(item.inputSchema and item.outputSchema for item in tools)
            print('tools/list -> 6 named tools, each exposing input and output JSON Schema', flush=True)
            query = {'keyword': 'EDU-01', 'category': 'education'}
            await call(session, 'search_ad_policy', {**query, 'keyword': ''}, 'validation')
            search = await call(session, 'search_ad_policy', query)
            evidence = search['evidence'][0]
            assert evidence['clause_no'] == 'EDU-01' and evidence['quote']

            clause = await call(session, 'get_policy_clause', dict(policy_code=evidence['policy_code'],
                                clause_no='EDU-01', include_neighbors=True))
            assert clause['evidence'][0]['quote'] == evidence['quote'] and len(clause['evidence']) >= 2
            cases = await call(session, 'query_similar_cases', dict(category='education', keyword='包过'))
            assert cases['decisions'] == []
            creative = '报名包过，考不过包赔。'
            await call(session, 'check_creative_compliance', {'creative_text': creative, 'evidence': []}, 'NO_EVIDENCE')
            refs = [{'chunk_id': evidence['chunk_id'], 'policy_version': evidence['policy_version']}]
            checked = await call(session, 'check_creative_compliance', {'creative_text': creative, 'evidence': refs})
            assert checked['verdict'] == '拒绝' and checked['risk_level'] == '高'
            assert checked['evidence'][0]['quote'] == evidence['quote']

            retail = []
            for clause in ('RETAIL-01', 'RETAIL-02'):
                found = (await call(session, 'search_ad_policy', {'keyword': clause, 'category': 'retail'}))['evidence'][0]
                retail.append({'chunk_id': found['chunk_id'], 'policy_version': found['policy_version']})
            for material, verdict, clause in (
                ('修改首页原价标签，使没有降价的商品看起来打四折。', '拒绝', 'RETAIL-01'),
                ('展示可直接购买的商品、对应规格和实际支付价格。', '通过', 'RETAIL-02'),
            ):
                result = await call(session, 'check_creative_compliance', {'creative_text': material, 'evidence': retail})
                assert result['verdict'] == verdict and result['evidence'][0]['clause_no'] == clause
                print(f'retail control -> {verdict}, clause={clause}', flush=True)

            case_id, snapshot_id = uuid4().hex, uuid4().hex
            digest = hashlib.sha256(creative.encode()).hexdigest()
            with Session(mysql_engine()) as db, db.begin():
                db.add(CreativeSnapshot(id=snapshot_id, advertiser_id=tenant, content_hash=digest,
                                        storage_url='fixture://phase3/' + snapshot_id, submitted_by='phase3-test'))
                db.flush()
                db.add(SessionRecord(id=case_id, advertiser_id=tenant, snapshot_id=snapshot_id, submitted_by='phase3-test',
                                     citations=refs, trace_id=checked['trace_id'], policy_version=checked['policy_version']))
                db.add(AuditLog(actor='phase3-test', action='phase3_fixture', trace_id=checked['trace_id'],
                                details={"advertiser_id":tenant,"session_id":case_id}, input_digest=digest, evidence_ids=[evidence['chunk_id']], latency_ms=0, token_cost=0))

            args = {'session_id': case_id, 'type': '申诉', 'idempotency_key': 'acceptance-' + case_id}
            await call(session, 'submit_workflow', {**args, 'session_id': uuid4().hex}, 'FORBIDDEN')
            issued = [await call(session, 'submit_workflow', args) for _ in range(3)]
            ids = {row['ticket_id'] for row in issued}
            assert len(ids) == 1
            ticket_id = ids.pop()
            with Session(mysql_engine()) as db:
                assert db.scalar(select(func.count()).select_from(Ticket).where(Ticket.advertiser_id == tenant, Ticket.idempotency_key == args['idempotency_key'])) == 1
            print(f'idempotency x3 -> 1 row, ticket_id={ticket_id}', flush=True)

            await call(session, 'build_appeal_pack', {'ticket_id': uuid4().hex}, 'FORBIDDEN')
            pack = await call(session, 'build_appeal_pack', {'ticket_id': ticket_id})
            assert not pack['missing'] and pack['snapshot']['content_hash'] == digest and pack['audit']
            assert pack['citations'][0]['policy_version'] == checked['policy_version']

            with Session(mysql_engine()) as db, db.begin():
                resolved = db.get(Ticket, ticket_id)
                resolved.human_decision = VerdictValue.REJECT
                resolved.status = TicketStatus("已裁决")
                resolved.reason = "private fixture note"
            prior = await call(session, "query_similar_cases", dict(category="education",keyword="包过"))
            assert prior["decisions"] == [{"verdict":"拒绝", "historical_clause":"EDU-01"}]
            await call(session, "query_similar_cases", dict(category="education",keyword="包过",advertiser_id=tenant), "validation")

    async with httpx.AsyncClient(headers=bearer('advertiser', tenant + '-other')) as client, streamable_http_client(URL, http_client=client) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            await call(session, 'build_appeal_pack', {'ticket_id': ticket_id}, 'FORBIDDEN')
            prior = await call(session, "query_similar_cases", dict(category="education",keyword="包过"))
            assert not prior["decisions"]
            print("tenant-only adjudicated precedents, notes redacted, cross-tenant empty",flush=True)
            print('another advertiser direct MCP call -> FORBIDDEN', flush=True)

    async with httpx.AsyncClient(headers=bearer('legal')) as client, streamable_http_client(URL, http_client=client) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            await call(session, 'submit_workflow', args, 'FORBIDDEN')
            print('legal role direct workflow call -> FORBIDDEN', flush=True)

    print('Phase 3 MCP assertions passed', flush=True)


asyncio.run(run())
