import asyncio
import logging
import threading
import time
from unittest.mock import MagicMock, patch
import uuid

import pytest
from serpapi.exceptions import HTTPConnectionError, HTTPError, SerpApiError
from serpapi.exceptions import TimeoutError as SerpApiTimeoutError
from serpapi.models import SerpResults as ProviderSerpResults
from test_local_serp_agent import FakeBrowser, fixture

from rustic_ai.core.agents.testutils.probe_agent import ProbeAgent
from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import (
    DependencyResolver,
    DependencySpec,
)
from rustic_ai.core.guild.agent_ext.mixins.health import AgentActivity
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder
from rustic_ai.core.guild.dsl import GuildSpec
from rustic_ai.core.messaging.core.message import AgentTag, Message
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.priority import Priority
from rustic_ai.serpapi.agent import SearchError, SearchUpdate, SERPQuery, SERPResults
from rustic_ai.serpapi.local_browser import PageContent
from rustic_ai.serpapi.search import (
    Blocked,
    LocalBrowserSearchResolver,
    SearchProvider,
    SearchProviderError,
    SearchRun,
    SerpApiSearchProvider,
    SerpApiSearchResolver,
    Unblocked,
    WebSearchAgent,
    search_with,
)

from rustic_ai.testing.helpers import get_recorded_activity, wrap_agent_for_testing

API_KEY = "secret-test-key"
CAPTCHA_REASON = "Google wants to check you're not a robot. Solve it in the Chrome window to continue."
CONSENT_REASON = "Google wants you to accept its cookie choices in the Chrome window to continue."


def make_agent(search: DependencySpec):
    return wrap_agent_for_testing(
        AgentBuilder(WebSearchAgent)
        .set_name("Search Agent")
        .set_id("serp_agent")
        .set_description("Web search")
        .build_spec(),
        dependency_map={"search": search},
    )


def send_query(generator, agent, **payload) -> None:
    agent._on_message(
        Message(
            topics="default_topic",
            sender=AgentTag(id="tester", name="tester"),
            format=get_qualified_class_name(SERPQuery),
            payload={"engine": "google", "query": "multi-agent AI", "id": "q1", **payload},
            id_obj=generator.get_id(Priority.NORMAL),
        )
    )


def serpapi_spec(**properties) -> DependencySpec:
    return DependencySpec(class_name=get_qualified_class_name(SerpApiSearchResolver), properties=properties)


def local_spec(**properties) -> DependencySpec:
    return DependencySpec(
        class_name=get_qualified_class_name(LocalBrowserSearchResolver),
        # The query's engine only, unless a test names `engines`.
        properties={"min_delay_s": 0, "max_delay_s": 0, "engines": None, **properties},
    )


def provider_results(payload=None):
    return ProviderSerpResults(
        payload
        or {
            "search_metadata": {"status": "Success"},
            "organic_results": [
                {"position": 1, "title": "Rustic AI", "link": "https://rustic.ai/", "snippet": "Multi-agent systems."}
            ],
            "search_information": {"total_results": 1},
        },
        client=MagicMock(),
    )


