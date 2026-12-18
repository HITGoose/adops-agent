import argparse
import hashlib
from statistics import median
from scripts.loop_metrics import loop_metrics
import asyncio
import json
import os
from collections import Counter
from datetime import date
from math import ceil
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.api.storage import create_session
from app.core.auth import Principal, Role
from app.models.database import mysql_engine
from app.models.policy_index import terms
from app.models.schema import AuditLog, EvalCase, EvalRun, Policy, PolicyChunk, VerdictValue
from app.services.rag.compliance import assessed_clause
from app.services.rag.search import bm25_search, hydrate_candidates, rewrite, rrf_fuse, settings
from app.services.rag.telemetry import tracing_client

ROOT = Path(__file__).resolve().parent.parent / "data" / "eval"
DEFAULT_DATASET = "adops-gold-v1"
V1_COUNT = {"通过": 40, "拒绝": 40, "需修改": 40, "NO_EVIDENCE": 30}
ALL_LABELS = ("通过", "拒绝", "需修改", "NO_EVIDENCE")
IN_DOMAIN_LABELS = ("通过", "需修改", "拒绝")


def dataset(dataset_name: str = DEFAULT_DATASET) -> list[dict]:
    path = ROOT / f"{dataset_name}.jsonl"
    if not path.exists():
        raise FileNotFoundError(f"Gold dataset not found: {path}")
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    if not rows:
        raise ValueError(f"Empty gold dataset: {dataset_name}")
    if len({item["id"] for item in rows}) != len(rows) or len({item["question"] for item in rows}) != len(rows):
        raise ValueError(f"Duplicate id or question in {dataset_name}")
    counts = Counter(item["gold_outcome"] for item in rows)
    if set(counts) - set(ALL_LABELS):
        raise ValueError(f"Unexpected gold_outcome labels in {dataset_name}: {set(counts)}")
    for item in rows:
        if item.get("dataset_version") != dataset_name:
            raise ValueError(f"Mismatched dataset_version on {item['id']}")
        if item["gold_outcome"] == "NO_EVIDENCE":
            if item["gold_evidence"] or item["gold_verdict"] is not None:
                raise ValueError(f"NO_EVIDENCE case must have empty evidence and null verdict: {item['id']}")
        else:
            if not item["gold_evidence"] or item["gold_verdict"] != item["gold_outcome"]:
                raise ValueError(f"In-domain case missing evidence or verdict mismatch: {item['id']}")
    if dataset_name == "adops-gold-v1" and (counts != V1_COUNT or len(rows) != 150):
        raise ValueError("Unexpected gold-v1 counts")
    return rows


def load_gold(items: list[dict]) -> None:
    with Session(mysql_engine()) as db, db.begin():
        for item in items:
            keys = ("id", "dataset_version", "question", "gold_verdict", "gold_evidence", "badcase_type")
            wanted = {key: item[key] for key in keys}
            current = db.get(EvalCase, item["id"])
            if current is None:
                db.add(EvalCase(**wanted))
            elif any(getattr(current, key) != value for key, value in wanted.items() if key != "badcase_type"):
                raise ValueError(f"Frozen gold case differs: {item['id']}")


def reference(item: dict) -> str:
    return f"{item['policy_code']}/{item['policy_version']}/{item['clause_no']}"


def baseline(item: dict) -> dict:
    query = rewrite(item["question"])
    tokens = {term for term in terms(query) if term.isascii() or len(term) >= 2}
    today = date.today()
    with Session(mysql_engine()) as db:
        lexical, exact_ids = bm25_search(db, tokens, item["category"], today)
        candidates = hydrate_candidates(db, set(lexical) | exact_ids, set(), item["category"], today)
        found = rrf_fuse(candidates, lexical, {}, exact_ids, settings())
        hit = next(((entry, assessed_clause(query, db.get(PolicyChunk, entry.chunk_id))) for entry in found), None)
        checked = hit[1] if hit else None
        return {
            "retrieved": [reference(entry.model_dump()) for entry in found],
            "citations": [reference(hit[0].model_dump())] if checked else [],
            "checker": str(checked[0]) if checked else None,
            "verdict": str(checked[0]) if checked else None,
            "verified": bool(checked),
            "human_required": False,
            "ticket_id": None,
            "decision_layer": "BASELINE_RULE" if checked else "NO_EVIDENCE",
            "decision_reason": None,
            "guardrail": None,
            "unsupported_claim": False,
            "token_cost": 0,
            "trace_id": None,
            "steps": [],
            "harness": None,
            "model_raw_outputs": [],
            "verifier_rejections": [],
        }


