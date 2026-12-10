from typing import get_args, get_origin
from unittest.mock import Mock

import pytest

from rustic_ai.core.guild.agent_ext.depends import DependencyResolver
from rustic_ai.core.guild.agent_ext.depends.embeddings import Embeddings
from rustic_ai.core.guild.agent_ext.depends.text_splitter import (
    CHARS_PER_TOKEN,
    SPECIAL_TOKENS,
    TextSplitter,
)
from rustic_ai.core.guild.dsl import DependencySpec
from rustic_ai.langchain.agent_ext.embeddings import openai
from rustic_ai.langchain.agent_ext.embeddings.openai import OpenAIEmbeddingsResolver
from rustic_ai.langchain.agent_ext.text_splitter.character_splitter import (
    CharacterSplitterResolver,
)
from rustic_ai.langchain.agent_ext.text_splitter.recursive_splitter import (
    RecursiveSplitterResolver,
)


def _provided_type(resolver: type[DependencyResolver]) -> type:
    for base in resolver.__orig_bases__:
        if get_origin(base) is DependencyResolver:
            return get_args(base)[0]
    raise AssertionError(f"{resolver.__name__} does not declare DependencyResolver[T]")


def test_langchain_resolvers_declare_interface_contracts():
    assert _provided_type(OpenAIEmbeddingsResolver) is Embeddings
    assert _provided_type(RecursiveSplitterResolver) is TextSplitter


def test_openai_embeddings_resolver_maps_local_compatible_configuration(monkeypatch):
    client = Mock()
    client.embed_documents.return_value = [[1.0, 0.0], [0.0, 1.0]]
    constructor = Mock(return_value=client)
    monkeypatch.setattr(openai, "LangchainOAIE", constructor)

    resolver = OpenAIEmbeddingsResolver(
        model_name="rustic/nomic-embed-default",
        model_conf={
            "openai_api_base": "http://localhost:55262/v1",
            "openai_api_key": "local-not-required",
        },
    )

    assert resolver.resolve("org", "guild", "agent").embed(["one", "two"]) == [
        [1.0, 0.0],
        [0.0, 1.0],
    ]
    constructor.assert_called_once_with(
        model="rustic/nomic-embed-default",
        deployment="rustic/nomic-embed-default",
        openai_api_base="http://localhost:55262/v1",
        openai_api_key="local-not-required",
    )


def test_openai_embeddings_can_send_plain_text_to_compatible_servers(monkeypatch):
    constructor = Mock(return_value=Mock())
    monkeypatch.setattr(openai, "LangchainOAIE", constructor)

    OpenAIEmbeddingsResolver(
        model_name="rustic/bge-small-en-v1.5",
        model_conf={
            "openai_api_base": "http://localhost:55262/v1",
            "openai_api_key": "local-not-required",
            "check_embedding_ctx_length": False,
        },
    )

    assert constructor.call_args.kwargs["check_embedding_ctx_length"] is False


def test_openai_embeddings_leave_tokenizer_default_unset(monkeypatch):
    constructor = Mock(return_value=Mock())
    monkeypatch.setattr(openai, "LangchainOAIE", constructor)

    OpenAIEmbeddingsResolver(model_name="text-embedding-3-small")

    assert "check_embedding_ctx_length" not in constructor.call_args.kwargs


def test_openai_embeddings_report_their_input_limit(monkeypatch):
    monkeypatch.setattr(openai, "LangchainOAIE", Mock(return_value=Mock()))

    def limit(**kwargs):
        return OpenAIEmbeddingsResolver(**kwargs).resolve("org", "guild", "agent").max_input_tokens

    assert limit(model_name="rustic/bge-small-en-v1.5", max_input_tokens=512) == 512
    assert limit(model_name="rustic/bge-small-en-v1.5") is None
    assert limit(model_name="text-embedding-3-small") == 8191
    assert limit(model_name="text-embedding-3-small", max_input_tokens=1000) == 1000
    with pytest.raises(ValueError):
        OpenAIEmbeddingsResolver(max_input_tokens=0)


def _embeddings_spec(max_input_tokens):
    properties = {"model_name": "rustic/bge-small-en-v1.5"}
    if max_input_tokens is not None:
        properties["max_input_tokens"] = max_input_tokens
    return DependencySpec(class_name=OpenAIEmbeddingsResolver.get_qualified_class_name(), properties=properties)


def _splitter(resolver_class, conf, embeddings=None, **kwargs):
    resolver = resolver_class(conf=conf, **kwargs)
    resolver.set_dependency_specs({} if embeddings is None else {"embeddings": embeddings})
    return resolver.resolve("org", "guild", "agent")


PROSE = "Some words in a sentence. " * 1500
PARAGRAPHS = ("A paragraph of a few words. " * 5 + "\n\n") * 200


@pytest.mark.parametrize(
    "resolver_class,text", [(RecursiveSplitterResolver, PROSE), (CharacterSplitterResolver, PARAGRAPHS)]
)
def test_splitters_fit_chunks_to_the_embeddings_beside_them(monkeypatch, resolver_class, text):
    monkeypatch.setattr(openai, "LangchainOAIE", Mock(return_value=Mock()))
    conf = {"chunk_size": 4000, "chunk_overlap": 200}

    unfitted = _splitter(resolver_class, conf).split(text)
    fitted = _splitter(resolver_class, conf, _embeddings_spec(512)).split(text)
    kept = _splitter(resolver_class, conf, _embeddings_spec(512), fit_to_embeddings=False).split(text)

    assert max(len(chunk) for chunk in unfitted) > (512 - SPECIAL_TOKENS) * CHARS_PER_TOKEN
    assert max(len(chunk) for chunk in fitted) <= (512 - SPECIAL_TOKENS) * CHARS_PER_TOKEN
    assert [len(chunk) for chunk in kept] == [len(chunk) for chunk in unfitted]


def test_splitter_keeps_chunks_that_already_fit(monkeypatch):
    monkeypatch.setattr(openai, "LangchainOAIE", Mock(return_value=Mock()))
    conf = {"chunk_size": 300, "chunk_overlap": 0}

    with_limit = _splitter(RecursiveSplitterResolver, conf, _embeddings_spec(512)).split(PROSE)
    without = _splitter(RecursiveSplitterResolver, conf).split(PROSE)

    assert with_limit == without


def test_splitter_keeps_its_size_when_embeddings_cannot_be_built(monkeypatch):
    monkeypatch.setattr(openai, "LangchainOAIE", Mock(side_effect=RuntimeError("no key")))
    conf = {"chunk_size": 4000, "chunk_overlap": 0}

    chunks = _splitter(RecursiveSplitterResolver, conf, _embeddings_spec(128)).split(PROSE)

    assert max(len(chunk) for chunk in chunks) > (128 - SPECIAL_TOKENS) * CHARS_PER_TOKEN


def test_splitter_reads_embeddings_under_its_key(monkeypatch):
    monkeypatch.setattr(openai, "LangchainOAIE", Mock(return_value=Mock()))
    resolver = RecursiveSplitterResolver(conf={"chunk_size": 4000, "chunk_overlap": 0}, embeddings_key="small")
    resolver.set_dependency_specs({"small": _embeddings_spec(128)})

    chunks = resolver.resolve("org", "guild", "agent").split(PROSE)

    assert max(len(chunk) for chunk in chunks) <= (128 - SPECIAL_TOKENS) * CHARS_PER_TOKEN
