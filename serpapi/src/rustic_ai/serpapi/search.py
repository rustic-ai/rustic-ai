"""
Web search behind one dependency, so a guild can choose its search provider without changing its routes.

`WebSearchAgent` answers `SERPQuery` with `SERPResults`, or `SearchError` when a search fails, using whichever
`SearchProvider` its `search` dependency resolves to:

- `SerpApiSearchResolver`: SerpAPI, with the API key read from an environment variable (`SERP_API_KEY` by default).
- `LocalBrowserSearchResolver`: a real browser on the user's own machine, with no API key. It takes the same settings
  as `LocalSERPAgent`, and each agent gets its own browser.

```json
"dependency_map": {
  "search": {"class_name": "rustic_ai.serpapi.search.LocalBrowserSearchResolver", "properties": {"headless": false}}
}
```

The messages are the same as `SERPAgent` and `LocalSERPAgent` send, so a guild can switch to `WebSearchAgent` by
changing its `class_name` and adding the `search` dependency.
"""

from abc import ABC, abstractmethod
import logging
import os

import serpapi

from rustic_ai.core.guild import Agent, agent
from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import (
    DependencyResolver,
)
from rustic_ai.core.messaging.core import JsonDict
from rustic_ai.serpapi.agent import (
    SearchError,
    SerpApiSearchFailure,
    SERPQuery,
    SERPResults,
    serpapi_error,
    serpapi_search,
)


class SearchProviderError(Exception):
    """A search could not be completed. `response` is the `SearchError.response` to report."""

    def __init__(self, response: JsonDict):
        super().__init__(response.get("error", "Search failed"))
        self.response = response


class SearchProvider(ABC):
    """Answers a `SERPQuery`. Implementations raise `SearchProviderError` when a search cannot be completed."""

    @abstractmethod
    def search(self, query: SERPQuery) -> SERPResults:
        pass  # pragma: no cover

    def close(self) -> None:
        """Release resources the provider holds, such as a browser."""


class SerpApiSearchProvider(SearchProvider):
    def __init__(self, api_key: str):
        self.client = serpapi.Client(api_key=api_key)  # type: ignore

    def search(self, query: SERPQuery) -> SERPResults:
        try:
            return serpapi_search(self.client, query)
        except SerpApiSearchFailure as failure:
            raise SearchProviderError(serpapi_error(query.id, failure.code).response) from failure


class SerpApiSearchResolver(DependencyResolver[SearchProvider]):
    """SerpAPI search; the API key is read from `api_key_env` when the dependency is resolved."""

    def __init__(self, api_key_env: str = "SERP_API_KEY"):
        super().__init__()
        self.api_key_env = api_key_env

    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> SearchProvider:
        api_key = os.getenv(self.api_key_env, "")
        if not api_key:
            raise ValueError(f"{self.api_key_env} environment variable not set")
        return SerpApiSearchProvider(api_key)


class LocalBrowserSearchProvider(SearchProvider):
    def __init__(self, local_search):
        self._local_search = local_search

    def search(self, query: SERPQuery) -> SERPResults:
        from rustic_ai.serpapi.local_search import (
            LocalBrowserSearch,
            LocalSearchFailure,
        )

        try:
            return self._local_search.search(query)
        except LocalSearchFailure as failure:
            raise SearchProviderError(LocalBrowserSearch.error_message(query, failure).response) from failure

    def close(self) -> None:
        self._local_search.close()


class LocalBrowserSearchResolver(DependencyResolver[SearchProvider]):
    """
    Search in a real browser on the user's machine, with no API key. Takes the settings of `LocalSERPConfig`.

    Requires the `local` extra (`rusticai-serpapi[local]`). Each agent gets its own browser, which is closed when the
    resolver shuts down.
    """

    def __init__(self, **settings):
        super().__init__()
        from rustic_ai.serpapi.local_search import LocalSERPConfig

        self.config = LocalSERPConfig.model_validate(settings)

    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> SearchProvider:
        from rustic_ai.serpapi.local_search import (
            LocalBrowserSearch,
            create_local_browser,
        )

        logger = logging.getLogger(f"{__name__}.local_browser.{agent_id}")
        config = self.config
        local_search = LocalBrowserSearch(
            config,
            logger,
            create_browser=lambda: create_local_browser(config, logger, private_profile_id=agent_id),
        )
        return LocalBrowserSearchProvider(local_search)

    def shutdown(self) -> None:
        for provider in list(self.cache.values()):
            try:
                provider.close()
            except Exception:  # pragma: no cover - a browser that fails to close must not block shutdown
                logging.getLogger(__name__).exception("Failed to close a local search browser")


class WebSearchAgent(Agent):
    """Answers `SERPQuery` with the guild's chosen `SearchProvider` (the `search` dependency)."""

    @agent.processor(SERPQuery, depends_on=["search"])
    def run_search(self, ctx: agent.ProcessContext[SERPQuery], search: SearchProvider) -> None:
        query = ctx.payload
        self.logger.debug(f"Received search query: {query.query} for engine: {query.engine}")
        try:
            results = self._search_results(search, query)
        except SearchProviderError as error:
            self.logger.warning(f"Search on {query.engine} failed: {error.response}")
            ctx.send_error(self._search_error(query, error))
            return
        ctx.send(results, new_thread=True)

    # The agent metaclass reads these annotations to list the messages `run_search` sends.
    @staticmethod
    def _search_results(search: SearchProvider, query: SERPQuery) -> SERPResults:
        return search.search(query)

    @staticmethod
    def _search_error(query: SERPQuery, error: SearchProviderError) -> SearchError:
        return SearchError(id=query.id, response=error.response)


__all__ = [
    "LocalBrowserSearchProvider",
    "LocalBrowserSearchResolver",
    "SearchProvider",
    "SearchProviderError",
    "SerpApiSearchProvider",
    "SerpApiSearchResolver",
    "WebSearchAgent",
]
