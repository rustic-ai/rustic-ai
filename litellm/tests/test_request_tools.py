"""A request's own tools are sent with that request only, next to the configured toolset's."""

import litellm
from pydantic import BaseModel
import pytest

from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    ChatCompletionRequest,
    UserMessage,
)
from rustic_ai.core.guild.agent_ext.depends.llm.tools_manager import ToolSpec
from rustic_ai.core.guild.builders import AgentBuilder
from rustic_ai.core.messaging.core.message import AgentTag, Message
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.priority import Priority
from rustic_ai.litellm.agent import LiteLLMAgent
from rustic_ai.litellm.agent_ext.llm import LiteLLM
from rustic_ai.litellm.conf import LiteLLMConf, ToolspecListModel

from rustic_ai.testing.helpers import wrap_agent_for_testing


class Params(BaseModel):
    x: int


def tool(name: str) -> ToolSpec:
    return ToolSpec(name=name, description=name, parameter_class=Params)


REQUESTS = [
    ChatCompletionRequest(messages=[UserMessage(content="Hi")], tools=tools)
    for tools in ([tool("two").chat_tool], None, [tool("two").chat_tool])
]
SENT = [["one", "two"], ["one"], ["one", "two"]]


@pytest.fixture
def conf(monkeypatch) -> LiteLLMConf:
    monkeypatch.setenv("OPENAI_API_KEY", "dummy_key")
    return LiteLLMConf(model="gpt-4o", toolset=ToolspecListModel(tools=[tool("one")]))


@pytest.fixture
def sent(monkeypatch) -> list[list[str]]:
    """The names of the tools in each call to the provider."""
    calls: list[list[str]] = []
    complete = litellm.completion

    def record(**prompt):
        calls.append([sent_tool["function"]["name"] for sent_tool in prompt["tools"]])
        return complete(**prompt, mock_response="Hello")

    monkeypatch.setattr(litellm, "completion", record)
    return calls


def test_the_llm_sends_a_requests_tools_once(conf, sent):
    llm = LiteLLM(conf)

    for request in REQUESTS:
        llm.completion(request.model_copy(deep=True))

    assert sent == SENT


def test_the_agent_sends_a_requests_tools_once(conf, sent, generator):
    spec = AgentBuilder(LiteLLMAgent).set_name("LLM").set_description("An LLM").set_properties(conf).build_spec()
    agent, _ = wrap_agent_for_testing(spec)

    for request in REQUESTS:
        agent._on_message(
            Message(
                id_obj=generator.get_id(Priority.NORMAL),
                topics="default_topic",
                sender=AgentTag(id="tester", name="tester"),
                format=get_qualified_class_name(ChatCompletionRequest),
                payload=request.model_dump(),
            )
        )

    assert sent == SENT
