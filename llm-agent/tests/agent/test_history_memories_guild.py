"""HistoryBasedMemoriesStore in running guilds: a debate between two agents, and a tool loop."""

import json
import time
from typing import Optional

from pydantic import BaseModel

from rustic_ai.core.agents.testutils.probe_agent import ProbeAgent
from rustic_ai.core.guild.agent import Agent, ProcessContext, processor
from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import (
    DependencyResolver,
    DependencySpec,
)
from rustic_ai.core.guild.agent_ext.depends.llm.llm import LLM
from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    AssistantMessage,
    ChatCompletionMessageToolCall,
    ChatCompletionRequest,
    ChatCompletionResponse,
    Choice,
    FinishReason,
    FunctionCall,
    ToolType,
    UserMessage,
)
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder
from rustic_ai.core.guild.dsl import GuildTopics
from rustic_ai.core.messaging.core.message import RoutingSlip
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.llm_agent.llm_agent import LLMAgent
from rustic_ai.llm_agent.llm_agent_conf import LLMAgentConfig

REQUEST = get_qualified_class_name(ChatCompletionRequest)
RESPONSE = get_qualified_class_name(ChatCompletionResponse)
STORE = "rustic_ai.llm_agent.memories.history_memories_store.HistoryBasedMemoriesStore"

# agent id → the requests its model received, each as (role, name, text or tool calls) tuples
RECEIVED: dict[str, list] = {}
# agent id → replies to give in turn: text, or a tool call {"name", "args"}
SCRIPTS: dict[str, list] = {}


def summary(message) -> tuple:
    role = str(getattr(message.role, "value", message.role))
    if getattr(message, "tool_calls", None):
        return (role, [(c.function.name, c.function.arguments) for c in message.tool_calls])
    if role == "tool":
        return (role, message.content)
    content = message.content if isinstance(message.content, str) else str(message.content)
    return (role, getattr(message, "name", None), content)


class StubLLM(LLM):
    def __init__(self, agent_id: str):
        self.agent_id = agent_id
        self.calls = 0

    def completion(self, prompt: ChatCompletionRequest, model: Optional[str] = None) -> ChatCompletionResponse:
        self.calls += 1
        RECEIVED.setdefault(self.agent_id, []).append([summary(m) for m in prompt.messages])
        script = SCRIPTS.get(self.agent_id)
        reply = script[self.calls - 1] if script else f"{self.agent_id} turn {self.calls}"
        if isinstance(reply, dict):
            call = ChatCompletionMessageToolCall(
                id="model-call-id",
                type=ToolType.function,
                function=FunctionCall(name=reply["name"], arguments=json.dumps(reply["args"])),
            )
            message, finish = AssistantMessage(content=None, tool_calls=[call]), FinishReason.tool_calls
        else:
            message, finish = AssistantMessage(content=reply), FinishReason.stop
        choice = Choice(index=0, message=message, finish_reason=finish)
        return ChatCompletionResponse(id=f"{self.agent_id}-{self.calls}", created=1, model="stub", choices=[choice])

    async def async_completion(self, prompt, model=None):
        return self.completion(prompt, model)

    @property
    def model(self) -> str:
        return "stub"

    def get_config(self) -> dict:
        return {"model": "stub"}


_LLMS: dict[str, StubLLM] = {}


class StubLLMResolver(DependencyResolver[LLM]):
    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> LLM:
        return _LLMS.setdefault(agent_id, StubLLM(agent_id))


class LookupParams(BaseModel):
    city: str


class LookupResult(BaseModel):
    city: str
    temperature_c: int


class ToolAgent(Agent):
    @processor(LookupParams)
    def lookup(self, ctx: ProcessContext[LookupParams]):
        ctx.send(LookupResult(city=ctx.payload.city, temperature_c=21))


DEPENDENCIES = {"llm": DependencySpec(class_name=get_qualified_class_name(StubLLMResolver), properties={})}


def llm_agent(agent_id: str, name: str, topic: str, prompt: str, wrappers: list):
    return (
        AgentBuilder(LLMAgent)
        .set_id(agent_id)
        .set_name(name)
        .set_description(name)
        .add_additional_topic(topic)
        .listen_to_default_topic(False)
        .set_properties(
            LLMAgentConfig.model_validate(
                {
                    "default_system_prompt": prompt,
                    "max_retries": 0,
                    "keep_repeated_messages": True,
                    "llm_request_wrappers": wrappers,
                }
            )
        )
        .build_spec()
    )


def probe_spec(*topics: str):
    builder = AgentBuilder(ProbeAgent).set_id("user_probe").set_name("User").set_description("probe")
    for topic in topics:
        builder = builder.add_additional_topic(topic)
    return builder.build_spec()


def wait_for(agent_id: str, calls: int, timeout: float = 20.0):
    """Until the agent's model has been called this many times."""
    deadline = time.time() + timeout
    while time.time() < deadline and len(RECEIVED.get(agent_id, [])) < calls:
        time.sleep(0.05)


def reply_route(sender: str, to: str, times: int) -> dict:
    """The reply's text, as a one-message request to the other agent, with the chain's history."""
    return {
        "agent": {"name": sender},
        "message_format": RESPONSE,
        "destination": {"topics": to},
        "route_times": times,
        "transformer": {
            "style": "content_based_router",
            "handler": '({"format": "%s", "payload": {"messages": [{"role": "user", "content": '
            '$.payload.choices[0].message.content}]}, "enrich_with_history": 20})' % REQUEST,
        },
    }


