import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from rustic_ai.core.guild.metaprog.agent_annotations import AgentAnnotations
from rustic_ai.vertexai.agent_ext.project import (
    CREDENTIALS_ENV,
    VERTEX_PROJECT,
    VertexAIProject,
    VertexAIProjectResolver,
    credentials_from_env,
    use_properties_when_unbound,
)
from rustic_ai.vertexai.agents.content_moderation import (
    ContentModerationAgent,
    ContentModeratorProps,
)
from rustic_ai.vertexai.agents.image_generation import VertexAiImagenAgent

PROJECT_TYPE = f"{VertexAIProject.__module__}.{VertexAIProject.__qualname__}"

KEY = {"type": "service_account", "project_id": "acme", "client_email": "bot@acme.iam.gserviceaccount.com"}


@pytest.fixture(autouse=True)
def no_vertex_env(monkeypatch):
    for env in (CREDENTIALS_ENV, "VERTEXAI_PROJECT", "VERTEXAI_LOCATION"):
        monkeypatch.delenv(env, raising=False)


class TestResolver:
    def test_resolves_the_project_and_region(self):
        project = VertexAIProjectResolver(project_id="acme", location="europe-west4").resolve("org", "guild", "agent")
        assert (project.project_id, project.location, project.credentials) == ("acme", "europe-west4", None)

    def test_region_defaults_to_us_central1(self):
        assert VertexAIProjectResolver(project_id="acme").resolve("o", "g", "a").location == "us-central1"

    def test_project_is_required(self):
        with pytest.raises(ValueError):
            VertexAIProjectResolver(project_id="")

    def test_credentials_come_from_the_key_content(self, monkeypatch):
        monkeypatch.setenv(CREDENTIALS_ENV, json.dumps(KEY))
        with patch(
            "rustic_ai.vertexai.agent_ext.project.service_account.Credentials.from_service_account_info"
        ) as from_info:
            project = VertexAIProjectResolver(project_id="acme").resolve("o", "g", "a")
        from_info.assert_called_once()
        assert from_info.call_args.args[0] == KEY
        assert project.credentials is from_info.return_value

    def test_a_path_is_refused(self, monkeypatch):
        monkeypatch.setenv(CREDENTIALS_ENV, "/home/me/key.json")
        with pytest.raises(ValueError, match="not a path"):
            credentials_from_env()

    def test_json_that_is_not_a_service_account_key_is_refused(self, monkeypatch):
        monkeypatch.setenv(CREDENTIALS_ENV, json.dumps({"type": "authorized_user"}))
        with pytest.raises(ValueError):
            credentials_from_env()


class TestDeclaredNeed:
    @pytest.mark.parametrize("agent_class", [ContentModerationAgent, VertexAiImagenAgent])
    def test_agent_declares_the_vertex_project_need(self, agent_class):
        deps = {dep.dependency_key: dep for dep in agent_class.__annotations__[AgentAnnotations.DEPENDS_ON]}
        assert deps[VERTEX_PROJECT].required_type == PROJECT_TYPE


def fake_agent(resolvers=None, **config):
    return SimpleNamespace(
        _dependency_resolvers=resolvers if resolvers is not None else {}, config=SimpleNamespace(**config)
    )


class TestPropertiesWhenUnbound:
    def test_properties_serve_an_unbound_need(self):
        shared: dict = {}
        agent = fake_agent(shared, project_id="acme", location="asia-east1")
        use_properties_when_unbound(agent)
        project = agent._dependency_resolvers[VERTEX_PROJECT].resolve("o", "g", "a")
        assert (project.project_id, project.location) == ("acme", "asia-east1")
        assert shared == {}, "the guild's shared mapping is left alone"

    def test_a_bound_need_wins(self):
        bound = object()
        agent = fake_agent({VERTEX_PROJECT: bound}, project_id="acme", location=None)
        use_properties_when_unbound(agent)
        assert agent._dependency_resolvers[VERTEX_PROJECT] is bound

    def test_the_environment_serves_when_no_property_is_set(self, monkeypatch):
        monkeypatch.setenv("VERTEXAI_PROJECT", "from-env")
        agent = fake_agent(project_id=None, location=None)
        use_properties_when_unbound(agent)
        project = agent._dependency_resolvers[VERTEX_PROJECT].resolve("o", "g", "a")
        assert (project.project_id, project.location) == ("from-env", "us-central1")

    def test_nothing_is_added_without_a_project(self):
        agent = fake_agent(project_id=None, location=None)
        use_properties_when_unbound(agent)
        assert VERTEX_PROJECT not in agent._dependency_resolvers


class TestModerationUsesTheGivenClient:
    def test_moderate_text_calls_the_projects_client(self):
        category = SimpleNamespace(name="Toxic", confidence=0.9)

        class FakeClient:
            def __init__(self):
                self.documents = []

            def moderate_text(self, document):
                self.documents.append(document)
                return SimpleNamespace(moderation_categories=[category])

        client = FakeClient()
        agent = SimpleNamespace(config=ContentModeratorProps(threshold=0.5))
        result = ContentModerationAgent.moderate_text(agent, "some text", client)  # type: ignore[arg-type]
        assert len(client.documents) == 1
        assert result.response.is_flagged
        assert result.response.flagged_categories == {"Toxic": 0.9}
