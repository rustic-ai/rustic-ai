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
from test_local_serp_agent import FakeBrowser

from rustic_ai.core.agents.testutils.probe_agent import ProbeAgent
from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import (
    DependencyResolver,
    DependencySpec,
)
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder
from rustic_ai.core.guild.dsl import GuildSpec
from rustic_ai.core.messaging.core.message import AgentTag, Message
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.priority import Priority
from rustic_ai.serpapi.agent import SearchError, SERPQuery, SERPResults
from rustic_ai.serpapi.search import (
    LocalBrowserSearchResolver,
    SearchProvider,
    SearchProviderError,
    SerpApiSearchResolver,
    WebSearchAgent,
)

from rustic_ai.testing.helpers import wrap_agent_for_testing

API_KEY = "secret-test-key"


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
        properties={"min_delay_s": 0, "max_delay_s": 0, **properties},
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

    def test_settings_are_validated(self):
        with pytest.raises(ValueError, match="max_delay_s"):
            LocalBrowserSearchResolver(min_delay_s=3, max_delay_s=1)

    def test_each_agent_gets_its_own_browser_and_shutdown_closes_all(self):
        browsers = {}

        def create(config, logger, private_profile_id):
            browsers[private_profile_id] = FakeBrowser()
            return browsers[private_profile_id]

        with patch("rustic_ai.serpapi.local_search.create_local_browser", side_effect=create):
            resolver = LocalBrowserSearchResolver(min_delay_s=0, max_delay_s=0)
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
        LocalBrowserSearchResolver(min_delay_s=0, max_delay_s=0).shutdown()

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
            resolver = LocalBrowserSearchResolver(min_delay_s=0, max_delay_s=0)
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