class TestSerpApiProvider:
    def test_results(self, generator, monkeypatch):
        monkeypatch.setenv("SERP_API_KEY", API_KEY)
        agent, results = make_agent(serpapi_spec())
        with patch("serpapi.Client.search", return_value=provider_results()):
            send_query(generator, agent)

        assert len(results) == 1
        assert not results[0].is_error_message
        result = SERPResults.model_validate(results[0].payload)
        assert (result.id, result.count, result.results[0].url) == ("q1", 1, "https://rustic.ai/")

    def test_a_result_without_a_snippet_is_kept(self, generator, monkeypatch):
        monkeypatch.setenv("SERP_API_KEY", API_KEY)
        agent, results = make_agent(serpapi_spec())
        payload = {
            "search_metadata": {"status": "Success"},
            "organic_results": [
                {"position": 1, "title": "Rustic AI", "link": "https://rustic.ai/", "snippet": "Multi-agent systems."},
                {"position": 2, "title": "A paper", "link": "https://example.org/paper"},
            ],
        }
        with patch("serpapi.Client.search", return_value=provider_results(payload)):
            send_query(generator, agent)

        assert not results[0].is_error_message
        result = SERPResults.model_validate(results[0].payload)
        assert [link.url for link in result.results] == ["https://rustic.ai/", "https://example.org/paper"]
        assert result.results[1].metadata["snippet"] == ""

    def test_api_key_env_is_configurable(self, generator, monkeypatch):
        monkeypatch.delenv("SERP_API_KEY", raising=False)
        monkeypatch.setenv("STUDIO_SERP_KEY", API_KEY)
        agent, results = make_agent(serpapi_spec(api_key_env="STUDIO_SERP_KEY"))
        with patch("serpapi.Client.search", return_value=provider_results()):
            send_query(generator, agent)

        assert SERPResults.model_validate(results[0].payload).count == 1

    @pytest.mark.parametrize(
        "search, payload, expected_code",
        [
            ({"side_effect": SerpApiTimeoutError(f"api_key={API_KEY}")}, {}, "search_timeout"),
            ({"side_effect": HTTPConnectionError(Exception(f"api_key={API_KEY}"))}, {}, "search_unavailable"),
            ({"side_effect": HTTPError(Exception(f"api_key={API_KEY}"))}, {}, "search_provider_error"),
            ({"side_effect": SerpApiError(f"api_key={API_KEY}")}, {}, "search_provider_error"),
            ({"return_value": {"unexpected": API_KEY}}, {}, "invalid_provider_response"),
            (
                {"return_value": provider_results({"search_metadata": {"status": "Error"}})},
                {},
                "search_rejected",
            ),
            (
                {"return_value": provider_results({"search_metadata": {"status": "Success"}, "organic_results": {}})},
                {},
                "invalid_provider_response",
            ),
            (
                {
                    "return_value": provider_results(
                        {"search_metadata": {"status": "Success"}, "organic_results": [{"title": "no link"}]}
                    )
                },
                {},
                "invalid_provider_response",
            ),
            ({"return_value": provider_results()}, {"engine": "altavista"}, "unsupported_engine"),
        ],
    )
    def test_failures_are_search_errors_without_secrets(
        self, generator, monkeypatch, caplog, search, payload, expected_code
    ):
        monkeypatch.setenv("SERP_API_KEY", API_KEY)
        agent, results = make_agent(serpapi_spec())
        with caplog.at_level(logging.DEBUG), patch("serpapi.Client.search", **search):
            send_query(generator, agent, **payload)

        assert len(results) == 1
        assert results[0].is_error_message
        error = SearchError.model_validate(results[0].payload)
        assert error.id == "q1"
        assert (error.response["provider"], error.response["code"]) == ("serpapi", expected_code)
        assert API_KEY not in str(results[0].payload)
        assert API_KEY not in caplog.text

    def test_missing_api_key_stops_the_agent_from_starting(self, monkeypatch):
        monkeypatch.delenv("SERP_API_KEY", raising=False)
        with pytest.raises(ValueError, match="SERP_API_KEY"):
            SerpApiSearchResolver()
        with pytest.raises(ValueError, match="SERP_API_KEY"):
            make_agent(serpapi_spec())


