"""A reply with reasoning and no answer gets one repair call, or fails with its own code."""

import json
from types import SimpleNamespace
from typing import ClassVar, Optional

import pytest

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
    ChatCompletionError,
    ChatCompletionRequest,
    ChatCompletionResponse,
    Choice,
    CompletionUsage,
    FinishReason,
    ResponseCodes,
    SystemMessage,
    UserMessage,
)
from rustic_ai.core.guild.builders import AgentBuilder
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.llm_agent.completion_controllers import (
    REASONING_EXHAUSTED_OUTPUT_BUDGET,
    REASONING_REPAIR_INSTRUCTION,
    CompletionControllerError,
    ReasoningExhaustedOutputBudgetError,
    StructuredContinuationController,
    TextContinuationController,
)
from rustic_ai.llm_agent.llm_agent import LLMAgent
from rustic_ai.llm_agent.llm_agent_conf import LLMAgentConfig
from rustic_ai.llm_agent.llm_agent_helper import LLMAgentHelper

from rustic_ai.testing.helpers import wrap_agent_for_testing

REASONING = "PRIVATE reasoning about the answer"


def reply(
    content: Optional[str],
    finish_reason: FinishReason = FinishReason.stop,
    reasoning: Optional[str] = REASONING,
) -> ChatCompletionResponse:
    return ChatCompletionResponse(
        id="completion",
        created=1,
        model="test-model",
        choices=[
            Choice(
                index=0,
                message=AssistantMessage(content=content, reasoning_content=reasoning),
                finish_reason=finish_reason,
            )
        ],
        usage=CompletionUsage(prompt_tokens=10, completion_tokens=20, total_tokens=30),
    )


def prompt() -> ChatCompletionRequest:
    return ChatCompletionRequest(messages=[SystemMessage(content="Be brief."), UserMessage(content="Question")])


class SequenceLLM(LLM):
    def __init__(self, responses: list[ChatCompletionResponse]):
        self.responses = list(responses)
        self.requests: list[ChatCompletionRequest] = []

    def completion(self, prompt: ChatCompletionRequest, model: Optional[str] = None) -> ChatCompletionResponse:
        self.requests.append(prompt)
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


def call(config: LLMAgentConfig, responses: list[ChatCompletionResponse], request=None):
    llm = SequenceLLM(responses)
    request = request or prompt()
    result = LLMAgentHelper.call_llm_with_plugins(
        agent=SimpleNamespace(name="Agent"),
        config=config,
        llm=llm,
        ctx=SimpleNamespace(payload=request),
        request=request,
    )
    return result, llm


def assert_repair_request(first: ChatCompletionRequest, repair: ChatCompletionRequest) -> None:
    # The same request plus one user message: no empty assistant turn, no reasoning sent back.
    assert repair.messages[:-1] == first.messages
    assert repair.messages[-1] == UserMessage(content=REASONING_REPAIR_INSTRUCTION)
    assert not any(isinstance(m, AssistantMessage) for m in repair.messages)
    assert REASONING not in repair.model_dump_json()


# --- LLMAgent without a completion controller ---------------------------------------------------


def test_flag_is_on_by_default_and_not_sent_to_the_model():
    config = LLMAgentConfig()
    assert config.repair_reasoning_only_replies is True
    assert "repair_reasoning_only_replies" not in config.get_llm_params()


def test_reasoning_only_stop_is_repaired_with_one_call():
    result, llm = call(LLMAgentConfig(), [reply(""), reply("The answer.", reasoning=None)])

    assert not result.is_error
    assert result.response.choices[0].message.content == "The answer."
    assert result.response.usage == CompletionUsage(prompt_tokens=20, completion_tokens=40, total_tokens=60)
    assert len(llm.requests) == 2
    assert_repair_request(llm.requests[0], llm.requests[1])


def test_reasoning_only_with_none_content_is_repaired():
    result, llm = call(LLMAgentConfig(), [reply(None), reply("The answer.")])

    assert not result.is_error
    assert result.response.choices[0].message.content == "The answer."
    assert len(llm.requests) == 2


