"""The Researcher's flow: saved pages first, the web when they don't answer, cited answers, progress and history."""

from typing import List, Optional

import pytest
from rustic_ai.core.agents.commons.media import Document, MediaLink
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
    COULD_NOT_READ_REPLY,
    EMPTY_ANSWER_REPLY,
    LOST_QUESTION_REPLY,
    NO_TEXT_REPLY,
    NOTHING_FOUND_REPLY,
    ResearchManager,
    ResearchManagerConf,
    ResearchUpdates,
    parse_not_in_sources,
)

REQUESTS: List[ChatCompletionRequest] = []
PARIS = "Paris is the capital [1].\n\n[1] https://example.org/paris"
# The model's replies, in order; the last one repeats.
REPLIES: List[Optional[str]] = [PARIS]


class FakeLLM(LLM):
    def completion(self, prompt: ChatCompletionRequest, model: Optional[str] = None) -> ChatCompletionResponse:
        REQUESTS.append(prompt)
        text = REPLIES.pop(0) if len(REPLIES) > 1 else REPLIES[0]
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


def _replies(*texts: Optional[str]):
    REPLIES[:] = list(texts)


@pytest.fixture
def researcher():
    REQUESTS.clear()
    _replies(PARIS)
    dependency_map = {"llm": DependencySpec(class_name=get_qualified_class_name(FakeLLMResolver))}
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


def _message(payload, session_state: Optional[dict] = None) -> Message:
    return Message(
        id_obj=_generator.get_id(Priority.NORMAL),
        sender=AgentTag(name="user", id="upa-someone@example.org"),
        topics=GuildTopics.DEFAULT_TOPICS,
        payload=payload.model_dump(),
        format=get_qualified_class_name(type(payload)),
        session_state=session_state,
    )


def _of(results: List[Message], cls) -> list:
    name = get_qualified_class_name(cls)
    return [cls.model_validate(m.payload) for m in results if m.format == name]


def _ask(agent, text, history: Optional[list] = None, session_state: Optional[dict] = None):
    messages = list(history or []) + [UserMessage(content=text)]
    agent._on_message(_message(ChatCompletionRequest(messages=messages), session_state))


def _page(n: int, request_id: str, url: Optional[str], title: str, content: str) -> VectorSearchResult:
    metadata = {"title": title, "request_id": request_id}
    if url:
        metadata["scraped_url"] = url
    return VectorSearchResult(document=Document(id=f"doc{n}", content=content, metadata=metadata))


def _store(agent, query_id: str, query: str, pages: list):
    agent._on_message(_message(VectorSearchResults(query=query, query_id=query_id, results=pages)))


def _scraped(agent, query_id: str, read: int, requested: int):
    links = [MediaLink(url=f"file:///page{i}.md", on_filesystem=True) for i in range(read)]
    agent._on_message(_message(WebScrapingCompleted(id=query_id, links=links, requested=requested)))


def _visible(results: List[Message]) -> List[str]:
    return [u.update for u in _of(results, ResearchUpdates) if u.visible]


def _texts(results: List[Message]) -> List[str]:
    return [t.text for t in _of(results, TextFormat)]


def _paris(query_id: str) -> list:
    return [_page(1, query_id, "https://example.org/paris", "Paris", "Paris is the capital.")]


def test_the_model_is_the_researchers_own_need():
    deps = [dep for dep in ResearchManager.list_all_dependencies() if dep.dependency_key == "llm"]
    assert deps and all(not dep.guild_level and not dep.org_level for dep in deps)


@pytest.mark.parametrize(
    "reply, query",
    [
        ("NOT_IN_SOURCES: capital of France", "capital of France"),
        ("  not_in_sources :  capital of France\n", "capital of France"),
        ("Not_In_Sources:", ""),
        ("**NOT_IN_SOURCES:** `capital of France`", "capital of France"),
        ("Paris is the capital [1].", None),
        ("The sources say NOT_IN_SOURCES: x", None),
    ],
)
def test_the_marker_is_read_ignoring_case_and_whitespace(reply, query):
    assert parse_not_in_sources(reply) == query


def test_a_question_searches_every_saved_page_first(researcher):
    agent, results = researcher
    _ask(agent, "What is the capital of France?")

    searches = _of(results, VectorSearchQuery)
    assert len(searches) == 1
    assert searches[0].query == "What is the capital of France?"
    assert searches[0].k == 5
    assert searches[0].metadata_filter is None
    assert _of(results, SERPQuery) == []


