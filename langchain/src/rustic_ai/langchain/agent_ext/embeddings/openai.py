from typing import Dict, List, Optional

from langchain_core.embeddings import Embeddings as LangchainEmbeddings
from langchain_openai import OpenAIEmbeddings as LangchainOAIE
from pydantic import BaseModel, Field

from rustic_ai.core.guild.agent_ext.depends import DependencyResolver
from rustic_ai.core.guild.agent_ext.depends.embeddings import Embeddings
from rustic_ai.core.utils import JsonDict

DEFAULT_MODEL: str = "text-embedding-ada-002"

KNOWN_INPUT_LIMITS: Dict[str, int] = {
    "text-embedding-3-small": 8191,
    "text-embedding-3-large": 8191,
    "text-embedding-ada-002": 8191,
}
"""Input limits, in tokens, of OpenAI's embeddings models, used when
`max_input_tokens` is not set. Other models, such as those an
OpenAI-compatible server runs, report a limit only when it is set."""


class OpenAIEmbeddingConf(BaseModel):
    openai_api_version: Optional[str] = Field(default=None)
    """Automatically inferred from env var `OPENAI_API_VERSION` if not provided."""
    # to support Azure OpenAI Service custom endpoints
    openai_api_base: Optional[str] = Field(default=None)
    """Base URL path for API requests, leave blank if not using a proxy or service
        emulator."""
    # to support Azure OpenAI Service custom endpoints
    openai_api_type: Optional[str] = None
    # to support explicit proxy for OpenAI
    openai_proxy: Optional[str] = None
    embedding_ctx_length: int = 8191
    """The maximum number of tokens to embed at once."""
    openai_api_key: Optional[str] = Field(default=None)
    """Automatically inferred from env var `OPENAI_API_KEY` if not provided."""
    openai_organization: Optional[str] = Field(default=None)
    """Automatically inferred from env var `OPENAI_ORG_ID` if not provided."""
    check_embedding_ctx_length: Optional[bool] = Field(default=None)
    """Whether to split inputs with OpenAI's tokenizer and send token IDs. Set
    it to False for OpenAI-compatible servers running other models, such as
    llama.cpp, which need the text itself."""


class OpenAIEmbeddings(Embeddings):
    """
    Embeddings backed by Open AI.
    """

    def __init__(
        self,
        model: str,
        deployment: str,
        conf: OpenAIEmbeddingConf,
        max_input_tokens: Optional[int] = None,
    ):
        self.max_input_tokens = max_input_tokens
        self.oaie = LangchainOAIE(
            model=model,
            deployment=deployment,
            **conf.model_dump(exclude_none=True, exclude_unset=True),
        )

    def embed(self, text: List[str]) -> List[List[float]]:
        return self.oaie.embed_documents(text)

    @property
    def langchain_embeddings(self) -> LangchainEmbeddings:
        return self.oaie


class OpenAIEmbeddingsResolver(DependencyResolver[Embeddings]):
    memoize_resolution: bool = False

    def __init__(
        self,
        model_name: str = DEFAULT_MODEL,
        deployment: Optional[str] = None,
        model_conf: JsonDict = {},
        max_input_tokens: Optional[int] = None,
    ):
        """
        Args:
            max_input_tokens: The most tokens the model embeds in one input,
                such as 512 for BGE Small. A text splitter beside these
                embeddings keeps its chunks within it. Unset, OpenAI's own
                models report their known limit (`KNOWN_INPUT_LIMITS`) and
                other models none.
        """
        super().__init__()
        if max_input_tokens is not None and max_input_tokens < 1:
            raise ValueError("max_input_tokens must be at least 1")
        mconf = OpenAIEmbeddingConf.model_validate(model_conf)

        self.embedding = OpenAIEmbeddings(
            model=model_name,
            deployment=deployment or model_name,
            conf=mconf,
            max_input_tokens=max_input_tokens or KNOWN_INPUT_LIMITS.get(model_name),
        )

    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> Embeddings:
        return self.embedding
