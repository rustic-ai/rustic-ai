import logging
from typing import List

import pytest

from rustic_ai.core.guild.agent_ext.depends import DependencyResolver
from rustic_ai.core.guild.agent_ext.depends.embeddings import Embeddings
from rustic_ai.core.guild.agent_ext.depends.text_splitter import (
    CHARS_PER_TOKEN,
    SPECIAL_TOKENS,
    ChunkSize,
    EmbeddingsFittedSplitterResolver,
    TextSplitter,
    embeddings_input_limit,
    fit_chunk_size,
)
from rustic_ai.core.guild.dsl import DependencySpec


def char_limit(max_input_tokens: int) -> int:
    """The longest chunk, in characters, for a model taking this many tokens."""
    return (max_input_tokens - SPECIAL_TOKENS) * CHARS_PER_TOKEN


class FixedEmbeddings(Embeddings):
    def __init__(self, max_input_tokens):
        self.max_input_tokens = max_input_tokens

    def embed(self, text: List[str]) -> List[List[float]]:
        return [[0.0] for _ in text]


class SilentEmbeddings(Embeddings):
    """Embeddings from before models reported a limit: no attribute set."""

    def embed(self, text: List[str]) -> List[List[float]]:
        return [[0.0] for _ in text]


class LimitedEmbeddingsResolver(DependencyResolver[Embeddings]):
    """Embeddings whose limit depends on the guild, as when two guilds bind
    different models."""

    def __init__(self, limits: dict = {}, default=None, fail: bool = False, silent: bool = False):
        super().__init__()
        self.limits = limits
        self.default = default
        self.fail = fail
        self.silent = silent

    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> Embeddings:
        if self.fail:
            raise RuntimeError("no API key")
        if self.silent:
            return SilentEmbeddings()
        return FixedEmbeddings(self.limits.get(guild_id, self.default))


class CharSplitter(TextSplitter):
    def __init__(self, size: int, overlap: int):
        self.size = size
        self.overlap = overlap

    def split(self, text: str) -> List[str]:
        step = self.size - self.overlap
        return [text[i : i + self.size] for i in range(0, max(len(text) - self.overlap, 1), step)]


class CharSplitterResolver(EmbeddingsFittedSplitterResolver):
    def __init__(self, chunk_size=4000, chunk_overlap=200, counts_tokens=False, **kwargs):
        super().__init__(chunk_size, chunk_overlap, counts_tokens, **kwargs)
        self.built = 0

    def build_splitter(self, chunk_size: int, chunk_overlap: int) -> TextSplitter:
        self.built += 1
        return CharSplitter(chunk_size, chunk_overlap)


def embeddings(**properties) -> DependencySpec:
    return DependencySpec(class_name=LimitedEmbeddingsResolver.get_qualified_class_name(), properties=properties)


def splitter_resolver(specs: dict, **kwargs) -> CharSplitterResolver:
    resolver = CharSplitterResolver(**kwargs)
    resolver.set_dependency_specs(specs)
    return resolver


def longest_chunk(resolver: EmbeddingsFittedSplitterResolver, guild_id: str = "guild") -> int:
    return max(len(chunk) for chunk in resolver.resolve("org", guild_id, "agent").split("x" * 20000))


