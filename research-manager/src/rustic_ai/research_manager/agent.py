"""Research workflow manager agent."""

import textwrap
from typing import Dict, List, Tuple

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


class ResearchManagerConf(BaseAgentProps):
    serp_results: int = Field(default=5)
    vector_results: int = Field(default=5)
    max_serp_attempts: int = Field(default=2)
    context_max: int = Field(default=100000)


SEARCHING_THE_WEB = "Searching the web"
NO_TEXT_REPLY = "Ask a question in text; attached files aren't read."
NOTHING_FOUND_REPLY = "I couldn't find anything on the web for that. Try different words."
EMPTY_ANSWER_REPLY = "The model returned no answer. Try again."
LOST_QUESTION_REPLY = "I lost track of this question while restarting. Ask it again."

ANSWER_PROMPT = textwrap.dedent("""\
    You are a helpful question-answering assistant.
    The user asks a question and gives you numbered sources from the web as context.
    Use the context to answer the question. Answer only from the context provided.
    If the context doesn't contain the answer, just say that you don't know.
    Keep the answer concise: at most a short paragraph.
    Cite the sources you use as [n], and list them after the answer with their URLs.""")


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


class ResearchManager(Agent[ResearchManagerConf]):
    """
    Agent that manages the research process: every question searches the web, the pages found are read into the
    Knowledge Base, and the answer comes from that question's own pages, with citations.
    """

    def __init__(self):
        self.serp_results = self.config.serp_results
        self.vector_results = self.config.vector_results
        self.max_serp_attempts = self.config.max_serp_attempts
        self.context_max = self.config.context_max

        self.queries: Dict[str, str] = {}
        self.query_status: Dict[str, str] = {}
        self.query_attempts: Dict[str, int] = {}

    def _update(self, ctx: ProcessContext, query_id: str, query: str, update: str):
        self.query_status[query_id] = update
        ctx.send(ResearchUpdates(id=query_id, query=query, update=update))

    def _search_web(self, ctx: ProcessContext, query_id: str, query: str):
        """Send the attempt's web search: attempt n reads results from (n - 1) * serp_results on."""
        attempts = self.query_attempts.get(query_id, 1)
        ctx.send(
            SERPQuery(
                engine="google",
                query=query,
                num=self.serp_results,
                id=query_id,
                start=(attempts - 1) * self.serp_results,
            )
        )
        self._update(ctx, query_id, query, SEARCHING_THE_WEB)

    def _process_query(self, query_id: str, query: str, ctx: ProcessContext):
        """
        Process the user query: search the web first.
        """
        self.queries[query_id] = query
        self.query_attempts[query_id] = 1
        self._search_web(ctx, query_id, query)

    @agent.processor(ChatCompletionRequest)
    def process_user_query(self, ctx: ProcessContext[ChatCompletionRequest]):
        """
        Start research on the text of the user's message.
        """
        messages = ctx.payload.messages
        user_messages = [msg.content for msg in messages if isinstance(msg, UserMessage)]
        parts: List[str] = []
        for u_msg in user_messages:
            if isinstance(u_msg, ArrayOfContentParts):
                for msg_part in u_msg:
                    content = msg_part[1]
                    parts.extend(msg.text for msg in content if isinstance(msg, TextContentPart))
            elif isinstance(u_msg, str):
                parts = [u_msg]
        question = " ".join(part.strip() for part in parts if part and part.strip())
        if question:
            query: UserQuery = UserQuery(query=question)
            self._process_query(query.id, query.query, ctx)
        else:
            ctx.send(TextFormat(text=NO_TEXT_REPLY))

    @agent.processor(VectorSearchResults, depends_on=[AgentDependency(dependency_key="llm")])
    def process_vector_results(self, ctx: ProcessContext[VectorSearchResults], llm: LLM):
        """
        Answer from the question's own pages, or search the web again when there are none.
        """
        data: VectorSearchResults = ctx.payload
        query_id = data.query_id
        # The results carry the question, so they can be answered after a restart too.
        query = self.queries.setdefault(query_id, data.query)

        if data.documents:
            context = label_sources(data.documents)

            if len(context) > self.context_max:
                context = context[: self.context_max]

            self._update(ctx, query_id, query, "Generating response")

            completion_request = ChatCompletionRequest(
                messages=[
                    SystemMessage(content=ANSWER_PROMPT),
                    UserMessage(content=f"Question: {query}\nContext:\n{context}"),
                ],
            )
            response = llm.completion(completion_request)
            answer = None
            if response.choices and response.choices[0].message:
                answer = response.choices[0].message.content
            if isinstance(answer, str) and answer.strip():
                self.query_status[query_id] = "Response generated"
                ctx.send(TextFormat(text=answer))
            else:
                self.query_status[query_id] = "No response"
                ctx.send(TextFormat(text=EMPTY_ANSWER_REPLY))

        elif self.query_attempts.get(query_id, 1) >= self.max_serp_attempts:
            self._update(ctx, query_id, query, "No results found")
            ctx.send(TextFormat(text=NOTHING_FOUND_REPLY))

        else:
            self.query_attempts[query_id] = self.query_attempts.get(query_id, 1) + 1
            self._search_web(ctx, query_id, query)

    @agent.processor(WebScrapingCompleted)
    def process_scraping_completion(self, ctx: ProcessContext[WebScrapingCompleted]):
        """
        Search the Knowledge Base for the question, among the pages read for it only.
        """
        data: WebScrapingCompleted = ctx.payload
        query_id = data.id
        query = self.queries.get(query_id)
        if query is None:
            # Scraping results carry no question: one asked before a restart can't be answered.
            ctx.send(TextFormat(text=LOST_QUESTION_REPLY))
            return

        self._update(ctx, query_id, query, "Scraping completed")
        ctx.send(
            VectorSearchQuery(
                query=query,
                id=query_id,
                k=self.vector_results,
                metadata_filter={"request_id": query_id},
            )
        )
        self._update(ctx, query_id, query, "Searching the pages read")
