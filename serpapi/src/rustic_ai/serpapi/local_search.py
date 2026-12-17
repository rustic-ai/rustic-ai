"""
Web search in a real browser on the user's own machine, without an API key.

`LocalBrowserSearch` holds the search itself: it loads result pages in a local browser (the user's installed Chrome
and a persistent profile by default), parses them, and resolves engine redirect links. `LocalSERPAgent` and the
`local_browser` search provider (`rustic_ai.serpapi.search`) both use it.

Modes (the `headless` setting):

- `headless=True` (default): an invisible browser. Engines, Google especially, challenge headless browsers more often.
- `headless=False`: a real Chrome window kept minimized. Engines trust it more, and when one shows a CAPTCHA the window
  is brought forward so the user can solve it (`captcha_wait_s`). Falls back to headless when there is no display.

Engines (the `engines` setting): by default every search runs on Google, Bing and DuckDuckGo at once, each in its own tab
of the one browser, so one engine showing a CAPTCHA or timing out does not fail the search. The lists are merged by
reciprocal-rank fusion: a page several engines return ranks above one only a single engine returns, and each page
appears once, with the engines that found it. In headed mode, a CAPTCHA is put to the user only when no engine returned
anything. `engines=None` searches only the engine each query names, as before.
"""

import asyncio
import dataclasses
from enum import StrEnum
import logging
import random
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple, Union
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from pydantic import Field, field_validator, model_validator

from rustic_ai.core.guild.dsl import BaseAgentProps
from rustic_ai.playwright.agent import get_playwright_loop_thread
from rustic_ai.serpapi.agent import (
    SearchError,
    SERPQuery,
    SERPResults,
    build_result_link,
)
from rustic_ai.serpapi.local_browser import (
    BrowserOptions,
    BrowserTab,
    LocalBrowser,
    PageContent,
)
from rustic_ai.serpapi.local_engines import (
    ENGINES,
    BlockReason,
    LocalSearchEngine,
    RawResult,
)
from rustic_ai.serpapi.search import (
    UNBLOCKED_SOLVED,
    UNBLOCKED_TIMED_OUT,
    OnBlocked,
    OnUnblocked,
)

# Extra time the caller waits beyond the search's own deadline, so the search can cancel itself cleanly first.
_DEADLINE_SLACK_S = 15.0
LOCAL_BROWSER_PROVIDER = "local_browser"
# A logger, or an adapter that adds context such as the agent id to every record.
SearchLogger = Union[logging.Logger, logging.LoggerAdapter]
# The browser, or one of its tabs: what a single-engine search drives.
BrowserView = Union[LocalBrowser, BrowserTab]

DEFAULT_ENGINES = ("google", "bing", "duckduckgo")
# Reciprocal-rank fusion constant: a result at rank r (from 1) scores 1 / (RRF_K + r) on each engine that returns it.
RRF_K = 60
# Query parameters that only track the click and never change the page.
_TRACKING_PARAMS = ("utm_", "gclid", "fbclid", "msclkid", "mc_cid", "mc_eid", "ref_src")


class SearchFailureReason(StrEnum):
    CAPTCHA = BlockReason.CAPTCHA.value  # the engine showed a bot check
    CONSENT = BlockReason.CONSENT.value  # the engine showed a consent wall that could not be dismissed
    TIMEOUT = "timeout"  # a page load or the whole search took too long
    UNSUPPORTED_ENGINE = "unsupported_engine"
    BROWSER_ERROR = "browser_error"  # the browser failed to launch or navigate


class LocalSearchFailure(Exception):
    def __init__(self, reason: SearchFailureReason, message: str, engine_failures: Optional[Dict[str, str]] = None):
        super().__init__(message)
        self.reason = reason
        # With several engines: each engine's name and why it failed, in the configured order.
        self.engine_failures = engine_failures or {}
        # Set by `LocalBrowserSearch.search`: whether it waited for the user, and whether the browser ran headless.
        self.waited = False
        self.headless: Optional[bool] = None