def test_repair_still_empty_is_an_error():
    result, llm = call(LLMAgentConfig(), [reply(""), reply("   ")])

    assert isinstance(result.response, ChatCompletionError)
    assert result.response.status_code == ResponseCodes.RESPONSE_PROCESSING_ERROR
    assert result.response.message == "The model response could not be completed reliably."
    assert REASONING not in result.response.model_dump_json()
    assert len(llm.requests) == 2


def test_repair_cut_off_while_reasoning_is_reasoning_exhausted():
    result, llm = call(LLMAgentConfig(), [reply(""), reply("", FinishReason.length)])

    assert isinstance(result.response, ChatCompletionError)
    assert result.response.message == REASONING_EXHAUSTED_OUTPUT_BUDGET
    assert len(llm.requests) == 2


def test_reasoning_only_length_fails_with_its_own_code_and_no_repair():
    result, llm = call(LLMAgentConfig(), [reply("", FinishReason.length)])

    assert isinstance(result.response, ChatCompletionError)
    assert result.response.status_code == ResponseCodes.RESPONSE_PROCESSING_ERROR
    assert result.response.message == "reasoning_exhausted_output_budget"
    assert REASONING not in result.response.model_dump_json()
    assert len(llm.requests) == 1


def test_flag_off_passes_the_empty_reply_on():
    for finish_reason in (FinishReason.stop, FinishReason.length):
        empty = reply("", finish_reason)
        result, llm = call(LLMAgentConfig(repair_reasoning_only_replies=False), [empty])

        assert not result.is_error
        assert result.response is empty
        assert len(llm.requests) == 1


def test_replies_with_content_or_without_reasoning_are_untouched():
    answered = reply("An answer.")
    result, llm = call(LLMAgentConfig(), [answered])
    assert result.response is answered
    assert len(llm.requests) == 1

    silent = reply("", reasoning=None)
    result, llm = call(LLMAgentConfig(), [silent])
    assert result.response is silent
    assert len(llm.requests) == 1


class SequenceLLMResolver(DependencyResolver[LLM]):
    responses: ClassVar[list[ChatCompletionResponse]] = []

    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> LLM:
        return SequenceLLM(type(self).responses)


def test_agent_sends_the_code_as_an_error(generator, build_message_from_payload):
    SequenceLLMResolver.responses = [reply("", FinishReason.length)]
    agent_spec = (
        AgentBuilder(LLMAgent)
        .set_id("llm-agent")
        .set_name("LLM Agent")
        .set_description("LLM agent")
        .set_properties(LLMAgentConfig())
        .build_spec()
    )
    dependency_map = {
        "llm": DependencySpec(class_name=get_qualified_class_name(SequenceLLMResolver), properties={}),
        "filesystem": DependencySpec(
            class_name=get_qualified_class_name(FileSystemResolver),
            properties={
                "path_base": "/tmp/rustic-reasoning-only-test",
                "protocol": "file",
                "storage_options": {"auto_mkdir": True},
            },
        ),
    }
    agent, results = wrap_agent_for_testing(agent_spec, dependency_map=dependency_map)

    agent._on_message(build_message_from_payload(generator, prompt()))

    assert len(results) == 1
    error = ChatCompletionError.model_validate(results[0].payload)
    assert error.message == REASONING_EXHAUSTED_OUTPUT_BUDGET


# --- TextContinuationController ------------------------------------------------------------------


def complete_text(initial, followups=(), **options):
    controller = TextContinuationController(**options)
    prepared = controller.prepare_request(prompt())
    llm = SequenceLLM(list(followups))
    result = controller.complete(object(), object(), prepared, initial, llm)
    return result, llm, prepared


def test_text_controller_repairs_reasoning_only_stop():
    result, llm, prepared = complete_text(reply(""), [reply("The answer.", reasoning=None)])

    assert result.choices[0].message.content == "The answer."
    assert result.choices[0].message.reasoning_content is None
    assert result.usage == CompletionUsage(prompt_tokens=20, completion_tokens=40, total_tokens=60)
    assert len(llm.requests) == 1
    assert_repair_request(prepared, llm.requests[0])


def test_text_controller_repair_still_empty_fails():
    with pytest.raises(CompletionControllerError, match="no text content") as exc_info:
        complete_text(reply(""), [reply("")])
    assert not isinstance(exc_info.value, ReasoningExhaustedOutputBudgetError)


