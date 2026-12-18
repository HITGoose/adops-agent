import asyncio
import json
import os
import re
from collections.abc import Callable
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from app.services.agent.harness import BudgetExceeded, BudgetTracker, HarnessPolicy, TerminationReason, initial_harness_state, format_schema_diagnostic

Output = TypeVar("Output", bound=BaseModel)
CODE_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)
BLIND_RETRY_PROMPT = "上次输出格式不合格，请只输出符合给定 JSON Schema 的对象。"


class ModelUnavailable(Exception):
    def __init__(self, meta=None):
        super().__init__("Model unavailable")
        self.meta = meta or {}


class ModelFormatError(Exception):
    def __init__(self, raw_outputs: list[str] | None = None, meta: dict[str, Any] | None = None):
        super().__init__("Model output failed schema validation")
        self.raw_outputs = raw_outputs or []
        self.meta = meta or {}


def _extract_json(raw: str) -> str:
    match = CODE_FENCE.match(raw)
    return match.group(1) if match else raw.strip()


def _strip_grammar_bloat(node):
    """Remove length/count/range constraints that stall or distort llama.cpp GBNF compilation;
    Pydantic still validates all bounds after JSON parsing."""
    if isinstance(node, dict):
        return {
            key: _strip_grammar_bloat(value)
            for key, value in node.items()
            if key not in {"minLength", "maxLength", "maxItems", "minItems", "minimum", "maximum"}
        }
    if isinstance(node, list):
        return [_strip_grammar_bloat(item) for item in node]
    return node


def _build_request(
    model: str,
    messages: list[dict],
    response_type: type[Output],
    schema: dict,
    *,
    json_object_mode: bool,
) -> dict:
    if json_object_mode:
        # Prefix-Cache friendly layout: keep the system prompt 100% byte-static across requests
        # by injecting the base model JSON schema (never per-request dynamic enums) into system.
        static_schema = response_type.model_json_schema()
        schema_note = (
            "\n\n请严格仅输出一个合法 JSON 对象，字段、类型与枚举值必须完全符合以下 JSON Schema：\n"
            + json.dumps(static_schema, ensure_ascii=False, sort_keys=True)
        )
        patched = [
            {**messages[0], "content": messages[0]["content"] + schema_note},
            *messages[1:],
        ]
        return {
            "model": model,
            "messages": patched,
            "temperature": 0,
            "stream": False,
            "max_tokens": 512,
            "response_format": {"type": "json_object"},
        }
    return {
        "model": model,
        "messages": messages,
        "temperature": 0,
        "stream": False,
        "max_tokens": 512,
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": response_type.__name__,
                "strict": True,
                "schema": _strip_grammar_bloat(schema),
            },
        },
    }


def _extract_usage(body: dict[str, Any]) -> tuple[int, int, int, int]:
    usage = body.get("usage") or {}
    prompt_tok = int(usage.get("prompt_tokens", 0) or 0)
    comp_tok = int(usage.get("completion_tokens", 0) or 0)
    total_tok = int(usage.get("total_tokens", 0) or (prompt_tok + comp_tok))
    cache_hit = usage.get("prompt_cache_hit_tokens")
    if cache_hit is None:
        cache_hit = (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
    return total_tok, prompt_tok, comp_tok, int(cache_hit or 0)


async def structured(
    response_type: type[Output],
    system: str,
    data: dict,
    *,
    small: bool = False,
    response_schema: dict | None = None,
    max_repairs: int = 1,
    diagnostic_repair: bool = True,
    timeout_seconds: float | None = None,
    post_validate: Callable[[Output], list[str]] | None = None,
    return_meta: bool = False,
    tracker: BudgetTracker | None = None,
    force_schema: bool = False,
    allow_fallback: bool = True,
    transport: httpx.AsyncBaseTransport | None = None,
):
    base = os.getenv("LLM_BASE_URL", "")
    endpoint = (os.getenv("LLM_SMALL_BASE_URL") or base) if small else base
    model = os.getenv("LLM_SMALL_MODEL" if small else "LLM_MODEL", "")
    if not endpoint or not model:
        raise ModelUnavailable
    secret = os.getenv("LLM_API_KEY", "")
    use_main_endpoint = (not small) or (endpoint == base)
    headers = {"Authorization": f"Bearer {secret}"} if (secret and use_main_endpoint) else {}
    schema = response_schema or response_type.model_json_schema()
    json_object_mode = use_main_endpoint and os.getenv("LLM_JSON_MODE", "").lower() == "json_object"
    if force_schema:
        json_object_mode = False
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
    ]

    configured_timeout = float(os.environ.get("LLM_TIMEOUT_SECONDS", "45"))
    effective_timeout = timeout_seconds if timeout_seconds is not None else configured_timeout

    if tracker is None:
        policy = HarnessPolicy.from_env()
        tracker = BudgetTracker({"harness": initial_harness_state(policy)}, policy)
    meta = tracker.meta
    meta.update(diagnostic_mode=diagnostic_repair, initial_schema_error=None, model=model)
    raw_outputs = []
    max_attempts = 1 + max(0, int(max_repairs))
    async with httpx.AsyncClient(headers=headers, trust_env=False, transport=transport) as client:
        for idx in range(max_attempts):
            value = ""
            try:
                while True:
                    request = _build_request(model, messages, response_type, schema, json_object_mode=json_object_mode)
                    timeout = tracker.admit(request, effective_timeout)
                    if idx and meta["schema_retries"] < idx:
                        meta.update(schema_repair_attempted=True, schema_retries=idx)
                    try:
                        result = await asyncio.wait_for(
                            client.post(endpoint.rstrip("/") + "/chat/completions", json=request, timeout=timeout),
                            timeout=timeout,
                        )
                        if result.status_code in {400, 422} and not json_object_mode and allow_fallback:
                            json_object_mode = True
                            continue
                        result.raise_for_status()
                        body = result.json()
                        if not isinstance(body, dict):
                            raise ValueError("Invalid model response")
                        tracker.settle(_extract_usage(body))
                        value = str(body["choices"][0]["message"]["content"])
                        break
                    finally:
                        tracker.settle()
                raw_outputs.append(value)
                parsed = response_type.model_validate_json(_extract_json(value) if json_object_mode else value)
                if post_validate is not None:
                    violations = post_validate(parsed)
                    if violations:
                        raise ValueError("; ".join(violations))
                meta["schema_repair_succeeded"] = bool(idx)
                output = (parsed, meta["total_tokens"], value)
                return (*output, meta) if return_meta else output
            except BudgetExceeded as exc:
                raise BudgetExceeded(exc.reason, meta) from exc
            except (httpx.HTTPError, TimeoutError) as exc:
                if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                    from time import perf_counter
                    if perf_counter() >= tracker.state["harness"]["inference_deadline_at"]:
                        raise BudgetExceeded(TerminationReason.DEADLINE_EXCEEDED, meta) from exc
                meta["failure"] = type(exc).__name__
                if isinstance(exc, httpx.HTTPStatusError):
                    meta["http_status"] = exc.response.status_code
                raise ModelUnavailable(meta) from exc
            except (KeyError, IndexError, TypeError, ValueError, ValidationError) as exc:
                if meta["initial_schema_error"] is None:
                    meta["initial_schema_error"] = f"{type(exc).__name__}: {str(exc)[:240]}"
                if idx + 1 < max_attempts:
                    messages.append({"role": "assistant", "content": value[:1200] or "{}"})
                    feedback = format_schema_diagnostic(exc) if diagnostic_repair else BLIND_RETRY_PROMPT
                    messages.append({"role": "user", "content": feedback})
    raise ModelFormatError(raw_outputs, meta=meta)


