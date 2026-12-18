from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.orm import Session

from app.models.schema import CreativeSnapshot, DeliveryRecord, Notification, Policy, TaskItem, TaskRecord


def notify(db: Session, tenant: str, recipient: str, kind: str, reference: str, message: str) -> None:
    key = sha256(f"{tenant}:{recipient}:{kind}:{reference}".encode()).hexdigest()
    statement = insert(Notification).values(id=key, advertiser_id=tenant, recipient=recipient,
        kind=kind, reference_id=reference, message=message).on_duplicate_key_update(id=Notification.id)
    db.execute(statement)


def schedule_inspections(db: Session, policy: Policy, trace_id: str) -> list[tuple[str, str]]:
    active = db.execute(select(DeliveryRecord, CreativeSnapshot).join(CreativeSnapshot).where(
        DeliveryRecord.status == "active", DeliveryRecord.category == policy.category,
        CreativeSnapshot.advertiser_id == DeliveryRecord.advertiser_id,
    ).order_by(DeliveryRecord.advertiser_id, DeliveryRecord.snapshot_id)).all()
    groups = {}
    for delivery, snapshot in active:
        groups.setdefault(delivery.advertiser_id, []).append((delivery, snapshot))

    task_ids = []
    for tenant, snapshots in groups.items():
        task_id = uuid5(NAMESPACE_URL, f"adops:inspect:{policy.id}:{tenant}").hex
        task_ids.append((tenant, task_id))
        if db.get(TaskRecord, task_id) is not None:
            continue
        task = TaskRecord(id=task_id, advertiser_id=tenant, submitted_by="adops-inspection", type="inspection",
                          status="pending", trace_id=uuid5(NAMESPACE_URL, f"adops:inspect-trace:{task_id}").hex, policy_version=policy.version, total=len(snapshots),
                          params={"policy_id": policy.id, "parent_trace_id": trace_id})
        db.add(task)
        db.flush()
        for offset, (delivery, snapshot) in enumerate(snapshots, start=1):
            item_id = uuid5(NAMESPACE_URL, f"adops:inspect:{task_id}:{snapshot.id}").hex
            db.add(TaskItem(id=item_id, task_id=task_id, ordinal=offset, category=delivery.category,
                            snapshot_id=snapshot.id, status="pending"))
    return task_ids
