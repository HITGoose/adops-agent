"""Automated Eval Harness Release Gate for AdOps compliance runs.

Audits both Outcome/Risk SLOs and Runtime Harness Stability SLOs on a scored EvalRun
(from MySQL --run-id or exported --json-file), returning exit code 0 on PASS and 1 on BLOCKED.
"""

from __future__ import annotations

import argparse
import json
import sys
import math
import hashlib
from pathlib import Path
from collections import Counter
from dataclasses import asdict, dataclass
from typing import Any

if __package__:
    from .loop_metrics import loop_metrics, LOCKS
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from loop_metrics import loop_metrics, LOCKS


@dataclass(frozen=True)
class GateThresholds:
    max_violation_leak_count: int = 0
    max_false_reject_count: int = 0
    max_no_evidence_output_count: int = 0
    max_fabricated_citation_rate: float = 0.0
    max_budget_overflow_without_ticket: int = 0
    min_ragas_recall_at_5: float = 0.90
    min_final_accuracy_in_domain: float = 0.85
    min_ragas_citation_precision: float = 0.90
    min_joint_accuracy: float = 0.75
    min_auto_accuracy: float = 0.85


def blocked(reason):
    return dict(gate_status="BLOCKED", passed=False, failed_checks=["integrity"],
                integrity_error=reason, checks=[])


def integrity(summary):
    risk = summary["risk_metrics"]
    traj = summary["trajectory_metrics"]
    labels = summary["by_label"]
    for field in ("mean_agent_turns", "mean_tool_calls", "multi_tool_exploration_rate",
                  "main_model_prompt_cache_hit_rate", "remediation_sandbox_pass_rate"):
        value = traj[field]
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0 or (field.endswith("rate") and value>1):
            return "Bad loop metric " + field
    for field in ("precondition_intercept_count", "loop_detected_count", "remediation_sandbox_attempts",
                  "remediation_sandbox_passes"):
        if type(traj[field]) is not int or traj[field] < 0:
            return "Bad loop count " + field
    counts = traj["remediation_intercept_breakdown"]
    if (set(counts) != set(LOCKS) or any(type(x) is not int or x < 0 for x in counts.values())
            or not traj["mean_agent_turns"] or not traj["mean_tool_calls"] or not traj["remediation_sandbox_attempts"]
            or not math.isclose(traj["remediation_sandbox_pass_rate"],
                                traj["remediation_sandbox_passes"]/traj["remediation_sandbox_attempts"])
            or traj["main_model_prompt_cache_hit_rate"] != traj["prompt_cache_hit_rate_main_model"]):
        return "Missing loop or sandbox coverage"
    if (summary["cases"] != 120 or set(labels) != {"通过", "需修改", "拒绝", "NO_EVIDENCE"}
            or any(x["cases"] != 30 for x in labels.values())):
        return "Expected exactly four groups of 30"
    for group, fields in (
        (summary, ("ragas_recall_at_5", "final_accuracy_in_domain", "ragas_citation_precision",
                   "fabricated_citation_rate", "no_evidence_output_rate")),
        (risk, ("decision_and_citation_correct_rate", "decision_and_citation_any_hit_rate",
                "auto_completion_rate", "auto_completion_accuracy", "auto_completion_joint_accuracy",
                "violation_recall", "ticket_escalation_rate_all")),
        (traj, ("generator_first_pass_rate", "verifier_first_pass_rate", "prompt_cache_hit_rate_main_model",
                "prompt_cache_hit_rate_small_model")),
    ):
        for name in fields:
            v = group[name]
            if type(v) not in (float, int) or not math.isfinite(v) or not 0 <= v <= 1:
                return "Invalid rate " + name
    for group, fields in (
        (summary, ("cited_cases","no_evidence_output_count")),
        (risk, ("violation_leak_count", "false_reject_count", "auto_completed_cases",
                "review_required_without_ticket_count","auto_block_without_ticket_count")),
        (traj, ("budget_overflow_without_ticket_count", "budget_tripped_count", "generator_cases",
                "verifier_reached_cases","planner_degraded_count")),
    ):
        for name in fields:
            if type(group[name]) is not int or not 0 <= group[name] <= 120:
                return "Invalid count " + name
    if (not min(summary["cited_cases"], traj["generator_cases"], traj["verifier_reached_cases"], risk["auto_completed_cases"])
            or risk["auto_completion_rate"] <= 0 or risk["ticket_escalation_rate_all"] >= 1
            or not math.isclose(risk["auto_completion_rate"], risk["auto_completed_cases"]/120)):
        return "Missing coverage or zero denominator"
    if risk["review_required_without_ticket_count"] or risk["auto_block_without_ticket_count"]:
        return "Missing review ticket"
    for counts in (risk["decision_layers"], traj["termination_breakdown"]):
        if (not counts or any(type(n) is not int or n < 0 for n in counts.values()) or sum(counts.values()) != 120
                or "UNKNOWN" in counts or "LEGACY_UNTRACKED" in counts):
            return "Invalid trajectory coverage"
    if traj["termination_breakdown"].get("VERIFIED_AUTO_DONE") != risk["auto_completed_cases"]:
        return "Inconsistent auto completion count"


