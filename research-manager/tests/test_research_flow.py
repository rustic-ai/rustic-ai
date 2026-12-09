"""The Researcher's flow: search the web first, answer from the question's own pages, with citations."""

from typing import List, Optional

import pytest
from rustic_ai.core.agents.commons.media import Document
from rustic_ai.core.agents.indexing.vector_agent import VectorSearchQuery
from rustic_ai.core.guild.agent_ext.depends import DependencyResolver
from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import DependencySpec
from rustic_ai.core.guild.agent_ext.depends.llm import LLM
from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    ArrayOfContentParts,
    AssistantMessage,
    ChatCompletionRequest,
    ChatCompletionResponse,
    Choice,
    FinishReason,
    TextContentPart,
    UserMessage,
)
from rustic_ai.core.guild.agent_ext.depends.vectorstore import VectorSearchResults
from rustic_ai.core.guild.agent_ext.depends.vectorstore.vectorstore import (
    VectorSearchResult,
)
from rustic_ai.core.guild.builders import AgentBuilder
from rustic_ai.core.guild.dsl import GuildTopics
from rustic_ai.core.messaging.core.message import AgentTag, Message
from rustic_ai.core.ui_protocol.types import TextFormat
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.gemstone_id import GemstoneGenerator
from rustic_ai.core.utils.priority import Priority
from rustic_ai.playwright.agent import WebScrapingCompleted
from rustic_ai.serpapi.agent import SERPQuery
from rustic_ai.testing.helpers import wrap_agent_for_testing

from rustic_ai.research_manager.agent import (
    EMPTY_ANSWER_REPLY,
    LOST_QUESTION_REPLY,
    NO_TEXT_REPLY,
    NOTHING_FOUND_REPLY,
    SEARCHING_THE_WEB,
    ResearchManager,
    ResearchManagerConf,
    ResearchUpdates,
)

REQUESTS: List[ChatCompletionRequest] = []
ANSWER: dict = {"text": "Paris is the capital [1].\n\n[1] https://example.org/paris"}


class FakeLLM(LLM):
    def completion(self, prompt: ChatCompletionRequest, model: Optional[str] = None) -> ChatCompletionResponse:
        REQUESTS.append(prompt)
        text = ANSWER["text"]
        choices = (
            []
            if text is None
            else [Choice(index=0, message=AssistantMessage(content=text), finish_reason=FinishReason.stop)]
        )
        return ChatCompletionResponse(id="r1", choices=choices, created=0, model="fake")

    async def async_completion(self, prompt, model=None):  # pragma: no cover
        return self.completion(prompt, model)

    @property
    def model(self) -> str:
        return "fake"

    def get_config(self) -> dict:  # pragma: no cover
        return {"model": "fake"}


class FakeLLMResolver(DependencyResolver[LLM]):
    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> LLM:
        return FakeLLM()


@pytest.fixture
def researcher():
    REQUESTS.clear()
    dependency_map = {"llm": DependencySpec(class_name=get_qualified_class_name(FakeLLMResolver))}
    ANSWER["text"] = "Paris is the capital [1].\n\n[1] https://example.org/paris"
    spec = (
        AgentBuilder(ResearchManager)
        .set_id("research_manager")
        .set_name("Researcher")
        .set_description("Researcher")
        .set_properties(ResearchManagerConf(serp_results=5, vector_results=5, max_serp_attempts=2))
        # The model is the Researcher's own need: the launch form binds it in the agent's dependency map.
        .set_dependency_map(dependency_map)
        .build_spec()
    )
    agent, results = wrap_agent_for_testing(spec, dependency_map=dependency_map)
    return agent, results


_generator = GemstoneGenerator(1)


def _message(payload) -> Message:
    return Message(
        id_obj=_generator.get_id(Priority.NORMAL),
        sender=AgentTag(name="user", id="upa-someone@example.org"),
        topics=GuildTopics.DEFAULT_TOPICS,
        payload=payload.model_dump(),
        format=get_qualified_class_name(type(payload)),
    )


def _of(results: List[Message], cls) -> list:
    name = get_qualified_class_name(cls)
    return [cls.model_validate(m.payload) for m in results if m.format == name]


def _ask(agent, text):
    agent._on_message(_message(ChatCompletionRequest(messages=[UserMessage(content=text)])))


def _page(n: int, request_id: str, url: str, title: str, content: str) -> VectorSearchResult:
    doc = Document(
        id=f"doc{n}",
        content=content,
        metadata={"scraped_url": url, "title": title, "request_id": request_id},
    )
    return VectorSearchResult(document=doc)


def test_the_model_is_the_researchers_own_need():
    deps = [dep for dep in ResearchManager.list_all_dependencies() if dep.dependency_key == "llm"]
    assert deps and all(not dep.guild_level and not dep.org_level for dep in deps)


