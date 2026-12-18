from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from operator import add
from typing import Annotated, TypedDict

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.auth import Principal


@dataclass(frozen=True)
class AgentContext:
    principal: Principal
    progress: Callable[[str, dict], Awaitable[None]] | None = None


class DecisionVerdict(StrEnum):
    PASS = "通过"
    REVISE = "需修改"
    REJECT = "拒绝"
    NO_APPLICABLE_EVIDENCE = "NO_APPLICABLE_EVIDENCE"


class State(TypedDict, total=False):
    query: str
    snapshot_saved: bool
    context_window: dict
    attempt_id: str | None
    review_reason: str
    category: str | None
    session_id: str
    evidence: list[dict]
    verdict: str | None
    risk_level: str | None
    confidence: float | None
    citations: list[dict]
    retry_count: dict[str, int]
    policy_version: str | None
    trace_id: str
    keyword: str
    human_required: bool
    guardrail: str | None
    verified: bool
    draft: dict | None
    ticket_id: str | None
    decision_layer: str | None
    decision_reason: str | None
    harness: dict
    model_raw_outputs: Annotated[list[dict], add]
    verifier_rejections: Annotated[list[dict], add]
    steps: Annotated[list[str], add]


class ModelResult(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Plan(ModelResult):
    keyword: str = Field(min_length=1, max_length=160)


class Decision(ModelResult):
    reason: str = Field(min_length=1, max_length=240)
    citation_ids: list[int] = Field(max_length=3)
    verdict: DecisionVerdict
    confidence: float = Field(ge=0, le=1)
    needs_human: bool

    @model_validator(mode="after")
    def citation_contract(self):
        abstain = self.verdict == DecisionVerdict.NO_APPLICABLE_EVIDENCE
        if abstain == bool(self.citation_ids):
            raise ValueError("NO_APPLICABLE_EVIDENCE 必须无引用，其他裁决必须包含候选 citation_ids")
        return self


class Suggestion(ModelResult):
    position: str = Field(min_length=1, max_length=2000, description="必须逐字等于输入 allowed_positions 中的某条完整原句")
    replacement: str = Field(max_length=1000, description='必须严格为空字符串 ""（仅标示删除/修改定位，禁止生成替代文案）')
    chunk_id: int = Field(gt=0, description="必须属于输入 allowed_citation_chunk_ids 中的条款 chunk_id")


class Draft(ModelResult):
    suggestions: list[Suggestion] = Field(max_length=3)
