"""Translate a chat-model dependency into a native Uniko LLM spec.

Lets a guild pick Uniko's answering model with the same chat-model profiles
its other agents use, instead of embedding a Uniko-specific ``llm_spec``.
"""

from typing import Any, Dict, Optional

from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import DependencySpec

LITELLM_RESOLVER = "rustic_ai.litellm.agent_ext.llm.LiteLLMResolver"

# LiteLLM provider prefix -> (Uniko generic provider id, API key variable).
_GENERIC_PROVIDERS = {
    "anthropic": ("remote/anthropic", "ANTHROPIC_API_KEY"),
    "gemini": ("remote/gemini", "GEMINI_API_KEY"),
    "mistral": ("remote/mistral", "MISTRAL_API_KEY"),
    "cohere": ("remote/cohere", "COHERE_API_KEY"),
    "cohere_chat": ("remote/cohere", "COHERE_API_KEY"),
}


class UnsupportedMemoryModelError(ValueError):
    """The chosen chat model cannot answer for Uniko memory."""


def _unsupported(model: str, reason: str) -> UnsupportedMemoryModelError:
    return UnsupportedMemoryModelError(f"Model '{model}' is not supported as a Uniko memory model: {reason}")


def uniko_llm_spec_from_dependency(spec: DependencySpec, key_env: Optional[str] = None) -> Dict[str, Any]:
    """Build a native Uniko LLM spec dict from a chat-model dependency spec.

    Args:
        spec: The chat-model dependency, a LiteLLMResolver spec.
        key_env: Environment variable holding the key for an OpenAI-compatible
            server at ``conf.base_url``; without it such a server is reached
            without a key through Uniko's llama.cpp provider.

    Returns:
        A dict accepted by ``uniko.models.LlmSpecAdapter``.

    Raises:
        UnsupportedMemoryModelError: The dependency is not a LiteLLM chat
            model, or its provider has no Uniko equivalent.
    """
    properties = spec.properties or {}
    model = properties.get("model")
    if spec.class_name != LITELLM_RESOLVER:
        raise _unsupported(str(model or spec.class_name), f"{spec.class_name} is not a LiteLLM chat model")
    if not isinstance(model, str) or not model:
        raise _unsupported(str(model), "the dependency names no model")

    conf = properties.get("conf") or {}
    base_url = conf.get("base_url")
    prefix, _, name = model.partition("/")
    if not name:
        prefix, name = "", model

    if base_url:
        # An OpenAI-compatible server, such as Studio's local llama.cpp router.
        if prefix not in ("", "openai"):
            raise _unsupported(model, "only OpenAI-compatible models can use a custom base_url")
        if key_env:
            return {
                "provider": "openai_with_key_env",
                "alias": "answer/openai",
                "model_id": name,
                "key_env": key_env,
                "base_url": base_url,
            }
        return {"provider": "llamacpp", "alias": "answer/llamacpp", "model_id": name, "base_url": base_url}

    if prefix in ("", "openai"):
        return {
            "provider": "openai_with_key_env",
            "alias": "answer/openai",
            "model_id": name,
            "key_env": "OPENAI_API_KEY",
        }

    if prefix in _GENERIC_PROVIDERS:
        provider_id, api_key_env = _GENERIC_PROVIDERS[prefix]
        return {
            "provider": "generic",
            "alias": f"answer/{provider_id.split('/', 1)[1]}",
            "provider_id": provider_id,
            "model_id": name,
            "api_key_env": api_key_env,
        }

    raise _unsupported(model, f"provider '{prefix}' has no Uniko equivalent")
