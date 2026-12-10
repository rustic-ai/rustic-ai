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

The messages are the same as the deprecated `SERPAgent` and `LocalSERPAgent` send. All three name their handler
`search` and send `SearchError` with `send_error`, so a guild can switch to `WebSearchAgent` by changing its
`class_name` and adding the `search` dependency. Every provider's `SearchError.response` carries `status`, `provider`,
`code` and `error`.

When the local browser meets a CAPTCHA or consent page in a visible window and waits for the user to clear it,
`WebSearchAgent` sends a `SearchUpdate` (`id`, `engine`, `reason`, `wait_s`) as the wait starts, before the
`SERPResults` or `SearchError`. SerpAPI never sends one.
"""

from abc import ABC, abstractmethod
import inspect
import logging
import os
import queue
import threading
from typing import Callable, Iterator, Optional, Tuple

import serpapi

from rustic_ai.core.guild import Agent, agent
from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import (
    DependencyResolver,
)
from rustic_ai.core.messaging.core import JsonDict
from rustic_ai.serpapi.agent import (
    SearchError,
    SearchUpdate,
    SerpApiSearchFailure,
    SERPQuery,
    SERPResults,
    serpapi_error,
    serpapi_search,
)

_local_browser_logger = logging.getLogger(f"{__name__}.local_browser")

# `on_blocked(engine, reason, wait_s)`: a search is about to wait up to `wait_s` seconds for the user to clear a
# CAPTCHA or consent page (`reason`, "captcha" or "consent") shown by `engine` (its display name, such as "Google").
OnBlocked = Callable[[str, str, float], None]


class SearchProviderError(Exception):
    """A search could not be completed. `response` is the `SearchError.response` to report."""

    def __init__(self, response: JsonDict):
        super().__init__(response.get("error", "Search failed"))
        self.response = response


class SearchProvider(ABC):
    """Answers a `SERPQuery`. Implementations raise `SearchProviderError` when a search cannot be completed."""

    @abstractmethod
    def search(self, query: SERPQuery, on_blocked: Optional[OnBlocked] = None) -> SERPResults:
        """
        Search for `query`. A provider that can wait for the user calls `on_blocked` once per wait, just before it;
        it may call it from any thread.
        """
        pass  # pragma: no cover

    def close(self) -> None:
        """Release resources the provider holds, such as a browser."""


class SerpApiSearchProvider(SearchProvider):
    def __init__(self, api_key: str):
        self.client = serpapi.Client(api_key=api_key)  # type: ignore

    def search(self, query: SERPQuery, on_blocked: Optional[OnBlocked] = None) -> SERPResults:
        # SerpAPI never waits for the user, so `on_blocked` is never called.
        try:
            return serpapi_search(self.client, query)
        except SerpApiSearchFailure as failure:
            raise SearchProviderError(serpapi_error(query.id, failure.code).response) from failure


class SerpApiSearchResolver(DependencyResolver[SearchProvider]):
    """SerpAPI search; the API key is read from `api_key_env` when the dependency is resolved."""

    def __init__(self, api_key_env: str = "SERP_API_KEY"):
        super().__init__()
        self.api_key_env = api_key_env
        # Checked when the agent starts, so a missing key stops the agent instead of failing every search.
        self._api_key()

    def _api_key(self) -> str:
        api_key = os.getenv(self.api_key_env, "")
        if not api_key:
            raise ValueError(f"{self.api_key_env} environment variable not set")
        return api_key

    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> SearchProvider:
        return SerpApiSearchProvider(self._api_key())


class LocalBrowserSearchProvider(SearchProvider):
    def __init__(self, local_search):
        self._local_search = local_search

    def search(self, query: SERPQuery, on_blocked: Optional[OnBlocked] = None) -> SERPResults:
        from rustic_ai.serpapi.local_search import (
            LocalBrowserSearch,
            LocalSearchFailure,
        )

        try:
            return self._local_search.search(query, on_blocked=on_blocked)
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

        logger = logging.LoggerAdapter(_local_browser_logger, {"agent_id": agent_id})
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
        self.cache.clear()


def accepts_on_blocked(provider: SearchProvider) -> bool:
    """Whether `provider.search` takes `on_blocked`; providers written before it was added take only the query."""
    try:
        parameters = inspect.signature(provider.search).parameters.values()
    except (TypeError, ValueError):  # pragma: no cover - a builtin or C callable
        return False
    return any(p.name == "on_blocked" or p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters)


def search_with(provider: SearchProvider, query: SERPQuery, on_blocked: Optional[OnBlocked]) -> SERPResults:
    """`provider.search(query, on_blocked=...)`, or `provider.search(query)` for a provider that predates it."""
    if accepts_on_blocked(provider):
        return provider.search(query, on_blocked=on_blocked)
    return provider.search(query)  # type: ignore[call-arg]


_DONE = object()


class SearchRun:
    """
    Runs `search(on_blocked)` on a worker thread, so the thread that started it can report the waits as they start.

    The local browser calls `on_blocked` from its own event-loop thread while the caller is blocked in the search, so
    the caller could not send anything until the search returned. Here the caller iterates `waits()`, which yields each
    `(engine, reason, wait_s)` as soon as it is reported and ends when the search does; `result()` then returns the
    results or raises the search's exception.
    """

    def __init__(self, search: Callable[[OnBlocked], SERPResults]):
        self._events: "queue.Queue[object]" = queue.Queue()
        self._result: Optional[SERPResults] = None
        self._error: Optional[BaseException] = None
        self._worker = threading.Thread(target=self._run, args=(search,), name="web-search", daemon=True)
        self._worker.start()

    def _on_blocked(self, engine: str, reason: str, wait_s: float) -> None:
        self._events.put((engine, reason, wait_s))

    def _run(self, search: Callable[[OnBlocked], SERPResults]) -> None:
        try:
            self._result = search(self._on_blocked)
        except BaseException as e:  # handed to the caller by result()
            self._error = e
        finally:
            self._events.put(_DONE)

    def waits(self) -> Iterator[Tuple[str, str, float]]:
        while (event := self._events.get()) is not _DONE:
            yield event  # type: ignore[misc]
        self._events.put(_DONE)  # a second call to waits() ends at once

    def result(self) -> SERPResults:
        for _ in self.waits():
            pass
        self._worker.join()
        if self._error is not None:
            raise self._error
        assert self._result is not None
        return self._result


class WebSearchAgent(Agent):
    """Answers `SERPQuery` with the guild's chosen `SearchProvider` (the `search` dependency)."""

    @agent.processor(SERPQuery, depends_on=["search:provider"])
    def search(self, ctx: agent.ProcessContext[SERPQuery], provider: SearchProvider) -> None:
        query = ctx.payload
        self.logger.debug(f"Received search query: {query.query} for engine: {query.engine}")
        run = SearchRun(lambda on_blocked: search_with(provider, query, on_blocked))
        for engine, reason, wait_s in run.waits():
            self.logger.info(f"Search on {engine} is waiting up to {wait_s:.0f}s for the user to clear a {reason} page")
            ctx.send(SearchUpdate(id=query.id, engine=engine, reason=reason, wait_s=wait_s))
        try:
            results: SERPResults = run.result()
        except SearchProviderError as failure:
            error: SearchError = SearchError(id=query.id, response=failure.response)
            self.logger.warning(f"Search on {query.engine} failed: {failure.response.get('code')}")
            ctx.send_error(error)
            return
        ctx.send(results, new_thread=True)


__all__ = [
    "LocalBrowserSearchProvider",
    "OnBlocked",
    "SearchRun",
    "LocalBrowserSearchResolver",
    "SearchProvider",
    "SearchProviderError",
    "SerpApiSearchProvider",
    "SerpApiSearchResolver",
    "WebSearchAgent",
]
