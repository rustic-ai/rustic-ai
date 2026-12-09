"""Provider failures reach the guild as a ChatCompletionError with a status the routes can read."""

from types import SimpleNamespace

import httpx
import openai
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
    ChatCompletionError,
    ChatCompletionRequest,
    ResponseCodes,
    UserMessage,
)
from rustic_ai.core.guild.builders import AgentBuilder
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.llm_agent.llm_agent import LLMAgent
from rustic_ai.llm_agent.llm_agent_conf import LLMAgentConfig
from rustic_ai.llm_agent.llm_agent_helper import response_code_for_status

from rustic_ai.testing.helpers import wrap_agent_for_testing

REQUEST = httpx.Request("POST", "https://provider.invalid/v1/chat/completions")


def status_error(status: int) -> openai.APIStatusError:
    response = httpx.Response(status, request=REQUEST, json={"error": {"message": "failure"}})
    return openai.APIStatusError("failure", response=response, body={"error": {"message": "failure"}})


class RaisingLLM(LLM):
    error: Exception = RuntimeError("unset")

    def completion(self, *args, **kwargs):
        raise RaisingLLM.error

    async def async_completion(self, *args, **kwargs):
        raise RaisingLLM.error

    @property
    def model(self) -> str:
        return "test-model"

    def get_config(self) -> dict:
        return {"model": self.model}


class RaisingLLMResolver(DependencyResolver[LLM]):
    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> LLM:
        return RaisingLLM()


def make_agent() -> LLMAgent:
    spec = (
        AgentBuilder(LLMAgent)
        .set_id("error-agent")
        .set_name("Error Agent")
        .set_description("Tests provider errors")
        .set_properties(LLMAgentConfig(model="test-model"))
        .build_spec()
    )
    dependency_map = {
        "llm": DependencySpec(class_name=get_qualified_class_name(RaisingLLMResolver), properties={}),
        "filesystem": DependencySpec(
            class_name=get_qualified_class_name(FileSystemResolver),
            properties={
                "path_base": "/tmp/rustic-provider-error-test",
                "protocol": "file",
                "storage_options": {"auto_mkdir": True},
            },
        ),
    }
    agent, _ = wrap_agent_for_testing(spec, dependency_map=dependency_map)
    return agent


def errors_for(error: Exception) -> list[ChatCompletionError]:
    RaisingLLM.error = error
    agent = make_agent()
    errors: list[ChatCompletionError] = []
    ctx = SimpleNamespace(
        payload=ChatCompletionRequest(messages=[UserMessage(content="Question")]),
        send_error=errors.append,
        send=lambda *args, **kwargs: pytest.fail("no response expected"),
        agent=agent,
        _direct_send=lambda **kwargs: None,
    )
    LLMAgent.invoke_llm.__wfn__(agent, ctx, RaisingLLM())
    return errors


@pytest.mark.parametrize(
    "status, expected",
    [
        (402, ResponseCodes.PAYMENT_REQUIRED_ERROR),
        (502, ResponseCodes.BAD_GATEWAY_ERROR),
        (503, ResponseCodes.SERVICE_UNAVAILABLE_ERROR),
        (429, ResponseCodes.RATE_LIMIT_ERROR),
        (418, ResponseCodes.INTERNAL_SERVER_ERROR),
    ],
)
def test_status_errors_become_chat_completion_errors(status, expected):
    errors = errors_for(status_error(status))
    assert len(errors) == 1
    assert errors[0].status_code == expected


def test_timeout_becomes_api_timeout_error():
    errors = errors_for(openai.APITimeoutError(request=REQUEST))
    assert [e.status_code for e in errors] == [ResponseCodes.API_TIMEOUT_ERROR]


def test_connection_error_becomes_api_connection_error():
    errors = errors_for(openai.APIConnectionError(request=REQUEST))
    assert [e.status_code for e in errors] == [ResponseCodes.API_CONNECTION_ERROR]


def test_unknown_status_maps_to_internal_server_error():
    assert response_code_for_status(599) == ResponseCodes.INTERNAL_SERVER_ERROR
    assert response_code_for_status(401) == ResponseCodes.AUTHENTICATION_ERROR
