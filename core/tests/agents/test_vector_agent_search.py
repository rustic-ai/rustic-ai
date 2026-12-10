"""VectorAgent ingests links as decoded text with their metadata, and scopes a search by metadata."""

import time
from typing import Dict, List, Optional

from fsspec import filesystem
from fsspec.implementations.dirfs import DirFileSystem
import pytest

from rustic_ai.core.agents.commons.media import Document, MediaLink
from rustic_ai.core.agents.indexing.vector_agent import (
    IngestDocuments,
    VectorAgent,
    VectorSearchQuery,
)
from rustic_ai.core.agents.testutils.probe_agent import ProbeAgent
from rustic_ai.core.guild.agent_ext.depends import DependencyResolver
from rustic_ai.core.guild.agent_ext.depends.text_splitter import TextSplitter
from rustic_ai.core.guild.agent_ext.depends.vectorstore import (
    UpsertResponse,
    VectorSearchResults,
    VectorStore,
)
from rustic_ai.core.guild.agent_ext.depends.vectorstore.vectorstore import (
    VectorSearchResult,
)
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder
from rustic_ai.core.guild.dsl import DependencySpec

STORED: Dict[str, Document] = {}
FS_ROOT: Dict[str, str] = {}


class FakeVectorStore(VectorStore):
    """Keeps documents in a dict and 'searches' by metadata only, in insertion order."""

    def upsert(self, documents: List[Document]) -> UpsertResponse:
        for doc in documents:
            STORED[doc.id] = doc
        return UpsertResponse(succeeded=[doc.id for doc in documents], failed=[])

    def delete(self, ids: Optional[List[str]] = None) -> Optional[bool]:  # pragma: no cover
        return True

    def get_by_ids(self, ids: List[str]) -> List[Document]:  # pragma: no cover
        return [STORED[i] for i in ids if i in STORED]

    def similarity_search(self, query, k=4, metadata_filter=None, where_documents=None) -> VectorSearchResults:
        docs = [
            doc
            for doc in STORED.values()
            if not metadata_filter or all((doc.metadata or {}).get(key) == val for key, val in metadata_filter.items())
        ]
        return VectorSearchResults(query=query, results=[VectorSearchResult(document=doc) for doc in docs[:k]])


class FakeVectorStoreResolver(DependencyResolver[VectorStore]):
    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> VectorStore:
        return FakeVectorStore()


class LineSplitter(TextSplitter):
    def split(self, text: str) -> List[str]:
        return [line for line in text.split("\n") if line]


class LineSplitterResolver(DependencyResolver[TextSplitter]):
    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> TextSplitter:
        return LineSplitter()


class TmpFileSystemResolver(DependencyResolver[DirFileSystem]):
    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> DirFileSystem:
        return DirFileSystem(path=FS_ROOT["path"], fs=filesystem("file", auto_mkdir=True))


def _qualified(cls) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


@pytest.fixture
def vector_guild(tmp_path, org_id, probe_spec):
    STORED.clear()
    FS_ROOT["path"] = str(tmp_path)
    dep_map = {
        "vectorstore": DependencySpec(class_name=_qualified(FakeVectorStoreResolver), properties={}),
        "textsplitter": DependencySpec(class_name=_qualified(LineSplitterResolver), properties={}),
        "filesystem": DependencySpec(class_name=_qualified(TmpFileSystemResolver), properties={}),
    }
    agent_spec = AgentBuilder(VectorAgent).set_name("Knowledge Base").set_description("Vector agent").build_spec()
    guild = (
        GuildBuilder(f"vector_guild_{time.time_ns()}", "Vector Guild", "Tests VectorAgent")
        .add_agent_spec(agent_spec)
        .set_dependency_map(dep_map)
        .launch(org_id)
    )
    probe: ProbeAgent = guild._add_local_agent(probe_spec)  # type: ignore
    yield tmp_path, probe
    guild.shutdown()


def _wait_for(probe: ProbeAgent, count: int) -> list:
    for _ in range(100):
        messages = probe.get_messages()
        if len(messages) >= count:
            return messages
        time.sleep(0.05)
    return probe.get_messages()


