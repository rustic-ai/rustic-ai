"""Choosing Uniko's answering model through a chat-model dependency."""

import os
from unittest.mock import patch

import pytest
from uniko.models import LlmSpecAdapter

from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import DependencySpec
from rustic_ai.uniko_agent.llm_mapping import (
    LITELLM_RESOLVER,
    UnsupportedMemoryModelError,
    uniko_llm_spec_from_dependency,
)
from rustic_ai.uniko_agent.resolver import UnikoResolver

LOCAL_BASE_URL = "http://127.0.0.1:55262/v1"


def litellm(model, **conf):
    properties = {"model": model}
    if conf:
        properties["conf"] = conf
    return DependencySpec(class_name=LITELLM_RESOLVER, properties=properties)


@pytest.mark.parametrize(
    "dependency, key_env, expected",
    [
        (
            litellm("openai/rustic/qwen3.5-2b-balanced", base_url=LOCAL_BASE_URL),
            None,
            {
                "provider": "llamacpp",
                "alias": "answer/llamacpp",
                "model_id": "rustic/qwen3.5-2b-balanced",
                "base_url": LOCAL_BASE_URL,
            },
        ),
        (
            litellm("openai/rustic/qwen3.5-2b-balanced", base_url=LOCAL_BASE_URL),
            "RUSTIC_LOCAL_LLM_API_KEY",
            {
                "provider": "openai_with_key_env",
                "alias": "answer/openai",
                "model_id": "rustic/qwen3.5-2b-balanced",
                "key_env": "RUSTIC_LOCAL_LLM_API_KEY",
                "base_url": LOCAL_BASE_URL,
            },
        ),
        (
            litellm("gpt-5.4"),
            None,
            {
                "provider": "openai_with_key_env",
                "alias": "answer/openai",
                "model_id": "gpt-5.4",
                "key_env": "OPENAI_API_KEY",
            },
        ),
        (
            litellm("openai/gpt-5.4"),
            "IGNORED_WITHOUT_BASE_URL",
            {
                "provider": "openai_with_key_env",
                "alias": "answer/openai",
                "model_id": "gpt-5.4",
                "key_env": "OPENAI_API_KEY",
            },
        ),
        (
            litellm("anthropic/claude-sonnet-4-6"),
            None,
            {
                "provider": "generic",
                "alias": "answer/anthropic",
                "provider_id": "remote/anthropic",
                "model_id": "claude-sonnet-4-6",
                "api_key_env": "ANTHROPIC_API_KEY",
            },
        ),
        (
            litellm("gemini/gemini-3.1-pro-preview"),
            None,
            {
                "provider": "generic",
                "alias": "answer/gemini",
                "provider_id": "remote/gemini",
                "model_id": "gemini-3.1-pro-preview",
                "api_key_env": "GEMINI_API_KEY",
            },
        ),
        (
            litellm("mistral/mistral-large-latest"),
            None,
            {
                "provider": "generic",
                "alias": "answer/mistral",
                "provider_id": "remote/mistral",
                "model_id": "mistral-large-latest",
                "api_key_env": "MISTRAL_API_KEY",
            },
        ),
        (
            litellm("cohere_chat/command-r-plus"),
            None,
            {
                "provider": "generic",
                "alias": "answer/cohere",
                "provider_id": "remote/cohere",
                "model_id": "command-r-plus",
                "api_key_env": "COHERE_API_KEY",
            },
        ),
    ],
)
def test_chat_dependencies_map_to_native_uniko_specs(dependency, key_env, expected):
    spec = uniko_llm_spec_from_dependency(dependency, key_env)
    assert spec == expected
    LlmSpecAdapter.validate_python(spec)


@pytest.mark.parametrize(
    "dependency, message",
    [
        (litellm("groq/llama-3.3-70b-versatile"), "provider 'groq' has no Uniko equivalent"),
        (litellm("bedrock/anthropic.claude-3-5-sonnet"), "provider 'bedrock'"),
        (litellm("azure/deployment"), "provider 'azure'"),
        (litellm("vertex_ai/gemini-3.1-pro-preview"), "provider 'vertex_ai'"),
        (litellm("anthropic/claude", base_url=LOCAL_BASE_URL), "only OpenAI-compatible models"),
        (
            DependencySpec(class_name="some.other.Resolver", properties={"model": "x"}),
            "is not a LiteLLM chat model",
        ),
        (DependencySpec(class_name=LITELLM_RESOLVER, properties={}), "names no model"),
    ],
)
def test_unsupported_memory_models_fail_clearly(dependency, message):
    with pytest.raises(UnsupportedMemoryModelError, match=message) as error:
        uniko_llm_spec_from_dependency(dependency)
    assert "not supported as a Uniko memory model" in str(error.value)


class TestResolverLlmDependency:
    def test_dependency_takes_precedence_over_llm_spec(self):
        resolver = UnikoResolver(
            llm_spec={"alias": "openai", "model_id": "gpt-4.1"},
            llm_dependency="memory_llm",
        )
        resolver.set_dependency_specs({"memory_llm": litellm("anthropic/claude-sonnet-4-6")})
        assert resolver._effective_llm_spec()["provider_id"] == "remote/anthropic"

    def test_llm_spec_is_used_when_the_agent_lacks_the_dependency(self):
        llm_spec = {"alias": "openai", "model_id": "gpt-4.1"}
        resolver = UnikoResolver(llm_spec=llm_spec, llm_dependency="memory_llm")
        resolver.set_dependency_specs({"llm": litellm("anthropic/claude-sonnet-4-6")})
        assert resolver._effective_llm_spec() == llm_spec

    def test_no_dependency_and_no_llm_spec_builds_without_an_llm(self):
        resolver = UnikoResolver(llm_dependency="memory_llm")
        assert resolver._effective_llm_spec() is None

    def test_resolve_builds_uniko_with_the_chosen_model(self):
        resolver = UnikoResolver(llm_dependency="memory_llm", llm_key_env="RUSTIC_LOCAL_LLM_API_KEY")
        resolver.set_dependency_specs(
            {"memory_llm": litellm("openai/rustic/qwen3.5-2b-balanced", base_url=LOCAL_BASE_URL)}
        )
        built = []
        original = UnikoResolver._build_llm_spec

        def record(self, spec):
            built.append(spec)
            return original(self, spec)

        with patch.object(UnikoResolver, "_build_llm_spec", record):
            with patch.dict(os.environ, {"RUSTIC_LOCAL_LLM_API_KEY": "local"}):
                agent = resolver.resolve("org", "guild", "agent")
        assert agent is not None
        assert built == [
            {
                "provider": "openai_with_key_env",
                "alias": "answer/openai",
                "model_id": "rustic/qwen3.5-2b-balanced",
                "key_env": "RUSTIC_LOCAL_LLM_API_KEY",
                "base_url": LOCAL_BASE_URL,
            }
        ]
        resolver.shutdown()

    def test_unsupported_dependency_fails_at_resolve(self):
        resolver = UnikoResolver(llm_dependency="memory_llm")
        resolver.set_dependency_specs({"memory_llm": litellm("groq/llama-3.3-70b-versatile")})
        with pytest.raises(UnsupportedMemoryModelError, match="groq"):
            resolver.resolve("org", "guild", "agent")
        resolver.shutdown()