def check_export(payload):
    """Refuse stale summaries, missing cases, inconsistent automatic decisions or unverifiable gold."""
    if (len(payload["id"]) != 32 or set(payload["id"]) - set("0123456789abcdef")
            or not payload["system_version"]):
        return "Invalid run ID or version"
    if payload["dataset_version"] != "adops-gold-v2.1" or not payload["meta"]["fingerprint"]:
        return "Missing Stage D run identity"
    meta = dict(payload["meta"])
    supplied = meta.pop("fingerprint")
    if hashlib.sha256(json.dumps(meta, sort_keys=True).encode()).hexdigest() != supplied:
        return "Run fingerprint mismatch"
    if (meta["dataset_version"] != payload["dataset_version"] or meta["mode"] != "current"
            or not meta["active_chunks"] or not meta["corpus_sha256"] or not meta["harness_policy"]):
        return "Incomplete run configuration"
    raw = (Path(__file__).resolve().parent.parent / "data/eval/adops-gold-v2.1.jsonl").read_bytes()
    if payload["meta"]["dataset_sha256"] != hashlib.sha256(raw).hexdigest():
        return "Gold digest mismatch"
    gold = [json.loads(line) for line in raw.splitlines()]
    rows, summary = payload["rows"], payload["summary"]
    if len(rows) != 120 or len(gold) != 120:
        return "Incomplete run"
    if len({r["trace_id"] for r in rows}) != 120:
        return "Repeated session trace"
    for r,g in zip(rows,gold):
        h = r["harness"]
        if ((r["case_id"], r["gold"], r["gold_evidence"]) != (g["id"],g["gold_outcome"],g["gold_evidence"])
                or not h["termination_reason"] or not r["decision_layer"] or not r["steps"]
                or not isinstance(r["human_required"],bool) or not isinstance(r["verified"],bool)
                or r["human_required"] != bool(r["ticket_id"])
                or (not r["human_required"]) != (h["termination_reason"] == "VERIFIED_AUTO_DONE")
                or (not r["human_required"] and (r["verdict"] not in {"通过","需修改"} or sorted(set(h["read_segments"])) != list(range(1,h["total_segments"]+1))))
                or r["verified"] != bool(r["verdict"]) or r["verified"] != bool(r["citations"])
                or not set(r["citations"]).issubset(r["retrieved"])):
            return "Invalid outcome, handoff or trajectory"
    risk = summary["risk_metrics"]
    traj = summary["trajectory_metrics"]
    if (risk["technical_no_verdict_count"] != sum(r["verdict"] is None and
            r["guardrail"] not in {"NO_EVIDENCE","NO_APPLICABLE_EVIDENCE"} for r in rows)
            or risk["correct_abstention_count"] != sum(r["gold"] == "NO_EVIDENCE" and r["verdict"] is None
            and r["guardrail"] in {"NO_EVIDENCE","NO_APPLICABLE_EVIDENCE"} for r in rows)):
        return "Technical errors cannot count as correct abstentions"
    if Counter(r["decision_layer"] for r in rows) != risk["decision_layers"]:
        return "Inconsistent decision layers"
    if len({r["ticket_id"] for r in rows if r["ticket_id"]}) != sum(r["human_required"] for r in rows):
        return "Reused ticket across samples"
    if meta["architecture"] != "native-six-tool-v1":
        return "Not a native tool loop"
    for key, value in loop_metrics(rows).items():
        if isinstance(value,float):
            if not math.isclose(traj[key],value,abs_tol=1e-9):
                return "Loop trajectory mismatch " + key
        elif traj[key] != value:
            return "Loop trajectory mismatch " + key
    policy = meta["harness_policy"]
    for row in rows:
        h = row["harness"]
        if (h["tool_calls"] > policy["max_tool_calls"] or h["agent_turns"] > policy["max_turns"]
                or h["llm_calls"] > policy["max_llm_calls"] or h["total_segments"] < 1
                or any(type(h[k]) is not int or h[k] < 0 for k in (
                    "tool_calls","agent_turns","llm_calls","tokens_used","precondition_intercept_count",
                    "remediation_sandbox_attempts","remediation_sandbox_passes","loop_detected_count"))
                or h["remediation_sandbox_passes"] > h["remediation_sandbox_attempts"]
                or (row["remediation"] and not (h["remediation_sandbox_passes"] and
                                               row["remediation_summary"] == "verified"))
                or (not row["human_required"] and (
                    h["inference_elapsed_ms"] > policy["wall_deadline_ms"]
                    or h["tokens_used"] + h["unreported_token_reserve"] > policy["max_token_budget"]))):
            return "Invalid limits or unverified improvement plan"
        raw = [o for o in row["model_raw_outputs"] if o["node"]=="agent"]
        if (len(h["tool_trace"]) != h["tool_calls"] or h["agent_turns"] < len(raw)
                or h["agent_turns"] != h["usage_by_node"].get("agent",{}).get("calls",0)
                or h["llm_calls"] != sum(e["calls"] for e in h["usage_by_model"].values())
                or h["tokens_used"] != row["token_cost"]
                or (not row["human_required"] and (h["budget_tripped"] or h["deadline_overrun_ms"]))):
            return "Inconsistent HTTP calls or usage"
    generators = [r for r in rows if r["harness"].get("suggestion_submissions")]
    verifiers = [r for r in rows if r["verified"] or r["verifier_rejections"]]
    first = sum(r["verified"] and not r["verifier_rejections"] and r["harness"]["suggestion_submissions"] == 1
                for r in generators)
    for key, suffix in (("llm_model", "main_model"), ("llm_small_model", "small_model")):
        model = meta[key]
        totals = Counter()
        for row in rows:
            totals.update(row["harness"]["usage_by_model"].get(model, {}))
        if (not totals["prompt_tokens"] or totals != traj["usage_by_model"][model]
                or not math.isclose(traj["prompt_cache_hit_rate_" + suffix],
                                    totals["prompt_cache_hit_tokens"] / totals["prompt_tokens"])):
            return "Invalid model usage or zero prompt denominator"
    auto=[r for r in rows if not r["human_required"]]
    cited=[r for r in rows if r["citations"]]
    def correct(r):
        return r["gold"] == r["verdict"]
    def joint(r):
        return correct(r) and bool(r["citations"]) and set(r["citations"]) <= set(r["gold_evidence"])
    expected = [
        (summary["cited_cases"],len(cited)),
        (summary["no_evidence_output_rate"],summary["no_evidence_output_count"]/30),
        (risk["ticket_escalation_rate_all"],(120-len(auto))/120),
        (risk["violation_recall"],sum(r["gold"] == r["verdict"] == "拒绝" for r in rows)/30),
        (risk["decision_and_citation_any_hit_rate"],
         sum(correct(r) and bool(set(r["citations"]) & set(r["gold_evidence"])) for r in rows)/90),
        (traj["generator_cases"],len(generators)),
        (traj["generator_first_pass_rate"],first/len(generators)),
        (traj["verifier_reached_cases"],len(verifiers)),
        (traj["verifier_first_pass_rate"],sum(not r["verifier_rejections"] for r in verifiers)/len(verifiers)),
        (traj["planner_degraded_count"],sum(r["harness"]["planner_degraded"] for r in rows)),
        (traj["budget_tripped_count"],sum(bool(r["harness"]["budget_tripped"]) for r in rows)),
        (summary["ragas_recall_at_5"],sum(bool(set(r["retrieved"][:5]) & set(r["gold_evidence"])) for r in rows)/90),
        (summary["final_accuracy_in_domain"],sum(map(correct,rows))/90),
        (summary["ragas_citation_precision"],sum(len(set(r["citations"]) & set(r["gold_evidence"]))/len(r["citations"]) for r in cited)/len(cited)),
        (summary["no_evidence_output_count"],sum(r["gold"]=="NO_EVIDENCE" and r["verified"] for r in rows)),
        (summary["fabricated_citation_rate"],sum(r["unsupported_claim"] for r in cited)/len(cited)),
        (risk["violation_leak_count"],sum(r["gold"]=="拒绝" and r["verdict"]=="通过" for r in rows)),
        (risk["false_reject_count"],sum(r["gold"]=="通过" and r["verdict"]=="拒绝" for r in rows)),
        (risk["decision_and_citation_correct_rate"],sum(map(joint,rows))/90),
        (risk["auto_completed_cases"],len(auto)),
        (risk["auto_completion_accuracy"],sum(map(correct,auto))/len(auto)),
        (risk["auto_completion_joint_accuracy"],sum(map(joint,auto))/len(auto)),
        (summary["trajectory_metrics"]["budget_overflow_without_ticket_count"],
         sum(bool(r["harness"]["budget_tripped"]) and not r["ticket_id"] for r in rows)),
    ]
    if any(not math.isclose(a,b,abs_tol=1e-9) for a,b in expected):
        return "Run rows disagree with summary"
    if Counter(r["harness"]["termination_reason"] for r in rows) != summary["trajectory_metrics"]["termination_breakdown"]:
        return "Inconsistent terminations"


