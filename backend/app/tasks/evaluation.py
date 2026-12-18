from math import ceil

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.database import mysql_engine
from app.models.schema import EvalCase, EvalRun, TaskRecord
from app.services.rag.search import search


def run_evaluation(task_id: str) -> None:
    with Session(mysql_engine(), expire_on_commit=False) as db, db.begin():
        task = db.get(TaskRecord, task_id)
        if task is None or task.type != "evaluation" or task.status == "completed":
            return
        task.status = "running"
        dataset_version = task.params["dataset_version"]
        cases = list(db.scalars(select(EvalCase).where(EvalCase.dataset_version == dataset_version).order_by(EvalCase.id)))
        task.total = len(cases)
        if not cases:
            task.status = "failed"
            task.params = {**task.params, "error": "EMPTY_DATASET"}
            return

    eligible = reached = cited = correct = no_evidence = unsupported = 0
    latencies = []
    for case in cases:
        result = search(case.question)
        expected = set(case.gold_evidence)
        retrieved = {f"{item.policy_code}/{item.policy_version}/{item.clause_no}" for item in result.evidence}
        if expected:
            eligible += len(expected)
            reached += len(expected & retrieved)
        else:
            no_evidence += 1
            unsupported += bool(retrieved)
        cited += len(retrieved)
        correct += len(expected & retrieved)
        latencies.append(result.latency_ms)

    metrics = {"cases": len(cases), "recall_at_5": reached / eligible if eligible else None,
               "citation_precision": correct / cited if cited else None,
               "unsupported_evidence_rate": unsupported / no_evidence if no_evidence else None,
               "retrieval_latency_p95_ms": sorted(latencies)[ceil(0.95 * len(latencies)) - 1]}
    with Session(mysql_engine()) as db, db.begin():
        row = db.get(TaskRecord, task_id)
        db.merge(EvalRun(id=task_id, dataset_version=dataset_version, system_version="hybrid-retrieval", run_score=metrics))
        row.params = {**row.params, "run_score": metrics}
        row.status = "completed"
