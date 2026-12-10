from unittest.mock import MagicMock

from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    AssistantMessage,
    ChatCompletionRequest,
    ChatCompletionResponse,
    SystemMessage,
    UserMessage,
)
from rustic_ai.llm_agent.llm_agent_conf import LLMAgentConfig
from rustic_ai.llm_agent.llm_agent_helper import LLMAgentHelper


class RecordingLLM:
    def __init__(self):
        self.requests = []

    def completion(self, prompt, model=None):
        self.requests.append(prompt)
        return ChatCompletionResponse(
            id="r",
            created=1,
            model="local",
            choices=[{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        )


def _conversation():
    return ChatCompletionRequest(
        messages=[
            UserMessage(content="Write a story"),
            AssistantMessage(content="Once upon a time"),
            UserMessage(content="continue"),
            AssistantMessage(content="there was a fox"),
            UserMessage(content="continue"),
        ]
    )


def _sent(config):
    llm = RecordingLLM()
    LLMAgentHelper.call_llm_with_plugins(
        agent=MagicMock(),
        config=config,
        llm=llm,
        ctx=MagicMock(),
        request=_conversation(),
        llm_params=config.get_llm_params(),
    )
    return [(m.role.value if hasattr(m.role, "value") else m.role, m.content) for m in llm.requests[0].messages]


def test_repeated_user_messages_reach_the_model_when_kept():
    sent = _sent(LLMAgentConfig(keep_repeated_messages=True, default_system_prompt="Be brief."))
    assert [content for role, content in sent if role == "user"] == ["Write a story", "continue", "continue"]
    assert sent[-1] == ("user", "continue")


def test_repeated_messages_are_dropped_by_default():
    sent = _sent(LLMAgentConfig())
    assert [content for role, content in sent if role == "user"] == ["Write a story", "continue"]


def test_the_flag_is_not_sent_to_the_model():
    config = LLMAgentConfig(keep_repeated_messages=True)
    assert "keep_repeated_messages" not in config.get_llm_params()


def test_system_messages_are_still_combined_when_kept():
    request = ChatCompletionRequest(
        messages=[
            SystemMessage(content="A"),
            UserMessage(content="yes"),
            SystemMessage(content="A"),
            UserMessage(content="yes"),
        ]
    )
    normalized = LLMAgentHelper._normalize_messages(request, keep_repeated=True)
    assert [m.content for m in normalized.messages] == ["A", "yes", "yes"]