class LocalSERPConfig(BaseAgentProps):
    engines: Optional[List[str]] = Field(
        default_factory=lambda: list(DEFAULT_ENGINES),
        description=(
            "Engines searched in parallel for every query, in separate tabs of the one browser, their results merged "
            f"and de-duplicated; any of {', '.join(sorted(ENGINES))}. None searches only the engine the query names."
        ),
    )
    headless: bool = Field(
        default=True,
        description=(
            "True: invisible headless browser. False: real Chrome window, kept minimized (hide_window), that engines "
            "trust more and that is shown to the user when a CAPTCHA needs solving."
        ),
    )
    hide_window: bool = Field(
        default=True,
        description="Headed mode: keep the window minimized except while the user must solve a CAPTCHA.",
    )
    captcha_wait_s: float = Field(
        default=120.0,
        ge=0.0,
        description="Headed mode: seconds to wait for the user to solve a CAPTCHA or consent page; 0 disables waiting.",
    )
    browser_channel: Optional[str] = Field(
        default="chrome",
        description="Playwright channel: 'chrome' uses the installed Google Chrome; None uses bundled Chromium.",
    )
    user_data_dir: Optional[str] = Field(
        default=None,
        description="Persistent browser profile root. Defaults to ~/.rustic_ai/rustic_assistant/search.",
    )
    hl: str = Field(default="en", description="Interface language.")
    gl: str = Field(default="us", description="Country / region.")
    min_delay_s: float = Field(default=1.0, ge=0.0, description="Minimum pause between result pages.")
    max_delay_s: float = Field(default=3.0, ge=0.0, description="Maximum pause between result pages.")
    max_pages: int = Field(default=5, ge=1, description="Maximum result pages fetched per search.")
    navigation_timeout_s: float = Field(default=30.0, gt=0.0, description="Timeout for a single page load.")
    search_timeout_s: float = Field(
        default=120.0,
        gt=0.0,
        description="Timeout for a whole search, not counting time spent waiting for the user to solve a CAPTCHA.",
    )
    close_browser_after_request: bool = Field(
        default=False, description="Close the browser after every search instead of keeping it open."
    )

    @field_validator("engines")
    @classmethod
    def _check_engines(cls, engines: Optional[List[str]]) -> Optional[List[str]]:
        if engines is None:
            return None
        names = list(dict.fromkeys(name.strip().lower() for name in engines))
        if not names:
            raise ValueError("engines must name at least one engine, or be null to use the query's engine")
        unknown = [name for name in names if name not in ENGINES]
        if unknown:
            raise ValueError(f"Unsupported engines {unknown}; use any of {', '.join(sorted(ENGINES))}")
        return names

    @model_validator(mode="after")
    def _check_delays(self):
        if self.max_delay_s < self.min_delay_s:
            raise ValueError("max_delay_s must be >= min_delay_s")
        return self


def result_key(url: str) -> str:
    """
    What makes two result URLs the same page: scheme, a leading "www.", a trailing slash, the fragment, tracking
    parameters and the order of the remaining parameters do not count.
    """
    parts = urlparse(url.strip())
    host = (parts.hostname or "").lower().removeprefix("www.")
    if parts.port and parts.port not in (80, 443):
        host = f"{host}:{parts.port}"
    params = sorted(
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith(_TRACKING_PARAMS)
    )
    return urlunparse(("", host, parts.path.rstrip("/") or "/", "", urlencode(params), ""))


def fuse_results(ranked: Sequence[Tuple[str, List[RawResult]]]) -> List[Tuple[RawResult, List[str]]]:
    """
    Merge engines' ranked lists (`(engine name, results)`, in order of preference) by reciprocal-rank fusion.

    Each page appears once, as the most preferred engine listed it, with every engine that returned it; a snippet or
    date it lacks is taken from another engine. Pages more engines return, and return higher, come first; ties keep
    the better rank, then the engine order.
    """
    merged: Dict[str, Tuple[RawResult, List[str]]] = {}
    scores: Dict[str, float] = {}
    first_seen: Dict[str, Tuple[int, int]] = {}
    for engine_index, (engine, results) in enumerate(ranked):
        for rank, result in enumerate(results, start=1):
            key = result_key(result.url)
            if key not in merged:
                merged[key] = (result, [engine])
                scores[key] = 0.0
                first_seen[key] = (rank, engine_index)
            else:
                kept, engines = merged[key]
                if engine in engines:
                    continue  # the engine listed the page twice; the first rank counts
                engines.append(engine)
                merged[key] = (
                    dataclasses.replace(kept, snippet=kept.snippet or result.snippet, date=kept.date or result.date),
                    engines,
                )
            scores[key] += 1.0 / (RRF_K + rank)
    order = sorted(merged, key=lambda key: (-scores[key], first_seen[key]))
    return [merged[key] for key in order]


