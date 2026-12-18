"""Runtime Harness control plane for AdOps compliance agent.

Provides:
1. Explicit execution budgets (steps, LLM calls, token budget, wall-clock deadline).
2. Deterministic diagnostic feedback builders for Schema Repair and L3 Verifier Repair.
3. Context window budgeting & sentence-indexed compaction (paired with snapshot:// disk offload).
4. Structured TerminationReason classification & trajectory telemetry aggregation.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass
from enum import StrEnum
from time import perf_counter
from typing import Any

from pydantic import ValidationError

from app.models.policy_index import terms

RISK_SIGNAL_RE = re.compile(
    r"包过|保过|必过|承诺|上岸|拿证|退费|保本|保息|无风险|稳赚|根治|治愈率|有效率|消炎|杀菌|替代母乳|"
    r"国家级|最高级|最佳|第一|特供|原价|五折|腰斩|抽奖|好评返现|食品级|可食用|"
    r"专利|赠|广告|自动续费|户口|升学|升值|分钟"
)


class TerminationReason(StrEnum):
    LOOP_DETECTED_PREEMPTED = "LOOP_DETECTED_PREEMPTED"
    BUDGET_EXCEEDED_TURNS = "BUDGET_EXCEEDED_TURNS"
    BUDGET_EXCEEDED_TOOL_CALLS = "BUDGET_EXCEEDED_TOOL_CALLS"
    AGENT_ESCALATED = "AGENT_ESCALATED"
    VERIFIED_AUTO_DONE = "VERIFIED_AUTO_DONE"
    VERIFIED_MANUAL_REVIEW = "VERIFIED_MANUAL_REVIEW"
    CONTEXT_UNAVAILABLE = "CONTEXT_UNAVAILABLE"
    TOOL_BLOCKED = "TOOL_BLOCKED"
    EVIDENCE_CONFLICT = "EVIDENCE_CONFLICT"
    ABSTAINED_NO_EVIDENCE = "ABSTAINED_NO_EVIDENCE"
    ABSTAINED_NO_APPLICABLE_EVIDENCE = "ABSTAINED_NO_APPLICABLE_EVIDENCE"
    REPAIR_EXHAUSTED_SCHEMA = "REPAIR_EXHAUSTED_SCHEMA"
    REPAIR_EXHAUSTED_VERIFIER = "REPAIR_EXHAUSTED_VERIFIER"
    BUDGET_EXCEEDED_STEPS = "BUDGET_EXCEEDED_STEPS"
    BUDGET_EXCEEDED_LLM_CALLS = "BUDGET_EXCEEDED_LLM_CALLS"
    BUDGET_EXCEEDED_TOKENS = "BUDGET_EXCEEDED_TOKENS"
    DEADLINE_EXCEEDED = "DEADLINE_EXCEEDED"
    DEPENDENCY_DEGRADED = "DEPENDENCY_DEGRADED"


@dataclass(frozen=True)
class HarnessPolicy:
    max_steps: int = 28
    max_turns: int = 7
    max_tool_calls: int = 10
    max_duplicate_calls: int = 2
    max_llm_calls: int = 9
    max_token_budget: int = 18000
    wall_deadline_ms: int = 45000
    handoff_reserve_ms: int = 5000
    max_context_chars: int = 2400
    max_retrieval_retries: int = 1
    max_schema_repairs: int = 1
    max_verifier_repairs: int = 1
    diagnostic_repair: bool = True

    def __post_init__(self):
        if self.max_context_chars < 1 or self.handoff_reserve_ms < 1:
            raise ValueError("Context and handoff reserve must be positive")
        if any(v < 0 for v in asdict(self).values()):
            raise ValueError("Budget limits must be nonnegative")

    @classmethod
    def from_env(cls) -> HarnessPolicy:
        def _int(name: str, default: int) -> int:
            raw = os.getenv(name)
            return int(raw) if raw is not None and raw.strip() != "" else default

        diag_raw = os.getenv("HARNESS_DIAGNOSTIC_REPAIR", "1").strip().lower()
        return cls(
            max_steps=_int("HARNESS_MAX_STEPS", 28),
            max_turns=_int("HARNESS_MAX_TURNS", 7),
            max_tool_calls=_int("HARNESS_MAX_TOOL_CALLS", 10),
            max_duplicate_calls=_int("HARNESS_MAX_DUPLICATE_CALLS", 2),
            max_llm_calls=_int("HARNESS_MAX_LLM_CALLS", 9),
            max_token_budget=_int("HARNESS_MAX_TOKEN_BUDGET", 18000),
            wall_deadline_ms=_int("HARNESS_WALL_DEADLINE_MS", 45000),
            handoff_reserve_ms=_int("HARNESS_HANDOFF_RESERVE_MS", 5000),
            max_context_chars=_int("HARNESS_MAX_CONTEXT_CHARS", 2400),
            max_retrieval_retries=_int("HARNESS_MAX_RETRIEVAL_RETRIES", 1),
            max_schema_repairs=_int("HARNESS_MAX_SCHEMA_REPAIRS", 1),
            max_verifier_repairs=_int("HARNESS_MAX_VERIFIER_REPAIRS", 1),
            diagnostic_repair=diag_raw not in {"0", "false", "no", "off"},
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def initial_harness_state(policy: HarnessPolicy) -> dict[str, Any]:
    now = perf_counter()
    return {
        "started_at": now,
        "inference_deadline_at": now + policy.wall_deadline_ms / 1000,
        "planner_degraded": False,
        "failed_node": None,
        "degraded_reason": None,
        "usage_by_model": {},
        "usage_by_node": {},
        "llm_usage_unknown_count": 0,
        "unreported_token_reserve": 0,
        "policy": policy.to_dict(),
        "agent_turns": 0, "tool_calls": 0, "tool_trace": [], "observations_folded": 0,
        "remediation_sandbox_attempts": 0, "remediation_sandbox_passes": 0,
        "remediation_intercept_breakdown": {}, "precondition_intercept_count": 0,
        "loop_detected_count": 0, "protocol_corrections": 0,
        "llm_calls": 0,
        "tokens_used": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "prompt_cache_hit_tokens": 0,
        "schema_repair_attempts": 0,
        "schema_repair_successes": 0,
        "verifier_repair_attempts": 0,
        "verifier_repair_successes": 0,
        "context_compacted": False,
        "context_meta": None,
        "budget_tripped": None,
        "termination_reason": None,
    }


def elapsed_ms(state: dict[str, Any]) -> int:
    h = state.get("harness") or {}
    started = h.get("started_at")
    if started is None:
        return 0
    return max(0, round((perf_counter() - float(started)) * 1000))


def check_budget(
    state: dict[str, Any],
    policy: HarnessPolicy,
    *,
    needs_llm: bool = False,
) -> tuple[str, str] | None:
    """Return (guardrail_code, termination_reason) when any execution budget is exhausted."""
    h = state.get("harness") or {}
    if h.get("budget_tripped"):
        return ("DEADLINE_EXCEEDED" if h["budget_tripped"] == TerminationReason.DEADLINE_EXCEEDED.value else "BUDGET_EXCEEDED"), h["budget_tripped"]

    if perf_counter() >= h.get("inference_deadline_at", float("inf")):
        return "DEADLINE_EXCEEDED", TerminationReason.DEADLINE_EXCEEDED.value

    if business_steps(state) >= policy.max_steps:
        return "BUDGET_EXCEEDED", TerminationReason.BUDGET_EXCEEDED_STEPS.value
    if needs_llm and h.get("llm_calls", 0) >= policy.max_llm_calls:
        return "BUDGET_EXCEEDED", TerminationReason.BUDGET_EXCEEDED_LLM_CALLS.value
    if needs_llm and spent(h) >= policy.max_token_budget:
        return "BUDGET_EXCEEDED", TerminationReason.BUDGET_EXCEEDED_TOKENS.value
    return None


def business_steps(state):
    return sum(n not in {"finish", "queue_review"} for n in state.get("steps", []))


def spent(h):
    return h.get("tokens_used", 0) + h.get("unreported_token_reserve", 0)


def check_exit(state, policy):
    h = state["harness"]
    if h.get("budget_tripped"):
        return h["budget_tripped"]
    if perf_counter() >= h["inference_deadline_at"]:
        return TerminationReason.DEADLINE_EXCEEDED.value
    if h["agent_turns"] > policy.max_turns:
        return TerminationReason.BUDGET_EXCEEDED_TURNS.value
    if h["tool_calls"] > policy.max_tool_calls:
        return TerminationReason.BUDGET_EXCEEDED_TOOL_CALLS.value
    if spent(h) > policy.max_token_budget:
        return TerminationReason.BUDGET_EXCEEDED_TOKENS.value
    if h["llm_calls"] > policy.max_llm_calls:
        return TerminationReason.BUDGET_EXCEEDED_LLM_CALLS.value
    if business_steps(state) > policy.max_steps:
        return TerminationReason.BUDGET_EXCEEDED_STEPS.value
    return None


class BudgetExceeded(Exception):
    def __init__(self, reason, meta=None):
        super().__init__(reason)
        self.reason = str(reason)
        self.meta = meta or {}


def remaining_timeout_seconds(state, policy, configured_timeout):
    h = state["harness"]
    remaining = min(configured_timeout, h["inference_deadline_at"] - perf_counter())
    if remaining <= 0:
        raise BudgetExceeded(TerminationReason.DEADLINE_EXCEEDED)
    return remaining


class BudgetTracker:
    """One structured call. Commit its deltas exactly once at the node boundary."""
    def __init__(self, state, policy):
        self.state = state
        self.policy = policy
        self.meta = dict(attempts=0, total_tokens=0, prompt_tokens=0, completion_tokens=0,
                         prompt_cache_hit_tokens=0, llm_usage_unknown_count=0,
                         unreported_token_reserve=0, schema_repair_attempted=False,
                         schema_repair_succeeded=False, schema_retries=0, modes=[])
        self.reservation = 0

    @staticmethod
    def estimate_prompt(request):
        estimate = 8
        blocks = [json.dumps(m, ensure_ascii=False) if request.get("tools") else m["content"] for m in request["messages"]]
        if request.get("tools"):
            blocks.append(json.dumps(request["tools"], ensure_ascii=False))
        for content in blocks:
            ascii_chars = sum(c.isascii() for c in content)
            estimate += 6 + len(content) - ascii_chars + (ascii_chars + 2) // 3
        if request.get("tool_choice"):
            estimate += len(json.dumps(request["tool_choice"]))
        return estimate

    def final_turn(self, messages, tools, output_cap):
        h, p = self.state["harness"], self.policy
        cost = self.estimate_prompt(dict(messages=messages, tools=tools)) + output_cap
        return (min(p.max_turns - h["agent_turns"], p.max_tool_calls - h["tool_calls"],
                    p.max_llm_calls - h["llm_calls"]) == 1 or p.max_token_budget - spent(h) < 2 * cost)

    def admit(self, request, configured_timeout):
        h, m = self.state["harness"], self.meta
        timeout = remaining_timeout_seconds(self.state, self.policy, configured_timeout)
        if h["llm_calls"] + m["attempts"] >= self.policy.max_llm_calls:
            raise BudgetExceeded(TerminationReason.BUDGET_EXCEEDED_LLM_CALLS, m)
        if request.get("tools") and h["tool_calls"] >= self.policy.max_tool_calls:
            raise BudgetExceeded(TerminationReason.BUDGET_EXCEEDED_TOOL_CALLS, m)
        if request.get("tools") and h["agent_turns"] >= self.policy.max_turns:
            raise BudgetExceeded(TerminationReason.BUDGET_EXCEEDED_TURNS, m)
        estimate = self.estimate_prompt(request)
        available = self.policy.max_token_budget - spent(h) - m["total_tokens"] - m["unreported_token_reserve"]
        cap = min(request["max_tokens"], available - estimate)
        if cap < 1:
            raise BudgetExceeded(TerminationReason.BUDGET_EXCEEDED_TOKENS, m)
        request["max_tokens"] = cap
        self.reservation = estimate + cap
        if request.get("tools"):
            h["agent_turns"] += 1
        m["modes"].append(request.get("response_format", {}).get("type", "tools"))
        m["attempts"] += 1
        return timeout

    def settle(self, usage=None):
        if not self.reservation:
            return
        m = self.meta
        if usage and usage[0] > 0:
            for key, value in zip(("total_tokens", "prompt_tokens", "completion_tokens", "prompt_cache_hit_tokens"), usage):
                m[key] += value
        else:
            m["llm_usage_unknown_count"] += 1
            m["unreported_token_reserve"] += self.reservation
        self.reservation = 0


def record_llm_usage(state, meta, model_name=None, node=None):
    h = dict(state["harness"])
    calls = meta.get("attempts", 0)
    h["llm_calls"] += calls
    h["tokens_used"] += meta.get("total_tokens", 0)
    fields = ("prompt_tokens", "completion_tokens", "prompt_cache_hit_tokens",
              "llm_usage_unknown_count", "unreported_token_reserve")
    for key in fields:
        h[key] += meta.get(key, 0)
    for group, name in (("usage_by_model", model_name), ("usage_by_node", node)):
        if name and calls:
            entry = dict(h[group].get(name, {}))
            entry["calls"] = entry.get("calls", 0) + calls
            for key in fields + ("total_tokens",):
                entry[key] = entry.get(key, 0) + meta.get(key, 0)
            h[group] = {**h[group], name: entry}
    h["schema_repair_attempts"] += meta.get("schema_retries", 0)
    h["schema_repair_successes"] += int(meta.get("schema_repair_succeeded", False))
    return h


def format_schema_diagnostic(exc: Exception) -> str:
    """Build compact, actionable field-level diagnostic feedback from JSON/Pydantic errors."""
    if isinstance(exc, ValidationError):
        parts = []
        for err in exc.errors()[:4]:
            loc = ".".join(str(x) for x in err.get("loc", ())) or "<root>"
            msg = err.get("msg", "invalid value")
            inp = repr(err.get("input"))
            if len(inp) > 80:
                inp = inp[:77] + "..."
            parts.append(f"- 字段 `{loc}` 校验失败：{msg}（当前输入={inp}）")
        detail = "\n".join(parts)
        return (
            "你上一次输出的 JSON 未通过 Schema 校验，具体错误如下：\n"
            f"{detail}\n"
            "请修正上述报错字段，并同时核对其余所有字段（例如 citation_ids 必须严格取自输入给定的 candidate_chunk_ids、confidence 必须在 [0, 1] 内），只输出一个符合 Schema 的合法 JSON 对象，不要附加任何解释。"
        )
    if isinstance(exc, json.JSONDecodeError):
        return (
            f"你上一次输出不是合法 JSON（解析错误：{exc.msg}，位置 line {exc.lineno} col {exc.colno}）。"
            "请去掉多余前后缀或未转义引号，只输出一个合法 JSON 对象。"
        )
    return f"你上一次输出未通过结构校验（{type(exc).__name__}: {str(exc)[:160]}），请修正后仅输出合法 JSON 对象。"


REASON_HINTS = {
    "NON_PASS_EMPTY_SUGGESTIONS": "当前裁决不是「通过」，`suggestions` 数组绝对不能为空，必须至少给出 1 条风险原句定位与删除建议（`replacement` 填空字符串 `\"\"`）。",
    "SUGGESTION_POSITION_NOT_IN_ORIGINAL": "`position` 必须逐字等于下方 `allowed_positions` 列表中的某一条完整原句（含句末标点与引号），禁止截断半句、改写或跨句拼接。",
    "SUGGESTION_CHUNK_NOT_IN_CITATIONS": "`chunk_id` 必须严格从下方 `allowed_citation_chunk_ids` 中选择，禁止填入未引用的条款 ID。",
    "SUGGESTION_NON_EMPTY_REPLACEMENT": "`replacement` 必须严格为空字符串 `\"\"`（表示删除风险表述），禁止自行编造替代宣传文案。",
    "PASS_HAS_UNEXPECTED_SUGGESTIONS": "当前裁决为「通过」，`suggestions` 必须为空数组 `[]`。",
}


def build_verifier_diagnostic(
    failed_draft: dict[str, Any] | None,
    reasons: list[str],
    allowed_sentences: list[str],
    allowed_chunk_ids: list[int],
) -> dict[str, Any]:
    """Construct structured L3 Verifier failure diagnostic for Generator self-correction."""
    explanations = []
    for code in reasons:
        prefix = code.split(":", 1)[0]
        hint = REASON_HINTS.get(prefix, "请严格对齐原句与已引用条款。")
        explanations.append(f"{code} -> {hint}")
    return {
        "failed_previous_draft": failed_draft,
        "verifier_error_codes": reasons,
        "repair_instructions": explanations,
        "allowed_positions": [{"idx": idx, "sentence": s} for idx, s in enumerate(allowed_sentences)],
        "allowed_citation_chunk_ids": allowed_chunk_ids,
    }


@dataclass(frozen=True)
class ContextWindow:
    text: str
    positions: list[str]
    spans: list[tuple[int, int]]
    compacted: bool


def prepare_creative_context(query, sentences, evidence, max_chars, *, snapshot_saved=False):
    """Keep exact source offsets. Fragments provide context but never become editable sentences."""
    if max_chars <= 0:
        raise ValueError("Empty context budget")
    original = set(sentences)
    compacted = len(query) > max_chars
    if not compacted:
        text, spans = query, [(0, len(query))]
        positions = list(dict.fromkeys(s for s in sentences if s and len(s) <= 2000))
    else:
        ev = {t for item in evidence for t in terms(item.get("quote", "")) if len(t) >= 2}
        segments, start = [], 0
        for s in sentences:
            if not s:
                continue
            i = query.index(s, start)
            start = i + len(s)
            segments.extend((j, min(start, j + max_chars)) for j in range(i, start, max_chars))
        if not segments:
            segments = [(0, max_chars)]
        def score(span):
            i, j = span
            s = query[i:j]
            return (len(set(terms(s)) & ev) + 3 * bool(RISK_SIGNAL_RE.search(s))
                    + int(i == 0 or j == len(query)))
        seen, spans, used = set(), [], 0
        for i, j in sorted(segments, key=score, reverse=True):
            s = query[i:j]
            cost = len(s) + int(bool(spans))
            if s not in seen and used + cost <= max_chars:
                seen.add(s)
                spans.append((i, j))
                used += cost
        spans.sort()
        selected = [query[i:j] for i, j in spans]
        text = "\n".join(selected)
        positions = [s for s in selected if s in original and len(s) <= 2000]
    window = ContextWindow(text, positions, spans, compacted)
    return window, dict(compacted=compacted, original_chars=len(query), context_chars=len(text),
                        kept_sentences=len(positions), total_sentences=len(sentences),
                        spans=spans, offloaded_to_snapshot=bool(snapshot_saved))


def classify_termination(state: dict[str, Any]) -> str:
    """Resolve deterministic final TerminationReason for audit and Trajectory Eval."""
    h = state.get("harness") or {}
    if h.get("budget_tripped"):
        return str(h["budget_tripped"])
    guardrail = state.get("guardrail")
    if guardrail in {"AGENT_ESCALATED", "LOOP_DETECTED_PREEMPTED"}:
        return guardrail
    if guardrail == "DEADLINE_EXCEEDED":
        return TerminationReason.DEADLINE_EXCEEDED.value
    if guardrail == "BUDGET_EXCEEDED":
        return TerminationReason.BUDGET_EXCEEDED_TOKENS.value
    if guardrail == "NO_EVIDENCE":
        return TerminationReason.ABSTAINED_NO_EVIDENCE.value
    if guardrail == "NO_APPLICABLE_EVIDENCE":
        return TerminationReason.ABSTAINED_NO_APPLICABLE_EVIDENCE.value
    if guardrail in {"CONTEXT_UNAVAILABLE", "TOOL_BLOCKED", "EVIDENCE_CONFLICT"}:
        return guardrail
    if guardrail == "MODEL_FORMAT":
        return TerminationReason.REPAIR_EXHAUSTED_SCHEMA.value
    if guardrail == "VERIFIER_REJECTED":
        return TerminationReason.REPAIR_EXHAUSTED_VERIFIER.value
    if guardrail in {"MODEL_UNAVAILABLE", "TOOL_FAILED"}:
        return TerminationReason.DEPENDENCY_DEGRADED.value
    if state.get("verified"):
        if state.get("human_required"):
            return TerminationReason.VERIFIED_MANUAL_REVIEW.value
        return TerminationReason.VERIFIED_AUTO_DONE.value
    return TerminationReason.DEPENDENCY_DEGRADED.value