def test_a_question_the_saved_pages_answer_costs_one_model_call_and_no_search(researcher):
    agent, results = researcher
    _ask(agent, "What is the capital of France?", session_state={"conversation_user": "someone"})
    query_id = _of(results, VectorSearchQuery)[0].id
    _store(agent, query_id, "What is the capital of France?", _paris(query_id))

    assert _texts(results) == [PARIS]
    assert len(REQUESTS) == 1
    assert _of(results, SERPQuery) == []
    assert REQUESTS[0].max_tokens == 1024
    answer = next(m for m in results if m.format == get_qualified_class_name(TextFormat))
    assert answer.session_state["conversation_user"] == "someone"
    assert answer.session_state["request_id"] == query_id
    assert answer.session_state["question"] == "What is the capital of France?"


def test_the_request_id_and_user_fall_back(researcher):
    agent, results = researcher
    _ask(agent, "Question?", session_state={"request_id": "req-1"})
    assert _of(results, VectorSearchQuery)[0].id == "req-1"
    _store(agent, "req-1", "Question?", _paris("req-1"))

    answer = next(m for m in results if m.format == get_qualified_class_name(TextFormat))
    assert answer.session_state["conversation_user"] == "upa-someone@example.org"
    assert answer.session_state["request_id"] == "req-1"


def test_an_empty_store_searches_the_web_without_a_model_call(researcher):
    agent, results = researcher
    _ask(agent, "What is the capital of France?")
    query_id = _of(results, VectorSearchQuery)[0].id
    _store(agent, query_id, "What is the capital of France?", [])

    queries = _of(results, SERPQuery)
    assert [(q.query, q.start, q.num, q.id) for q in queries] == [("What is the capital of France?", 0, 5, query_id)]
    assert REQUESTS == []
    assert _visible(results) == ["Searching the web for: What is the capital of France?"]


def test_chunks_without_a_url_never_reach_the_model(researcher):
    agent, results = researcher
    _ask(agent, "Question?")
    query_id = _of(results, VectorSearchQuery)[0].id
    _store(agent, query_id, "Question?", [_page(1, query_id, None, "Old", "b'mangled\\n'")])

    assert REQUESTS == []
    assert [q.query for q in _of(results, SERPQuery)] == ["Question?"]


def test_the_marker_sends_the_models_query_to_the_web_from_the_top(researcher):
    agent, results = researcher
    _replies("  not_in_sources :  capital of France  ")
    _ask(agent, "What is the capital of France?")
    query_id = _of(results, VectorSearchQuery)[0].id
    _store(agent, query_id, "What is the capital of France?", _paris(query_id))

    assert [(q.query, q.start) for q in _of(results, SERPQuery)] == [("capital of France", 0)]
    assert _texts(results) == []
    assert _visible(results) == ["Searching the web for: capital of France"]


def test_a_marker_with_no_query_searches_the_question(researcher):
    agent, results = researcher
    _replies("NOT_IN_SOURCES:")
    _ask(agent, "Question?")
    query_id = _of(results, VectorSearchQuery)[0].id
    _store(agent, query_id, "Question?", _paris(query_id))

    assert [q.query for q in _of(results, SERPQuery)] == ["Question?"]


def _after_scraping(agent, results, query_id: str, scoped: list, saved: list, read: int = 5):
    _scraped(agent, query_id, read=read, requested=5)
    searches = _of(results, VectorSearchQuery)[-2:]
    for search, pages in zip(searches, (scoped, saved)):
        _store(agent, search.id, search.query, pages)
    return searches


def test_after_scraping_a_scoped_and_an_unscoped_search_are_merged(researcher):
    agent, results = researcher
    _ask(agent, "What is the capital of France?")
    query_id = _of(results, VectorSearchQuery)[0].id
    _store(agent, query_id, "What is the capital of France?", [])

    scoped = [
        _page(1, query_id, "https://example.org/paris", "Paris", "Paris is the capital."),
        _page(2, query_id, "https://example.org/lyon", "Lyon", "Lyon is a city."),
    ]
    saved = [
        _page(3, "older", "https://example.org/paris", "Paris", "Paris is the capital."),
        _page(4, "older", None, "Old", "mangled"),
        _page(5, "older", "https://example.org/paris", "Paris", "It is on the Seine."),
    ]
    _scraped(agent, query_id, read=5, requested=5)
    searches = _of(results, VectorSearchQuery)[-2:]
    assert [s.metadata_filter for s in searches] == [{"request_id": query_id}, None]
    assert len({s.id for s in searches}) == 2
    assert all(s.query == "What is the capital of France?" for s in searches)

    # The unscoped results arrive first; the answer waits for both.
    _store(agent, searches[1].id, searches[1].query, saved)
    assert REQUESTS == []
    _store(agent, searches[0].id, searches[0].query, scoped)

    assert _texts(results) == [PARIS]
    assert len(REQUESTS) == 1
    assert REQUESTS[0].messages[-1].content == (
        "Question: What is the capital of France?\nContext:\n"
        "[1] Paris (https://example.org/paris)\nParis is the capital.\n\nIt is on the Seine.\n\n"
        "[2] Lyon (https://example.org/lyon)\nLyon is a city."
    )


