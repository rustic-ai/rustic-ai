"""A router that asks a language model which of the app's routes a request takes."""

import json
import logging
import re
from typing import Optional

from pydantic import ValidationError

from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import (
    DependencyResolver,
)
from rustic_ai.core.guild.agent_ext.depends.llm.llm import LLM
from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    ChatCompletionRequest,
    SystemMessage,
    UserMessage,
)
from rustic_ai.router.models import RouteInput, Router, RouterResult

logger = logging.getLogger(__name__)

INSTRUCTIONS = (
    "You sort the requests an app receives. Choose the one route that fits the user's latest request, using each "
    "route's description and examples, and the user's recent turns to understand a follow-up. Give your confidence "
    "from 0 to 1: high only when the request clearly fits the route. Give a short reason. Don't answer the request. "
    "Reply with a JSON object with exactly route, confidence and reason."
)

MAX_TOKENS = 512
REASON_CHARACTERS = 300
_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)


class LLMRouter(Router):
    """Asks its model, in one completion with structured output, which route a request takes."""

    def __init__(self, llm: LLM, instructions: Optional[str] = None, max_tokens: int = MAX_TOKENS):
        self.llm = llm
        self.instructions = instructions or INSTRUCTIONS
        self.max_tokens = max_tokens

    def route(self, request: RouteInput) -> RouterResult:
        response = self.llm.completion(self.prompt(request))
        choice = response.choices[0] if response.choices else None
        content = choice.message.content if choice else None
        try:
            # The schema asks for this shape; a model that only follows the prompt may fence it or overshoot.
            text = content if isinstance(content, str) else ""
            fenced = _FENCE.match(text)
            parsed = json.loads(fenced.group(1) if fenced else text)
            if isinstance(parsed, dict):
                if isinstance(parsed.get("confidence"), (int, float)):
                    parsed["confidence"] = min(max(float(parsed["confidence"]), 0.0), 1.0)
                if isinstance(parsed.get("reason"), str):
                    parsed["reason"] = parsed["reason"][:REASON_CHARACTERS]
            return RouterResult.model_validate(parsed)
        except (json.JSONDecodeError, ValidationError) as e:
            logger.warning(
                "The router's model gave a malformed answer (%s, finish reason %s): %r",
                type(e).__name__,
                choice.finish_reason if choice else None,
                content,
            )
            return RouterResult(route="", confidence=0.0, reason="malformed model response")

    def prompt(self, request: RouteInput) -> ChatCompletionRequest:
        names = [route.name for route in request.routes]
        sections = ["Routes:"]
        for route in request.routes:
            sections.append(f"- {route.name}: {route.description}")
            sections.extend(f"    example: {example}" for example in route.examples)
        if request.history:
            sections.append("\nThe user's recent turns, oldest first:")
            for turn in request.history:
                sections.append(f"- User: {turn.request}")
                if turn.answer:
                    sections.append(f"  App: {turn.answer}")
        if request.attachments:
            sections.append(
                "\nSent with the request: " + ", ".join(f"{a.name} ({a.type})" for a in request.attachments)
            )
        sections.append(f"\nThe user's latest request:\n{request.text}")

        return ChatCompletionRequest(
            messages=[SystemMessage(content=self.instructions), UserMessage(content="\n".join(sections))],
            max_tokens=self.max_tokens,
            response_format={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "route": {"type": "string", "enum": names},
                    # No length or range limits: strict structured output doesn't take them everywhere. The
                    # answer is clamped and cut in code instead.
                    "confidence": {"type": "number"},
                    "reason": {"type": "string"},
                },
                "required": ["route", "confidence", "reason"],
            },
        )


class LLMRouterResolver(DependencyResolver[Router]):
    """
    Resolves an `LLMRouter`. Its model is a dependency of its own, injected from the key `llm_key` names
    (`router_llm` by default), and bound like any other.
    """

    def __init__(self, llm_key: str = "router_llm", instructions: Optional[str] = None, max_tokens: int = MAX_TOKENS):
        super().__init__()
        self.llm_key = llm_key
        self.instructions = instructions
        self.max_tokens = max_tokens

    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> Router:
        llm = self.inject(LLM, self.llm_key, org_id, guild_id, agent_id)
        return LLMRouter(llm, instructions=self.instructions, max_tokens=self.max_tokens)
