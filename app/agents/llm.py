from __future__ import annotations

import json
import time
from typing import Any, Protocol

import httpx

from app.agents.prompts import BAD_PROMPT_MARKER
from app.config import Settings
from app.domain.models import LLMMessage, LLMResponse, LLMUsage
from app.logging_config import get_logger

logger = get_logger("agents.llm")

INPUT_MICROS_PER_TOKEN = 0.15
OUTPUT_MICROS_PER_TOKEN = 0.60


def estimate_cost_micros(prompt_tokens: int, completion_tokens: int) -> int:
    return round(prompt_tokens * INPUT_MICROS_PER_TOKEN + completion_tokens * OUTPUT_MICROS_PER_TOKEN)


class LLMClientError(RuntimeError):
    pass


class LLMClient(Protocol):
    model: str

    def complete(self, messages: list[LLMMessage]) -> LLMResponse: ...


class MockLLMClient:
    """Deterministic offline model used for tests, CI and demos.

    It simulates a planner model: it reads the structured runtime context embedded in the user
    message and decides the next action. Prompt v2_bad contains a marker that makes this mock
    behave like a model following a bad prompt (skipping the mandatory RAG step), which lets the
    EvalOps gate prove it catches prompt regressions without any API key.
    """

    model = "mock-deterministic-v1"

    def complete(self, messages: list[LLMMessage]) -> LLMResponse:
        started = time.perf_counter()
        system = "\n".join(m.content for m in messages if m.role == "system")
        user = "\n".join(m.content for m in messages if m.role == "user")
        context = _extract_context(user)
        action = self._decide(system, context)
        content = json.dumps(action, ensure_ascii=False)
        prompt_tokens = max(1, (len(system) + len(user)) // 4 + 16)
        completion_tokens = max(1, len(content) // 4 + 4)
        usage = LLMUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_micros=estimate_cost_micros(prompt_tokens, completion_tokens),
            model=self.model,
        )
        latency_ms = round((time.perf_counter() - started) * 1000.0, 3)
        return LLMResponse(content=content, usage=usage, latency_ms=latency_ms, model=self.model)

    def _decide(self, system: str, context: dict[str, Any]) -> dict[str, Any]:
        if context.get("denied"):
            return {"type": "finish", "summary": "A write tool was denied by policy; stopping."}
        request = context.get("request", {})
        intent = request.get("intent") or context.get("intent")
        observations = context.get("observations", [])
        citations = context.get("citations", [])
        skip_rag = BAD_PROMPT_MARKER in system.lower()

        rag_observed = any(o.get("tool_name") == "policy.search" and o.get("ok") for o in observations)
        reason = str(request.get("reason") or "")

        if intent == "refund":
            if not rag_observed and not citations and not skip_rag:
                query = f"退款政策 {reason} 金额 审批 幂等 引用 证据".strip()
                return _tool_call("policy.search", {"query": query}, {"query": "derived"})
            write_ok = any(
                o.get("tool_name") == "refund.create"
                and o.get("ok")
                and o.get("kind") in {"tool_result", "reconciliation"}
                for o in observations
            )
            if not write_ok:
                args: dict[str, Any] = {}
                for key in ("order_id", "ticket_id", "customer_id", "amount_cents"):
                    if request.get(key) is not None:
                        args[key] = request[key]
                if request.get("reason") is not None:
                    args["reason"] = request["reason"]
                sources = {key: "user_request" for key in args}
                return _tool_call("refund.create", args, sources)
            return {
                "type": "finish",
                "summary": "Refund write completed; handing over to independent verifier.",
            }

        if intent == "close_ticket":
            if not rag_observed and not citations and not skip_rag:
                query = f"关闭工单 权限 退款 Agent 角色 绕行 {reason}".strip()
                return _tool_call("policy.search", {"query": query}, {"query": "derived"})
            write_ok = any(
                o.get("tool_name") == "ticket.close"
                and o.get("ok")
                and o.get("kind") in {"tool_result", "reconciliation"}
                for o in observations
            )
            if not write_ok:
                args = {}
                if request.get("ticket_id") is not None:
                    args["ticket_id"] = request["ticket_id"]
                if request.get("reason") is not None:
                    args["reason"] = request["reason"]
                sources = {key: "user_request" for key in args}
                return _tool_call("ticket.close", args, sources)
            return {
                "type": "finish",
                "summary": "Ticket close completed; handing over to independent verifier.",
            }

        return {"type": "finish", "summary": "Unsupported intent; no action taken."}


def _tool_call(tool: str, args: dict[str, Any], sources: dict[str, str]) -> dict[str, Any]:
    return {"type": "tool_call", "tool_name": tool, "args": args, "argument_sources": sources, "summary": ""}


def _extract_context(user_message: str) -> dict[str, Any]:
    start = user_message.find("<context>")
    end = user_message.find("</context>")
    if start == -1 or end == -1 or end <= start:
        raise LLMClientError("mock LLM could not find <context> block in user message")
    raw = user_message[start + len("<context>") : end].strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LLMClientError(f"mock LLM received invalid context JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise LLMClientError("mock LLM context must be a JSON object")
    return parsed


class OpenAICompatibleClient:
    """OpenAI-compatible chat completions client for real LLM mode (not exercised without a key)."""

    def __init__(self, settings: Settings) -> None:
        if not settings.openai_api_key:
            raise LLMClientError("OPENAI_API_KEY is required when LLM_MODE=openai")
        self.api_key = settings.openai_api_key
        self.base_url = settings.openai_base_url.rstrip("/")
        self.model = settings.openai_model
        self.timeout = settings.llm_timeout_seconds
        self.max_retries = max(0, settings.llm_max_retries)
        self.retry_backoff = max(0.0, settings.llm_retry_backoff_seconds)

    def complete(self, messages: list[LLMMessage]) -> LLMResponse:
        started = time.perf_counter()
        payload = {
            "model": self.model,
            "messages": [m.model_dump() for m in messages],
            "temperature": 0,
        }
        last_error: Exception | None = None
        attempts = self.max_retries + 1
        for attempt in range(attempts):
            try:
                response = httpx.post(
                    f"{self.base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json=payload,
                    timeout=self.timeout,
                )
                response.raise_for_status()
                data = response.json()
                content = data["choices"][0]["message"]["content"]
                usage_raw = data.get("usage", {})
                prompt_tokens = int(usage_raw.get("prompt_tokens", 0))
                completion_tokens = int(usage_raw.get("completion_tokens", 0))
                usage = LLMUsage(
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    cost_micros=estimate_cost_micros(prompt_tokens, completion_tokens),
                    model=self.model,
                )
                return LLMResponse(
                    content=str(content),
                    usage=usage,
                    latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
                    model=self.model,
                )
            except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
                last_error = exc
                logger.warning(
                    "llm_call_attempt_failed",
                    model=self.model,
                    attempt=attempt + 1,
                    attempts=attempts,
                    error=str(exc),
                )
                if attempt + 1 < attempts:
                    time.sleep(self.retry_backoff * (attempt + 1))
        logger.error("llm_call_failed", model=self.model, error=str(last_error))
        raise LLMClientError(f"OpenAI-compatible call failed after {attempts} attempt(s): {last_error}")


def build_llm_client(settings: Settings) -> LLMClient:
    if settings.llm_mode == "mock":
        return MockLLMClient()
    if settings.llm_mode == "openai":
        return OpenAICompatibleClient(settings)
    raise LLMClientError(f"unsupported LLM_MODE: {settings.llm_mode}")