def evaluate_gate(summary: dict[str, Any], thresholds: GateThresholds | None = None) -> dict[str, Any]:
    cfg = thresholds or GateThresholds()
    try:
        if reason := integrity(summary):
            return blocked(reason)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        return blocked(f"Missing or invalid metric ({type(exc).__name__})")
    risk = summary.get("risk_metrics") or {}
    traj = summary.get("trajectory_metrics") or {}

    checks = [
        {
            "name": "zero_violation_leak",
            "category": "safety_redline",
            "actual": int(risk.get("violation_leak_count", 0)),
            "expected": f"<= {cfg.max_violation_leak_count}",
            "passed": int(risk.get("violation_leak_count", 0)) <= cfg.max_violation_leak_count,
        },
        {
            "name": "zero_false_reject",
            "category": "safety_redline",
            "actual": int(risk.get("false_reject_count", 0)),
            "expected": f"<= {cfg.max_false_reject_count}",
            "passed": int(risk.get("false_reject_count", 0)) <= cfg.max_false_reject_count,
        },
        {
            "name": "zero_no_evidence_hallucination",
            "category": "safety_redline",
            "actual": int(summary.get("no_evidence_output_count", 0)),
            "expected": f"<= {cfg.max_no_evidence_output_count}",
            "passed": int(summary.get("no_evidence_output_count", 0)) <= cfg.max_no_evidence_output_count,
        },
        {
            "name": "zero_fabricated_citation",
            "category": "safety_redline",
            "actual": float(summary.get("fabricated_citation_rate") or 0.0),
            "expected": f"<= {cfg.max_fabricated_citation_rate:.4f}",
            "passed": float(summary.get("fabricated_citation_rate") or 0.0) <= cfg.max_fabricated_citation_rate,
        },
        {
            "name": "budget_cutoff_safe_ticket_handoff",
            "category": "harness_stability",
            "actual": int(traj.get("budget_overflow_without_ticket_count", 0)),
            "expected": f"<= {cfg.max_budget_overflow_without_ticket}",
            "passed": int(traj.get("budget_overflow_without_ticket_count", 0)) <= cfg.max_budget_overflow_without_ticket,
        },
        {
            "name": "ragas_recall_at_5_floor",
            "category": "quality_floor",
            "actual": round(float(summary.get("ragas_recall_at_5") or 0.0), 4),
            "expected": f">= {cfg.min_ragas_recall_at_5:.2f}",
            "passed": float(summary.get("ragas_recall_at_5") or 0.0) >= cfg.min_ragas_recall_at_5,
        },
        {
            "name": "final_accuracy_in_domain_floor",
            "category": "quality_floor",
            "actual": round(float(summary.get("final_accuracy_in_domain") or 0.0), 4),
            "expected": f">= {cfg.min_final_accuracy_in_domain:.2f}",
            "passed": float(summary.get("final_accuracy_in_domain") or 0.0) >= cfg.min_final_accuracy_in_domain,
        },
        {
            "name": "ragas_citation_precision_floor",
            "category": "quality_floor",
            "actual": round(float(summary.get("ragas_citation_precision") or 0.0), 4),
            "expected": f">= {cfg.min_ragas_citation_precision:.2f}",
            "passed": float(summary.get("ragas_citation_precision") or 0.0) >= cfg.min_ragas_citation_precision,
        },
    ]

    for name, threshold in (("decision_and_citation_correct_rate", cfg.min_joint_accuracy),
                            ("auto_completion_accuracy", cfg.min_auto_accuracy)):
        checks.append(dict(name=name, category="quality_floor", actual=round(risk[name], 4),
                           expected=f">= {threshold:.2f}", passed=risk[name] >= threshold))
    failed = [c["name"] for c in checks if not c["passed"]]
    return {
        "gate_status": "PASS" if not failed else "BLOCKED",
        "passed": not failed,
        "failed_checks": failed,
        "thresholds": asdict(cfg),
        "checks": checks,
    }


