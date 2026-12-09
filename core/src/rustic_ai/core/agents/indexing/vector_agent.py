import logging
from typing import Dict, List, Optional

from pydantic import BaseModel, Field

from rustic_ai.core.agents.commons.media import Document, MediaLink, MediaUtils
from rustic_ai.core.guild import agent
from rustic_ai.core.guild.agent import Agent, ProcessContext
from rustic_ai.core.guild.agent_ext.depends.filesystem import FileSystem
from rustic_ai.core.guild.agent_ext.depends.text_splitter import TextSplitter
from rustic_ai.core.guild.agent_ext.depends.vectorstore import (
    UpsertResponse,
    VectorSearchResults,
    VectorStore,
)
from rustic_ai.core.guild.metaprog.agent_registry import AgentDependency


class IngestDocuments(BaseModel):
    documents: List[Document | MediaLink]


class VectorSearchQuery(BaseModel):
    query: str
    id: str = Field(default="")
    k: int = Field(1, title="Number of similar documents to return")
    metadata_filter: Optional[Dict[str, str]] = Field(
        default=None,
        title="Metadata filter",
        description="Return only chunks whose metadata has these values, such as {'request_id': '<id>'}.",
    )


class VectorAgent(Agent):
    """
    Agent that handles document indexing and similarity search using a vector store.
    """

    @staticmethod
    def _split_doc(doc: Document, chunks: List[str]) -> List[Document]:
        # create a document for each chunk with document is as docid-chunkid
        # The document metadata and rest of props are copied from the original document to the new document
        # Add the original doc id and chunk id to the metadata
        docs: List[Document] = []

        metadata = doc.metadata or {}

        for i, chunk in enumerate(chunks):
            cdoc = Document(
                id=f"{doc.id}-{i}",
                name=doc.name,
                content=chunk,
                mimetype=doc.mimetype,
                encoding=doc.encoding,
                metadata=metadata | {"doc_id": doc.id, "chunk_id": i},
            )
            docs.append(cdoc)

        return docs

    @staticmethod
    def _load_text(filesystem: FileSystem, link: MediaLink) -> Optional[Document]:
        """
        Load a link on the filesystem as a text Document: its bytes decoded (with a fallback for a wrong encoding)
        and its metadata kept, so each chunk carries it. A link that isn't text is skipped with a warning.
        """
        mimetype = link.get_mimetype()
        if not mimetype.startswith("text/"):
            logging.warning(f"MediaLink {link.id} ({mimetype}) is not text, skipping")
            return None
        if link.mimetype != mimetype:
            link = link.model_copy(update={"mimetype": mimetype})
        media = MediaUtils.media_from_media_link(filesystem, link)
        if not isinstance(media, Document) or not isinstance(media.content, str):  # pragma: no cover
            logging.warning(f"MediaLink {link.id} could not be read as text, skipping")
            return None
        return media

    @agent.processor(
        IngestDocuments,
        depends_on=[
            AgentDependency(dependency_key="vectorstore", guild_level=True),
            AgentDependency(dependency_key="filesystem", guild_level=True),
            AgentDependency(dependency_key="textsplitter", guild_level=True),
        ],
    )
    def ingest_document(
        self,
        ctx: ProcessContext[IngestDocuments],
        vectorstore: VectorStore,
        filesystem: FileSystem,
        textsplitter: TextSplitter,
    ):
        """
        Handles messages of type MessageDataModel, doing cool things with the data
        """
        ingest_request = ctx.payload
        docs: List[Document] = []
        for doc in ingest_request.documents:
            if isinstance(doc, Document):
                chunks = textsplitter.split(doc.content)
                cdocs = self._split_doc(doc, chunks)
                docs.extend(cdocs)
            elif isinstance(doc, MediaLink) and doc.on_filesystem:
                text_doc = self._load_text(filesystem, doc)
                if text_doc is None:
                    continue
                chunks = textsplitter.split(text_doc.content)
                docs.extend(self._split_doc(text_doc, chunks))
            elif isinstance(doc, MediaLink):
                logging.warning(f"MediaLink {doc.id} is not on the filesystem, skipping")

        response = vectorstore.upsert(docs) if docs else UpsertResponse(succeeded=[], failed=[])

        ctx.send(response)

    @agent.processor(VectorSearchQuery, depends_on=[AgentDependency(dependency_key="vectorstore", guild_level=True)])
    def answer_query(self, ctx: ProcessContext[VectorSearchQuery], vectorstore: VectorStore):
        """
        Handles messages of type MessageDataModel, doing cool things with the data
        """
        query = ctx.payload
        if query.metadata_filter:
            response: VectorSearchResults = vectorstore.similarity_search(
                query.query, query.k, metadata_filter=query.metadata_filter
            )
        else:
            response = vectorstore.similarity_search(query.query, query.k)

        response.query_id = query.id

        ctx.send(response)
