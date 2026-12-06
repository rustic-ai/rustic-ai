from abc import ABC, abstractmethod
from typing import List, Optional


class Embeddings(ABC):
    """
    Interface for embedding models.
    """

    max_input_tokens: Optional[int] = None
    """The most tokens the model embeds in one input, if known. A text
    splitter that shares this model's binding keeps its chunks within it."""

    @abstractmethod
    def embed(self, text: List[str]) -> List[List[float]]:
        """
        Get the embeddings for the given text.
        """
        pass