def test_chunks_reach_the_model_labelled_one_number_per_page(researcher):
    agent, results = researcher
    _ask(agent, "What is the capital of France?")
    query_id = _of(results, VectorSearchQuery)[0].id
    _store(
        agent,
        query_id,
        "What is the capital of France?",
        [
            _page(1, query_id, "https://example.org/paris", "Paris", "Paris is the capital."),
            _page(2, query_id, "https://example.org/lyon", "Lyon", "Lyon is a city."),
            _page(3, query_id, "https://example.org/paris", "Paris", "It is on the Seine."),
        ],
    )

    assert _texts(results) == [PARIS]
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
    assert "NOT_IN_SOURCES: " in system
    assert "short paragraph" in system
    assert "three sentences" not in system


def test_repeated_queries_page_on_and_new_ones_start_at_the_top(researcher):
    agent, results = researcher
    _replies("NOT_IN_SOURCES: capital of France")
    _ask(agent, "What is the capital of France?")
    query_id = _of(results, VectorSearchQuery)[0].id
    _store(agent, query_id, "What is the capital of France?", _paris(query_id))

    _replies("NOT_IN_SOURCES:   Capital  OF france ")
    _after_scraping(agent, results, query_id, _paris(query_id), [])
    assert [q.start for q in _of(results, SERPQuery)] == [0, 5]
    assert _of(results, SERPQuery)[1].query == "Capital  OF france"


def test_a_new_query_on_the_second_attempt_starts_at_the_top(researcher):
    agent, results = researcher
    _replies("NOT_IN_SOURCES: capital of France")
    _ask(agent, "What is the capital of France?")
    query_id = _of(results, VectorSearchQuery)[0].id
    _store(agent, query_id, "What is the capital of France?", _paris(query_id))

    _replies("NOT_IN_SOURCES: Paris city hall")
    _after_scraping(agent, results, query_id, _paris(query_id), [])
    assert [(q.query, q.start) for q in _of(results, SERPQuery)] == [("capital of France", 0), ("Paris city hall", 0)]


def test_two_searches_answered_with_the_marker_send_the_no_results_message(researcher):
    agent, results = researcher
    _replies("NOT_IN_SOURCES: q")
    _ask(agent, "Question?")
    query_id = _of(results, VectorSearchQuery)[0].id
    _store(agent, query_id, "Question?", [])
    _after_scraping(agent, results, query_id, _paris(query_id), [])
    _after_scraping(agent, results, query_id, _paris(query_id), [])

    assert len(_of(results, SERPQuery)) == 2
    assert _texts(results) == [NOTHING_FOUND_REPLY]
    # The question's state is dropped when it ends.
    assert agent.questions == {} and agent.pending == {}


def test_empty_rounds_search_the_next_results_then_give_up(researcher):
    agent, results = researcher
    _ask(agent, "Question?")
    query_id = _of(results, VectorSearchQuery)[0].id
    _store(agent, query_id, "Question?", [])
    _after_scraping(agent, results, query_id, [], [])
    assert [q.start for q in _of(results, SERPQuery)] == [0, 5]

    _after_scraping(agent, results, query_id, [], [])
    assert len(_of(results, SERPQuery)) == 2
    assert _texts(results) == [NOTHING_FOUND_REPLY]
    assert REQUESTS == []


