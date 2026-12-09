"""ReActAgent sends every request with one system message, at index 0.

Some chat templates (Qwen's) refuse a system message anywhere else. The agent's
own prompt comes first in that message, then the incoming system messages, then
what request preprocessors add.
"""

import json
from typing import Any, ClassVar, List, Optional

from pydantic import BaseModel

from rustic_ai.core.guild.agent import Agent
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
    SystemMessage,
    ToolType,
    UserMessage,
)
from rustic_ai.core.guild.agent_ext.depends.llm.tools_manager import ToolSpec
from rustic_ai.core.guild.builders import AgentBuilder
from rustic_ai.llm_agent.plugins.request_preprocessor import RequestPreprocessor
from rustic_ai.llm_agent.react import (
    DEFAULT_REACT_SYSTEM_PROMPT,
    ReActAgent,
    ReActAgentConfig,
    ReActToolset,
)

from rustic_ai.testing.helpers import wrap_agent_for_testing

INCOMING = "The user is a data analyst."
FILE_LIST = "Uploaded files: sales.csv"
ITERATION_NOTE = "Iteration note."


class AddParams(BaseModel):
    a: int
    b: int


class AddToolset(ReActToolset):
    def get_toolspecs(self) -> List[ToolSpec]:
        return [ToolSpec(name="add", description="Add two integers", parameter_class=AddParams)]

    def execute(self, tool_name: str, args: Any) -> str:
        return str(args.a + args.b)


def _insert_after_last_system(request: ChatCompletionRequest, content: str) -> ChatCompletionRequest:
    """Insert a system message the way pandas-analyst's FileUrlPreprocessor does."""
    messages = list(request.messages)
    last = max((i for i, m in enumerate(messages) if isinstance(m, SystemMessage)), default=-1)
    messages.insert(last + 1, SystemMessage(content=content))
    return request.model_copy(update={"messages": messages})


class FileListPreprocessor(RequestPreprocessor):
    def preprocess(self, agent: Agent, ctx, request: ChatCompletionRequest, llm: LLM) -> ChatCompletionRequest:
        return _insert_after_last_system(request, FILE_LIST)


class IterationNotePreprocessor(RequestPreprocessor):
    def preprocess(self, agent: Agent, ctx, request: ChatCompletionRequest, llm: LLM) -> ChatCompletionRequest:
        return _insert_after_last_system(request, ITERATION_NOTE)


def _response(content: Optional[str], tool_calls=None) -> ChatCompletionResponse:
    return ChatCompletionResponse(
        id="r",
        created=1,
        model="test-model",
        choices=[
            Choice(
                index=0,
                message=AssistantMessage(content=content, tool_calls=tool_calls),
                finish_reason=FinishReason.tool_calls if tool_calls else FinishReason.stop,
            )
        ],
    )


class RecordingLLM(LLM):
    def __init__(self, responses: list[ChatCompletionResponse]):
        self.responses = responses
        self.requests: list[ChatCompletionRequest] = []

    def completion(self, prompt: ChatCompletionRequest, model: Optional[str] = None) -> ChatCompletionResponse:
        self.requests.append(prompt.model_copy(deep=True))
        return self.responses.pop(0)

    async def async_completion(
        self, prompt: ChatCompletionRequest, model: Optional[str] = None
    ) -> ChatCompletionResponse:
        return self.completion(prompt, model)

    @property
    def model(self) -> str:
        return "test-model"

    def get_config(self) -> dict:
        return {"model": self.model}


class ToolThenAnswerLLMResolver(DependencyResolver[LLM]):
    last_llm: ClassVar[Optional[RecordingLLM]] = None

    def __init__(self):
        super().__init__()
        tool_call = ChatCompletionMessageToolCall(
            id="call-1",
            type=ToolType.function,
            function=FunctionCall(name="add", arguments=json.dumps({"a": 2, "b": 3})),
        )
        self.llm = RecordingLLM([_response(None, [tool_call]), _response("5")])
        type(self).last_llm = self.llm

    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> LLM:
        return self.llm


def _run(generator, build_message_from_payload, **config) -> RecordingLLM:
    agent_spec = (
        AgentBuilder(ReActAgent)
        .set_id("react_agent")
        .set_name("ReAct Agent")
        .set_description("ReAct agent")
        .set_properties(ReActAgentConfig(model="test-model", toolset=AddToolset(), **config))
        .build_spec()
    )
    dependency_map = {"llm": DependencySpec(class_name=f"{__name__}.ToolThenAnswerLLMResolver", properties={})}
    agent, results = wrap_agent_for_testing(agent_spec, dependency_map=dependency_map)
    agent._on_message(
        build_message_from_payload(
            generator,
            ChatCompletionRequest(messages=[SystemMessage(content=INCOMING), UserMessage(content="What is 2 + 3?")]),
        )
    )
    assert len(results) == 1
    output = ChatCompletionResponse.model_validate(results[0].payload)
    assert output.choices[0].message.content == "5"
    llm = ToolThenAnswerLLMResolver.last_llm
    assert llm is not None
    assert len(llm.requests) == 2
    return llm


def _system_messages(request: ChatCompletionRequest) -> list[SystemMessage]:
    return [m for m in request.messages if isinstance(m, SystemMessage)]


def test_preprocessor_system_message_is_merged_on_every_call(generator, build_message_from_payload):
    llm = _run(generator, build_message_from_payload, request_preprocessors=[FileListPreprocessor()])

    expected = f"{DEFAULT_REACT_SYSTEM_PROMPT}\n{INCOMING}\n{FILE_LIST}"
    for request in llm.requests:
        assert len(_system_messages(request)) == 1
        assert isinstance(request.messages[0], SystemMessage)
        assert request.messages[0].content == expected

    # The second call carries the loop's tool call and result after the system message.
    second = llm.requests[1]
    assert [m.role.value if hasattr(m.role, "value") else m.role for m in second.messages] == [
        "system",
        "user",
        "assistant",
        "tool",
    ]


def test_iteration_preprocessor_system_message_is_merged_on_later_iterations(generator, build_message_from_payload):
    llm = _run(
        generator,
        build_message_from_payload,
        request_preprocessors=[FileListPreprocessor()],
        iteration_preprocessors=[IterationNotePreprocessor()],
    )

    expected = f"{DEFAULT_REACT_SYSTEM_PROMPT}\n{INCOMING}\n{FILE_LIST}\n{ITERATION_NOTE}"
    for request in llm.requests:
        assert len(_system_messages(request)) == 1
        assert isinstance(request.messages[0], SystemMessage)
        assert request.messages[0].content == expected


def test_own_prompt_comes_first_without_preprocessors(generator, build_message_from_payload):
    llm = _run(generator, build_message_from_payload, system_prompt="Solve it with tools.")

    for request in llm.requests:
        assert len(_system_messages(request)) == 1
        assert request.messages[0].content == f"Solve it with tools.\n{INCOMING}"