class TestFitChunkSize:
    def test_keeps_the_size_without_a_limit(self):
        assert fit_chunk_size(4000, 200, None, counts_tokens=False) == ChunkSize(4000, 200)
        assert fit_chunk_size(4000, 200, 0, counts_tokens=False) == ChunkSize(4000, 200)

    def test_keeps_a_size_that_already_fits(self):
        assert fit_chunk_size(400, 40, 512, counts_tokens=False) == ChunkSize(400, 40)
        assert fit_chunk_size(1000, 100, 8191, counts_tokens=False) == ChunkSize(1000, 100)

    def test_lowers_a_default_size_for_a_512_token_model(self):
        # Web pages full of links run near one character a token, so a
        # 1000-character chunk overflowed BGE Small's 512 tokens.
        fitted = fit_chunk_size(1000, 100, 512, counts_tokens=False)

        assert fitted.size == 512 - SPECIAL_TOKENS
        assert fitted.overlap == 100 * fitted.size // 1000

    def test_lowers_a_character_size_and_scales_the_overlap(self):
        fitted = fit_chunk_size(4000, 200, 512, counts_tokens=False)

        assert fitted.size == char_limit(512)
        assert fitted.overlap == 200 * fitted.size // 4000

    def test_leaves_room_for_special_tokens_when_counting_tokens(self):
        fitted = fit_chunk_size(1000, 100, 512, counts_tokens=True)

        assert fitted.size == 512 - SPECIAL_TOKENS
        assert 0 <= fitted.overlap < fitted.size

    def test_overlap_stays_below_the_smallest_size(self):
        assert fit_chunk_size(1000, 999, 1, counts_tokens=True) == ChunkSize(1, 0)


def test_embeddings_input_limit_ignores_unusable_values():
    assert embeddings_input_limit(FixedEmbeddings(512)) == 512
    assert embeddings_input_limit(SilentEmbeddings()) is None
    for value in (None, 0, -1, True, "512", 512.0):
        assert embeddings_input_limit(FixedEmbeddings(value)) is None


def test_has_dependency_names_registered_dependencies():
    resolver = splitter_resolver({"embeddings": embeddings(default=512)})

    assert resolver.has_dependency("embeddings")
    assert not resolver.has_dependency("vectors")


class TestEmbeddingsFittedSplitterResolver:
    def test_keeps_its_size_without_embeddings(self):
        assert longest_chunk(splitter_resolver({})) == 4000

    def test_fits_chunks_to_the_embeddings_beside_it(self):
        assert longest_chunk(splitter_resolver({"embeddings": embeddings(default=512)})) == char_limit(512)

    def test_keeps_its_size_when_the_model_reports_no_limit(self):
        assert longest_chunk(splitter_resolver({"embeddings": embeddings(silent=True)})) == 4000
        assert longest_chunk(splitter_resolver({"embeddings": embeddings(default=None)})) == 4000

    def test_keeps_its_size_when_fitting_is_off(self):
        resolver = splitter_resolver({"embeddings": embeddings(default=512)}, fit_to_embeddings=False)

        assert longest_chunk(resolver) == 4000

    def test_reads_the_embeddings_under_its_key(self):
        specs = {"embeddings": embeddings(default=8191), "small": embeddings(default=100)}

        assert longest_chunk(splitter_resolver(specs, embeddings_key="small")) == char_limit(100)
        assert longest_chunk(splitter_resolver(specs)) == 4000

    def test_refuses_an_empty_key(self):
        with pytest.raises(ValueError):
            CharSplitterResolver(embeddings_key=" ")

    def test_keeps_its_size_and_warns_when_embeddings_cannot_be_built(self, caplog):
        resolver = splitter_resolver({"embeddings": embeddings(fail=True)})

        with caplog.at_level(logging.WARNING):
            assert longest_chunk(resolver) == 4000
        assert "RuntimeError: no API key" in caplog.text

    def test_fits_each_guild_and_builds_one_splitter_per_size(self):
        resolver = splitter_resolver({"embeddings": embeddings(limits={"small": 100, "large": 8191})})

        assert longest_chunk(resolver, "small") == char_limit(100)
        assert longest_chunk(resolver, "large") == 4000
        assert resolver.resolve("org", "small", "agent") is resolver.resolve("org", "small", "agent")
        assert resolver.built == 2

    def test_logs_when_it_lowers_the_size(self, caplog):
        resolver = splitter_resolver({"embeddings": embeddings(default=512)})

        with caplog.at_level(logging.INFO):
            resolver.resolve("org", "guild", "agent")
        assert "Text chunks of at most 504 characters (not 4000)" in caplog.text