def test_each_debater_sees_its_own_turns_as_its_own():
    RECEIVED.clear()
    SCRIPTS.clear()
    _LLMS.clear()
    store = {"kind": STORE, "merge_consecutive": True}
    routes = RoutingSlip.model_validate(
        {"steps": [reply_route("Debater A", "debate_b", 3), reply_route("Debater B", "debate_a", 2)]}
    )
    guild = (
        GuildBuilder(f"hbms_debate_{time.time_ns()}", "Debate", "debate")
        .add_agent_spec(llm_agent("debater_a", "Debater A", "debate_a", "You are A.", [store]))
        .add_agent_spec(llm_agent("debater_b", "Debater B", "debate_b", "You are B.", [store]))
        .set_dependency_map(DEPENDENCIES)
        .set_routes(routes)
        .launch("org")
    )
    try:
        probe: ProbeAgent = guild._add_local_agent(probe_spec(GuildTopics.DEFAULT_TOPICS[0]))
        probe.publish_with_guild_route(
            topic="debate_a", payload=ChatCompletionRequest(messages=[UserMessage(content="Cats or dogs?")])
        )
        wait_for("debater_a", 3)
        wait_for("debater_b", 3)
    finally:
        guild.shutdown()

    a, b = RECEIVED["debater_a"], RECEIVED["debater_b"]
    assert len(a) == 3 and len(b) == 3
    assert a[2] == [
        ("system", None, "You are A."),
        ("user", "User", "Cats or dogs?"),
        ("assistant", None, "debater_a turn 1"),
        ("user", "Debater_B", "debater_b turn 1"),
        ("assistant", None, "debater_a turn 2"),
        ("user", "Debater_B", "debater_b turn 2"),
    ]
    # Debater B's first user turns (the topic, A's opening) are merged: roles alternate.
    assert b[2] == [
        ("system", None, "You are B."),
        ("user", None, "User: Cats or dogs?\n\nDebater_A: debater_a turn 1"),
        ("assistant", None, "debater_b turn 1"),
        ("user", "Debater_A", "debater_a turn 2"),
        ("assistant", None, "debater_b turn 2"),
        ("user", "Debater_A", "debater_a turn 3"),
    ]


def test_a_tool_result_comes_back_after_its_call():
    RECEIVED.clear()
    SCRIPTS.clear()
    _LLMS.clear()
    SCRIPTS["orch"] = [{"name": "lookup", "args": {"city": "Paris"}}, "It is 21C in Paris."]
    tools = {
        "kind": "rustic_ai.llm_agent.tools.tools_manager_plugin.ToolsManagerPlugin",
        "toolset": {
            "tools": [
                {
                    "name": "lookup",
                    "description": "Look up the weather",
                    "parameter_class": get_qualified_class_name(LookupParams),
                }
            ]
        },
    }
    routes = RoutingSlip.model_validate(
        {
            "steps": [
                {
                    "agent": {"name": "Orchestrator"},
                    "message_format": get_qualified_class_name(LookupParams),
                    "destination": {"topics": "tools"},
                    "route_times": -1,
                },
                {
                    "agent": {"name": "Tool Agent"},
                    "message_format": get_qualified_class_name(LookupResult),
                    "destination": {"topics": "orch"},
                    "route_times": -1,
                    "transformer": {
                        "style": "content_based_router",
                        "handler": '({"format": "%s", "payload": {"messages": [{"role": "user", "content": '
                        '"Tool result: " & $string($.payload)}]}, "enrich_with_history": 20})' % REQUEST,
                    },
                },
            ]
        }
    )
    tool_agent = (
        AgentBuilder(ToolAgent)
        .set_id("tool_agent")
        .set_name("Tool Agent")
        .set_description("tool")
        .add_additional_topic("tools")
        .listen_to_default_topic(False)
        .build_spec()
    )
    guild = (
        GuildBuilder(f"hbms_tools_{time.time_ns()}", "Tools", "tool loop")
        .add_agent_spec(llm_agent("orch", "Orchestrator", "orch", "You orchestrate.", [{"kind": STORE}, tools]))
        .add_agent_spec(tool_agent)
        .set_dependency_map(DEPENDENCIES)
        .set_routes(routes)
        .launch("org")
    )
    try:
        probe: ProbeAgent = guild._add_local_agent(probe_spec(GuildTopics.DEFAULT_TOPICS[0], "tools", "orch"))
        probe.publish_with_guild_route(
            topic="orch", payload=ChatCompletionRequest(messages=[UserMessage(content="Weather in Paris?")])
        )
        wait_for("orch", 2)
        tool_message = next(m for m in probe.get_messages() if m.format == get_qualified_class_name(LookupParams))
    finally:
        guild.shutdown()

    assert len(RECEIVED.get("orch", [])) == 2, {k: len(v) for k, v in RECEIVED.items()}
    second = RECEIVED["orch"][1]
    assert second[:2] == [("system", None, "You orchestrate."), ("user", "User", "Weather in Paris?")]
    assert second[2] == ("assistant", [("lookup", json.dumps({"city": "Paris"}))])
    assert second[3] == ("tool", 'Tool result: {"city":"Paris","temperature_c":21}')
    assert len(second) == 4
    assert tool_message.id  # the call id is call_<this id>; checked in the unit tests