TURN_OUTPUT_CAP = 680


async def tool_turn(messages, tools, tracker, *, force_submit=False, transport=None):
    """One native tool round. Malformed replies are accounted for before protocol repair."""
    from time import perf_counter

    endpoint = os.getenv("LLM_BASE_URL", "")
    name = os.getenv("LLM_MODEL")
    if not name or not endpoint:
        raise ModelUnavailable(tracker.meta)
    secret = os.getenv("LLM_API_KEY")
    headers = {"Authorization": "Bearer " + secret} if secret else {}
    req = dict(model=name, messages=messages, tools=tools, temperature=0, max_tokens=TURN_OUTPUT_CAP, stream=False)
    if force_submit:
        req["tools"] = [t for t in tools if t["function"]["name"] == "submit_verdict"]
        req["tool_choice"] = {"type": "function", "function": {"name": "submit_verdict"}}
    async with httpx.AsyncClient(headers=headers, trust_env=False, transport=transport) as client:
        try:
            timeout = tracker.admit(req, min(15.0, float(os.getenv("LLM_TIMEOUT_SECONDS", "45"))))
            reply = await asyncio.wait_for(client.post(endpoint.rstrip("/") + "/chat/completions",
                json=req, timeout=timeout), timeout)
            reply.raise_for_status()
            body = reply.json()
            tracker.settle(_extract_usage(body))
            msg = body["choices"][0]["message"]
            calls = msg.get("tool_calls")
            if not isinstance(calls, list) or not calls:
                raise ValueError("Expected native tool_calls")
            clean = []
            for i, call in enumerate(calls):
                fn = call["function"]
                if not isinstance(fn["name"], str) or not isinstance(fn["arguments"], str):
                    raise ValueError("Invalid function call")
                clean.append(dict(type="function", id=call.get("id") or f"turn{tracker.state['harness']['agent_turns']}_{i}",
                                  function=dict(name=fn["name"], arguments=fn["arguments"])))
            if force_submit and (len(clean) != 1 or clean[0]["function"]["name"] != "submit_verdict"):
                raise ValueError("Final turn requires one submission")
            if len(set(c["id"] for c in clean)) != len(clean):
                raise ValueError("Duplicate protocol IDs")
            return dict(role="assistant", content=msg.get("content") or "", tool_calls=clean)
        except (httpx.HTTPError, TimeoutError) as exc:
            if perf_counter() >= tracker.state["harness"]["inference_deadline_at"]:
                raise BudgetExceeded(TerminationReason.DEADLINE_EXCEEDED, tracker.meta) from exc
            if isinstance(exc, httpx.HTTPStatusError):
                tracker.meta["http_status"] = exc.response.status_code
            tracker.meta["failure_type"] = type(exc).__name__
            tracker.meta["retryable"] = (isinstance(exc, (httpx.NetworkError, httpx.TimeoutException, TimeoutError))
                                         or tracker.meta.get("http_status") in {429, 502, 503, 504})
            raise ModelUnavailable(tracker.meta) from exc
        except (KeyError, TypeError, ValueError, AttributeError, IndexError) as exc:
            raise ModelFormatError(meta=tracker.meta) from exc
        finally:
            tracker.settle()
