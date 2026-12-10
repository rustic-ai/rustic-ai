"""StateBackedMemoriesStore in a running guild: memories kept in the agent's state, and loaded again
when the agent restarts. A small keeper agent answers state requests, as the guild manager does."""

import time
from typing import Optional

from rustic_ai.core.agents.testutils.probe_agent import ProbeAgent
from rustic_ai.core.guild.agent import Agent, ProcessContext, processor
from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import (
    DependencyResolver,
    DependencySpec,
)
from rustic_ai.core.guild.agent_ext.depends.filesystem.filesystem import (
    FileSystemResolver,
)
from rustic_ai.core.guild.agent_ext.depends.llm.llm import LLM
from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    AssistantMessage,
    ChatCompletionRequest,
    ChatCompletionResponse,
    Choice,
    FinishReason,
    UserMessage,
)
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder
from rustic_ai.core.guild.dsl import GuildTopics
from rustic_ai.core.state.manager.in_memory_state_manager import InMemoryStateManager
from rustic_ai.core.state.models import (
    StateFetchRequest,
    StateFetchResponse,
    StateOwner,
    StateUpdateRequest,
    StateUpdateResponse,
)
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.priority import Priority
from rustic_ai.llm_agent.llm_agent import LLMAgent
from rustic_ai.llm_agent.llm_agent_conf import LLMAgentConfig

SYSTEM_PROMPT = "Answer briefly."
STORE = "rustic_ai.llm_agent.memories.state_memories_store.StateBackedMemoriesStore"

STATES = InMemoryStateManager()
FETCHES: list[str] = []  # agent ids whose state the keeper was asked for
REQUESTS: dict[str, list[ChatCompletionRequest]] = {}


class StateKeeper(Agent):
    """Answers state requests from a state manager that outlives the agents."""

    @processor(StateFetchRequest, handle_essential=True)
    def fetch(self, ctx: ProcessContext[StateFetchRequest]):
        FETCHES.append(ctx.payload.agent_id or "")
        ctx._direct_send(
            priority=Priority.NORMAL,
            format=get_qualified_class_name(StateFetchResponse),
            payload=STATES.get_state(ctx.payload).model_dump(),
            topics=[GuildTopics.STATE_TOPIC],
        )

    @processor(StateUpdateRequest, handle_essential=True)
    def update(self, ctx: ProcessContext[StateUpdateRequest]):
        ctx._direct_send(
            priority=Priority.NORMAL,
            format=get_qualified_class_name(StateUpdateResponse),
            payload=STATES.update_state(ctx.payload).model_dump(),
            topics=[GuildTopics.STATE_TOPIC],
        )


class EchoLLM(LLM):
    def __init__(self, agent_id: str):
        self.agent_id = agent_id

    def completion(self, prompt: ChatCompletionRequest, model: Optional[str] = None) -> ChatCompletionResponse:
        REQUESTS.setdefault(self.agent_id, []).append(prompt)
        return ChatCompletionResponse(
            id=f"r{len(REQUESTS[self.agent_id])}",
            created=1,
            model="test-model",
            choices=[
                Choice(
                    index=0,
                    message=AssistantMessage(content=f"answer to {prompt.messages[-1].content}"),
                    finish_reason=FinishReason.stop,
                )
            ],
        )

    async def async_completion(self, prompt, model=None):
        return self.completion(prompt, model)

    @property
    def model(self) -> str:
        return "test-model"

    def get_config(self) -> dict:
        return {"model": self.model}


class EchoLLMResolver(DependencyResolver[LLM]):
    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> LLM:
        return EchoLLM(agent_id)


def llm_agent_spec(agent_id: str, memory_size: int):
    return (
        AgentBuilder(LLMAgent)
        .set_id(agent_id)
        .set_name(agent_id)
        .set_description("Remembers in its state")
        .add_additional_topic("questions")
        .listen_to_default_topic(False)
        .set_properties(
            LLMAgentConfig.model_validate(
                {
                    "default_system_prompt": SYSTEM_PROMPT,
                    "max_retries": 0,
                    "llm_request_wrappers": [{"kind": STORE, "memory_size": memory_size}],
                }
            )
        )
        .build_spec()
    )


def until(condition, timeout: float = 15.0):
    deadline = time.time() + timeout
    while time.time() < deadline and not condition():
        time.sleep(0.05)
    assert condition()