class TestLocalBrowserProvider:
    @pytest.fixture
    def browser(self):
        fake = FakeBrowser()
        with patch("rustic_ai.serpapi.local_search.create_local_browser", return_value=fake) as create:
            yield fake, create

    def test_results_come_from_the_local_browser(self, generator, browser):
        fake, create = browser
        agent, results = make_agent(local_spec(headless=True))
        send_query(generator, agent, engine="bing", num=3)

        result = SERPResults.model_validate(results[0].payload)
        assert result.count == 3
        assert all(link.metadata["source"] == "local_browser" for link in result.results)
        config = create.call_args.args[0]
        assert config.headless is True
        assert create.call_args.kwargs["private_profile_id"] == "serp_agent"

    def test_block_is_a_search_error(self, generator, browser):
        fake, _ = browser
        fake.pages["www.bing.com"] = "bing_captcha.html"
        agent, results = make_agent(local_spec(headless=True))
        send_query(generator, agent, engine="bing")

        assert results[0].is_error_message
        error = SearchError.model_validate(results[0].payload)
        assert error.response["provider"] == "local_browser"
        assert error.response["code"] == error.response["reason"] == "captcha"
        assert error.response["engine"] == "bing"

    def test_captcha_wait_sends_an_update_before_the_results(self, generator, browser):
        fake, _ = browser
        fake.pages["www.google.com"] = "google_captcha.html"
        fake.solved_page = "google_page1.html"
        fake.headless = False
        agent, results = make_agent(local_spec(headless=False, captcha_wait_s=5))
        send_query(generator, agent, engine="google", num=3)

        assert [m.format for m in results] == [
            get_qualified_class_name(SearchUpdate),
            get_qualified_class_name(SERPResults),
        ]
        update = SearchUpdate.model_validate(results[0].payload)
        assert update == SearchUpdate(id="q1", engine="Google", reason="captcha", wait_s=5)
        assert SERPResults.model_validate(results[1].payload).count == 3

    def test_unsolved_captcha_sends_the_update_then_the_error(self, generator, browser):
        fake, _ = browser
        fake.pages["www.google.com"] = "google_captcha.html"
        fake.headless = False
        agent, results = make_agent(local_spec(headless=False, captcha_wait_s=0.05))
        send_query(generator, agent, engine="google")

        assert results[0].format == get_qualified_class_name(SearchUpdate)
        assert results[1].is_error_message
        assert SearchError.model_validate(results[1].payload).response["code"] == "captcha"

    @pytest.mark.parametrize(
        "settings", [{"headless": True, "captcha_wait_s": 5}, {"headless": False, "captcha_wait_s": 0}]
    )
    def test_no_update_without_a_wait(self, generator, browser, settings):
        fake, _ = browser
        fake.pages["www.google.com"] = "google_captcha.html"
        fake.solved_page = "google_page1.html"
        fake.headless = settings["headless"]
        agent, results = make_agent(local_spec(**settings))
        send_query(generator, agent, engine="google")

        assert len(results) == 1
        assert results[0].is_error_message

    def test_provider_calls_on_blocked_once_before_waiting(self, browser):
        fake, _ = browser
        fake.pages["www.google.com"] = "google_captcha.html"
        fake.headless = False
        calls = []

        def on_blocked(engine, reason, wait_s):
            calls.append((engine, reason, wait_s, list(fake.window)))

        provider = LocalBrowserSearchResolver(
            min_delay_s=0, max_delay_s=0, headless=False, captcha_wait_s=0.05, engines=None
        ).get_or_resolve("org", "guild", "agent_a")
        with pytest.raises(SearchProviderError):
            provider.search(SERPQuery(engine="google", query="x", id="q1"), on_blocked=on_blocked)

        # Called once, before the window was shown for the wait.
        assert calls == [("Google", "captcha", 0.05, [])]
        assert fake.window == ["shown", "minimized"]

    def test_a_failing_callback_does_not_stop_the_wait(self, browser):
        fake, _ = browser
        fake.pages["www.google.com"] = "google_captcha.html"
        fake.solved_page = "google_page1.html"
        fake.headless = False

        def on_blocked(engine, reason, wait_s):
            raise RuntimeError("boom")

        provider = LocalBrowserSearchResolver(
            min_delay_s=0, max_delay_s=0, headless=False, captcha_wait_s=5, engines=None
        ).get_or_resolve("org", "guild", "agent_a")
        results = provider.search(SERPQuery(engine="google", query="x", id="q1", num=3), on_blocked=on_blocked)
        assert results.count == 3

    def test_settings_are_validated(self):
        with pytest.raises(ValueError, match="max_delay_s"):
            LocalBrowserSearchResolver(min_delay_s=3, max_delay_s=1)

    def test_each_agent_gets_its_own_browser_and_shutdown_closes_all(self):
        browsers = {}

        def create(config, logger, private_profile_id):
            browsers[private_profile_id] = FakeBrowser()
            return browsers[private_profile_id]

        with patch("rustic_ai.serpapi.local_search.create_local_browser", side_effect=create):
            resolver = LocalBrowserSearchResolver(min_delay_s=0, max_delay_s=0, engines=None)
            first = resolver.get_or_resolve("org", "guild", "agent_a")
            second = resolver.get_or_resolve("org", "guild", "agent_b")
            assert first is not second
            assert resolver.get_or_resolve("org", "guild", "agent_a") is first
            for provider in (first, second):
                provider.search(SERPQuery(engine="bing", query="multi-agent AI", id="q1", num=1))
            resolver.shutdown()

        assert set(browsers) == {"agent_a", "agent_b"}
        assert all(browser.closed == 1 for browser in browsers.values())
        assert resolver.cache == {}

    def test_shutdown_before_any_search(self):
        LocalBrowserSearchResolver(min_delay_s=0, max_delay_s=0, engines=None).shutdown()

    def test_shutdown_waits_for_a_search_in_progress(self):
        started = threading.Event()

        class SlowBrowser(FakeBrowser):
            async def goto(self, url, consent_selectors=()):
                started.set()
                await asyncio.sleep(0.5)
                return await super().goto(url, consent_selectors)

        slow = SlowBrowser()
        outcome = {}
        with patch("rustic_ai.serpapi.local_search.create_local_browser", return_value=slow):
            resolver = LocalBrowserSearchResolver(min_delay_s=0, max_delay_s=0, engines=None)
            provider = resolver.get_or_resolve("org", "guild", "serp_agent")

            def run():
                try:
                    outcome["results"] = provider.search(SERPQuery(engine="bing", query="x", id="q1", num=1))
                except SearchProviderError as error:
                    outcome["error"] = error.response

            search = threading.Thread(target=run)
            search.start()
            assert started.wait(5)
            resolver.shutdown()
            search.join(5)

        assert "error" not in outcome, outcome.get("error")
        assert outcome["results"].count == 1
        assert slow.closed == 1


