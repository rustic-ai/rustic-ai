"""Research workflow manager agent."""

import re
import textwrap
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple, Union

import shortuuid
from pydantic import BaseModel, Field
from rustic_ai.core import Agent
from rustic_ai.core.agents.commons.media import Document
from rustic_ai.core.agents.indexing.vector_agent import VectorSearchQuery
from rustic_ai.core.guild import BaseAgentProps, agent
from rustic_ai.core.guild.agent import ProcessContext
from rustic_ai.core.guild.agent_ext.depends.llm import LLM
from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    ArrayOfContentParts,
    AssistantMessage,
    ChatCompletionRequest,
    SystemMessage,
    TextContentPart,
    UserMessage,
)
from rustic_ai.core.guild.agent_ext.depends.vectorstore import VectorSearchResults
from rustic_ai.core.guild.metaprog.agent_registry import AgentDependency
from rustic_ai.core.ui_protocol.types import TextFormat
from rustic_ai.playwright.agent import WebScrapingCompleted
from rustic_ai.serpapi.agent import SERPQuery


class UserQuery(BaseModel):
    id: str = Field(default_factory=shortuuid.uuid)
    query: str


class ResearchUpdates(BaseModel):
    id: str
    query: str
    update: str
    visible: bool = Field(default=False, title="Whether the update is shown in the chat")


class ResearchManagerConf(BaseAgentProps):
    serp_results: int = Field(default=5)
    vector_results: int = Field(default=5)
    max_serp_attempts: int = Field(default=2)
    context_max: int = Field(default=100000)
    # The answer is a short paragraph plus its sources; the limit stops a model that keeps going.
    answer_max_tokens: Optional[int] = Field(default=1024, ge=1)


NOT_IN_SOURCES = "NOT_IN_SOURCES"

SEARCHING_THE_WEB_FOR = "Searching the web for: {query}"
PAGES_READ = "Read {read} of {requested} pages."
NO_PAGE_READ = "None of the {requested} pages could be read; trying the next results."

NO_TEXT_REPLY = "Ask a question in text; attached files aren't read."
NOTHING_FOUND_REPLY = "I couldn't find anything on the web for that. Try different words."
COULD_NOT_READ_REPLY = "I found pages but couldn't read them. Try again later, or different words."
EMPTY_ANSWER_REPLY = "The model returned no answer. Try again."
LOST_QUESTION_REPLY = "I lost track of this question while restarting. Ask it again."

ANSWER_PROMPT = textwrap.dedent(f"""\
    You are a helpful question-answering assistant.
    The user asks a question and gives you numbered sources from the web as context.
    Earlier messages, if any, are the conversation so far: use them to understand what the question refers to.
    Answer only from the sources provided, never from your own knowledge.
    Keep the answer concise: at most a short paragraph.
    Cite the sources you use as [n], and list them after the answer with their URLs.
    If the sources don't answer the question, reply with `{NOT_IN_SOURCES}: ` followed by a short web search query
    for the question, written from the conversation so that it names its topic, and nothing else.""")

# A reply starting with the marker, ignoring case and whitespace (and stray markdown around it).
_MARKER = re.compile(r"^[\s`*_\"']*NOT[\s_]*IN[\s_]*SOURCES\b[\s`*_]*:?(.*)$", re.IGNORECASE | re.DOTALL)

# Store searches after scraping: one over the question's own pages, one over every saved page. The Knowledge Base
# answers each with its own VectorSearchResults carrying the query's id, so the suffix tells them apart.
_PAGES = "pages"
_SAVED = "saved"
_PARTS = (_PAGES, _SAVED)

HistoryMessage = Union[UserMessage, AssistantMessage]


def label_sources(documents: List[Document]) -> str:
    """
    Join the chunks into one context, grouped by page: each page is numbered once, in the order it first
    appears, and labelled `[n] title (url)` from the metadata the Web Reader records.
    """
    pages: Dict[str, Tuple[str, List[str]]] = {}
    for doc in documents:
        metadata = doc.metadata or {}
        url = str(metadata.get("scraped_url") or metadata.get("source_uri") or "")
        key = url or str(metadata.get("doc_id") or doc.id)
        if key not in pages:
            n = len(pages) + 1
            title = str(metadata.get("title") or doc.name or f"Source {n}").strip()
            label = f"[{n}] {title} ({url})" if url else f"[{n}] {title}"
            pages[key] = (label, [])
        pages[key][1].append(doc.content)
    return "\n\n".join(label + "\n" + "\n\n".join(chunks) for label, chunks in pages.values())


