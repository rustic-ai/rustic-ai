"""
LocalSERPAgent: web search without an API key, by driving a real browser on the user's own machine.

Deprecated: use `WebSearchAgent` (`rustic_ai.serpapi.search`) with the `LocalBrowserSearchResolver` for its `search`
dependency, which takes the same settings. It sends the same messages and lets a guild switch to SerpAPI without
changing its routes.

Searches come from the user's own IP, installed Chrome and a persistent browser profile, just like ordinary browsing.
Use SerpAPI on shared or hosted infrastructure.

Modes (the `headless` property):

- `headless=True` (default): an invisible browser. Engines, Google especially, challenge headless browsers more often.
- `headless=False`: a real Chrome window kept minimized. Engines trust it more, and when one shows a CAPTCHA the window
  is brought forward so the user can solve it (`captcha_wait_s`). Falls back to headless when there is no display.

When the window waits for the user to solve a CAPTCHA or consent page, the agent sends a `SearchUpdate` (`id`, `engine`,
`reason`, `wait_s`) as the wait starts, and reports itself as waiting for the user (`ctx.waiting_for_user`), with a reason
naming the engine, until the page is cleared, the wait times out, or the search returns.

When a search cannot be completed, the agent sends a `SearchError` on the error transport (`send_error`). Its
`response` holds `provider` ("local_browser"), `code` (the `SearchFailureReason`), `engine`, `reason` (the same value
as `code`), `waited` (whether the search waited for the user), `headless` (whether the browser ran headless) and a
human-readable `error`; retrying on another engine is left to the guild.

Run `python -m rustic_ai.serpapi.local_setup` once to accept consent pages / solve a CAPTCHA / sign in on the profile.
"""

from rustic_ai.core.guild import Agent, agent
from rustic_ai.serpapi.agent import SearchError, SearchUpdate, SERPQuery, SERPResults
from rustic_ai.serpapi.local_browser import LocalBrowser
from rustic_ai.serpapi.local_search import (
    LocalBrowserSearch,
    LocalSearchFailure,
    LocalSERPConfig,
    SearchFailureReason,
    create_local_browser,
)
from rustic_ai.serpapi.search import Blocked, SearchRun, wait_reason

__all__ = ["LocalSERPAgent", "LocalSERPConfig", "LocalSearchFailure", "SearchFailureReason"]


class LocalSERPAgent(Agent[LocalSERPConfig]):
    # Seconds between checks while waiting for the user to solve a CAPTCHA.
    _user_poll_s: float = 1.0

    def __init__(self):
        self._search = LocalBrowserSearch(
            self.config,
            self.logger,
            create_browser=self._create_browser,
            user_poll_s=lambda: self._user_poll_s,
        )

    @agent.processor(SERPQuery)
    def search(self, ctx: agent.ProcessContext[SERPQuery]) -> None:
        query = ctx.payload
        self.logger.debug(f"Received local search query: {query.query} for engine: {query.engine}")
        run = SearchRun(
            lambda on_blocked, on_unblocked: self._search.search(
                query, on_blocked=on_blocked, on_unblocked=on_unblocked
            )
        )
        # On the processor's thread: each wait is announced as it starts and ends, or when the search returns.
        for event in run.events():
            if isinstance(event, Blocked):
                ctx.send(SearchUpdate(id=query.id, engine=event.engine, reason=event.reason, wait_s=event.wait_s))
                if event.wait_s > 0:
                    ctx.waiting_for_user(wait_reason(event.engine, event.reason))
            else:
                ctx.done_waiting()
        ctx.done_waiting()
        try:
            results: SERPResults = run.result()
        except LocalSearchFailure as failure:
            error: SearchError = LocalBrowserSearch.error_message(query, failure)
            self.logger.warning(f"Local search on {query.engine} failed ({failure.reason.value}): {failure}")
            ctx.send_error(error)
            return
        ctx.send(results, new_thread=True)

    def on_shutdown(self) -> None:
        self._search.close()

    def _create_browser(self) -> LocalBrowser:
        return create_local_browser(self.config, self.logger, private_profile_id=self.id)

    def _deadline_s(self) -> float:
        return self._search.deadline_s()
