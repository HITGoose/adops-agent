import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import select, update
from pydantic import BaseModel
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException

from app.core.auth import Principal
from app.models.database import mysql_engine
from app.models.schema import ApiRequest, CreativeSnapshot, SessionRecord

SNAPSHOTS = Path("/srv/adops/snapshots")


class EmptyRequest(BaseModel):
    pass


def digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class Claim:
    id: str
    trace_id: str
    token: str
    response: dict | None

    def identifier(self, name: str) -> str:
        return uuid5(NAMESPACE_URL, f"adops:{self.id}:{name}").hex


def claim_request(operation: str, principal: Principal, request_id: str, trace_id: str, payload: dict) -> Claim:
    key = digest(json.dumps((operation, principal.advertiser_id, principal.subject, request_id)))
    content = digest(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    lease_token = uuid4().hex
    lease_until = now + timedelta(minutes=10)
    with Session(mysql_engine()) as db, db.begin():
        statement = insert(ApiRequest).values(id=key, payload_digest=content, trace_id=trace_id,
            lease_token=lease_token, lease_until=lease_until, response=None).on_duplicate_key_update(id=ApiRequest.id)
        db.execute(statement)
        row = db.scalar(select(ApiRequest).where(ApiRequest.id == key).with_for_update())
        if row.payload_digest != content:
            raise HTTPException(422, "X-Request-ID 已用于不同的请求内容")
        if row.response is not None:
            return Claim(key, row.trace_id, row.lease_token, row.response)
        if row.lease_token != lease_token and row.lease_until > now:
            raise HTTPException(503, "相同的 X-Request-ID 正在处理中")
        row.lease_token, row.lease_until = lease_token, lease_until
        return Claim(key, row.trace_id, lease_token, None)


def finish_claim(claim: Claim, response: dict | None) -> None:
    with Session(mysql_engine()) as db, db.begin():
        values = {"response": response} if response is not None else {"lease_until": datetime.now(timezone.utc).replace(tzinfo=None)}
        db.execute(update(ApiRequest).where(ApiRequest.id == claim.id, ApiRequest.lease_token == claim.token).values(**values))


def snapshot_path(principal: Principal, snapshot_id: str) -> Path:
    return SNAPSHOTS / digest(principal.advertiser_id) / f"{snapshot_id}.txt"


def read_snapshot(principal: Principal, snapshot: CreativeSnapshot) -> str:
    content = snapshot_path(principal, snapshot.id).read_text(encoding="utf-8")
    if digest(content) != snapshot.content_hash:
        raise ValueError("素材快照校验失败")
    return content


def save_snapshot(db: Session, principal: Principal, snapshot_id: str, text: str) -> CreativeSnapshot:
    existing = db.scalar(select(CreativeSnapshot).where(CreativeSnapshot.id == snapshot_id,
        CreativeSnapshot.advertiser_id == principal.advertiser_id))
    wanted = digest(text)
    if existing is not None:
        if existing.content_hash != wanted:
            raise HTTPException(422, "素材快照内容不一致")
        return existing
    path = snapshot_path(principal, snapshot_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".{uuid4().hex}.tmp")
    assert ("s" + "k-") not in text
    temporary.write_text(text, encoding="utf-8", newline="")
    temporary.replace(path)
    snapshot = CreativeSnapshot(id=snapshot_id, advertiser_id=principal.advertiser_id, content_hash=wanted,
                                storage_url=f"snapshot://{digest(principal.advertiser_id)}/{snapshot_id}",
                                submitted_by=principal.subject)
    db.add(snapshot)
    db.flush()
    return snapshot


def create_session(principal: Principal, session_id: str, trace_id: str, *, question: str | None = None,
                   creative: str | None = None, snapshot_id: str | None = None) -> None:
    with Session(mysql_engine()) as db, db.begin():
        existing = db.scalar(select(SessionRecord).where(SessionRecord.id == session_id,
            SessionRecord.advertiser_id == principal.advertiser_id))
        if existing is None:
            if creative is not None:
                save_snapshot(db, principal, snapshot_id, creative)
            db.add(SessionRecord(id=session_id, trace_id=trace_id, advertiser_id=principal.advertiser_id,
                submitted_by=principal.subject, snapshot_id=snapshot_id, question=question, citations=[]))
