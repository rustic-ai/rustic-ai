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
`SERPResults` or `SearchError`, and reports the agent as waiting for the user (`ctx.waiting_for_user`) with a reason
naming the engine, until the user clears the page, the wait times out, or the search returns. SerpAPI never waits.

The local browser's `SearchError.response` also carries `waited` (whether the search waited for the user) and
`headless` (whether the browser ran headless), so a guild can tell a block the user could not see from a wait that
timed out.
"""

from abc import ABC, abstractmethod
import inspect
import logging
import os
import queue
import threading
from typing import Any, Callable, Dict, Iterator, NamedTuple, Optional, Tuple, Union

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
# `on_unblocked(engine, outcome)`: the wait `on_blocked` announced is over; `outcome` is "solved" or "timed_out".
OnUnblocked = Callable[[str, str], None]

UNBLOCKED_SOLVED = "solved"
UNBLOCKED_TIMED_OUT = "timed_out"


def wait_reason(engine: str, reason: str) -> str:
    """What the user reads while a search waits for them to clear `engine`'s `reason` page ("captcha" or "consent")."""
    if reason == "consent":
        return f"{engine} wants you to accept its cookie choices in the Chrome window to continue."
    return f"{engine} wants to check you're not a robot. Solve it in the Chrome window to continue."


class SearchProviderError(Exception):
    """A search could not be completed. `response` is the `SearchError.response` to report."""

    def __init__(self, response: JsonDict):
        super().__init__(response.get("error", "Search failed"))
        self.response = response


class SearchProvider(ABC):
    """Answers a `SERPQuery`. Implementations raise `SearchProviderError` when a search cannot be completed."""

    @abstractmethod
    def search(
        self, query: SERPQuery, on_blocked: Optional[OnBlocked] = None, on_unblocked: Optional[OnUnblocked] = None
    ) -> SERPResults:
        """
        Search for `query`. A provider that can wait for the user calls `on_blocked` once per wait, just before it,
        and `on_unblocked` once the wait is over, solved or timed out; it may call either from any thread.
        """
        pass  # pragma: no cover

    def close(self) -> None:
        """Release resources the provider holds, such as a browser."""


class SerpApiSearchProvider(SearchProvider):
    def __init__(self, api_key: str):
        self.client = serpapi.Client(api_key=api_key)  # type: ignore

    def search(
        self, query: SERPQuery, on_blocked: Optional[OnBlocked] = None, on_unblocked: Optional[OnUnblocked] = None
    ) -> SERPResults:
        # SerpAPI never waits for the user, so neither callback is called.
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

    def search(
        self, query: SERPQuery, on_blocked: Optional[OnBlocked] = None, on_unblocked: Optional[OnUnblocked] = None
    ) -> SERPResults:
        from rustic_ai.serpapi.local_search import (
            LocalBrowserSearch,
            LocalSearchFailure,
        )

        try:
            return self._local_search.search(query, on_blocked=on_blocked, on_unblocked=on_unblocked)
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


def _accepts_keyword(function: Callable, name: str) -> bool:
    try:
        parameters = inspect.signature(function).parameters.values()
    except (TypeError, ValueError):  # pragma: no cover - a builtin or C callable
        return False
    return any(p.name == name or p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters)


def accepts_on_blocked(provider: SearchProvider) -> bool:
    """Whether `provider.search` takes `on_blocked`; providers written before it was added take only the query."""
    return _accepts_keyword(provider.search, "on_blocked")


def accepts_on_unblocked(provider: SearchProvider) -> bool:
    """Whether `provider.search` takes `on_unblocked`; providers written before it was added don't."""
    return _accepts_keyword(provider.search, "on_unblocked")


def search_with(
    provider: SearchProvider,
    query: SERPQuery,
    on_blocked: Optional[OnBlocked],
    on_unblocked: Optional[OnUnblocked] = None,
) -> SERPResults:
    """
    `provider.search(query, on_blocked=..., on_unblocked=...)`, leaving out each callback a provider written before it
    doesn't take.
    """
    callbacks: Dict[str, Any] = {}
    if accepts_on_blocked(provider):
        callbacks["on_blocked"] = on_blocked
        if accepts_on_unblocked(provider):
            callbacks["on_unblocked"] = on_unblocked
    return provider.search(query, **callbacks)  # type: ignore[arg-type]


_DONE = object()


class Blocked(NamedTuple):
    """A search started waiting up to `wait_s` seconds for the user to clear `engine`'s `reason` page."""

    engine: str
    reason: str
    wait_s: float


