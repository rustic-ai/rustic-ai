from abc import ABC, abstractmethod
from typing import List, Optional


class Embeddings(ABC):
    """
    Interface for embedding models.
    """

    max_input_tokens: Optional[int] = None
    """The most tokens the model embeds in one input, if known. A text
    splitter built on `EmbeddingsFittedSplitterResolver` that finds these
    embeddings beside it keeps its chunks within the limit."""

    @abstractmethod
    def embed(self, text: List[str]) -> List[List[float]]:
        """
        Get the embeddings for the given text.
        """
        pass
