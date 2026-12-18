"""Stage D metrics computed from observed native turns, never inferred from expected routes."""
from collections import Counter
from statistics import mean

LOCKS = ("REMEDIATION_BLOCKED_CONTRABAND", "REMEDIATION_FABRICATED_FACT",
         "REMEDIATION_SECONDARY_VIOLATION", "REMEDIATION_FIDELITY")


def loop_metrics(rows):
    hs = [r["harness"] for r in rows]
    calls = [h["tool_trace"] for h in hs]
    summaries = Counter(t["name"] for trace in calls for t in trace)
    attempts = sum(h["remediation_sandbox_attempts"] for h in hs)
    passed = sum(h["remediation_sandbox_passes"] for h in hs)
    breakdown = Counter({k: 0 for k in LOCKS})
    for h in hs:
        breakdown.update(h["remediation_intercept_breakdown"])
    exploratory = {"search_ad_policy", "get_policy_clause", "query_similar_cases", "read_creative_segment"}
    def explored(trace):
        return sum(t["name"] in exploratory and t["result"] in {"OK", "NO_EVIDENCE"}
                   for t in trace) >= 2
    return dict(
        mean_agent_turns=mean(h["agent_turns"] for h in hs),
        mean_tool_calls=mean(h["tool_calls"] for h in hs),
        multi_tool_exploration_rate=mean(int(explored(trace)) for trace in calls),
        multi_tool_distinct_rate=mean(int(len({t["name"] for t in trace} & exploratory)>=2) for trace in calls),
        tool_counts=dict(summaries), remediation_sandbox_attempts=attempts,
        remediation_sandbox_passes=passed, remediation_sandbox_pass_rate=passed/attempts if attempts else None,
        remediation_intercept_breakdown=dict(breakdown),
        precondition_intercept_count=sum(h["precondition_intercept_count"] for h in hs),
        loop_detected_count=sum(h["loop_detected_count"] for h in hs),
        loop_preempted_cases=sum(h["termination_reason"]=="LOOP_DETECTED_PREEMPTED" for h in hs),
        protocol_corrections=sum(h["protocol_corrections"] for h in hs),
        folded_observations=sum(h["observations_folded"] for h in hs),
        snapshot_confirmed_count=sum(bool((h.get("context_meta") or {}).get("offloaded_to_snapshot")) for h in hs),
        remediation_published_count=sum(bool(r.get("remediation")) for r in rows),
    )
