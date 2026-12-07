from typing import Callable, Literal, Union

from langchain_text_splitters import CharacterTextSplitter
from pydantic import BaseModel

from rustic_ai.core.guild.agent_ext.depends.text_splitter import (
    EMBEDDINGS_KEY,
    EmbeddingsFittedSplitterResolver,
    TextSplitter,
)
from rustic_ai.core.utils import JsonDict


class CharacterSplitterConf(BaseModel):
    """
    Configuration for the CharacterSplitter.
    """

    chunk_size: int = 1000
    chunk_overlap: int = 100
    length_function: Callable[[str], int] = len
    keep_separator: Union[bool, Literal["start", "end"]] = False
    add_start_index: bool = False
    strip_whitespace: bool = True
    separator: str = "\n\n"
    is_separator_regex: bool = False


class CharacterSplitter(TextSplitter):
    """
    Character text splitter that splits text into chunks of a specified size.
    """

    def __init__(self, conf: CharacterSplitterConf):
        self.splitter = CharacterTextSplitter(
            separator=conf.separator,
            is_separator_regex=conf.is_separator_regex,
            **conf.model_dump(exclude={"separator", "is_separator_regex"}),
        )

    def split(self, text: str) -> list[str]:
        return self.splitter.split_text(text)


class CharacterSplitterResolver(EmbeddingsFittedSplitterResolver):
    """
    Resolves a character text splitter. When the agent or guild has
    embeddings under `embeddings_key` and the model says how many tokens it
    takes, `chunk_size` is lowered to fit it. The splitter cuts only at its
    separator, so a single passage longer than the chunk size stays whole:
    use the recursive splitter where every chunk must fit.

    Args:
        conf: The splitter's settings (`CharacterSplitterConf`).
        embeddings_key: The key of the embeddings to fit, `embeddings` by
            default.
        fit_to_embeddings: Set it to False to keep `chunk_size` as set.
    """

    def __init__(
        self,
        conf: JsonDict = {},
        embeddings_key: str = EMBEDDINGS_KEY,
        fit_to_embeddings: bool = True,
    ):
        self.conf = CharacterSplitterConf.model_validate(conf)
        super().__init__(
            chunk_size=self.conf.chunk_size,
            chunk_overlap=self.conf.chunk_overlap,
            counts_tokens=False,
            embeddings_key=embeddings_key,
            fit_to_embeddings=fit_to_embeddings,
        )

    def build_splitter(self, chunk_size: int, chunk_overlap: int) -> TextSplitter:
        return CharacterSplitter(
            self.conf.model_copy(update={"chunk_size": chunk_size, "chunk_overlap": chunk_overlap})
        )