def citable(*searches: List[Document]) -> List[Document]:
    """
    Merge the chunks of the searches in order, dropping duplicates (the same page saved by two questions) by
    `scraped_url` and text, and chunks without `scraped_url`: earlier versions stored those mangled and uncitable.
    """
    seen = set()
    merged: List[Document] = []
    for documents in searches:
        for doc in documents:
            url = (doc.metadata or {}).get("scraped_url")
            if not url:
                continue
            key = (str(url), doc.content)
            if key not in seen:
                seen.add(key)
                merged.append(doc)
    return merged


def parse_not_in_sources(reply: str) -> Optional[str]:
    """The web search query of a `NOT_IN_SOURCES:` reply ("" when it gives none), or None for an answer."""
    match = _MARKER.match(reply)
    if match is None:
        return None
    lines = [line.strip() for line in match.group(1).strip().splitlines() if line.strip()]
    return lines[0].strip("`*\"' ") if lines else ""


def normalize_query(query: str) -> str:
    return " ".join(query.split()).lower()


def _text(content) -> str:
    """The text of a message's content: a string, or its text parts joined with a space."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, ArrayOfContentParts):
        parts = [part.text for part in content.root if isinstance(part, TextContentPart)]
        return " ".join(part.strip() for part in parts if part and part.strip())
    return ""


@dataclass
class _Question:
    """What the Researcher keeps for a question in flight; dropped when the question ends."""

    id: str
    question: str
    search_text: str
    user: str = ""
    history: List[HistoryMessage] = field(default_factory=list)
    searches: int = 0
    last_query: str = ""
    # The next offset of each query searched, keyed by the query ignoring case and runs of spaces.
    offsets: Dict[str, int] = field(default_factory=dict)
    pages_requested: int = 0
    pages_read: int = 0


class ResearchManager(Agent[ResearchManagerConf]):
    """
    Agent that manages the research process: a question is answered from the pages saved in the Knowledge Base
    when they cover it, and otherwise from pages the web search finds and the Web Reader reads, with citations.
    """

    def __init__(self):
        self.serp_results = self.config.serp_results
        self.vector_results = self.config.vector_results
        self.max_serp_attempts = self.config.max_serp_attempts
        self.context_max = self.config.context_max

        self.questions: Dict[str, _Question] = {}
        # The first of the two store searches after scraping, until the other one arrives.
        self.pending: Dict[str, Tuple[str, List[Document]]] = {}

    def _update(self, ctx: ProcessContext, state: _Question, update: str, visible: bool = False):
        ctx.send(ResearchUpdates(id=state.id, query=state.question, update=update, visible=visible))

    def _end(self, state: _Question):
        self.questions.pop(state.id, None)
        self.pending.pop(state.id, None)

    def _search_store(self, ctx: ProcessContext, state: _Question):
        """Search every saved page for the question and the previous one."""
        ctx.send(VectorSearchQuery(query=state.search_text, id=state.id, k=self.vector_results))
        self._update(ctx, state, "Searching the saved pages")

    def _search_web(self, ctx: ProcessContext, state: _Question, query: str):
        """A new query starts at the top of the results; a repeated one reads the next results."""
        key = normalize_query(query)
        start = state.offsets.get(key, 0)
        state.offsets[key] = start + self.serp_results
        state.searches += 1
        state.last_query = query
        self._update(ctx, state, SEARCHING_THE_WEB_FOR.format(query=query), visible=True)
        ctx.send(SERPQuery(engine="google", query=query, num=self.serp_results, id=state.id, start=start))

    def _not_found(self, ctx: ProcessContext, state: _Question, query: str):
        """The sources don't answer: search the web for the query, or give up after the last attempt."""
        if state.searches < self.max_serp_attempts:
            self._search_web(ctx, state, query or state.question)
            return
        self._update(ctx, state, "No results found")
        unread = state.pages_requested > 0 and state.pages_read == 0
        ctx.send(TextFormat(text=COULD_NOT_READ_REPLY if unread else NOTHING_FOUND_REPLY))
        self._end(state)

    def _answer(self, ctx: ProcessContext, state: _Question, documents: List[Document], llm: LLM):
        """Answer from the sources, or search the web for the query the model wrote when they don't answer."""
        context = label_sources(documents)
        if len(context) > self.context_max:
            context = context[: self.context_max]

        self._update(ctx, state, "Generating response")
        completion_request = ChatCompletionRequest(
            messages=[
                SystemMessage(content=ANSWER_PROMPT),
                *state.history,
                UserMessage(content=f"Question: {state.question}\nContext:\n{context}"),
            ],
            max_tokens=self.config.answer_max_tokens,
        )
        response = llm.completion(completion_request)
        answer = None
        if response.choices and response.choices[0].message:
            answer = response.choices[0].message.content
        if not isinstance(answer, str) or not answer.strip():
            ctx.send(TextFormat(text=EMPTY_ANSWER_REPLY))
            self._end(state)
            return

        query = parse_not_in_sources(answer)
        if query is not None:
            self._update(ctx, state, "Not in the saved pages")
            self._not_found(ctx, state, query)
            return

        ctx.update_context({"conversation_user": state.user, "request_id": state.id, "question": state.question})
        ctx.send(TextFormat(text=answer))
        self._end(state)

    @agent.processor(ChatCompletionRequest)
    def process_user_query(self, ctx: ProcessContext[ChatCompletionRequest]):
        """
        Research the last user message; the messages before it are the conversation so far.
        """
        messages = list(ctx.payload.messages)
        last = max((i for i, msg in enumerate(messages) if isinstance(msg, UserMessage)), default=-1)
        question = _text(messages[last].content) if last >= 0 else ""
        if not question:
            ctx.send(TextFormat(text=NO_TEXT_REPLY))
            return

        history: List[HistoryMessage] = []
        for msg in messages[:last]:
            if isinstance(msg, UserMessage) and _text(msg.content):
                history.append(UserMessage(content=_text(msg.content)))
            elif isinstance(msg, AssistantMessage) and isinstance(msg.content, str) and msg.content.strip():
                history.append(AssistantMessage(content=msg.content.strip()))
        previous = next((str(msg.content) for msg in reversed(history) if isinstance(msg, UserMessage)), "")

        context = ctx.get_context()
        request_id = context.get("request_id")
        query_id = request_id if isinstance(request_id, str) and request_id else UserQuery(query=question).id
        user = context.get("conversation_user")
        if not isinstance(user, str) or not user:
            sender = ctx.message.sender
            user = (sender.id if sender else None) or ""

        state = _Question(
            id=query_id,
            question=question,
            search_text=f"{question}\n{previous}" if previous else question,
            user=user,
            history=history,
        )
        self.questions[query_id] = state
        self.pending.pop(query_id, None)
        self._search_store(ctx, state)

    @agent.processor(VectorSearchResults, depends_on=[AgentDependency(dependency_key="llm")])
    def process_vector_results(self, ctx: ProcessContext[VectorSearchResults], llm: LLM):
        """
        Answer from the chunks found, or search the web when there are none or the model finds they don't answer.
        """
        data: VectorSearchResults = ctx.payload
        query_id, part = data.query_id, None
        head, sep, tail = data.query_id.rpartition(":")
        if sep and tail in _PARTS:
            query_id, part = head, tail

        state = self.questions.get(query_id)
        if state is None:
            # The results carry the question, so they can be answered after a restart too.
            state = _Question(id=query_id, question=data.query, search_text=data.query)
            self.questions[query_id] = state

        if part is None:
            documents = citable(data.documents)
            if documents:
                self._answer(ctx, state, documents, llm)
            else:
                # Nothing saved yet: search the web without asking the model.
                self._not_found(ctx, state, state.question)
            return

        other = self.pending.get(query_id)
        if other is None or other[0] == part:
            self.pending[query_id] = (part, data.documents)
            return
        del self.pending[query_id]
        scoped, saved = (data.documents, other[1]) if part == _PAGES else (other[1], data.documents)
        documents = citable(scoped, saved)
        if documents:
            self._answer(ctx, state, documents, llm)
        else:
            self._not_found(ctx, state, state.last_query)

    @agent.processor(WebScrapingCompleted)
    def process_scraping_completion(self, ctx: ProcessContext[WebScrapingCompleted]):
        """
        Say how many pages were read, then search the Knowledge Base twice: among the pages read for the question,
        so they are seen even when older chunks sit nearer, and among every saved page.
        """
        data: WebScrapingCompleted = ctx.payload
        state = self.questions.get(data.id)
        if state is None:
            # Scraping results carry no question: one asked before a restart can't be answered.
            ctx.send(TextFormat(text=LOST_QUESTION_REPLY))
            return

        read, requested = len(data.links), data.requested
        state.pages_read += read
        state.pages_requested += max(read, requested)
        self._update(ctx, state, "Scraping completed")

        if read == 0:
            # Nothing new to search: the saved pages were already found not to answer.
            if requested > 0 and state.searches < self.max_serp_attempts:
                self._update(ctx, state, NO_PAGE_READ.format(requested=requested), visible=True)
            self._not_found(ctx, state, state.last_query)
            return

        if read < requested:
            self._update(ctx, state, PAGES_READ.format(read=read, requested=requested), visible=True)

        self.pending.pop(state.id, None)
        for part, metadata_filter in ((_PAGES, {"request_id": state.id}), (_SAVED, None)):
            ctx.send(
                VectorSearchQuery(
                    query=state.search_text,
                    id=f"{state.id}:{part}",
                    k=self.vector_results,
                    metadata_filter=metadata_filter,
                )
            )
        self._update(ctx, state, "Searching the pages read")
