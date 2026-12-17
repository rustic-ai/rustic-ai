"""The LLM router: one structured completion per decision, its model a dependency under the key llm_key names."""

import json
from typing import Optional

from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import (
    DependencyResolver,
    DependencySpec,
)
from rustic_ai.core.guild.agent_ext.depends.llm.llm import LLM
from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    AssistantMessage,
    ChatCompletionRequest,
    ChatCompletionResponse,
    Choice,
    FinishReason,
)
from rustic_ai.core.guild.builders import AgentBuilder
from rustic_ai.core.messaging.core.message import AgentTag, Message, ProcessEntry
from rustic_ai.core.utils import Priority
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.llm_agent.router import LLMRouter, LLMRouterResolver
from rustic_ai.router import (
    AttachmentSummary,
    RouteDecision,
    RouteInput,
    RouteOption,
    ScopeAgent,
    ScopeAgentProps,
    Turn,
)

from rustic_ai.testing.helpers import wrap_agent_for_testing

ROUTES = [
    RouteOption(name="about", description="Questions about the app itself", examples=["What can you do?"]),
    RouteOption(name="research", description="Research questions", examples=["How do vaccines work?"]),
]

PROMPTS: list[ChatCompletionRequest] = []


def response(content: str) -> ChatCompletionResponse:
    return ChatCompletionResponse(
        id="r",
        created=1,
        model="test-model",
        choices=[Choice(index=0, message=AssistantMessage(content=content), finish_reason=FinishReason.stop)],
    )


class KeywordLLM(LLM):
    """Answers like a model that sorts by what the request mentions; 'garbled' gets a malformed answer."""

    def completion(self, prompt: ChatCompletionRequest, model: Optional[str] = None) -> ChatCompletionResponse:
        PROMPTS.append(prompt)
        latest = str(prompt.messages[-1].content).rsplit("The user's latest request:\n", 1)[-1].lower()
        if "garbled" in latest:
            return response("about, I think")
        if "you" in latest:
            return response(json.dumps({"route": "about", "confidence": 0.95, "reason": "asks about the app"}))
        return response(json.dumps({"route": "research", "confidence": 0.8, "reason": "a research question"}))

    async def async_completion(self, prompt, model=None):
        return self.completion(prompt, model)

    @property
    def model(self) -> str:
        return "test-model"

    def get_config(self) -> dict:
        return {"model": self.model}


class KeywordLLMResolver(DependencyResolver[LLM]):
    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> LLM:
        return KeywordLLM()


def test_decides_a_fixed_set():
    router = LLMRouter(KeywordLLM())
    cases = {
        "What can you do for me?": ("about", 0.95),
        "Are you able to read PDFs?": ("about", 0.95),
        "How do vaccines work?": ("research", 0.8),
        "Latest results on CRISPR safety": ("research", 0.8),
    }
    for text, expected in cases.items():
        result = router.route(RouteInput(text=text, routes=ROUTES))
        assert (result.route, result.confidence) == expected, text


def test_a_malformed_answer_has_confidence_zero():
    result = LLMRouter(KeywordLLM()).route(RouteInput(text="garbled", routes=ROUTES))
    assert (result.route, result.confidence) == ("", 0.0)


class FixedLLM(KeywordLLM):
    """Gives the same answer to every request."""

    def __init__(self, content: str):
        self.content = content

    def completion(self, prompt: ChatCompletionRequest, model: Optional[str] = None) -> ChatCompletionResponse:
        return response(self.content)


def test_a_fenced_answer_is_read_and_its_confidence_and_reason_kept_in_range():
    answer = '```json\n{"route": "research", "confidence": 1.4, "reason": "' + "x" * 500 + '"}\n```'
    result = LLMRouter(FixedLLM(answer)).route(RouteInput(text="How do vaccines work?", routes=ROUTES))
    assert (result.route, result.confidence, len(result.reason)) == ("research", 1.0, 300)


def test_the_schema_has_no_limits_strict_structured_output_refuses():
    schema = LLMRouter(FixedLLM("{}")).prompt(RouteInput(text="hi", routes=ROUTES)).response_format
    assert schema is not None
    for field in schema["properties"].values():
        assert not {"maxLength", "minLength", "minimum", "maximum"} & set(field)


def test_one_structured_completion_with_the_routes_turns_and_attachments():
    PROMPTS.clear()
    LLMRouter(KeywordLLM()).route(
        RouteInput(
            text="and the second one?",
            history=[Turn(request="Compare these papers", answer="The first says…")],
            attachments=[AttachmentSummary(name="paper.pdf", type="application/pdf")],
            routes=ROUTES,
        )
    )
    assert len(PROMPTS) == 1
    prompt = PROMPTS[0]
    assert prompt.response_format and prompt.response_format["properties"]["route"]["enum"] == ["about", "research"]
    text = str(prompt.messages[-1].content)
    for expected in (
        "about: Questions about the app itself",
        "example: What can you do?",
        "User: Compare these papers",
        "App: The first says…",
        "paper.pdf (application/pdf)",
        "and the second one?",
    ):
        assert expected in text


def test_its_model_is_injected_under_the_key_llm_key_names():
    specs = {
        "router": DependencySpec(
            class_name=get_qualified_class_name(LLMRouterResolver), properties={"llm_key": "sorter_model"}
        ),
        "sorter_model": DependencySpec(class_name=get_qualified_class_name(KeywordLLMResolver)),
    }
    resolver = specs["router"].to_resolver()
    resolver.set_dependency_specs(specs)
    router = resolver.get_or_resolve("org", "guild", "agent")
    assert isinstance(router, LLMRouter) and isinstance(router.llm, KeywordLLM)

    # The default key is router_llm; with nothing bound there, the router can't be resolved.
    default = DependencySpec(class_name=get_qualified_class_name(LLMRouterResolver)).to_resolver()
    default.set_dependency_specs({})
    try:
        default.get_or_resolve("org", "guild", "agent")
    except ValueError as e:
        assert "router_llm" in str(e)
    else:
        raise AssertionError("resolved a router with no model")


def test_the_scope_agent_decides_through_it(generator):
    spec = (
        AgentBuilder(ScopeAgent)
        .set_id("scope")
        .set_name("Request Sorter")
        .set_description("Decides how the app handles each message")
        .set_properties(
            ScopeAgentProps.model_validate(
                {
                    "routes": [
                        {"name": "about", "description": "Questions about the app itself", "reply": "I research."},
                        {"name": "research", "description": "Research questions", "topic": "RESEARCH"},
                    ],
                    "default_route": "research",
                }
            )
        )
        .set_dependency_map(
            {
                "router": DependencySpec(class_name=get_qualified_class_name(LLMRouterResolver)),
                "router_llm": DependencySpec(class_name=get_qualified_class_name(KeywordLLMResolver)),
            }
        )
        .build_spec()
    )
    agent, results = wrap_agent_for_testing(spec)
    agent.update_state = lambda *args, **kwargs: None  # type: ignore[method-assign]
    agent._on_message(
        Message(
            id_obj=generator.get_id(Priority.NORMAL),
            topics=["SCOPE"],
            sender=AgentTag(id="upa-alice", name="alice"),
            format=get_qualified_class_name(ChatCompletionRequest),
            payload={"messages": [{"role": "user", "content": "What can you do for me?"}]},
            message_history=[
                ProcessEntry(agent=AgentTag(id="upa-alice"), origin=5, result=6, processor="unwrap_and_forward_message")
            ],
        )
    )
    decision = RouteDecision.model_validate(results[-1].payload)
    assert (decision.route, decision.source, decision.reply) == ("about", "router", "I research.")