def create_local_browser(config: LocalSERPConfig, logger: SearchLogger, private_profile_id: str) -> LocalBrowser:
    """The browser `LocalBrowserSearch` uses for `config`; `private_profile_id` names its fallback profile."""
    options = BrowserOptions(
        headless=config.headless,
        hide_window=config.hide_window,
        channel=config.browser_channel,
        user_data_dir=config.user_data_dir,
        locale=f"{config.hl}-{config.gl.upper()}",
        navigation_timeout_s=config.navigation_timeout_s,
        private_profile_id=private_profile_id,
        headless_without_display=True,
    )
    return LocalBrowser(options, logger)


class LocalBrowserSearch:
    """
    Runs `SERPQuery` searches in one local browser, one search at a time.

    `create_browser` is called on the first search (and after `close_browser_after_request`); `user_poll_s` returns
    the seconds between checks while waiting for the user to solve a CAPTCHA.
    """

    def __init__(
        self,
        config: LocalSERPConfig,
        logger: SearchLogger,
        create_browser: Callable[[], LocalBrowser],
        user_poll_s: Callable[[], float] = lambda: 1.0,
    ):
        self.config = config
        self.logger = logger
        self._create_browser = create_browser
        self._user_poll_s = user_poll_s
        self._browser: Optional[LocalBrowser] = None
        self._search_lock = asyncio.Lock()
        self._loop_thread = get_playwright_loop_thread()

    def search(
        self, query: SERPQuery, on_blocked: Optional[OnBlocked] = None, on_unblocked: Optional[OnUnblocked] = None
    ) -> SERPResults:
        """
        Search synchronously; raises `LocalSearchFailure` when the search cannot be completed.

        `on_blocked` is called once per wait for the user, just before it, and `on_unblocked` once the wait is over,
        with "solved" or "timed_out". Both run on the browser's event-loop thread, not the caller's, and must return
        quickly; an exception either raises is logged and ignored.
        """
        waited = False

        def blocked(engine: str, reason: str, wait_s: float) -> None:
            nonlocal waited
            waited = True
            if on_blocked is not None:
                on_blocked(engine, reason, wait_s)

        try:
            found, total_results = self._loop_thread.run_coroutine(
                self._run_search(self.engines_for(query), query, blocked, on_unblocked),
                timeout=self.deadline_s() + _DEADLINE_SLACK_S,
            )
        except Exception as e:
            failure = self.as_failure(e)
            failure.waited = waited
            failure.headless = self._browser.headless if self._browser is not None else self.config.headless
            raise failure from e
        return self.results_message(query, [result for result, _ in found], total_results, [by for _, by in found])

    def close(self) -> None:
        """Close the browser once any search in progress has finished, or given up at its deadline."""
        if self._browser is not None:
            self._loop_thread.run_coroutine(self._close(), timeout=self.deadline_s() + 2 * _DEADLINE_SLACK_S)

    async def _close(self) -> None:
        async with self._search_lock:
            if self._browser is not None:
                await self._browser.close()

    # ------------------------------------------------------------------ messages

    @staticmethod
    def engine_for(query: SERPQuery) -> LocalSearchEngine:
        engine = ENGINES.get(query.engine)
        if engine is None:
            raise LocalSearchFailure(
                SearchFailureReason.UNSUPPORTED_ENGINE,
                f"Engine '{query.engine}' is not supported; use one of {', '.join(sorted(ENGINES))}",
            )
        return engine

    def engines_for(self, query: SERPQuery) -> List[LocalSearchEngine]:
        """The configured engines, or the query's own engine when none are configured."""
        if self.config.engines is None:
            return [self.engine_for(query)]
        return [ENGINES[name] for name in self.config.engines]

    @staticmethod
    def as_failure(error: BaseException) -> LocalSearchFailure:
        if isinstance(error, LocalSearchFailure):
            return error
        if isinstance(error, (PlaywrightTimeoutError, TimeoutError)):
            return LocalSearchFailure(SearchFailureReason.TIMEOUT, "The search timed out")
        return LocalSearchFailure(SearchFailureReason.BROWSER_ERROR, str(error) or repr(error))

    @staticmethod
    def error_message(query: SERPQuery, failure: LocalSearchFailure) -> SearchError:
        response: Dict[str, Any] = {
            "status": "Error",
            "provider": LOCAL_BROWSER_PROVIDER,
            "code": failure.reason.value,
            "engine": query.engine,
            "reason": failure.reason.value,
            "error": str(failure),
            # Whether the search waited for the user; a block without a wait was headless when `headless` is true,
            # else waiting was disabled (`captcha_wait_s` 0).
            "waited": failure.waited,
        }
        if failure.headless is not None:
            response["headless"] = failure.headless
        if failure.engine_failures:
            response["engines"] = dict(failure.engine_failures)
        return SearchError(id=query.id, response=response)

    @staticmethod
    def results_message(
        query: SERPQuery,
        results: List[RawResult],
        total_results: Optional[int],
        found_by: Optional[List[List[str]]] = None,
    ) -> SERPResults:
        """`found_by[i]` names the engines that returned `results[i]`; by default, the query's engine."""
        first_position = (query.start or 0) + 1
        engines = found_by or [[query.engine]] * len(results)
        links = [
            build_result_link(
                url=result.url,
                title=result.title,
                snippet=result.snippet,
                position=position,
                query_id=query.id,
                date=result.date,
                extra_metadata={"engine": by[0], "engines": list(by), "source": "local_browser"},
            )
            for position, (result, by) in enumerate(zip(results, engines), start=first_position)
        ]
        return SERPResults(
            count=len(links),
            results=links,
            total_results=total_results,
            id=query.id,
            query=query.query,
            engine=query.engine,
        )

    # ------------------------------------------------------------------ search

    def deadline_s(self) -> float:
        user_wait = 0.0 if self.config.headless else self.config.captcha_wait_s
        return self.config.search_timeout_s + user_wait

    async def _run_search(
        self,
        engines: List[LocalSearchEngine],
        query: SERPQuery,
        on_blocked: Optional[OnBlocked] = None,
        on_unblocked: Optional[OnUnblocked] = None,
    ) -> Tuple[List[Tuple[RawResult, List[str]]], Optional[int]]:
        async with self._search_lock:
            if self._browser is None:
                self._browser = self._create_browser()
            try:
                return await asyncio.wait_for(
                    self._search_engines(self._browser, engines, query, on_blocked, on_unblocked), self.deadline_s()
                )
            finally:
                if self.config.close_browser_after_request:
                    await self._browser.close()

    async def _search_engines(
        self,
        browser: LocalBrowser,
        engines: List[LocalSearchEngine],
        query: SERPQuery,
        on_blocked: Optional[OnBlocked] = None,
        on_unblocked: Optional[OnUnblocked] = None,
    ) -> Tuple[List[Tuple[RawResult, List[str]]], Optional[int]]:
        """
        Search every engine at once, each in its own tab, and merge what they return.

        Engines that fail are left out; the search fails only when all of them do. Each engine fetches `query.num`
        results from `query.start`, and the merged list keeps the first `query.num`.
        """
        if len(engines) == 1:
            engine = engines[0]
            results, total = await self._collect(browser, engine, query, on_blocked, on_unblocked=on_unblocked)
            return [(result, [engine.name]) for result in results], total

        tabs = {engine.name: browser.tab(engine.name) for engine in engines}
        outcomes = await asyncio.gather(
            *(self._collect(tabs[engine.name], engine, query, ask_user=False) for engine in engines),
            return_exceptions=True,
        )
        found: Dict[str, List[RawResult]] = {}
        failures: Dict[str, LocalSearchFailure] = {}
        total_results: Optional[int] = None
        for engine, outcome in zip(engines, outcomes):
            if isinstance(outcome, asyncio.CancelledError):
                raise outcome
            if isinstance(outcome, BaseException):
                failures[engine.name] = self.as_failure(outcome)
                self.logger.info(f"{engine.name} failed ({failures[engine.name].reason.value}): {outcome}")
                continue
            found[engine.name], engine_total = outcome
            total_results = max(filter(None, (total_results, engine_total)), default=None)

        if not any(found.values()):
            await self._ask_user_on_a_blocked_engine(tabs, engines, query, on_blocked, found, failures, on_unblocked)
        if not found:
            raise self._all_failed(engines, failures)

        ranked = [(engine.name, found[engine.name]) for engine in engines if engine.name in found]
        merged = fuse_results(ranked)[: query.num or None]
        self.logger.info(
            f"Searched {', '.join(name for name, _ in ranked)}: "
            + ", ".join(f"{name} {len(results)}" for name, results in ranked)
            + f"; {len(merged)} after merging"
            + (f"; failed: {', '.join(failures)}" if failures else "")
        )
        return merged, total_results

    async def _ask_user_on_a_blocked_engine(
        self,
        tabs: Dict[str, BrowserTab],
        engines: List[LocalSearchEngine],
        query: SERPQuery,
        on_blocked: Optional[OnBlocked],
        found: Dict[str, List[RawResult]],
        failures: Dict[str, LocalSearchFailure],
        on_unblocked: Optional[OnUnblocked] = None,
    ) -> None:
        """
        No engine returned anything: search again on the first engine that showed a CAPTCHA or consent page, this time
        waiting for the user to clear it (headed mode only). Updates `found` and `failures` in place.
        """
        blocked = (SearchFailureReason.CAPTCHA, SearchFailureReason.CONSENT)
        engine = next((e for e in engines if e.name in failures and failures[e.name].reason in blocked), None)
        if engine is None or tabs[engine.name].headless or self.config.captcha_wait_s <= 0:
            return
        try:
            found[engine.name], _ = await self._collect(
                tabs[engine.name], engine, query, on_blocked, on_unblocked=on_unblocked
            )
            del failures[engine.name]
        except asyncio.CancelledError:
            raise
        except Exception as e:
            failures[engine.name] = self.as_failure(e)

    @staticmethod
    def _all_failed(engines: List[LocalSearchEngine], failures: Dict[str, LocalSearchFailure]) -> LocalSearchFailure:
        """One failure for a search on which every engine failed; its reason is the first engine's."""
        first = failures[next(e.name for e in engines if e.name in failures)]
        summary = "; ".join(f"{e.display_name}: {failures[e.name]}" for e in engines if e.name in failures)
        return LocalSearchFailure(
            first.reason,
            f"No search engine completed the search ({summary})",
            {name: failure.reason.value for name, failure in failures.items()},
        )

    async def _collect(
        self,
        browser: BrowserView,
        engine: LocalSearchEngine,
        query: SERPQuery,
        on_blocked: Optional[OnBlocked] = None,
        ask_user: bool = True,
        on_unblocked: Optional[OnUnblocked] = None,
    ) -> Tuple[List[RawResult], Optional[int]]:
        """
        Collect `query.num` results starting at `query.start`, page by page. With `ask_user` False, a CAPTCHA or
        consent page is never put to the user.
        """
        offset = query.start or 0
        wanted = query.num or engine.page_size
        # Click-paginated engines always open on page one, so the results before `offset` are loaded and dropped.
        first_offset = 0 if engine.paginate_by_click else offset
        skip = offset - first_offset
        needed = skip + wanted

        collected: List[RawResult] = []
        seen: Set[str] = set()
        total_results: Optional[int] = None
        pages_read = 0
        asked_user = retried_next = False

        content: Optional[PageContent] = await browser.goto(
            self._search_url(engine, query, first_offset), engine.consent_selectors
        )
        while content is not None:
            parsed = engine.parse(content.html, content.url)

            if parsed.block_reason is not None:
                if ask_user and not asked_user:
                    asked_user = True  # at most once per search, so an unattended guild is not stalled repeatedly
                    content = await self._wait_for_user(browser, engine, parsed.block_reason, on_blocked, on_unblocked)
                    if content is not None:
                        continue
                if collected:
                    self.logger.info(f"{engine.name} blocked after {pages_read} page(s); returning results so far")
                    break
                reason = parsed.block_reason.value
                raise LocalSearchFailure(SearchFailureReason(reason), f"{engine.name} showed a {reason} page")

            pages_read += 1
            if total_results is None:
                total_results = parsed.total_results

            page_results = await self._resolve_links(browser, parsed.results[: needed - len(collected)])
            new_results = [result for result in page_results if result.url not in seen]
            seen.update(result.url for result in new_results)
            collected.extend(new_results)

            if len(collected) >= needed or pages_read >= self.config.max_pages:
                break
            if not new_results:
                if not (engine.next_may_repeat_page and pages_read > 1) or retried_next:
                    break
                retried_next = True

            await asyncio.sleep(random.uniform(self.config.min_delay_s, self.config.max_delay_s))
            content = await self._next_page(browser, engine, query, first_offset + pages_read * engine.page_size)

        return collected[skip:needed], total_results

    def _search_url(self, engine: LocalSearchEngine, query: SERPQuery, offset: int) -> str:
        return engine.search_url(query.query, offset, self.config.hl, self.config.gl)

    async def _next_page(
        self, browser: BrowserView, engine: LocalSearchEngine, query: SERPQuery, offset: int
    ) -> Optional[PageContent]:
        if engine.next_page_selector is not None:
            return await browser.click_next(engine.next_page_selector)
        return await browser.goto(self._search_url(engine, query, offset), engine.consent_selectors)

    async def _wait_for_user(
        self,
        browser: BrowserView,
        engine: LocalSearchEngine,
        reason: BlockReason,
        on_blocked: Optional[OnBlocked] = None,
        on_unblocked: Optional[OnUnblocked] = None,
    ) -> Optional[PageContent]:
        """
        Headed mode: show the window and wait for the user to clear a CAPTCHA / consent page; `on_blocked` is told
        first, and `on_unblocked` once the wait is over ("solved", or "timed_out" for any other end).

        Returns the page once it is no longer blocked, or None when waiting is disabled or the user does not respond.
        """
        if browser.headless or self.config.captcha_wait_s <= 0:
            return None

        if on_blocked is not None:
            try:
                on_blocked(engine.display_name, reason.value, self.config.captcha_wait_s)
            except Exception:
                self.logger.exception("The on_blocked callback failed; waiting for the user anyway")

        self.logger.warning(
            f"{engine.name} is showing a {reason.value} page. Please complete it in the browser window within "
            f"{self.config.captcha_wait_s:.0f}s; the search will then continue."
        )
        outcome = UNBLOCKED_TIMED_OUT
        try:
            await browser.show_window()
            deadline = time.monotonic() + self.config.captcha_wait_s
            while time.monotonic() < deadline:
                await asyncio.sleep(self._user_poll_s())
                snapshot = await browser.snapshot()
                if snapshot is not None and not engine.parse(snapshot.html, snapshot.url).blocked:
                    outcome = UNBLOCKED_SOLVED
                    self.logger.info(f"{engine.name} {reason.value} page completed; continuing the search")
                    return await browser.read()
            return None
        finally:
            try:
                if self.config.hide_window:
                    await browser.hide_window()
            finally:
                if on_unblocked is not None:
                    try:
                        on_unblocked(engine.display_name, outcome)
                    except Exception:
                        self.logger.exception("The on_unblocked callback failed")

    @staticmethod
    async def _resolve_links(browser: BrowserView, results: List[RawResult]) -> List[RawResult]:
        """Replace engine redirect links with their targets; results whose target cannot be resolved are dropped."""
        pending = [result for result in results if result.needs_resolve]
        if not pending:
            return results
        targets = await asyncio.gather(*(browser.resolve_redirect(r.url) for r in pending), return_exceptions=True)
        target_by_link = {r.url: target for r, target in zip(pending, targets) if isinstance(target, str)}

        resolved = []
        for result in results:
            if not result.needs_resolve:
                resolved.append(result)
            elif result.url in target_by_link:
                resolved.append(dataclasses.replace(result, url=target_by_link[result.url], needs_resolve=False))
        return resolved
