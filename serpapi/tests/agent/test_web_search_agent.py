from unittest.mock import MagicMock, patch

import pytest
from serpapi.exceptions import HTTPError
from serpapi.models import SerpResults as ProviderSerpResults
from test_local_serp_agent import FakeBrowser

from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import (
    DependencyResolver,
    DependencySpec,
)
from rustic_ai.core.guild.builders import AgentBuilder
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


def provider_results():
    return ProviderSerpResults(
        {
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
        monkeypatch.setenv("SERP_API_KEY", "test-key")
        agent, results = make_agent(serpapi_spec())
        with patch("serpapi.Client.search", return_value=provider_results()):
            send_query(generator, agent)

        assert len(results) == 1
        result = SERPResults.model_validate(results[0].payload)
        assert (result.id, result.count, result.results[0].url) == ("q1", 1, "https://rustic.ai/")

    def test_api_key_env_is_configurable(self, generator, monkeypatch):
        monkeypatch.delenv("SERP_API_KEY", raising=False)
        monkeypatch.setenv("STUDIO_SERP_KEY", "test-key")
        agent, results = make_agent(serpapi_spec(api_key_env="STUDIO_SERP_KEY"))
        with patch("serpapi.Client.search", return_value=provider_results()):
            send_query(generator, agent)

        assert SERPResults.model_validate(results[0].payload).count == 1

    def test_provider_failure_is_a_search_error_without_secrets(self, generator, monkeypatch):
        monkeypatch.setenv("SERP_API_KEY", "test-key")
        agent, results = make_agent(serpapi_spec())
        with patch("serpapi.Client.search", side_effect=HTTPError(Exception("api_key=test-key"))):
            send_query(generator, agent)

        assert len(results) == 1
        error = SearchError.model_validate(results[0].payload)
        assert error.id == "q1"
        assert error.response["code"] == "search_provider_error"
        assert "test-key" not in str(results[0].payload)

    def test_missing_api_key_fails_resolution(self, monkeypatch):
        monkeypatch.delenv("SERP_API_KEY", raising=False)
        with pytest.raises(ValueError, match="SERP_API_KEY"):
            SerpApiSearchResolver().resolve("org", "guild", "agent")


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

        error = SearchError.model_validate(results[0].payload)
        assert (error.response["engine"], error.response["reason"]) == ("bing", "captcha")

    def test_settings_are_validated(self):
        with pytest.raises(Exception, match="max_delay_s"):
            LocalBrowserSearchResolver(min_delay_s=3, max_delay_s=1)

    def test_shutdown_closes_the_browser(self, generator, browser):
        fake, _ = browser
        resolver = LocalBrowserSearchResolver(min_delay_s=0, max_delay_s=0)
        provider = resolver.get_or_resolve("org", "guild", "serp_agent")
        provider.search(SERPQuery(engine="bing", query="multi-agent AI", id="q1", num=1))
        resolver.shutdown()

        assert fake.closed == 1


class FailingProvider(SearchProvider):
    def search(self, query):
        raise SearchProviderError({"status": "Error", "code": "quota", "error": "Out of searches."})


class FailingResolver(DependencyResolver[SearchProvider]):
    def resolve(self, org_id, guild_id, agent_id):
        return FailingProvider()


class TestAnyProvider:
    def test_agent_reports_the_provider_error_response(self, generator):
        agent, results = make_agent(DependencySpec(class_name=get_qualified_class_name(FailingResolver), properties={}))
        send_query(generator, agent)

        error = SearchError.model_validate(results[0].payload)
        assert error.response == {"status": "Error", "code": "quota", "error": "Out of searches."}
