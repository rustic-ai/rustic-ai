"""
LocalSERPAgent: web search without an API key, by driving a real browser on the user's own machine.

A drop-in replacement for `SERPAgent` (same `SERPQuery` / `SERPResults` / `SearchError` messages) for guilds that run
locally: searches come from the user's own IP, installed Chrome and a persistent browser profile, just like ordinary
browsing. Use `SERPAgent` on shared or hosted infrastructure. To let a guild choose between the two at launch, use
`WebSearchAgent` with a `search` dependency (`rustic_ai.serpapi.search`).

Modes (the `headless` property):

- `headless=True` (default): an invisible browser. Engines, Google especially, challenge headless browsers more often.
- `headless=False`: a real Chrome window kept minimized. Engines trust it more, and when one shows a CAPTCHA the window
  is brought forward so the user can solve it (`captcha_wait_s`). Falls back to headless when there is no display.

When a search cannot be completed, the agent sends a `SearchError` whose `response` holds `engine`, `reason` (see
`SearchFailureReason`) and a human-readable `error`; retrying on another engine is left to the guild.

Run `python -m rustic_ai.serpapi.local_setup` once to accept consent pages / solve a CAPTCHA / sign in on the profile.
"""

from rustic_ai.core.guild import Agent, agent
from rustic_ai.serpapi.agent import SearchError, SERPQuery, SERPResults
from rustic_ai.serpapi.local_browser import LocalBrowser
from rustic_ai.serpapi.local_search import (
    LocalBrowserSearch,
    LocalSearchFailure,
    LocalSERPConfig,
    SearchFailureReason,
    create_local_browser,
)

__all__ = ["LocalSERPAgent", "LocalSERPConfig", "LocalSearchFailure", "SearchFailureReason"]


class LocalSERPAgent(Agent[LocalSERPConfig]):
    # Seconds between checks while waiting for the user to solve a CAPTCHA.
    _user_poll_s: float = 1.0

    def __init__(self):
        self._search = LocalBrowserSearch(
            self.config,
            self.logger,
            create_browser=self._create_browser,
            user_poll_s=lambda: type(self)._user_poll_s,
        )

    @agent.processor(SERPQuery)
    def search(self, ctx: agent.ProcessContext[SERPQuery]) -> None:
        query = ctx.payload
        self.logger.debug(f"Received local search query: {query.query} for engine: {query.engine}")
        try:
            results = self._search_results(query)
        except LocalSearchFailure as failure:
            self.logger.warning(f"Local search on {query.engine} failed ({failure.reason.value}): {failure}")
            ctx.send(self._error_message(query, failure))
            return
        ctx.send(results, new_thread=True)

    # The agent metaclass reads these annotations to list the messages `search` sends.
    def _search_results(self, query: SERPQuery) -> SERPResults:
        return self._search.search(query)

    @staticmethod
    def _error_message(query: SERPQuery, failure: LocalSearchFailure) -> SearchError:
        return LocalBrowserSearch.error_message(query, failure)

    def _create_browser(self) -> LocalBrowser:
        return create_local_browser(self.config, self.logger, private_profile_id=self.id)

    def _deadline_s(self) -> float:
        return self._search.deadline_s()