class FailingProvider(SearchProvider):
    def search(self, query):
        raise SearchProviderError({"status": "Error", "provider": "quota_test", "code": "quota", "error": "Out."})


class FailingResolver(DependencyResolver[SearchProvider]):
    def resolve(self, org_id, guild_id, agent_id):
        return FailingProvider()


class CannedProvider(SearchProvider):
    def __init__(self, label: str):
        self.label = label

    def search(self, query):
        return SERPResults(engine=query.engine, query=self.label, count=0, id=query.id, results=[])


class CannedResolver(DependencyResolver[SearchProvider]):
    def __init__(self, label: str):
        super().__init__()
        self.label = label

    def resolve(self, org_id, guild_id, agent_id):
        return CannedProvider(self.label)


def canned(label: str) -> DependencySpec:
    return DependencySpec(class_name=get_qualified_class_name(CannedResolver), properties={"label": label})


class CallbackProvider(SearchProvider):
    """Calls `on_blocked` from another thread, as the local browser's event loop does."""

    def search(self, query, on_blocked=None):
        if on_blocked is not None:
            thread = threading.Thread(target=lambda: on_blocked("Bing", "consent", 30.0))
            thread.start()
            thread.join()
        return SERPResults(engine=query.engine, query=query.query, count=0, id=query.id, results=[])


class CallbackResolver(DependencyResolver[SearchProvider]):
    def resolve(self, org_id, guild_id, agent_id):
        return CallbackProvider()


