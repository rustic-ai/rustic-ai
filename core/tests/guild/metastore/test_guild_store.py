from pathlib import Path
import time

import pytest
from sqlalchemy import Engine, create_engine

from rustic_ai.core.agents.testutils import ProbeAgent
from rustic_ai.core.agents.testutils.echo_agent import EchoAgent
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder, GuildHelper
from rustic_ai.core.guild.dsl import AgentSpec, DependencySpec
from rustic_ai.core.guild.metastore.database import Metastore
from rustic_ai.core.guild.metastore.guild_store import GuildStore
from rustic_ai.core.guild.metastore.models import GuildModel, GuildStatus
from rustic_ai.core.messaging import MessageConstants
from rustic_ai.core.messaging.core.message import (
    AgentTag,
    ForwardHeader,
    FunctionalTransformer,
    Message,
    PayloadTransformer,
    RoutingDestination,
    RoutingRule,
    RoutingSlip,
)


class TestGuildStore:

    @pytest.fixture
    def engine(self, request):
        import os
        import re

        # Generate unique database filename based on test name and worker
        test_name = request.node.name
        worker_id = os.environ.get("PYTEST_XDIST_WORKER", "master")

        # Sanitize test name for filename
        sanitized_test_name = re.sub(r"[^\w\-_.]", "_", test_name)
        db_filename = f"rustic_store_test_{sanitized_test_name}_{worker_id}.db"
        db_url = f"sqlite:///{db_filename}"

        Metastore.drop_db(True)
        Metastore.initialize_engine(db_url)
        yield Metastore.get_engine()
        Metastore.drop_db(True)

        # Clean up database file
        try:
            os.remove(db_filename)
        except FileNotFoundError:
            pass

    @pytest.fixture
    def guild(self):
        return self._get_guild("guild1")

    @pytest.fixture
    def agent(self):
        return self._get_agent("agent1")

    def _get_agent(self, name):
        return AgentBuilder(EchoAgent).set_name(name).set_description(name).build_spec()

    def _get_guild(self, name):
        return GuildBuilder(name).set_name(name).set_description(name).build_spec()

    def test_add_guild(self, engine: Engine, guild, org_id):
        store = GuildStore(engine)
        gm1 = store.add_guild(guild, org_id)
        assert gm1.id == "guild1"
        guild_model = store.get_guild(gm1.id)
        assert guild_model is not None
        assert guild_model.id == "guild1"

    def test_update_guild_status(self, engine, guild, org_id):
        store = GuildStore(engine)
        store.add_guild(guild, org_id)
        added_guild = store.get_guild(guild.id)
        assert added_guild is not None
        assert added_guild.status == "running"

        store.update_guild_status(guild.id, GuildStatus.STOPPED)

        added_guild = store.get_guild(guild.id)
        assert added_guild is not None
        assert added_guild.status == "stopped"

    def test_list_guilds(self, engine, guild, org_id):
        store = GuildStore(engine)
        store.add_guild(guild, org_id)
        store.add_guild(self._get_guild("guild2"), org_id)
        guilds = store.list_guilds()
        assert len(guilds) == 2

        assert guilds[0].id == "guild1"
        assert guilds[1].id == "guild2"

    def test_remove_guild(self, engine, guild, org_id):
        store = GuildStore(engine)
        store.add_guild(guild, org_id)
        store.remove_guild(guild.id)
        guild = store.get_guild(guild.id)
        assert guild is None

    def test_add_agent(self, engine, guild, agent, org_id):
        store = GuildStore(engine)
        store.add_guild(guild, org_id)
        store.add_agent(guild.id, agent)

        agent2 = self._get_agent("agent2")
        store.add_agent(guild.id, agent2)

        guild = store.get_guild(guild.id)

        assert guild is not None
        assert len(guild.agents) == 2
        assert guild.agents[0].name == "agent1"
        assert guild.agents[1].name == "agent2"

        agent1 = store.get_agent(guild.id, agent.id)

        assert agent1 is not None
        assert agent1.name == "agent1"

    def test_get_guild_none(self, engine):
        store = GuildStore(engine)
        guild = store.get_guild("test_guild")
        assert guild is None

    def test_get_guilds_none(self, engine):
        store = GuildStore(engine)
        guilds = store.list_guilds()
        assert guilds == []

    def test_remove_guild_none(self, engine, guild, org_id):
        store = GuildStore(engine)
        store.add_guild(guild, org_id)
        gm = store.get_guild(guild.id)

        assert gm is not None

        assert gm.id == guild.id

        store.remove_guild(guild.id)
        guild = store.get_guild(guild.id)

        assert guild is None

    def test_remove_agent(self, engine, guild, agent, org_id):
        store = GuildStore(engine)

        store.add_guild(guild, org_id)
        store.add_agent(guild.id, agent)

        gm = store.get_guild(guild.id)

        assert gm is not None

        assert len(gm.agents) == 1
        assert gm.agents[0].name == "agent1"

        store.remove_agent(guild.id, agent.id)

        gm = store.get_guild(guild.id)

        assert gm is not None

        assert len(gm.agents) == 0

    def test_remove_agent_none(self, engine):
        store = GuildStore(engine)
        with pytest.raises(ValueError):
            store.remove_agent("test_guild", "test_agent")

    def test_remove_agent_guild_none(self, engine, guild, org_id):

        store = GuildStore(engine)
        store.add_guild(guild, org_id)

        with pytest.raises(ValueError):
            store.remove_agent(guild.id, "test_agent")

    def test_list_agents(self, engine, guild, agent, org_id):
        store = GuildStore(engine)
        store.add_guild(guild, org_id)

        agent2 = self._get_agent("agent2")
        store.add_agent(guild.id, agent)
        store.add_agent(guild.id, agent2)

        agents = store.list_agents(guild.id)

        assert len(agents) == 2
        assert agents[0].name == "agent1"

        assert agents[1].name == "agent2"

    def test_model_from_spec(self, org_id):
        spec = GuildBuilder("guild1").set_name("guild1").set_description("guild1").build_spec()
        gm = GuildModel.from_guild_spec(spec, org_id)

        assert gm.id == "guild1"
        assert gm.name == "guild1"
        assert gm.description == "guild1"

        assert gm.execution_engine == "rustic_ai.core.guild.execution.sync.sync_exec_engine.SyncExecutionEngine"
        assert gm.backend_module == "rustic_ai.core.messaging.backend"
        assert gm.backend_class == "InMemoryMessagingBackend"
        assert gm.backend_config == {}

    def test_model_with_routing_rules(self, engine, org_id):
        guild_id = "guild_with_routing"

        spec = (
            GuildBuilder(guild_id)
            .set_name("guild1")
            .set_description("guild1")
            .set_routes(
                routes=RoutingSlip(
                    steps=[
                        RoutingRule(
                            agent=AgentTag(id="test_agent01", name="test_agent01"),
                            method_name="test_method01",
                            mark_forwarded=True,
                            destination=RoutingDestination(topics="new_test_topic"),
                            transformer=PayloadTransformer(
                                expression="$",
                                output_format="test_message_format",
                            ),
                        )
                    ]
                )
            )
            .add_route(
                route=RoutingRule(
                    agent=AgentTag(id="test", name="Test Agent"),
                    mark_forwarded=False,
                    destination=RoutingDestination(
                        topics="test_topic",
                        recipient_list=[AgentTag(id="agent2", name="Agent 002")],
                    ),
                )
            )
            .add_route(
                route=RoutingRule(
                    agent=AgentTag(id="test_agent_02", name="Test Agent"),
                    transformer=PayloadTransformer(
                        output_format="test_message_format2",
                    ),
                )
            )
            .add_route(
                route=RoutingRule(
                    agent=AgentTag(id="test_agent_03", name="Test Agent"),
                    mark_forwarded=True,
                    transformer=FunctionalTransformer(
                        handler="{'payload': {'new_key': payload.key, 'origin_id': $.origin.id}}",
                    ),
                )
            )
            .build_spec()
        )

        store = GuildStore(engine)
        store.add_guild(spec, org_id)

        # Reload through a new engine so an in-memory model cannot mask lost fields.
        engine.dispose()
        reloaded_engine = create_engine(engine.url)
        try:
            guild_model = GuildStore(reloaded_engine).get_guild(guild_id)
        finally:
            reloaded_engine.dispose()

        assert guild_model is not None
        guild = guild_model.to_guild_spec()

        assert guild is not None
        assert guild.id == guild_id
        assert guild.name == "guild1"
        assert guild.description == "guild1"

        assert guild.routes is not None
        assert len(guild.routes.steps) == 4

        rule01 = guild.routes.steps[0]

        assert rule01 is not None
        assert rule01.method_name == "test_method01"
        assert rule01.mark_forwarded is True
        assert rule01.destination is not None
        assert rule01.destination.topics == "new_test_topic"
        assert rule01.transformer is not None
        assert isinstance(rule01.transformer, PayloadTransformer)
        assert rule01.transformer.expression == "$"
        assert rule01.transformer.output_format == "test_message_format"

        rule02 = guild.routes.steps[1]

        assert rule02 is not None
        assert rule02.agent is not None
        assert rule02.agent.id == "test"
        assert rule02.agent.name == "Test Agent"
        assert rule02.mark_forwarded is False
        assert rule02.destination is not None
        assert rule02.destination.topics == "test_topic"
        assert len(rule02.destination.recipient_list) == 1
        assert rule02.destination.recipient_list[0].id == "agent2"
        assert rule02.destination.recipient_list[0].name == "Agent 002"

        rule03 = guild.routes.steps[2]

        assert rule03 is not None
        assert rule03.agent is not None
        assert rule03.agent.id == "test_agent_02"
        assert rule03.agent.name == "Test Agent"
        assert rule03.mark_forwarded is False
        assert rule03.transformer is not None
        assert isinstance(rule03.transformer, PayloadTransformer)
        assert rule03.transformer.output_format == "test_message_format2"

        rule04 = guild.routes.steps[3]

        assert rule04 is not None
        assert rule04.agent is not None
        assert rule04.agent.id == "test_agent_03"
        assert rule04.agent.name == "Test Agent"
        assert rule04.mark_forwarded is True
        assert rule04.transformer is not None
        assert isinstance(rule04.transformer, FunctionalTransformer)
        assert rule04.transformer.handler == "{'payload': {'new_key': payload.key, 'origin_id': $.origin.id}}"
        assert guild.model_dump(mode="json") == spec.model_dump(mode="json")

    @pytest.mark.parametrize("mark_forwarded", [True, False, None])
    def test_bootstrapped_route_preserves_forwarding_identity(self, engine, org_id, mark_forwarded):
        route = RoutingRule(
            agent=AgentTag(id="echo", name="Echo"),
            method_name="echo_message",
            message_format=MessageConstants.RAW_JSON_FORMAT,
            destination=RoutingDestination(topics="forwarding.responses"),
        )
        if mark_forwarded is not None:
            route.mark_forwarded = mark_forwarded
        builder = (
            GuildBuilder("forwarding-guild", "Forwarding", "Persist forwarding identity")
            .add_agent_spec(
                AgentBuilder(EchoAgent)
                .set_id("echo")
                .set_name("Echo")
                .set_description("Forward requests")
                .listen_to_default_topic(False)
                .add_additional_topic("forwarding.requests")
                .build_spec()
            )
            .set_routes(RoutingSlip(steps=[route]))
        )
        guild = builder.bootstrap(str(engine.url), org_id)
        try:
            manager_wrapper = guild.execution_engine.agent_tracker.get_agent_wrapper(
                guild.id, GuildHelper.get_manager_agent_id(guild.id)
            )
            if hasattr(manager_wrapper, "initialization_complete"):
                assert manager_wrapper.initialization_complete.wait(10)
            manager = manager_wrapper.agent
            deadline = time.monotonic() + 10
            while getattr(manager, "guild", None) is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert manager.guild is not None
            echo = manager.guild.execution_engine.agent_tracker.get_agent_wrapper(guild.id, "echo")
            assert echo is not None
            if hasattr(echo, "initialization_complete"):
                assert echo.initialization_complete.wait(10)
            probe = manager.guild._add_local_agent(
                AgentBuilder(ProbeAgent)
                .set_id("probe")
                .set_name("Probe")
                .set_description("Observe forwarded responses")
                .listen_to_default_topic(False)
                .add_additional_topic("forwarding.responses")
                .build_spec()
            )
            request_id = probe.publish_dict_with_guild_route("forwarding.requests", {"request": "hello"})
            deadline = time.monotonic() + 10
            responses: list[Message] = []
            while not responses and time.monotonic() < deadline:
                responses = [m for m in probe.get_messages() if m.topic_published_to == "forwarding.responses"]
                if not responses:
                    time.sleep(0.01)
            assert len(responses) == 1
            response = responses[0]
            assert response.id != request_id.to_int()
            assert response.payload == {"request": "hello"}
            if mark_forwarded:
                assert response.forward_header == ForwardHeader(
                    origin_message_id=request_id.to_int(), on_behalf_of=probe.get_agent_tag()
                )
            else:
                assert response.forward_header is None
        finally:
            guild.shutdown()

    def test_migrate_legacy_route_forwarding(self, tmp_path):
        # Exercise the deployment SQL against a populated table without the new column.
        engine = create_engine("sqlite:///" + str(tmp_path / "legacy.db"))
        migration = Path(__file__).resolve().parents[4] / "scripts/migrations/add_route_mark_forwarded.sql"
        try:
            with engine.begin() as connection:
                connection.exec_driver_sql(
                    "CREATE TABLE guild_routes (id VARCHAR PRIMARY KEY, guild_id VARCHAR NOT NULL)"
                )
                connection.exec_driver_sql("INSERT INTO guild_routes (id, guild_id) VALUES ('existing', 'guild')")
                connection.exec_driver_sql(migration.read_text())
                assert connection.exec_driver_sql("SELECT id, guild_id, mark_forwarded FROM guild_routes").one() == (
                    "existing",
                    "guild",
                    0,
                )
                connection.exec_driver_sql("INSERT INTO guild_routes (id, guild_id) VALUES ('default', 'guild')")
                connection.exec_driver_sql(
                    "INSERT INTO guild_routes (id, guild_id, mark_forwarded) VALUES ('forwarded', 'guild', TRUE)"
                )
            engine.dispose()
            with engine.connect() as connection:
                rows = connection.exec_driver_sql("SELECT id, mark_forwarded FROM guild_routes ORDER BY id").all()
                assert rows == [("default", 0), ("existing", 0), ("forwarded", 1)]
        finally:
            engine.dispose()

    def test_model_with_dependencies(self, engine, org_id):
        guild_id = "guild_with_deps"

        builder = (
            GuildBuilder(guild_id)
            .set_name("guild1")
            .set_description("guild1")
            .set_dependency_map(
                {
                    "test_dep_01": DependencySpec(
                        class_name="test_dep01",
                        properties={"test_dep": "test_dep_value1"},
                    )
                }
            )
            .add_dependency_resolver(
                "test_dep_02",
                DependencySpec(class_name="test_dep02", properties={"test_dep": "test_dep_value2"}),
            )
        )

        agent: AgentSpec = (
            AgentBuilder(EchoAgent)
            .set_name("test_agent")
            .set_description("test_agent")
            .set_dependency_map(
                {
                    "test_dep_03": DependencySpec(
                        class_name="test_dep03",
                        properties={"test_dep": "test_dep_value3"},
                    )
                }
            )
            .add_dependency_resolver(
                "test_dep_04",
                DependencySpec(class_name="test_dep04", properties={"test_dep": "test_dep_value4"}),
            )
            .build_spec()
        )

        spec = builder.build_spec()

        store = GuildStore(engine)
        store.add_guild(spec, org_id)
        store.add_agent(guild_id, agent)

        guild_model = store.get_guild(guild_id)

        assert guild_model is not None

        gs = guild_model.to_guild_spec()

        assert gs.id == guild_id
        assert gs.name == "guild1"
        assert gs.description == "guild1"

        assert len(gs.dependency_map) == 2
        gdmap = gs.dependency_map

        assert "test_dep_01" in gdmap
        assert "test_dep_02" in gdmap

        d1 = gdmap["test_dep_01"]
        d2 = gdmap["test_dep_02"]

        assert d1.class_name == "test_dep01"
        assert d1.properties == {"test_dep": "test_dep_value1"}

        assert d2.class_name == "test_dep02"
        assert d2.properties == {"test_dep": "test_dep_value2"}

        agent_spec = gs.agents[0]

        assert len(agent_spec.dependency_map) == 2
        admap = agent_spec.dependency_map

        assert "test_dep_03" in admap
        assert "test_dep_04" in admap

        d3 = admap["test_dep_03"]
        d4 = admap["test_dep_04"]

        assert d3.class_name == "test_dep03"
        assert d3.properties == {"test_dep": "test_dep_value3"}

        assert d4.class_name == "test_dep04"
        assert d4.properties == {"test_dep": "test_dep_value4"}
        expected = spec.model_copy(update={"agents": [agent]})
        assert gs.model_dump(mode="json") == expected.model_dump(mode="json")