class Unblocked(NamedTuple):
    """The wait on `engine` is over: `outcome` is "solved" or "timed_out"."""

    engine: str
    outcome: str


SearchEvent = Union[Blocked, Unblocked]


class SearchRun:
    """
    Runs `search(on_blocked, on_unblocked)` on a worker thread, so the thread that started it can report the waits as
    they start and end.

    The local browser calls the callbacks from its own event-loop thread while the caller is blocked in the search, so
    the caller could not send anything until the search returned. Here the caller iterates `events()`, which yields
    each `Blocked` and `Unblocked` as soon as it is reported and ends when the search does; `result()` then returns
    the results or raises the search's exception. A `search` that takes only `on_blocked` is called with it alone.
    """

    def __init__(self, search: Callable[..., SERPResults]):
        self._events: "queue.Queue[object]" = queue.Queue()
        self._result: Optional[SERPResults] = None
        self._error: Optional[BaseException] = None
        self._worker = threading.Thread(target=self._run, args=(search,), name="web-search", daemon=True)
        self._worker.start()

    def _on_blocked(self, engine: str, reason: str, wait_s: float) -> None:
        self._events.put(Blocked(engine, reason, wait_s))

    def _on_unblocked(self, engine: str, outcome: str) -> None:
        self._events.put(Unblocked(engine, outcome))

    def _run(self, search: Callable[..., SERPResults]) -> None:
        try:
            if _takes_two_arguments(search):
                self._result = search(self._on_blocked, self._on_unblocked)
            else:
                self._result = search(self._on_blocked)
        except BaseException as e:  # handed to the caller by result()
            self._error = e
        finally:
            self._events.put(_DONE)

    def events(self) -> Iterator[SearchEvent]:
        while (event := self._events.get()) is not _DONE:
            yield event  # type: ignore[misc]
        self._events.put(_DONE)  # a second call ends at once

    def waits(self) -> Iterator[Tuple[str, str, float]]:
        """The `(engine, reason, wait_s)` of each wait as it starts; the ends of waits are skipped."""
        for event in self.events():
            if isinstance(event, Blocked):
                yield tuple(event)  # type: ignore[misc]

    def result(self) -> SERPResults:
        for _ in self.events():
            pass
        self._worker.join()
        if self._error is not None:
            raise self._error
        assert self._result is not None
        return self._result


def _takes_two_arguments(function: Callable) -> bool:
    try:
        parameters = list(inspect.signature(function).parameters.values())
    except (TypeError, ValueError):  # pragma: no cover - a builtin or C callable
        return True
    positional = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    return (
        any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in parameters)
        or len([p for p in parameters if p.kind in positional]) >= 2
    )


class WebSearchAgent(Agent):
    """Answers `SERPQuery` with the guild's chosen `SearchProvider` (the `search` dependency)."""

    @agent.processor(SERPQuery, depends_on=["search:provider"])
    def search(self, ctx: agent.ProcessContext[SERPQuery], provider: SearchProvider) -> None:
        query = ctx.payload
        self.logger.debug(f"Received search query: {query.query} for engine: {query.engine}")
        run = SearchRun(lambda on_blocked, on_unblocked: search_with(provider, query, on_blocked, on_unblocked))
        # On the processor's thread: each wait is announced as it starts and ends, or when the search returns.
        for event in run.events():
            if isinstance(event, Blocked):
                self.logger.info(
                    f"Search on {event.engine} is waiting up to {event.wait_s:.0f}s for the user to clear a "
                    f"{event.reason} page"
                )
                ctx.send(SearchUpdate(id=query.id, engine=event.engine, reason=event.reason, wait_s=event.wait_s))
                if event.wait_s > 0:
                    ctx.waiting_for_user(wait_reason(event.engine, event.reason))
            else:
                self.logger.info(f"The wait on {event.engine} is over: {event.outcome}")
                ctx.done_waiting()
        ctx.done_waiting()
        try:
            results: SERPResults = run.result()
        except SearchProviderError as failure:
            error: SearchError = SearchError(id=query.id, response=failure.response)
            self.logger.warning(f"Search on {query.engine} failed: {failure.response.get('code')}")
            ctx.send_error(error)
            return
        ctx.send(results, new_thread=True)


__all__ = [
    "Blocked",
    "LocalBrowserSearchProvider",
    "OnBlocked",
    "OnUnblocked",
    "SearchRun",
    "LocalBrowserSearchResolver",
    "SearchProvider",
    "SearchProviderError",
    "Unblocked",
    "SerpApiSearchProvider",
    "SerpApiSearchResolver",
    "WebSearchAgent",
    "wait_reason",
]
