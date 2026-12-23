"""``stream: true`` makes no difference: the caller gets the whole answer, as it does without it."""

import asyncio

import litellm
import pytest

from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    UserMessage,
)
from rustic_ai.core.guild.builders import AgentBuilder
from rustic_ai.core.messaging.core.message import AgentTag, Message
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.priority import Priority
from rustic_ai.litellm.agent import LiteLLMAgent
from rustic_ai.litellm.agent_ext.llm import LiteLLMResolver
from rustic_ai.litellm.conf import LiteLLMConf

from rustic_ai.testing.helpers import wrap_agent_for_testing

REQUEST = ChatCompletionRequest(messages=[UserMessage(content="Hi")])


@pytest.fixture(autouse=True)
def provider(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "dummy_key")
    complete, acomplete = litellm.completion, litellm.acompletion

    def answer(**prompt):
        assert not prompt.get("stream")
        return complete(**prompt, mock_response="Hello there")

    async def answer_async(**prompt):
        assert not prompt.get("stream")
        return await acomplete(**prompt, mock_response="Hello there")

    monkeypatch.setattr(litellm, "completion", answer)
    monkeypatch.setattr(litellm, "acompletion", answer_async)


def check(response: ChatCompletionResponse) -> None:
    [choice] = response.choices
    assert (choice.message.content, choice.finish_reason) == ("Hello there", "stop")
    assert response.usage.prompt_tokens > 0 and response.usage.completion_tokens > 0


def test_the_llm_answers_whole():
    llm = LiteLLMResolver(model="gpt-4o", conf={"stream": True}).resolve("org", "guild", "agent")

    check(llm.completion(REQUEST))
    check(asyncio.run(llm.async_completion(REQUEST)))


def test_the_agent_answers_whole(generator):
    conf = LiteLLMConf(model="gpt-4o", stream=True)
    spec = AgentBuilder(LiteLLMAgent).set_name("LLM").set_description("An LLM").set_properties(conf).build_spec()
    agent, results = wrap_agent_for_testing(spec)

    agent._on_message(
        Message(
            id_obj=generator.get_id(Priority.NORMAL),
            topics="default_topic",
            sender=AgentTag(id="tester", name="tester"),
            format=get_qualified_class_name(ChatCompletionRequest),
            payload=REQUEST.model_dump(),
        )
    )

    check(ChatCompletionResponse.model_validate(results[0].payload))