def test_history_goes_to_the_answer_call_and_the_store_search(researcher):
    agent, results = researcher
    history = [
        UserMessage(content="What is the AI Act?"),
        AssistantMessage(content="An EU law on AI [1]."),
        UserMessage(content="When was it passed?"),
        AssistantMessage(content="In 2024 [1]."),
        UserMessage(content="Who enforces AI rules in the US?"),
        AssistantMessage(content="Several agencies [1]."),
    ]
    _replies("NOT_IN_SOURCES: AI regulation Europe")
    _ask(agent, "What about in Europe?", history=history)

    search = _of(results, VectorSearchQuery)[0]
    assert search.query == "What about in Europe?\nWho enforces AI rules in the US?"
    _store(agent, search.id, search.query, _paris(search.id))

    request = REQUESTS[0]
    assert [m.content for m in request.messages[1:-1]] == [m.content for m in history]
    assert [type(m) for m in request.messages[1:-1]] == [type(m) for m in history]
    assert request.messages[-1].content.startswith("Question: What about in Europe?\nContext:\n")
    assert [q.query for q in _of(results, SERPQuery)] == ["AI regulation Europe"]
    assert _visible(results) == ["Searching the web for: AI regulation Europe"]


def test_text_parts_are_joined_with_a_space(researcher):
    agent, results = researcher
    content = ArrayOfContentParts([TextContentPart(text="What is"), TextContentPart(text="the capital?")])
    agent._on_message(_message(ChatCompletionRequest(messages=[UserMessage(content=content)])))

    assert _of(results, VectorSearchQuery)[0].query == "What is the capital?"


def test_a_message_with_no_text_is_answered(researcher):
    agent, results = researcher
    _ask(agent, "   ", history=[UserMessage(content="Earlier question?")])

    assert _texts(results) == [NO_TEXT_REPLY]
    assert _of(results, VectorSearchQuery) == []


def test_an_empty_reply_is_reported(researcher):
    agent, results = researcher
    _replies(None)
    _ask(agent, "Question?")
    query_id = _of(results, VectorSearchQuery)[0].id
    _store(agent, query_id, "Question?", _paris(query_id))

    assert _texts(results) == [EMPTY_ANSWER_REPLY]
    assert agent.questions == {}


def _to_scraping(agent, results) -> str:
    _ask(agent, "Question?")
    query_id = _of(results, VectorSearchQuery)[0].id
    _store(agent, query_id, "Question?", [])
    return query_id


def test_pages_read_are_counted(researcher):
    agent, results = researcher
    query_id = _to_scraping(agent, results)
    _scraped(agent, query_id, read=3, requested=5)

    assert _visible(results)[-1] == "Read 3 of 5 pages."
    assert len(_of(results, VectorSearchQuery)) == 3


def test_all_pages_read_says_nothing(researcher):
    agent, results = researcher
    query_id = _to_scraping(agent, results)
    _scraped(agent, query_id, read=5, requested=5)

    assert _visible(results) == ["Searching the web for: Question?"]


def test_no_page_read_tries_the_next_results(researcher):
    agent, results = researcher
    query_id = _to_scraping(agent, results)
    _scraped(agent, query_id, read=0, requested=5)

    assert _visible(results) == [
        "Searching the web for: Question?",
        "None of the 5 pages could be read; trying the next results.",
        "Searching the web for: Question?",
    ]
    assert [q.start for q in _of(results, SERPQuery)] == [0, 5]
    assert len(_of(results, VectorSearchQuery)) == 1


def test_two_attempts_with_no_page_read_say_so(researcher):
    agent, results = researcher
    query_id = _to_scraping(agent, results)
    _scraped(agent, query_id, read=0, requested=5)
    _scraped(agent, query_id, read=0, requested=5)

    assert len(_of(results, SERPQuery)) == 2
    assert _texts(results) == [COULD_NOT_READ_REPLY]
    assert _visible(results)[-1] == "Searching the web for: Question?"


def test_pages_read_in_an_earlier_attempt_end_in_no_results(researcher):
    agent, results = researcher
    _replies("NOT_IN_SOURCES:")
    query_id = _to_scraping(agent, results)
    _after_scraping(agent, results, query_id, _paris(query_id), [], read=2)
    _scraped(agent, query_id, read=0, requested=5)

    assert _texts(results) == [NOTHING_FOUND_REPLY]


def test_results_after_a_restart_are_answered_from_their_own_query(researcher):
    agent, results = researcher
    _store(agent, "unknown-id", "What is the capital of France?", _paris("unknown-id"))

    assert _texts(results) == [PARIS]
    assert REQUESTS[0].messages[-1].content.startswith("Question: What is the capital of France?\n")


def test_scraping_completed_after_a_restart_asks_again(researcher):
    agent, results = researcher
    _scraped(agent, "unknown-id", read=0, requested=0)

    assert _texts(results) == [LOST_QUESTION_REPLY]
    assert _of(results, VectorSearchQuery) == []