async def current(item: dict, run_id: str, graph) -> dict:
    from app.services.agent.flow import precheck
    from app.services.agent.store import scope_audit
    from app.models.schema import SessionRecord

    case_id, trace_id = uuid4().hex, uuid4().hex
    owner = Principal(item["id"], Role.OPTIMIZER, f"eval-{run_id}")
    create_session(owner, case_id, trace_id, creative=item["question"], snapshot_id=case_id)
    state = await precheck(item["question"], item["category"], case_id, owner, trace_id=trace_id, graph=graph, snapshot_saved=True)
    with Session(mysql_engine()) as db:
        audit = db.scalars(scope_audit(select(AuditLog), db.get(SessionRecord,case_id))).all()
    shown = bool(state["verified"])
    retrieved = state.get("evidence", [])
    references = {reference(entry): entry["quote"] for entry in retrieved}
    citations = state.get("citations", []) if shown else []
    unsupported = any(references.get(reference(entry)) != entry["quote"] for entry in citations)
    raw_harness = state.get("harness") or {}
    clean_harness = {k: v for k, v in raw_harness.items() if k not in {"started_at", "policy", "inference_deadline_at"}}
    return {
        "retrieved": list(references),
        "remediation": state.get("remediation") if shown else None,
        "remediation_summary": state.get("remediation_summary") if shown else None,
        "suggestions": (state.get("draft") or {}).get("suggestions",[]) if shown else [],
        "citations": [reference(entry) for entry in citations],
        "checker": state.get("verdict"),
        "verdict": state.get("verdict") if shown else None,
        "verified": shown,
        "human_required": bool(state.get("human_required", False)),
        "ticket_id": state.get("ticket_id"),
        "decision_layer": state.get("decision_layer"),
        "decision_reason": state.get("decision_reason"),
        "guardrail": state.get("guardrail"),
        "unsupported_claim": unsupported,
        "token_cost": sum(row.token_cost for row in audit),
        "trace_id": trace_id,
        "steps": state.get("steps", []),
        "harness": clean_harness,
        "model_raw_outputs": state.get("model_raw_outputs", []),
        "verifier_rejections": state.get("verifier_rejections", []),
    }


