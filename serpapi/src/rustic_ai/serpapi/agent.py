from collections.abc import Mapping
from enum import Enum
import os
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from pydantic import BaseModel, Field
import serpapi
from serpapi.core import Client
from serpapi.exceptions import (
    HTTPConnectionError,
    HTTPError,
    SerpApiError,
    TimeoutError,
)
import shortuuid

from rustic_ai.core.agents.commons.media import MediaLink
from rustic_ai.core.guild import Agent, agent
from rustic_ai.core.messaging.core import JsonDict


class SearchEngines(Enum):
    google = {"key": "q"}
    bing = {"key": "q"}
    baidu = {"key": "q"}
    yahoo = {"key": "p"}
    duckduckgo = {"key": "q"}
    ebay = {"key": "_nkw"}
    yandex = {"key": "text"}
    home_depot = {"key": "keyword"}
    google_scholar = {"key": "q"}
    youtube = {"key": "search_query"}
    walmart = {"key": "query"}
    google_maps = {"key": "query"}
    google_patents = {"key": "q"}

    def get_query(self, query):
        return {self.value["key"]: query}


class SERPQuery(BaseModel):
    """
    A class representing a search query.
    """

    engine: str
    query: str
    id: str = Field(default="")
    num: Optional[int] = Field(default=12)
    start: Optional[int] = Field(default=0)


class SERPResults(BaseModel):
    """
    A class representing a search result.
    """

    engine: str
    query: str
    count: int
    id: str = Field(default="")
    results: List[MediaLink]
    total_results: Optional[int] = Field(default=None)


class SearchUpdate(BaseModel):
    """
    Sent while a search waits for the user: the engine showed a CAPTCHA or consent page in a visible browser window,
    and the search waits up to `wait_s` seconds for the user to clear it. A `SERPResults` or `SearchError` follows.
    """

    id: str = Field(default="")
    engine: str = Field(description='The engine\'s display name, such as "Google".')
    reason: str = Field(description='"captcha" or "consent".')
    wait_s: float = Field(description="The longest the search waits for the user, in seconds.")


class SearchError(BaseModel):

    id: str = Field(default="")
    response: JsonDict


def build_result_link(
    url: str,
    title: str,
    snippet: str,
    position: int,
    query_id: str,
    favicon: str = "",
    date: str = "",
    extra_metadata: Optional[Dict[str, Any]] = None,
) -> MediaLink:
    """Build the MediaLink emitted for a single search result."""
    filename = os.path.basename(urlparse(url).path)
    if not filename:
        filename = f"{shortuuid.uuid()}.html"

    metadata: Dict[str, Any] = {
        "title": title,
        "favicon": favicon,
        "search_position": position,
        "snippet": snippet,
        "date": date,
        "query_id": query_id,
    }
    if extra_metadata:
        metadata.update(extra_metadata)

    return MediaLink(
        url=url,
        name=filename,
        metadata=metadata,
        mimetype="text/html",
        encoding="utf-8",
    )


class SerpApiSearchFailure(Exception):
    """A SerpAPI search could not be completed; `code` says why."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


SERPAPI_PROVIDER = "serpapi"


def serpapi_error(query_id: str, code: str) -> SearchError:
    """The `SearchError` for a failed SerpAPI search. It never includes the provider's own message, which can hold
    request parameters such as the API key."""
    return SearchError(
        id=query_id,
        response={
            "status": "Error",
            "provider": SERPAPI_PROVIDER,
            "code": code,
            "error": "The search provider could not complete the request.",
        },
    )


def serpapi_search(client: Client, search_query: SERPQuery) -> SERPResults:
    """Run `search_query` through SerpAPI; raises `SerpApiSearchFailure` when the search cannot be completed."""
    try:
        engine = SearchEngines[search_query.engine]
    except KeyError:
        raise SerpApiSearchFailure("unsupported_engine")
    search_params = engine.get_query(search_query.query)

    try:
        results = client.search(
            params=search_params,
            engine=search_query.engine,
            num=search_query.num,
            start=search_query.start,
        )
    except TimeoutError:
        raise SerpApiSearchFailure("search_timeout")
    except HTTPConnectionError:
        raise SerpApiSearchFailure("search_unavailable")
    except (HTTPError, SerpApiError):
        raise SerpApiSearchFailure("search_provider_error")

    if not isinstance(results, Mapping):
        raise SerpApiSearchFailure("invalid_provider_response")

    provider_results = dict(results)
    metadata = provider_results.get("search_metadata")
    if not isinstance(metadata, Mapping) or not isinstance(metadata.get("status"), str):
        raise SerpApiSearchFailure("invalid_provider_response")
    if metadata["status"] != "Success":
        raise SerpApiSearchFailure("search_rejected")

    search_results = provider_results.get("organic_results", [])
    if not isinstance(search_results, list) or any(not isinstance(result, Mapping) for result in search_results):
        raise SerpApiSearchFailure("invalid_provider_response")

    result_links = []
    for provider_result in search_results:
        result = dict(provider_result)
        result.update({"search_parameters": search_params})
        try:
            link = build_result_link(
                url=result["link"],
                title=result["title"],
                # SerpAPI omits the snippet for some results; the link is still worth reading.
                snippet=result.get("snippet") or "",
                position=result["position"],
                query_id=search_query.id,
                favicon=result.get("favicon", ""),
                date=result.get("date", ""),
            )
        except (KeyError, TypeError):
            raise SerpApiSearchFailure("invalid_provider_response")
        result_links.append(link)

    total_results = None
    search_information = provider_results.get("search_information")
    if isinstance(search_information, Mapping) and "total_results" in search_information:
        total_results = search_information["total_results"]

    return SERPResults(
        count=len(result_links),
        results=result_links,
        total_results=total_results,
        id=search_query.id,
        query=search_query.query,
        engine=search_query.engine,
    )


class SERPAgent(Agent):
    """
    Searches with SerpAPI, using the key in the `SERP_API_KEY` environment variable.

    Deprecated: use `WebSearchAgent` (`rustic_ai.serpapi.search`) with the `SerpApiSearchResolver` for its `search`
    dependency. It sends the same messages and lets a guild switch providers without changing its routes.
    """

    def __init__(self):
        self.serp_api_key = os.getenv("SERP_API_KEY", "")
        assert self.serp_api_key, "SERP_API_KEY environment variable not set"
        self.client = serpapi.Client(api_key=self.serp_api_key)  # type: ignore

    @agent.processor(SERPQuery)
    def search(self, ctx: agent.ProcessContext[SERPQuery]) -> None:
        query = ctx.payload
        self.logger.debug(f"Received search query: {query.query} for engine: {query.engine}")
        try:
            results: SERPResults = serpapi_search(self.client, query)
        except SerpApiSearchFailure as failure:
            error: SearchError = serpapi_error(query.id, failure.code)
            self.logger.warning(f"Search on {query.engine} failed: {failure.code}")
            ctx.send_error(error)
            return
        self.logger.debug(
            f"Publishing {results.count} search results for query: {query.query} "
            f"with total results: {results.total_results}"
        )
        ctx.send(results, new_thread=True)