def test_text_controller_reasoning_only_length_is_reasoning_exhausted():
    with pytest.raises(ReasoningExhaustedOutputBudgetError):
        complete_text(reply("", FinishReason.length))


def test_text_controller_repair_counts_against_the_continuation_limit():
    # No continuation left, so no repair call is made.
    with pytest.raises(CompletionControllerError, match="no text content"):
        complete_text(reply(""), [], max_continuations=0)

    # The repair uses one of two calls; the cut-off answer then gets the last one.
    result, llm, _ = complete_text(
        reply(""),
        [reply("Start. ", FinishReason.length), reply("End.")],
        max_continuations=2,
    )
    assert result.choices[0].message.content == "Start. End."
    assert len(llm.requests) == 2

    with pytest.raises(CompletionControllerError, match="remained incomplete"):
        complete_text(
            reply(""),
            [reply("Start. ", FinishReason.length)],
            max_continuations=1,
        )


def test_text_controller_codes_reach_the_helper_result():
    config = LLMAgentConfig(completion_controller=TextContinuationController())

    result, _ = call(config, [reply("", FinishReason.length)])
    assert isinstance(result.response, ChatCompletionError)
    assert result.response.message == REASONING_EXHAUSTED_OUTPUT_BUDGET

    result, llm = call(config, [reply(""), reply("The answer.")])
    assert not result.is_error
    assert result.response.choices[0].message.content == "The answer."
    assert len(llm.requests) == 2


# --- StructuredContinuationController is unaffected ----------------------------------------------

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {"answer": {"type": "string", "maxLength": 4000}},
    "required": ["answer"],
}


def test_structured_controller_keeps_its_own_repair():
    structured = ChatCompletionRequest(messages=[UserMessage(content="Question")], response_format=SCHEMA)
    config = LLMAgentConfig(completion_controller=StructuredContinuationController(status_field=None))
    answer = json.dumps({"answer": "The answer.", "continuation": "complete"})

    result, llm = call(config, [reply(""), reply(answer)], request=structured)

    assert not result.is_error
    assert json.loads(result.response.choices[0].message.content) == {"answer": "The answer."}
    assert len(llm.requests) == 2
    repair_instruction = llm.requests[1].messages[-1].content
    assert repair_instruction != REASONING_REPAIR_INSTRUCTION
    assert "Replace the rejected structured chunk" in repair_instruction

    # A reasoning-only reply cut off by its limit is still the structured controller's to handle.
    result, llm = call(config, [reply("", FinishReason.length), reply(answer)], request=structured)
    assert not result.is_error
    assert len(llm.requests) == 2


# --- merge_system_messages / dedupe_messages -----------------------------------------------------


def test_merge_system_messages_keeps_order_and_drops_repeats_only_of_system_parts():
    request = ChatCompletionRequest(
        messages=[
            SystemMessage(content="A"),
            UserMessage(content="yes"),
            SystemMessage(content="B"),
            UserMessage(content="yes"),
            SystemMessage(content="A"),
        ]
    )
    merged = LLMAgentHelper.merge_system_messages(request)
    assert [(m.role, m.content) for m in merged.messages] == [
        ("system", "A\nB"),
        ("user", "yes"),
        ("user", "yes"),
    ]


def test_merge_system_messages_leaves_a_request_with_one_leading_system_message():
    request = prompt()
    assert LLMAgentHelper.merge_system_messages(request) is request
    no_system = ChatCompletionRequest(messages=[UserMessage(content="Q")])
    assert LLMAgentHelper.merge_system_messages(no_system) is no_system


def test_dedupe_messages_drops_repeated_non_system_messages():
    request = ChatCompletionRequest(
        messages=[
            SystemMessage(content="A"),
            UserMessage(content="yes"),
            SystemMessage(content="A"),
            UserMessage(content="yes"),
        ]
    )
    deduped = LLMAgentHelper.dedupe_messages(request)
    assert [m.content for m in deduped.messages] == ["A", "yes", "A"]
    assert LLMAgentHelper.dedupe_messages(request, keep_repeated=True) is request
    assert [m.content for m in LLMAgentHelper._normalize_messages(request).messages] == ["A", "yes"]