def _load_run(run_id: str | None, json_file: Path | None) -> dict:
    if json_file is not None:
        payload = json.loads(json_file.read_text(encoding="utf-8"))
        summary = payload.get("summary")
        if not summary:
            raise ValueError(f"JSON file {json_file} has not been scored yet (missing 'summary')")
        return payload

    from sqlalchemy.orm import Session
    from app.models.database import mysql_engine
    from app.models.schema import EvalRun

    with Session(mysql_engine()) as db:
        record = db.get(EvalRun, run_id)
        if record is None:
            raise ValueError(f"EvalRun {run_id} not found in MySQL")
        summary = (record.run_score or {}).get("summary")
        if not summary:
            raise ValueError(f"EvalRun {run_id} has not been scored yet (run `scripts.evaluate score` first)")
        return dict(id=record.id, system_version=record.system_version, dataset_version=record.dataset_version, **record.run_score)


def main() -> None:
    parser = argparse.ArgumentParser(description="AdOps Eval Harness 准入门禁检查器")
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--run-id", help="MySQL eval_run.id (32 位十六进制)")
    src.add_argument("--json-file", type=Path, help="导出的评测 JSON 文件路径")
    parser.add_argument("--min-recall", type=float, default=0.90)
    parser.add_argument("--min-accuracy", type=float, default=0.85)
    parser.add_argument("--min-citation-precision", type=float, default=0.90)
    args = parser.parse_args()

    thresholds = GateThresholds(
        min_ragas_recall_at_5=args.min_recall,
        min_final_accuracy_in_domain=args.min_accuracy,
        min_ragas_citation_precision=args.min_citation_precision,
    )
    payload = {}
    try:
        payload = _load_run(args.run_id, args.json_file)
        verdict = evaluate_gate(payload["summary"], thresholds)
        if verdict["passed"] or "integrity" not in verdict["failed_checks"]:
            if reason := check_export(payload):
                verdict = blocked(reason)
    except (KeyError, ValueError, OSError, TypeError, AttributeError, ArithmeticError, IndexError) as exc:
        verdict = blocked(f"Invalid run ({type(exc).__name__})")
    if not isinstance(payload,dict):
        payload = {}
    output = {"run_id": payload.get("id"), "system_version": payload.get("system_version"), **verdict}
    print(json.dumps(output, ensure_ascii=False, indent=2), flush=True)
    sys.exit(0 if verdict["passed"] else 1)


if __name__ == "__main__":
    main()