class TestSearchUpdates:
    def test_update_from_another_thread_is_sent_by_the_handler_before_the_results(self, generator):
        building_threads = []

        def recording_update(**fields):
            building_threads.append(threading.get_ident())
            return SearchUpdate(**fields)

        agent, results = make_agent(
            DependencySpec(class_name=get_qualified_class_name(CallbackResolver), properties={})
        )
        with patch("rustic_ai.serpapi.search.SearchUpdate", side_effect=recording_update):
            send_query(generator, agent, engine="bing")

        assert [m.format for m in results] == [
            get_qualified_class_name(SearchUpdate),
            get_qualified_class_name(SERPResults),
        ]
        assert SearchUpdate.model_validate(results[0].payload) == SearchUpdate(
            id="q1", engine="Bing", reason="consent", wait_s=30.0
        )
        # The update is built and sent on the handler's thread (here the test's), not the one that reported the wait.
        assert building_threads == [threading.get_ident()]

    def test_serpapi_never_calls_on_blocked(self, monkeypatch):
        on_blocked = MagicMock()
        provider = SerpApiSearchProvider(API_KEY)
        with patch("serpapi.Client.search", return_value=provider_results()):
            provider.search(SERPQuery(engine="google", query="x", id="q1"), on_blocked=on_blocked)
        on_blocked.assert_not_called()

    def test_serpapi_agent_sends_no_update(self, generator, monkeypatch):
        monkeypatch.setenv("SERP_API_KEY", API_KEY)
        agent, results = make_agent(serpapi_spec())
        with patch("serpapi.Client.search", return_value=provider_results()):
            send_query(generator, agent)
        assert [m.format for m in results] == [get_qualified_class_name(SERPResults)]

    def test_search_run_raises_the_search_error_after_the_waits(self):
        def search(on_blocked):
            on_blocked("Google", "captcha", 1.0)
            raise SearchProviderError({"code": "captcha"})

        run = SearchRun(search)
        assert list(run.waits()) == [("Google", "captcha", 1.0)]
        assert list(run.waits()) == []
        with pytest.raises(SearchProviderError):
            run.result()


class TestAnyProvider:
    def test_agent_reports_the_provider_error_response(self, generator):
        agent, results = make_agent(DependencySpec(class_name=get_qualified_class_name(FailingResolver), properties={}))
        send_query(generator, agent)

        assert results[0].is_error_message
        error = SearchError.model_validate(results[0].payload)
        assert error.response == {"status": "Error", "provider": "quota_test", "code": "quota", "error": "Out."}

    def test_catalog_lists_the_messages_it_sends(self):
        from rustic_ai.core.guild.metaprog.agent_registry import AgentRegistry

        entry = AgentRegistry.get_agent(get_qualified_class_name(WebSearchAgent))
        assert entry is not None
        sent = {(call.call_type, call.message_type) for call in entry.message_handlers["search"].send_message_calls}
        assert sent == {
            ("send", get_qualified_class_name(SearchUpdate)),
            ("send", get_qualified_class_name(SERPResults)),
            ("send_error", get_qualified_class_name(SearchError)),
        }
        (dependency,) = entry.agent_dependencies
        assert (dependency.dependency_key, dependency.required_type) == (
            "search",
            get_qualified_class_name(SearchProvider),
        )

    def test_guild_spec_round_trip_and_agent_level_override(self, probe_spec, org_id):
        guild_level = canned("guild-level")
        agent_level = canned("agent-level")
        guild_id = f"web_search_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
        overriding = (
            AgentBuilder(WebSearchAgent)
            .set_id("overriding_agent")
            .set_name("Overriding")
            .set_description("Agent-level search")
            .set_dependency_map({"search": agent_level})
            .build_spec()
        )
        inheriting = (
            AgentBuilder(WebSearchAgent)
            .set_id("inheriting_agent")
            .set_name("Inheriting")
            .set_description("Guild-level search")
            .build_spec()
        )
        spec = (
            GuildBuilder(guild_id, "Web search guild", "Guild and agent level search")
            .add_agent_spec(overriding)
            .add_agent_spec(inheriting)
            .set_dependency_map({"search": guild_level})
            .build_spec()
        )
        spec = GuildSpec.model_validate_json(spec.model_dump_json())
        guild = GuildBuilder.from_spec(spec).launch(organization_id=org_id)
        probe: ProbeAgent = guild._add_local_agent(probe_spec)  # type: ignore

        try:
            probe.publish_dict(
                topic="default_topic",
                payload={"engine": "google", "query": "multi-agent AI", "id": "q1"},
                format=get_qualified_class_name(SERPQuery),
            )
            deadline = time.time() + 5
            while len(probe.get_messages()) < 2 and time.time() < deadline:
                time.sleep(0.05)

            answered = {
                message.sender.id: SERPResults.model_validate(message.payload).query
                for message in probe.get_messages()
                if message.format == get_qualified_class_name(SERPResults)
            }
            assert answered == {"overriding_agent": "agent-level", "inheriting_agent": "guild-level"}
        finally:
            guild.shutdown()