def _link(name: str, mimetype: Optional[str], metadata: dict) -> dict:
    return MediaLink(
        url=f"scraped_data/{name}", name=name, on_filesystem=True, mimetype=mimetype, metadata=metadata
    ).model_dump()


def test_markdown_link_is_stored_decoded_with_its_metadata(vector_guild):
    root, probe = vector_guild
    (root / "scraped_data").mkdir()
    (root / "scraped_data" / "page.md").write_bytes("# Café\nÉté à Paris\n".encode("utf-8"))
    metadata = {"scraped_url": "https://example.org/ete", "title": "Été", "request_id": "q1"}

    probe.publish_dict(
        topic="default_topic",
        payload={"documents": [_link("page.md", "text/markdown", metadata)]},
        format=IngestDocuments,
    )
    messages = _wait_for(probe, 1)

    assert [doc_id.rsplit("-", 1)[1] for doc_id in messages[0].payload["succeeded"]] == ["0", "1"]
    contents = [doc.content for doc in STORED.values()]
    assert contents == ["# Café", "Été à Paris"]
    for doc in STORED.values():
        assert doc.metadata["scraped_url"] == "https://example.org/ete"
        assert doc.metadata["title"] == "Été"
        assert doc.metadata["request_id"] == "q1"


def test_link_without_mimetype_is_guessed_from_its_name(vector_guild):
    root, probe = vector_guild
    (root / "scraped_data").mkdir()
    (root / "scraped_data" / "page.txt").write_text("plain text\n", encoding="utf-8")

    probe.publish_dict(
        topic="default_topic",
        payload={"documents": [_link("page.txt", None, {"request_id": "q1"})]},
        format=IngestDocuments,
    )
    _wait_for(probe, 1)

    assert [doc.content for doc in STORED.values()] == ["plain text"]


def test_non_text_link_is_skipped(vector_guild):
    root, probe = vector_guild
    (root / "scraped_data").mkdir()
    (root / "scraped_data" / "paper.pdf").write_bytes(b"%PDF-1.4 \x00\x01")

    probe.publish_dict(
        topic="default_topic",
        payload={"documents": [_link("paper.pdf", "application/pdf", {"request_id": "q1"})]},
        format=IngestDocuments,
    )
    messages = _wait_for(probe, 1)

    assert messages[0].payload["succeeded"] == []
    assert STORED == {}


def test_search_with_metadata_filter_returns_only_matching_chunks(vector_guild):
    _, probe = vector_guild
    documents = [
        Document(id="a", content="one", metadata={"request_id": "q1"}).model_dump(),
        Document(id="b", content="two", metadata={"request_id": "q2"}).model_dump(),
    ]
    probe.publish_dict(topic="default_topic", payload={"documents": documents}, format=IngestDocuments)
    _wait_for(probe, 1)
    probe.clear_messages()

    probe.publish_dict(
        topic="default_topic",
        payload={"query": "anything", "id": "q2", "k": 5, "metadata_filter": {"request_id": "q2"}},
        format=VectorSearchQuery,
    )
    messages = _wait_for(probe, 1)

    results = messages[0].payload["results"]
    assert [r["document"]["content"] for r in results] == ["two"]
    assert messages[0].payload["query_id"] == "q2"


def test_search_without_filter_is_unchanged(vector_guild):
    _, probe = vector_guild
    documents = [
        Document(id="a", content="one", metadata={"request_id": "q1"}).model_dump(),
        Document(id="b", content="two", metadata={"request_id": "q2"}).model_dump(),
    ]
    probe.publish_dict(topic="default_topic", payload={"documents": documents}, format=IngestDocuments)
    _wait_for(probe, 1)
    probe.clear_messages()

    probe.publish_dict(topic="default_topic", payload={"query": "anything", "k": 5}, format=VectorSearchQuery)
    messages = _wait_for(probe, 1)

    assert len(messages[0].payload["results"]) == 2
