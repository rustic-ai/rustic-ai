"""
Text splitters whose chunks fit the embeddings model that embeds them.

A splitter and a vector store usually work side by side: the splitter cuts a
document into chunks and the vector store embeds each one. An embeddings
model takes a limited number of tokens per input, and a chunk past that limit
is truncated or refused by the model. A splitter built on
`EmbeddingsFittedSplitterResolver` reads the limit from the embeddings bound
under its `embeddings_key` (the key a vector store injects its embeddings
under, `embeddings` by default) and lowers its chunk size to fit.

The splitter never binds the embeddings itself: it uses them only when the
agent or guild already has them, so a splitter alone brings no embeddings
model, credentials or packages with it.
"""

from abc import abstractmethod
from dataclasses import dataclass
import logging
import threading
from typing import Dict, Optional

from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import (
    DependencyResolver,
)
from rustic_ai.core.guild.agent_ext.depends.embeddings import Embeddings
from rustic_ai.core.guild.agent_ext.depends.text_splitter.text_splitter import (
    TextSplitter,
)

EMBEDDINGS_KEY = "embeddings"
"""The key a vector store injects its embeddings under, and so the key a
splitter reads the embeddings model's input limit from by default."""

CHARS_PER_TOKEN = 1
"""Characters a chunk may hold per token the embeddings model takes, for a
splitter that counts characters. English prose runs four to five characters
a token, but text the model's tokenizer breaks up finely runs near one: web
pages full of links, identifiers, numbers, and scripts such as Chinese or
Japanese. Tokenizers rarely make more than one token of a character, so one
keeps any text within the limit. It only matters for models with small
limits: a 512-token model gets chunks of 504 characters, while an 8191-token
one keeps a 1000-character chunk size. A splitter that counts tokens with the
model's own tokenizer can be exact instead."""

SPECIAL_TOKENS = 8
"""Tokens left for the markers an embeddings model adds to each input."""

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChunkSize:
    """A splitter's chunk size and the overlap between consecutive chunks,
    both in the splitter's unit (characters or tokens)."""

    size: int
    overlap: int


def fit_chunk_size(
    chunk_size: int,
    chunk_overlap: int,
    max_input_tokens: Optional[int],
    counts_tokens: bool,
) -> ChunkSize:
    """
    The chunk size and overlap that fit an embeddings model taking at most
    `max_input_tokens` tokens per input.

    The chunk size is an upper bound: a smaller one is kept, and when it is
    lowered the overlap shrinks in proportion. With no limit the size is kept.

    Args:
        chunk_size: The splitter's configured chunk size.
        chunk_overlap: The splitter's configured overlap.
        max_input_tokens: The embeddings model's input limit, if known.
        counts_tokens: Whether the splitter measures chunks in tokens rather
            than characters.
    """
    if not max_input_tokens or max_input_tokens < 1:
        return ChunkSize(chunk_size, chunk_overlap)
    limit = max(1, max_input_tokens - SPECIAL_TOKENS)
    if not counts_tokens:
        limit *= CHARS_PER_TOKEN
    if chunk_size <= limit:
        return ChunkSize(chunk_size, chunk_overlap)
    overlap = chunk_overlap * limit // chunk_size
    return ChunkSize(limit, min(overlap, limit - 1))


def embeddings_input_limit(embeddings: object) -> Optional[int]:
    """The input limit an embeddings model reports, or None when it reports
    none or an unusable one."""
    limit = getattr(embeddings, "max_input_tokens", None)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        return None
    return limit


class EmbeddingsFittedSplitterResolver(DependencyResolver[TextSplitter]):
    """
    Base for a text splitter resolver whose chunks fit the embeddings bound
    beside it.

    A subclass gives its configured chunk size and overlap, whether it counts
    tokens, and builds its splitter for a size in `build_splitter`. One
    splitter is built per chunk size, since guilds sharing the resolver may
    bind embeddings with different limits.

    Args:
        chunk_size: The configured chunk size: an upper bound when fitting.
        chunk_overlap: The configured overlap.
        counts_tokens: Whether chunks are measured in tokens. The limit is
            then counted with the splitter's own tokenizer, so it is exact
            only when that is the embeddings model's tokenizer.
        embeddings_key: The key of the embeddings to fit, `embeddings` by
            default.
        fit_to_embeddings: Set it to False to keep the configured size, for
            instance when the embeddings split long inputs themselves.
    """

    memoize_resolution: bool = False

    def __init__(
        self,
        chunk_size: int,
        chunk_overlap: int,
        counts_tokens: bool,
        embeddings_key: str = EMBEDDINGS_KEY,
        fit_to_embeddings: bool = True,
    ):
        super().__init__()
        if not embeddings_key or not embeddings_key.strip():
            raise ValueError("embeddings_key must name a dependency")
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.counts_tokens = counts_tokens
        self.embeddings_key = embeddings_key
        self.fit_to_embeddings = fit_to_embeddings
        self._splitters: Dict[ChunkSize, TextSplitter] = {}
        self._lock = threading.Lock()

    @abstractmethod
    def build_splitter(self, chunk_size: int, chunk_overlap: int) -> TextSplitter:
        """Build the splitter for a chunk size and overlap."""

    def fitted_chunk_size(self, org_id: str, guild_id: str, agent_id: str) -> ChunkSize:
        """The chunk size and overlap this resolver splits with for an agent."""
        limit = self._embeddings_limit(org_id, guild_id, agent_id) if self.fit_to_embeddings else None
        return fit_chunk_size(self.chunk_size, self.chunk_overlap, limit, self.counts_tokens)

    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> TextSplitter:
        fitted = self.fitted_chunk_size(org_id, guild_id, agent_id)
        with self._lock:
            splitter = self._splitters.get(fitted)
            if splitter is None:
                if fitted.size != self.chunk_size:
                    logger.info(
                        "Text chunks of at most %d %s (not %d), to fit the embeddings under %r%s",
                        fitted.size,
                        "tokens" if self.counts_tokens else "characters",
                        self.chunk_size,
                        self.embeddings_key,
                        ", counted with the splitter's tokenizer" if self.counts_tokens else "",
                    )
                splitter = self.build_splitter(fitted.size, fitted.overlap)
                self._splitters[fitted] = splitter
        return splitter

    def _embeddings_limit(self, org_id: str, guild_id: str, agent_id: str) -> Optional[int]:
        """The bound embeddings model's input limit; None when nothing is
        bound under the key or the model doesn't say. Embeddings that can't
        be built here (a missing key, say) leave the chunk size as set: the
        agent that embeds will report that itself."""
        if not self.has_dependency(self.embeddings_key):
            return None
        try:
            embeddings = self.inject(Embeddings, self.embeddings_key, org_id, guild_id, agent_id)
        except Exception as e:
            logger.warning(
                "Text chunks keep their set size: the embeddings under %r are unavailable (%s: %s)",
                self.embeddings_key,
                type(e).__name__,
                e,
            )
            return None
        return embeddings_input_limit(embeddings)
