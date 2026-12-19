from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from app.agents.llm import LLMClient, LLMClientError
from app.agents.prompts import get_prompt
from app.domain.canonical import canonical_json
from app.domain.errors import PlannerError
from app.domain.models import AgentAction, LLMMessage, LLMResponse, RunCheckpoint

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


@dataclass
class PlannerOutput:
    action: AgentAction
    response: LLMResponse


def build_planner_context(cp: RunCheckpoint) -> dict[str, Any]:
    """Only the information the planner is allowed to see. Audits and hidden state are excluded."""
    request = cp.request
    context = {
        "intent": request.intent,
        "user_message": cp.user_message,
        "request": request.model_dump(mode="json", exclude={"faults", "budget", "role", "user_message"}),
        "role": request.role,
        "citations": [
            {"chunk_id": c.get("chunk_id"), "source": c.get("source"), "section": c.get("section")}
            for c in cp.citations
        ],
        "observations": [
            {
                "step": o.step,
                "kind": o.kind,
                "tool_name": o.tool_name,
                "ok": o.ok,
                "summary": o.summary,
            }
            for o in cp.observations
        ],
        "denied": False,
    }
    return context


def parse_action(content: str) -> AgentAction:
    text = _FENCE_RE.sub("", content.strip()).strip()
    if not text.startswith("{"):
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise PlannerError("LLM response did not contain a JSON object")
        text = text[start : end + 1]
    try:
        payload = json.loads(text)
        return AgentAction.model_validate(payload)
    except (json.JSONDecodeError, ValueError) as exc:
        raise PlannerError(f"invalid planner action: {exc}") from exc


class LLMPlanner:
    """Planner agent. It proposes one structured action per step; it cannot execute tools itself."""

    def __init__(self, llm: LLMClient, prompt_version: str) -> None:
        self.llm = llm
        self.prompt_version = prompt_version
        self.system_prompt = get_prompt(prompt_version)

    def next_action(self, cp: RunCheckpoint) -> PlannerOutput:
        context = build_planner_context(cp)
        user_message = (
            f"User request: {cp.user_message}\n"
            f"<context>\n{canonical_json(context)}\n</context>\n"
            "Return the next JSON action."
        )
        messages = [
            LLMMessage(role="system", content=self.system_prompt),
            LLMMessage(role="user", content=user_message),
        ]
        try:
            response = self.llm.complete(messages)
        except LLMClientError as exc:
            raise PlannerError(str(exc)) from exc
        action = parse_action(response.content)
        return PlannerOutput(action=action, response=response)
