"""Contract tests for the LiteLLM dependency resolver."""

import inspect
from typing import get_args, get_origin

import pytest

from rustic_ai.core.guild.agent_ext.depends import DependencyResolver
from rustic_ai.core.guild.agent_ext.depends.llm import LLM
from rustic_ai.litellm.agent_ext.llm import LiteLLMResolver


def test_litellm_resolver_declares_llm_contract():
    for base in LiteLLMResolver.__orig_bases__:
        if get_origin(base) is DependencyResolver:
            assert get_args(base)[0] is LLM
            return
    raise AssertionError("LiteLLMResolver does not declare DependencyResolver[T]")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="The constructor writes the model into the caller's dict")
def test_litellm_resolver_leaves_the_callers_conf_alone():
    conf = {"temperature": 0.5}
    LiteLLMResolver(model="gpt-4o", conf=conf)
    assert conf == {"temperature": 0.5}


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="The default conf is one dict shared by every resolver")
def test_litellm_resolver_leaves_its_default_conf_alone():
    LiteLLMResolver(model="gpt-4o")
    default = inspect.signature(LiteLLMResolver.__init__).parameters["conf"].default
    assert not default
