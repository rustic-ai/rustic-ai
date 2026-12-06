import logging
from typing import Callable, Dict, List, Literal, Optional, Union

from langchain_text_splitters import RecursiveCharacterTextSplitter
from pydantic import BaseModel

from rustic_ai.core.guild.agent_ext.depends import DependencyResolver
from rustic_ai.core.guild.agent_ext.depends.embeddings import Embeddings
from rustic_ai.core.guild.agent_ext.depends.text_splitter import TextSplitter
from rustic_ai.core.utils import JsonDict


class RecursiveSplitterConf(BaseModel):
    """
    Configuration class for a recursive splitter.

    This class specifies the configuration for a recursive splitting algorithm
    used to divide text into smaller chunks based on specified rules. The class
    allows customization of chunk size, overlap, and other properties that define
    how the splitting process occurs.

    Attributes:
        chunk_size (int): The size of each text chunk.
        chunk_overlap (int): The overlap size between consecutive chunks.
        length_function (Callable[[str], int]): Function to calculate the length
            of a text. Default is the built-in `len` function.
        add_start_index (bool): Indicates whether to include the start index of
            each chunk in the output.
        strip_whitespace (bool): Specifies if leading and trailing whitespaces
            should be removed from chunks.
        separators (List[str]): A list of delimiters or separators to use for
            splitting text.
        keep_separator (Union[bool, Literal["start", "end"]]): Determines whether
            to retain the separator in the resulting chunks, and if so, whether
            to keep it at the start or end of the chunk.
        is_separator_regex (bool): Indicates if the separators provided should
            be treated as regular expressions.
        hf_tokenizer_model (Optional[str]): The name of a Hugging Face tokenizer
            model to be used for token-based splitting, if applicable.
            If specified, the unit for chunk_size is tokens instead of characters
            and tokenizer is used for the length_function
    """

    chunk_size: int = 1000
    chunk_overlap: int = 100
    length_function: Callable[[str], int] = len
    add_start_index: bool = False
    strip_whitespace: bool = True
    separators: List[str] = ["\n\n", "\n", " ", ""]
    keep_separator: Union[bool, Literal["start", "end"]] = True
    is_separator_regex: bool = False
    hf_tokenizer_model: Optional[str] = None


class RecursiveSplitter(TextSplitter):
    """
    Recursive text splitter that splits text into chunks of a specified size.
    """

    def __init__(self, conf: RecursiveSplitterConf):
        if conf.hf_tokenizer_model:
            from transformers import AutoTokenizer

            tokenizer = AutoTokenizer.from_pretrained(conf.hf_tokenizer_model)
            self.tokenizer = tokenizer
            self.splitter = RecursiveCharacterTextSplitter.from_huggingface_tokenizer(
                tokenizer, **conf.model_dump(exclude={"hf_tokenizer_model", "length_function"})
            )
        else:
            self.splitter = RecursiveCharacterTextSplitter(
                separators=conf.separators,
                is_separator_regex=conf.is_separator_regex,
                keep_separator=conf.keep_separator,
                **conf.model_dump(exclude={"separators", "is_separator_regex", "keep_separator", "hf_tokenizer_model"}),
            )

    def split(self, text: str) -> list[str]:
        return self.splitter.split_text(text)


EMBEDDINGS_KEY = "embeddings"
"""The key of the embeddings binding the splitter's chunks must fit."""

CHARS_PER_TOKEN = 3
"""Characters a chunk may hold per token the embeddings model takes. English
prose and code run four to five characters a token, so three leaves room;
text in scripts such as Chinese or Japanese runs nearer one, so a splitter
for it should count tokens (`hf_tokenizer_model`)."""

SPECIAL_TOKENS = 8
"""Tokens left for the markers an embeddings model adds to each input."""


def fit_to_embeddings(conf: RecursiveSplitterConf, max_input_tokens: Optional[int]) -> RecursiveSplitterConf:
    """
    The splitter settings with chunks small enough for an embeddings model
    that takes at most `max_input_tokens` tokens. The chunk size is an upper
    bound: a smaller one is kept, and the overlap shrinks in proportion.
    """
    if not max_input_tokens:
        return conf
    if conf.hf_tokenizer_model:
        limit = max(1, max_input_tokens - SPECIAL_TOKENS)
    else:
        limit = max_input_tokens * CHARS_PER_TOKEN
    if conf.chunk_size <= limit:
        return conf
    overlap = conf.chunk_overlap * limit // conf.chunk_size
    return conf.model_copy(update={"chunk_size": limit, "chunk_overlap": min(overlap, limit - 1)})


class RecursiveSplitterResolver(DependencyResolver[TextSplitter]):
    """
    Resolves a recursive text splitter. When the guild binds embeddings under
    the key `embeddings` and the model says how many tokens it takes, chunks
    are kept small enough for it, so the splitter and the vector store that
    embeds its chunks always agree.
    """

    memoize_resolution: bool = False

    def __init__(self, conf: JsonDict = {}):
        super().__init__()
        self.conf = RecursiveSplitterConf.model_validate(conf)
        self._splitters: Dict[int, RecursiveSplitter] = {}

    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> TextSplitter:
        conf = fit_to_embeddings(self.conf, self._embeddings_limit(org_id, guild_id, agent_id))
        splitter = self._splitters.get(conf.chunk_size)
        if splitter is None:
            if conf.chunk_size != self.conf.chunk_size:
                logging.info(
                    "Text chunks of at most %d %s (not %d), to fit the embeddings model",
                    conf.chunk_size,
                    "tokens" if conf.hf_tokenizer_model else "characters",
                    self.conf.chunk_size,
                )
            splitter = RecursiveSplitter(conf)
            self._splitters[conf.chunk_size] = splitter
        return splitter

    def _embeddings_limit(self, org_id: str, guild_id: str, agent_id: str) -> Optional[int]:
        """The bound embeddings model's input limit; None when nothing is
        bound under the key or the model doesn't say. Embeddings that can't
        be built here (a missing key, say) leave the chunk size as set: the
        agent that embeds will report that itself."""
        if EMBEDDINGS_KEY not in self._dependency_specs:
            return None
        try:
            embeddings = self.inject(Embeddings, EMBEDDINGS_KEY, org_id, guild_id, agent_id)
        except Exception as e:
            logging.warning("Text chunks keep their set size: the embeddings model is unavailable: %s", e)
            return None
        return getattr(embeddings, "max_input_tokens", None)