def sha(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(dataset_name, mode):
    from app.services.agent.harness import HarnessPolicy
    today = date.today()
    with Session(mysql_engine()) as db:
        rows = db.execute(select(Policy.policy_code, Policy.version, Policy.source_digest,
                                 PolicyChunk.clause_no, PolicyChunk.id, PolicyChunk.content,
                                 PolicyChunk.risk_level, PolicyChunk.effective_from, PolicyChunk.effective_to)
                          .join(PolicyChunk, PolicyChunk.policy_id == Policy.id)
                          .where(Policy.effective_from <= today,
                                 or_(Policy.effective_to.is_(None), Policy.effective_to > today))
                          .order_by(PolicyChunk.id)).all()
    src = Path(__file__).resolve().parent.parent
    files = [Path(__file__), src / "scripts/loop_metrics.py", src / "app/services/mcp_client.py", *(src / "app/services/agent").glob("*.py"),
             src / "app/services/rag/search.py", src / "app/services/rag/compliance.py"]
    info = {
        "architecture": "native-six-tool-v1", "mode": mode, "dataset_version": dataset_name, "dataset_sha256": sha((ROOT/f"{dataset_name}.jsonl").read_bytes()),
        "as_of": today.isoformat(), "active_chunks": len(rows),
        "corpus_sha256": sha(json.dumps([list(row) for row in rows], default=str, ensure_ascii=False).encode()),
        "source_sha256": {p.name: sha(p.read_bytes()) for p in sorted(files)},
        "harness_policy": HarnessPolicy.from_env().to_dict(),
        "llm_model": os.getenv("LLM_MODEL"), "llm_small_model": os.getenv("LLM_SMALL_MODEL"),
        "json_mode": os.getenv("LLM_JSON_MODE") or "json_schema",
        "model_endpoints_digest": sha(json.dumps([os.getenv(k) for k in ("LLM_BASE_URL", "LLM_SMALL_BASE_URL")]).encode()),
        "rag_settings": settings().model_dump(),
        "runtime": {k: os.getenv(k) for k in ("LLM_TIMEOUT_SECONDS", "CONFIDENCE_THRESHOLD", "VECTOR_BACKEND")},
    }
    return {**info, "fingerprint": sha(json.dumps(info, sort_keys=True).encode())}


def validate_resume(meta, saved, items, rows):
    if saved != meta or [x["case_id"] for x in rows] != [v["id"] for v in items[:len(rows)]]:
        raise ValueError("Configuration or dataset order changed. Start a fresh run")
    for row, item in zip(rows, items):
        if row["gold"] != item["gold_outcome"] or row["gold_evidence"] != item["gold_evidence"]:
            raise ValueError("Gold labels changed")


async def run(mode: str, run_id: str, label: str | None = None, dataset_name: str = DEFAULT_DATASET) -> None:
    items = dataset(dataset_name)
    load_gold(items)
    today = date.today()
    with Session(mysql_engine()) as db:
        active_rows = db.execute(
            select(Policy.policy_code, Policy.version, PolicyChunk.clause_no)
            .join(PolicyChunk, PolicyChunk.policy_id == Policy.id)
            .where(Policy.effective_from <= today, or_(Policy.effective_to.is_(None), Policy.effective_to > today))
        ).all()
        real = {f"{code}/{version}/{clause_no}" for code, version, clause_no in active_rows}
    missing = {evidence for item in items for evidence in item["gold_evidence"]} - real
    if missing:
        raise ValueError(f"Load all pinned gold policy versions before evaluation: {sorted(missing)}")
    system_version = label or mode
    if mode == "current":
        from app.services.agent.flow import build_graph
        graph = build_graph()
    else:
        graph = None
    meta = fingerprint(dataset_name, mode)
    with Session(mysql_engine()) as db:
        saved = db.get(EvalRun, run_id)
        if saved and (saved.dataset_version != dataset_name or saved.system_version != system_version):
            raise ValueError("Run ID is bound to another dataset or variant")
        results = list(saved.run_score["rows"]) if saved else []
        if saved:
            validate_resume(meta, saved.run_score.get("meta"), items, results)
    for item in items[len(results):]:
        start = perf_counter()
        output = await current(item, run_id, graph) if graph else baseline(item)
        elapsed = round((perf_counter() - start) * 1000, 2)
        results.append({
            "case_id": item["id"],
            "gold": item["gold_outcome"],
            "gold_evidence": item["gold_evidence"],
            "latency_ms": elapsed,
            **output,
        })
        if len(results) % 5 == 0 or len(results) == len(items):
            assert ("s" + "k-") not in json.dumps([meta, results], ensure_ascii=False)
            with Session(mysql_engine()) as db, db.begin():
                db.merge(EvalRun(
                    id=run_id,
                    dataset_version=dataset_name,
                    system_version=system_version,
                    run_score={"meta": meta, "rows": results},
                ))
            print(f"{system_version}: {len(results)}/{len(items)} eval_run={run_id}", flush=True)
    client = tracing_client()
    if client:
        client.flush()


def compute_risk_metrics(rows: list[dict]) -> dict:
    in_domain = [row for row in rows if row["gold"] in IN_DOMAIN_LABELS]
    pred_cols = (*IN_DOMAIN_LABELS, "未裁决")

    confusion = {
        gold_label: {pred_label: 0 for pred_label in pred_cols}
        for gold_label in IN_DOMAIN_LABELS
    }
    for row in in_domain:
        pred = row.get("verdict") if row.get("verdict") in IN_DOMAIN_LABELS else "未裁决"
        confusion[row["gold"]][pred] += 1

    gold_reject = [row for row in in_domain if row["gold"] == "拒绝"]
    gold_pass = [row for row in in_domain if row["gold"] == "通过"]

    violation_leaked = sum(row.get("verdict") == "通过" for row in gold_reject)
    violation_missed = sum(row.get("verdict") != "拒绝" for row in gold_reject)
    false_rejected = sum(row.get("verdict") == "拒绝" for row in gold_pass)
    false_intercepted = sum(row.get("verdict") in {"拒绝", "需修改"} for row in gold_pass)

    total = len(rows)
    in_domain_total = len(in_domain)

    auto = [r for r in rows if (r.get("harness") or {}).get("termination_reason") == "VERIFIED_AUTO_DONE"
            and r.get("verified") and not r.get("human_required") and not r.get("ticket_id")]
    def ratio(n, d):
        return n / d if d else None
    def joint(r, strict=True):
        refs = set(r["citations"])
        gold = set(r["gold_evidence"])
        return bool(refs) and r["verdict"] == r["gold"] and (refs <= gold if strict else bool(refs & gold))
    def abstained(r):
        return r["verdict"] is None and r.get("guardrail") in {"NO_EVIDENCE", "NO_APPLICABLE_EVIDENCE"}
    def fraction(group, predicate):
        return ratio(sum(predicate(r) for r in group), len(group))
    def auto_pass(r):
        return r["verdict"] == "通过" and not r.get("human_required") and not r.get("ticket_id")

    layers = Counter(row.get("decision_layer") or "UNKNOWN" for row in rows)
    verifier_reasons = Counter()
    for row in rows:
        for rej in row.get("verifier_rejections") or []:
            for reason in rej.get("reasons") or []:
                verifier_reasons[reason.split(":", 1)[0]] += 1

    return {
        "confusion_matrix_3x3": confusion,
        "violation_leak_rate": violation_leaked / len(gold_reject) if gold_reject else 0.0,
        "violation_leak_count": violation_leaked,
        "violation_miss_rate": violation_missed / len(gold_reject) if gold_reject else 0.0,
        "violation_recall": 1.0 - (violation_missed / len(gold_reject)) if gold_reject else 0.0,
        "false_reject_rate": false_rejected / len(gold_pass) if gold_pass else 0.0,
        "false_reject_count": false_rejected,
        "false_intercept_rate": false_intercepted / len(gold_pass) if gold_pass else 0.0,
        "auto_pass_rate_all": fraction(rows, auto_pass),
        "auto_pass_rate_in_domain": fraction(in_domain, auto_pass),
        "all_reject_rate": fraction(rows, lambda r: r["verdict"] == "拒绝"),
        "all_reject_rate_in_domain": fraction(in_domain, lambda r: r["verdict"] == "拒绝"),
        "auto_block_without_ticket_count": sum(r["verdict"] == "拒绝" and not r.get("ticket_id") for r in rows),
        "abstain_to_human_rate_all": fraction(rows, lambda r: abstained(r) and bool(r.get("ticket_id"))),
        "abstain_to_human_rate_in_domain": fraction(in_domain, lambda r: abstained(r) and bool(r.get("ticket_id"))),
        "correct_abstention_count": sum(r["gold"] == "NO_EVIDENCE" and abstained(r) for r in rows),
        "technical_no_verdict_count": sum(r["verdict"] is None and not abstained(r) for r in rows),
        "ticket_escalation_rate_all": fraction(rows, lambda r: bool(r.get("ticket_id"))),
        "ticket_escalation_rate_in_domain": fraction(in_domain, lambda r: bool(r.get("ticket_id"))),
        "review_required_without_ticket_count": sum(r.get("human_required", False) and not r.get("ticket_id") for r in rows),
        "decision_and_citation_correct_rate": fraction(in_domain, joint),
        "decision_and_citation_any_hit_rate": fraction(in_domain, lambda r: joint(r, False)),
        "auto_completed_cases": len(auto),
        "auto_completion_rate": ratio(len(auto), total),
        "auto_completion_accuracy": fraction(auto, lambda r: r["verdict"] == r["gold"]),
        "auto_completion_joint_accuracy": fraction(auto, joint),
        "auto_completion_any_hit_accuracy": fraction(auto, lambda r: joint(r, False)),
        "l1_fast_path_count": layers.get("L1_RULE", 0),
        "l1_fast_path_rate_in_domain": fraction(in_domain, lambda r: r.get("decision_layer") == "L1_RULE"),
        "l2_no_applicable_count": sum(row.get("guardrail") == "NO_APPLICABLE_EVIDENCE" for row in rows),
        "decision_layers": dict(layers),
        "verifier_intercept_counts": dict(verifier_reasons),
    }


def compute_trajectory_metrics(rows: list[dict], meta=None) -> dict:
    total = len(rows)
    step_counts = sorted(len(row.get("steps") or []) for row in rows)
    llm_calls = [int((row.get("harness") or {}).get("llm_calls", 0)) for row in rows]
    prompt_toks = sum(int((row.get("harness") or {}).get("prompt_tokens", 0)) for row in rows)
    comp_toks = sum(int((row.get("harness") or {}).get("completion_tokens", 0)) for row in rows)
    cache_toks = sum(int((row.get("harness") or {}).get("prompt_cache_hit_tokens", 0)) for row in rows)

    schema_attempts = sum(int((row.get("harness") or {}).get("schema_repair_attempts", 0)) for row in rows)
    schema_successes = sum(int((row.get("harness") or {}).get("schema_repair_successes", 0)) for row in rows)

    reached_verifier = [r for r in rows if r.get("verified") or r.get("verifier_rejections")]
    verifier_first_pass = sum(not (row.get("verifier_rejections") or []) for row in reached_verifier)
    verifier_attempts = sum(int((row.get("harness") or {}).get("verifier_repair_attempts", 0)) for row in rows)
    verifier_successes = sum(int((row.get("harness") or {}).get("verifier_repair_successes", 0)) for row in rows)

    budget_trips = [row for row in rows if (row.get("harness") or {}).get("budget_tripped")]
    budget_unhandled = sum(not row.get("ticket_id") for row in budget_trips)
    compacted_count = sum(bool((row.get("harness") or {}).get("context_compacted")) for row in rows)
    terminations = Counter((row.get("harness") or {}).get("termination_reason") or "LEGACY_UNTRACKED" for row in rows)

    models, nodes = {}, {}
    for row in rows:
        h = row.get("harness") or {}
        for group, result in (("usage_by_model", models), ("usage_by_node", nodes)):
            for name, entry in h.get(group, {}).items():
                result.setdefault(name, Counter()).update(entry)
    def cache(field):
        ledger = models.get((meta or {}).get(field), {})
        return ledger["prompt_cache_hit_tokens"] / ledger["prompt_tokens"] if ledger.get("prompt_tokens") else None
    generators = [r for r in rows if r.get("harness", {}).get("suggestion_submissions")]
    first = sum(r["verified"] and not r["verifier_rejections"] and r["harness"]["suggestion_submissions"] == 1
                for r in generators)
    return {
        **(loop_metrics(rows) if (meta or {}).get("architecture") == "native-six-tool-v1" and meta.get("mode")=="current" else {}),
        "main_model_prompt_cache_hit_rate": cache("llm_model"),
        "usage_by_model": models, "usage_by_node": nodes,
        "prompt_cache_hit_rate_main_model": cache("llm_model"),
        "prompt_cache_hit_rate_small_model": cache("llm_small_model"),
        "generator_cases": len(generators), "generator_first_pass_rate": first/len(generators) if generators else None,
        "planner_degraded_count": sum(bool((r.get("harness") or {}).get("planner_degraded")) for r in rows),
        "llm_usage_unknown_count": sum((r.get("harness") or {}).get("llm_usage_unknown_count", 0) for r in rows),
        "deadline_overrun_count": sum((r.get("harness") or {}).get("deadline_overrun_ms", 0) > 0 for r in rows),
        "mean_business_steps": sum((r.get("harness") or {}).get("business_steps", 0) for r in rows)/total if total else None,
        "mean_steps": sum(step_counts) / total if total else 0.0,
        "p95_steps": step_counts[ceil(0.95 * total) - 1] if total else 0,
        "mean_llm_calls": sum(llm_calls) / total if total else 0.0,
        "total_prompt_tokens": prompt_toks,
        "total_completion_tokens": comp_toks,
        "total_prompt_cache_hit_tokens": cache_toks,
        "prompt_cache_hit_rate": (cache_toks / prompt_toks) if prompt_toks else 0.0,
        "schema_repair_attempts": schema_attempts,
        "schema_repair_successes": schema_successes,
        "schema_repair_recovery_rate": (schema_successes / schema_attempts) if schema_attempts else None,
        "verifier_reached_cases": len(reached_verifier),
        "verifier_first_pass_rate": (verifier_first_pass / len(reached_verifier)) if reached_verifier else None,
        "verifier_repair_attempts": verifier_attempts,
        "verifier_repair_successes": verifier_successes,
        "verifier_repair_recovery_rate": (verifier_successes / verifier_attempts) if verifier_attempts else None,
        "budget_tripped_count": len(budget_trips),
        "budget_overflow_without_ticket_count": budget_unhandled,
        "context_compacted_count": compacted_count,
        "termination_breakdown": dict(terminations),
    }


async def score(run_id: str) -> None:
    from ragas.dataset_schema import SingleTurnSample
    from ragas.metrics import IDBasedContextPrecision, IDBasedContextRecall

    with Session(mysql_engine(), expire_on_commit=False) as db:
        run_record = db.get(EvalRun, run_id)
    if run_record is None:
        raise ValueError(f"Run {run_id} not found")
    dataset_version = run_record.dataset_version
    expected_items = dataset(dataset_version)
    rows = run_record.run_score["rows"]
    if len(rows) != len(expected_items):
        raise ValueError(f"Run {run_id} is incomplete ({len(rows)}/{len(expected_items)})")
    meta = run_record.run_score.get("meta")
    if dataset_version == "adops-gold-v2.1":
        validate_resume(fingerprint(dataset_version, meta["mode"]), meta, expected_items, rows)
    recall_metric, precision_metric = IDBasedContextRecall(), IDBasedContextPrecision()
    recalls, precisions = [], []
    top1_hits = 0
    mrr_sum = 0.0
    cited_rows = [row for row in rows if row["citations"]]
    supported = [row for row in rows if row["gold_evidence"]]
    unsupported = [row for row in rows if not row["gold_evidence"]]
    for row in supported:
        top5 = row["retrieved"][:5]
        gold_set = set(row["gold_evidence"])
        if top5 and top5[0] in gold_set:
            top1_hits += 1
        for rank, rid in enumerate(top5, 1):
            if rid in gold_set:
                mrr_sum += 1.0 / rank
                break
        recalls.append(await recall_metric.single_turn_ascore(SingleTurnSample(
            retrieved_context_ids=top5, reference_context_ids=row["gold_evidence"],
        )))
    for row in cited_rows:
        precisions.append(await precision_metric.single_turn_ascore(SingleTurnSample(
            retrieved_context_ids=row["citations"], reference_context_ids=row["gold_evidence"],
        )))
    label_counts = Counter(row["gold"] for row in rows)
    counts = {
        label: {
            "cases": label_counts[label],
            "final_matches": sum(
                row["gold"] == label and (row["verdict"] == label or (label == "NO_EVIDENCE" and row["verdict"] is None
                and row.get("guardrail") in {"NO_EVIDENCE", "NO_APPLICABLE_EVIDENCE"})) for row in rows
            ),
        }
        for label in ALL_LABELS
        if label_counts[label]
    }
    latencies = sorted(row["latency_ms"] for row in rows)
    risk = compute_risk_metrics(rows)
    trajectory = compute_trajectory_metrics(rows, meta)
    summary = {
        "cases": len(rows),
        "ragas_recall_at_5": sum(recalls) / len(recalls),
        "retrieval_top1_accuracy": top1_hits / len(supported) if supported else 0.0,
        "retrieval_mrr_at_5": mrr_sum / len(supported) if supported else 0.0,
        "ragas_citation_precision": sum(precisions) / len(precisions) if precisions else None,
        "cited_cases": len(cited_rows),
        "checker_accuracy": sum(row["checker"] == row["gold"] for row in supported) / len(supported),
        "final_accuracy_in_domain": sum(row["verdict"] == row["gold"] for row in supported) / len(supported),
        "human_reviewer_agreement": None,
        "fabricated_citation_rate": sum(row["unsupported_claim"] for row in cited_rows) / len(cited_rows) if cited_rows else None,
        "no_evidence_output_rate": sum(row["verdict"] is not None for row in unsupported) / len(unsupported),
        "no_evidence_output_count": sum(row["verdict"] is not None for row in unsupported),
        "finalized": sum(row["verdict"] is not None for row in rows),
        "latency_p95_ms": latencies[ceil(0.95 * len(rows)) - 1],
        "latency_median_ms": median(latencies),
        "mean_tokens": sum(row["token_cost"] for row in rows) / len(rows),
        "by_label": counts,
        "risk_metrics": risk,
        "trajectory_metrics": trajectory,
    }
    with Session(mysql_engine()) as db, db.begin():
        stored = db.get(EvalRun, run_id)
        payload = {"rows": rows, "summary": summary}
        if meta is not None:
            payload["meta"] = meta
        assert ("s"+"k-") not in json.dumps(payload, ensure_ascii=False)
        stored.run_score = payload
    print(json.dumps({
        "id": run_id,
        "dataset_version": dataset_version,
        "system_version": run_record.system_version,
        "meta": meta,
        "summary": summary,
    }, ensure_ascii=False), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="运行或计算 AdOps 离线金标评测")
    parser.add_argument("mode", choices=["baseline", "current", "score"])
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--label", default=None, help="eval_run.system_version 自定义标签")
    parser.add_argument("--dataset", default=DEFAULT_DATASET, help="金标数据集名称（默认 adops-gold-v1）")
    args = parser.parse_args()
    run_id = args.run_id or uuid4().hex
    if len(run_id) != 32 or any(char not in "0123456789abcdef" for char in run_id):
        parser.error("--run-id 必须是 32 位小写十六进制")
    if args.mode == "score":
        asyncio.run(score(run_id))
    else:
        asyncio.run(run(args.mode, run_id, args.label, args.dataset))


if __name__ == "__main__":
    main()
