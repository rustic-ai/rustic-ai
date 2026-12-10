"""Two LLMAgents with QueueBasedMemoriesStore, configured as Model Explorer runs them, each keep
their own conversation: a request holds only that agent's earlier questions and answers."""

from typing import Optional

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
from rustic_ai.core.guild.builders import AgentBuilder
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.llm_agent.llm_agent import LLMAgent
from rustic_ai.llm_agent.llm_agent_conf import LLMAgentConfig

from rustic_ai.testing.helpers import wrap_agent_for_testing

SYSTEM_PROMPT = "Answer the user's request clearly."


class RecordingLLM(LLM):
    """Answers '<agent id> answer to <question>' and records every request it gets."""

    def __init__(self, name: str):
        self.name = name
        self.requests: list[ChatCompletionRequest] = []

    def completion(self, prompt: ChatCompletionRequest, model: Optional[str] = None) -> ChatCompletionResponse:
        self.requests.append(prompt)
        question = prompt.messages[-1].content
        return ChatCompletionResponse(
            id=f"{self.name}-{len(self.requests)}",
            created=1,
            model="test-model",
            choices=[
                Choice(
                    index=0,
                    message=AssistantMessage(content=f"{self.name} answer to {question}"),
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


LLMS: dict[str, RecordingLLM] = {}


class RecordingLLMResolver(DependencyResolver[LLM]):
    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> LLM:
        return LLMS.setdefault(agent_id, RecordingLLM(agent_id))


def make_agent(agent_id: str, keep_repeated_messages: bool = True) -> LLMAgent:
    spec = (
        AgentBuilder(LLMAgent)
        .set_id(agent_id)
        .set_name(agent_id)
        .set_description("Model Explorer responder")
        .set_properties(
            LLMAgentConfig.model_validate(
                {
                    "default_system_prompt": SYSTEM_PROMPT,
                    "max_retries": 0,
                    "keep_repeated_messages": keep_repeated_messages,
                    "llm_request_wrappers": [
                        {"kind": "rustic_ai.llm_agent.memories.queue_memories_store.QueueBasedMemoriesStore"}
                    ],
                    "completion_controller": {
                        "kind": "rustic_ai.llm_agent.completion_controllers.TextContinuationController",
                        "max_continuations": 3,
                        "combined_max_characters": 64000,
                    },
                }
            )
        )
        .build_spec()
    )
    dependency_map = {
        "llm": DependencySpec(class_name=get_qualified_class_name(RecordingLLMResolver), properties={}),
        "filesystem": DependencySpec(
            class_name=get_qualified_class_name(FileSystemResolver),
            properties={
                "path_base": "/tmp/rustic-queue-memory-test",
                "protocol": "file",
                "storage_options": {"auto_mkdir": True},
            },
        ),
    }
    agent, _ = wrap_agent_for_testing(spec, dependency_map=dependency_map)
    return agent


def transcript(request: ChatCompletionRequest) -> list[tuple[str, str]]:
    return [(str(m.role.value if hasattr(m.role, "value") else m.role), m.content) for m in request.messages]


def test_each_agent_keeps_only_its_own_questions_and_answers(generator, build_message_from_payload):
    LLMS.clear()
    agents = {agent_id: make_agent(agent_id) for agent_id in ("model-1", "model-2")}

    def ask(question: str, *agent_ids: str):
        for agent_id in agent_ids:
            request = ChatCompletionRequest(messages=[UserMessage(content=question)])
            agents[agent_id]._on_message(build_message_from_payload(generator, request))

    ask("Q1", "model-1", "model-2")
    ask("Q2", "model-1")  # tagged to the first model
    ask("Q3", "model-1", "model-2")
    ask("Q4", "model-1", "model-2")
    ask("Q5", "model-1", "model-2")

    first, second = LLMS["model-1"], LLMS["model-2"]
    assert len(first.requests) == 5
    assert len(second.requests) == 4

    # The second question each model saw, and the fifth.
    assert transcript(first.requests[1]) == [
        ("system", SYSTEM_PROMPT),
        ("user", "Q1"),
        ("assistant", "model-1 answer to Q1"),
        ("user", "Q2"),
    ]
    assert transcript(second.requests[1]) == [
        ("system", SYSTEM_PROMPT),
        ("user", "Q1"),
        ("assistant", "model-2 answer to Q1"),
        ("user", "Q3"),
    ]
    assert transcript(first.requests[4]) == [("system", SYSTEM_PROMPT)] + [
        turn for q in ("Q1", "Q2", "Q3", "Q4") for turn in (("user", q), ("assistant", f"model-1 answer to {q}"))
    ] + [("user", "Q5")]
    assert transcript(second.requests[3]) == [("system", SYSTEM_PROMPT)] + [
        turn for q in ("Q1", "Q3", "Q4") for turn in (("user", q), ("assistant", f"model-2 answer to {q}"))
    ] + [("user", "Q5")]


def test_a_repeated_question_is_asked_again(generator, build_message_from_payload):
    # The store holds no message twice, so repeats are the user's own and kept.
    LLMS.clear()
    agent = make_agent("model-1")
    for question in ("continue", "continue"):
        request = ChatCompletionRequest(messages=[UserMessage(content=question)])
        agent._on_message(build_message_from_payload(generator, request))

    assert transcript(LLMS["model-1"].requests[1]) == [
        ("system", SYSTEM_PROMPT),
        ("user", "continue"),
        ("assistant", "model-1 answer to continue"),
        ("user", "continue"),
    ]