def transcript(request: ChatCompletionRequest) -> list[tuple[str, str]]:
    return [(str(getattr(m.role, "value", m.role)), m.content) for m in request.messages]


def stored(guild_id: str, agent_id: str) -> dict:
    return STATES.get_state(
        StateFetchRequest(state_owner=StateOwner.AGENT, guild_id=guild_id, agent_id=agent_id)
    ).state.get("memories", {})


def run(memory_size: int, questions_before: list[str], questions_after: list[str], restart: bool):
    agent_id = f"remembering_{time.time_ns()}"
    keeper = AgentBuilder(StateKeeper).set_id("keeper").set_name("Keeper").set_description("state").build_spec()
    spec = llm_agent_spec(agent_id, memory_size)
    guild = (
        GuildBuilder(f"sbms_{time.time_ns()}", "State memories", "test")
        .add_agent_spec(keeper)
        .add_agent_spec(spec)
        .set_dependency_map(
            {
                "llm": DependencySpec(class_name=get_qualified_class_name(EchoLLMResolver)),
                "filesystem": DependencySpec(
                    class_name=get_qualified_class_name(FileSystemResolver),
                    properties={
                        "path_base": "/tmp/rustic-state-memory-test",
                        "protocol": "file",
                        "storage_options": {"auto_mkdir": True},
                    },
                ),
            }
        )
        .launch("org")
    )
    try:
        probe: ProbeAgent = guild._add_local_agent(
            AgentBuilder(ProbeAgent).set_id("probe").set_name("Probe").set_description("probe").build_spec()
        )
        until(lambda: FETCHES.count(agent_id) >= 1)  # loaded at start

        def ask(question: str):
            count = len(REQUESTS.get(agent_id, []))
            probe.publish("questions", ChatCompletionRequest(messages=[UserMessage(content=question)]))
            until(lambda: len(REQUESTS.get(agent_id, [])) > count)

        for question in questions_before:
            ask(question)
        expected = 2 * len(questions_before)
        until(lambda: len(stored(guild.id, agent_id)) == min(expected, memory_size))

        if restart:
            guild.remove_agent(agent_id)
            guild.launch_agent(spec)
            until(lambda: FETCHES.count(agent_id) >= 2)
            time.sleep(0.3)  # the fetched state reaching the agent

        for question in questions_after:
            ask(question)
        expected += 2 * len(questions_after)
        until(lambda: len(stored(guild.id, agent_id)) == min(expected, memory_size))
        return REQUESTS[agent_id], stored(guild.id, agent_id)
    finally:
        guild.shutdown()


def test_a_fresh_agent_remembers_each_turn_in_its_state():
    requests, memories = run(12, ["Q1", "Q2"], [], restart=False)

    assert transcript(requests[1]) == [
        ("system", SYSTEM_PROMPT),
        ("user", "Q1"),
        ("assistant", "answer to Q1"),
        ("user", "Q2"),
    ]
    # Kept in order, and without the system prompt.
    assert [m["content"] for _, m in sorted(memories.items())] == ["Q1", "answer to Q1", "Q2", "answer to Q2"]


def test_only_the_last_memory_size_messages_are_kept():
    requests, memories = run(3, ["Q1", "Q2", "Q3"], [], restart=False)

    assert [m["content"] for _, m in sorted(memories.items())] == ["answer to Q2", "Q3", "answer to Q3"]
    # The third question is asked with the last three messages.
    assert transcript(requests[2]) == [
        ("system", SYSTEM_PROMPT),
        ("assistant", "answer to Q1"),
        ("user", "Q2"),
        ("assistant", "answer to Q2"),
        ("user", "Q3"),
    ]


def test_memories_survive_a_restart():
    requests, memories = run(12, ["Q1", "Q2"], ["Q3"], restart=True)

    assert transcript(requests[-1]) == [
        ("system", SYSTEM_PROMPT),
        ("user", "Q1"),
        ("assistant", "answer to Q1"),
        ("user", "Q2"),
        ("assistant", "answer to Q2"),
        ("user", "Q3"),
    ]
    assert [m["content"] for _, m in sorted(memories.items())] == [
        "Q1",
        "answer to Q1",
        "Q2",
        "answer to Q2",
        "Q3",
        "answer to Q3",
    ]