def activity(agent):
    """The agent's recorded activity as `(kind, reason)` pairs."""
    events = [AgentActivity.model_validate(m.payload) for m in get_recorded_activity(agent)]
    return [(event.kind.value if event.kind else None, event.reason) for event in events]


WORKING, IDLE = ("working", None), ("idle", None)


class UnblockingProvider(SearchProvider):
    """Reports a wait and its end, then returns only once the agent has shown it is Working again."""

    resumed = threading.Event()

    def search(self, query, on_blocked=None, on_unblocked=None):
        on_blocked("Google", "captcha", 30.0)
        on_unblocked("Google", "solved")
        UnblockingProvider.resumed.wait(5)
        return SERPResults(engine=query.engine, query=query.query, count=0, id=query.id, results=[])


class UnblockingResolver(DependencyResolver[SearchProvider]):
    def resolve(self, org_id, guild_id, agent_id):
        return UnblockingProvider()


class TestWaitingForUser:
    @pytest.fixture
    def browser(self):
        fake = FakeBrowser()
        fake.pages["www.google.com"] = "google_captcha.html"
        with patch("rustic_ai.serpapi.local_search.create_local_browser", return_value=fake):
            yield fake

    def test_solved_captcha_waits_then_works_again(self, generator, browser):
        browser.solved_page = "google_page1.html"
        browser.headless = False
        agent, results = make_agent(local_spec(headless=False, captcha_wait_s=5))
        send_query(generator, agent, engine="google", num=3)

        assert activity(agent) == [WORKING, ("waiting_for_user", CAPTCHA_REASON), WORKING, IDLE]
        assert [m.format for m in results] == [
            get_qualified_class_name(SearchUpdate),
            get_qualified_class_name(SERPResults),
        ]

    def test_timed_out_captcha_waits_then_fails_with_waited(self, generator, browser):
        browser.headless = False
        agent, results = make_agent(local_spec(headless=False, captcha_wait_s=0.05))
        send_query(generator, agent, engine="google")

        assert activity(agent) == [WORKING, ("waiting_for_user", CAPTCHA_REASON), WORKING, IDLE]
        assert results[1].is_error_message
        response = SearchError.model_validate(results[1].payload).response
        assert (response["code"], response["waited"], response["headless"]) == ("captcha", True, False)

    def test_consent_page_waits_with_its_own_reason(self, generator, browser):
        async def consent_wall(url, consent_selectors=()):
            browser._current = PageContent(fixture("google_empty.html"), "https://consent.google.com/ml?continue=x")
            return browser._current

        browser.goto = consent_wall  # type: ignore[method-assign]
        browser.headless = False
        agent, results = make_agent(local_spec(headless=False, captcha_wait_s=0.05))
        send_query(generator, agent, engine="google")

        assert activity(agent) == [WORKING, ("waiting_for_user", CONSENT_REASON), WORKING, IDLE]
        response = SearchError.model_validate(results[1].payload).response
        assert (response["code"], response["waited"], response["headless"]) == ("consent", True, False)

    def test_window_without_a_wait_reports_no_wait(self, generator, browser):
        browser.solved_page = "google_page1.html"
        browser.headless = False
        agent, results = make_agent(local_spec(headless=False, captcha_wait_s=0))
        send_query(generator, agent, engine="google")

        assert activity(agent) == [WORKING, IDLE]
        assert len(results) == 1 and results[0].is_error_message
        response = SearchError.model_validate(results[0].payload).response
        assert (response["code"], response["waited"], response["headless"]) == ("captcha", False, False)

    def test_headless_block_reports_no_wait(self, generator, browser):
        browser.solved_page = "google_page1.html"
        agent, results = make_agent(local_spec(headless=True, captcha_wait_s=5))
        send_query(generator, agent, engine="google")

        assert activity(agent) == [WORKING, IDLE]
        assert len(results) == 1 and results[0].is_error_message
        response = SearchError.model_validate(results[0].payload).response
        assert (response["code"], response["waited"], response["headless"]) == ("captcha", False, True)

    def test_a_browser_that_fell_back_to_headless_reports_headless(self, generator, browser):
        browser.headless = True  # asked for a window, but there was no display
        agent, results = make_agent(local_spec(headless=False, captcha_wait_s=5))
        send_query(generator, agent, engine="google")

        assert activity(agent) == [WORKING, IDLE]
        response = SearchError.model_validate(results[0].payload).response
        assert (response["waited"], response["headless"]) == (False, True)

    def test_every_local_failure_says_whether_it_waited(self, generator, browser):
        agent, results = make_agent(local_spec(headless=True))
        send_query(generator, agent, engine="altavista")

        response = SearchError.model_validate(results[0].payload).response
        assert (response["code"], response["waited"], response["headless"]) == ("unsupported_engine", False, True)

    def test_provider_reports_the_end_of_each_wait(self, browser):
        browser.headless = False
        provider = LocalBrowserSearchResolver(
            min_delay_s=0, max_delay_s=0, headless=False, captcha_wait_s=0.05, engines=None
        ).get_or_resolve("org", "guild", "agent_a")
        calls = []
        with pytest.raises(SearchProviderError):
            provider.search(
                SERPQuery(engine="google", query="x", id="q1"),
                on_blocked=lambda *args: calls.append(("blocked", *args)),
                on_unblocked=lambda *args: calls.append(("unblocked", *args, list(browser.window))),
            )
        # Told after the window was minimized again.
        assert calls == [
            ("blocked", "Google", "captcha", 0.05),
            ("unblocked", "Google", "timed_out", ["shown", "minimized"]),
        ]

        browser.solved_page = "google_page1.html"
        calls.clear()
        provider.search(
            SERPQuery(engine="google", query="x", id="q2", num=3),
            on_blocked=lambda *args: calls.append(("blocked", *args)),
            on_unblocked=lambda *args: calls.append(("unblocked", *args)),
        )
        assert calls == [("blocked", "Google", "captcha", 0.05), ("unblocked", "Google", "solved")]

    def test_a_failing_on_unblocked_does_not_fail_the_search(self, browser):
        browser.solved_page = "google_page1.html"
        browser.headless = False
        provider = LocalBrowserSearchResolver(
            min_delay_s=0, max_delay_s=0, headless=False, captcha_wait_s=5, engines=None
        ).get_or_resolve("org", "guild", "agent_a")

        def on_unblocked(engine, outcome):
            raise RuntimeError("boom")

        results = provider.search(SERPQuery(engine="google", query="x", id="q1", num=3), on_unblocked=on_unblocked)
        assert results.count == 3

    def test_done_waiting_is_sent_when_the_wait_ends_not_when_the_search_returns(self, generator):
        UnblockingProvider.resumed.clear()
        agent, results = make_agent(
            DependencySpec(class_name=get_qualified_class_name(UnblockingResolver), properties={})
        )
        working_again_during_search = []

        def watch():
            deadline = time.time() + 5
            while len(get_recorded_activity(agent)) < 3 and time.time() < deadline:
                time.sleep(0.01)
            working_again_during_search.append(len(get_recorded_activity(agent)) >= 3)
            UnblockingProvider.resumed.set()

        watcher = threading.Thread(target=watch)
        watcher.start()
        agent._on_message(
            Message(
                topics="default_topic",
                sender=AgentTag(id="tester", name="tester"),
                format=get_qualified_class_name(SERPQuery),
                payload={"engine": "google", "query": "x", "id": "q1"},
                id_obj=generator.get_id(Priority.NORMAL),
            )
        )
        watcher.join()

        assert activity(agent) == [WORKING, ("waiting_for_user", CAPTCHA_REASON), WORKING, IDLE]
        # The agent was Working again while the provider still ran, not only once the search returned.
        assert working_again_during_search == [True]

    def test_a_provider_without_on_unblocked_waits_until_the_search_returns(self, generator):
        # `CallbackProvider` predates `on_unblocked`: it takes only `on_blocked`, and its wait ends with the search.
        agent, results = make_agent(
            DependencySpec(class_name=get_qualified_class_name(CallbackResolver), properties={})
        )
        send_query(generator, agent, engine="bing")

        assert activity(agent) == [
            WORKING,
            ("waiting_for_user", "Bing wants you to accept its cookie choices in the Chrome window to continue."),
            WORKING,
            IDLE,
        ]
        assert results[-1].format == get_qualified_class_name(SERPResults)

    def test_a_provider_without_any_callback_still_works(self, generator):
        agent, results = make_agent(canned("plain"))
        send_query(generator, agent)

        assert activity(agent) == [WORKING, IDLE]
        assert SERPResults.model_validate(results[0].payload).query == "plain"

    def test_search_with_passes_only_the_callbacks_a_provider_takes(self):
        seen = {}

        class OnlyOnBlocked(SearchProvider):
            def search(self, query, on_blocked=None):
                seen["on_blocked"] = on_blocked
                return SERPResults(engine=query.engine, query=query.query, count=0, id=query.id, results=[])

        class Both(SearchProvider):
            def search(self, query, **callbacks):
                seen.update(callbacks)
                return SERPResults(engine=query.engine, query=query.query, count=0, id=query.id, results=[])

        def on_blocked(engine, reason, wait_s):
            pass

        def on_unblocked(engine, outcome):
            pass

        query = SERPQuery(engine="google", query="x", id="q1")
        search_with(OnlyOnBlocked(), query, on_blocked, on_unblocked)
        assert seen == {"on_blocked": on_blocked}
        seen.clear()
        search_with(Both(), query, on_blocked, on_unblocked)
        assert seen == {"on_blocked": on_blocked, "on_unblocked": on_unblocked}

    def test_search_run_hands_over_the_ends_of_waits(self):
        def search(on_blocked, on_unblocked):
            on_blocked("Google", "captcha", 1.0)
            on_unblocked("Google", "timed_out")
            raise SearchProviderError({"code": "captcha"})

        run = SearchRun(search)
        assert list(run.events()) == [Blocked("Google", "captcha", 1.0), Unblocked("Google", "timed_out")]
        with pytest.raises(SearchProviderError):
            run.result()

    def test_a_wait_without_time_is_not_shown(self, generator):
        class ZeroWait(SearchProvider):
            def search(self, query, on_blocked=None):
                on_blocked("Bing", "captcha", 0.0)
                return SERPResults(engine=query.engine, query=query.query, count=0, id=query.id, results=[])

        class ZeroWaitResolver(DependencyResolver[SearchProvider]):
            def resolve(self, org_id, guild_id, agent_id):
                return ZeroWait()

        with patch.object(CallbackResolver, "resolve", ZeroWaitResolver.resolve):
            agent, results = make_agent(
                DependencySpec(class_name=get_qualified_class_name(CallbackResolver), properties={})
            )
            send_query(generator, agent, engine="bing")

        assert activity(agent) == [WORKING, IDLE]
        assert results[0].format == get_qualified_class_name(SearchUpdate)