def test_every_question_searches_the_web_first_from_the_top(researcher):
    agent, results = researcher
    _ask(agent, "What is the capital of France?")
    _ask(agent, "And of Spain?")

    queries = _of(results, SERPQuery)
    assert [q.query for q in queries] == ["What is the capital of France?", "And of Spain?"]
    assert all(q.start == 0 and q.num == 5 for q in queries)
    assert _of(results, VectorSearchQuery) == []
    updates = _of(results, ResearchUpdates)
    assert [u.update for u in updates] == [SEARCHING_THE_WEB, SEARCHING_THE_WEB]


def test_text_parts_are_joined_with_a_space(researcher):
    agent, results = researcher
    content = ArrayOfContentParts([TextContentPart(text="What is"), TextContentPart(text="the capital?")])
    agent._on_message(_message(ChatCompletionRequest(messages=[UserMessage(content=content)])))

    assert _of(results, SERPQuery)[0].query == "What is the capital?"


def test_a_message_with_no_text_is_answered(researcher):
    agent, results = researcher
    _ask(agent, "   ")

    assert [t.text for t in _of(results, TextFormat)] == [NO_TEXT_REPLY]
    assert _of(results, SERPQuery) == []


def test_store_search_after_scraping_is_scoped_to_the_question(researcher):
    agent, results = researcher
    _ask(agent, "What is the capital of France?")
    query_id = _of(results, SERPQuery)[0].id

    agent._on_message(_message(WebScrapingCompleted(id=query_id, links=[])))

    searches = _of(results, VectorSearchQuery)
    assert len(searches) == 1
    assert searches[0].id == query_id
    assert searches[0].metadata_filter == {"request_id": query_id}
    assert searches[0].query == "What is the capital of France?"


def test_chunks_reach_the_model_labelled_one_number_per_page(researcher):
    agent, results = researcher
    _ask(agent, "What is the capital of France?")
    query_id = _of(results, SERPQuery)[0].id

    search = VectorSearchResults(
        query="What is the capital of France?",
        query_id=query_id,
        results=[
            _page(1, query_id, "https://example.org/paris", "Paris", "Paris is the capital."),
            _page(2, query_id, "https://example.org/lyon", "Lyon", "Lyon is a city."),
            _page(3, query_id, "https://example.org/paris", "Paris", "It is on the Seine."),
        ],
    )
    agent._on_message(_message(search))

    assert [t.text for t in _of(results, TextFormat)] == [ANSWER["text"]]
    request = REQUESTS[0]
    user = request.messages[1]
    assert user.name is None
    assert user.content == (
        "Question: What is the capital of France?\nContext:\n"
        "[1] Paris (https://example.org/paris)\nParis is the capital.\n\nIt is on the Seine.\n\n"
        "[2] Lyon (https://example.org/lyon)\nLyon is a city."
    )
    system = request.messages[0].content
    assert "Cite the sources you use as [n]" in system
    assert "short paragraph" in system
    assert "three sentences" not in system


def test_an_empty_reply_is_reported(researcher):
    agent, results = researcher
    ANSWER["text"] = None
    _ask(agent, "Question?")
    query_id = _of(results, SERPQuery)[0].id

    agent._on_message(
        _message(
            VectorSearchResults(
                query="Question?", query_id=query_id, results=[_page(1, query_id, "https://e.org", "E", "x")]
            )
        )
    )

    assert [t.text for t in _of(results, TextFormat)] == [EMPTY_ANSWER_REPLY]


def test_empty_rounds_search_the_next_results_then_give_up(researcher):
    agent, results = researcher
    _ask(agent, "Question?")
    query_id = _of(results, SERPQuery)[0].id

    agent._on_message(_message(VectorSearchResults(query="Question?", query_id=query_id, results=[])))
    queries = _of(results, SERPQuery)
    assert [q.start for q in queries] == [0, 5]

    agent._on_message(_message(VectorSearchResults(query="Question?", query_id=query_id, results=[])))
    assert len(_of(results, SERPQuery)) == 2
    assert [t.text for t in _of(results, TextFormat)] == [NOTHING_FOUND_REPLY]


def test_results_after_a_restart_are_answered_from_their_own_query(researcher):
    agent, results = researcher
    search = VectorSearchResults(
        query="What is the capital of France?",
        query_id="unknown-id",
        results=[_page(1, "unknown-id", "https://example.org/paris", "Paris", "Paris is the capital.")],
    )
    agent._on_message(_message(search))

    assert [t.text for t in _of(results, TextFormat)] == [ANSWER["text"]]
    assert REQUESTS[0].messages[1].content.startswith("Question: What is the capital of France?\n")


def test_scraping_completed_after_a_restart_asks_again(researcher):
    agent, results = researcher
    agent._on_message(_message(WebScrapingCompleted(id="unknown-id", links=[])))

    assert [t.text for t in _of(results, TextFormat)] == [LOST_QUESTION_REPLY]
    assert _of(results, VectorSearchQuery) == []
