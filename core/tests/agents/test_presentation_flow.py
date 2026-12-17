import asyncio

import pytest
import shortuuid

from rustic_ai.core import Guild, GuildTopics, Priority
from rustic_ai.core.agents.eip.aggregating_agent import (
    AggregatedMessages,
    AggregatingAgent,
    AggregatorConf,
    CountingAggregator,
    DictCollector,
)
from rustic_ai.core.agents.system.models import UserAgentCreationRequest
from rustic_ai.core.agents.testutils import ProbeAgent
from rustic_ai.core.agents.testutils.echo_agent import EchoAgent
from rustic_ai.core.agents.utils import UserProxyAgent
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder, RouteBuilder
from rustic_ai.core.messaging.core.message import (
    AgentTag,
    Message,
    MessageConstants,
    Presentation,
    RoutingSlip,
)
from rustic_ai.core.utils import GemstoneGenerator
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name

USER = "presentation_user"


class TestPresentationFlow:
    """A step reaches the user marked as one; what is built from it is not a step."""

    @pytest.fixture
    def guild(self, database):
        worker = AgentTag(id="worker", name="Worker")
        reviewer = AgentTag(id="reviewer", name="Reviewer")

        routes = RoutingSlip(
            steps=[
                # The worker's output goes to the user as a step, and on to the reviewer.
                RouteBuilder(worker)
                .set_destination_topics(UserProxyAgent.BROADCAST_TOPIC)
                .set_presentation(Presentation.STEP)
                .set_route_times(-1)
                .build(),
                RouteBuilder(worker).set_destination_topics("review").set_route_times(-1).build(),
                # The reviewer's output, built from the step, is the answer.
                RouteBuilder(reviewer)
                .set_destination_topics(UserProxyAgent.BROADCAST_TOPIC)
                .set_route_times(-1)
                .build(),
            ]
        )

        builder = GuildBuilder(
            guild_id=f"presentation_guild{shortuuid.uuid()}",
            guild_name="PresentationGuild",
            guild_description="Steps and answers",
        )
        for tag, topic in ((worker, "work"), (reviewer, "review")):
            builder.add_agent_spec(
                AgentBuilder(EchoAgent)
                .set_id(tag.id)
                .set_name(tag.name)
                .set_description(tag.name)
                .add_additional_topic(topic)
                .listen_to_default_topic(False)
                .build_spec()
            )

        guild = builder.set_routes(routes).bootstrap(database, "dummy_org")
        yield guild
        guild.shutdown()

    @pytest.mark.asyncio
    async def test_step_reaches_the_user_and_its_descendant_is_not_a_step(
        self, guild: Guild, generator: GemstoneGenerator
    ):
        probe: ProbeAgent = guild._add_local_agent(
            AgentBuilder(ProbeAgent)
            .set_id("probe")
            .set_name("Probe")
            .set_description("Probe")
            .add_additional_topic(GuildTopics.SYSTEM_TOPIC)
            .add_additional_topic(UserProxyAgent.get_user_notifications_topic(USER))
            .build_spec()
        )

        probe.publish_dict(
            topic=GuildTopics.SYSTEM_TOPIC,
            payload=UserAgentCreationRequest(user_id=USER, user_name=USER).model_dump(),
            format=UserAgentCreationRequest,
        )
        await asyncio.sleep(2)
        probe.clear_messages()

        request = Message(
            id_obj=generator.get_id(Priority.NORMAL),
            topics="work",
            payload={"question": "why"},
            format=MessageConstants.RAW_JSON_FORMAT,
            sender=AgentTag(id="probe", name="Probe"),
        )
        wrapper_id = probe.publish(topic=UserProxyAgent.get_user_inbox_topic(USER), payload=request)

        notifications_topic = UserProxyAgent.get_user_notifications_topic(USER)
        to_user: list[Message] = []
        for _ in range(80):
            await asyncio.sleep(0.1)
            to_user = [
                m
                for m in probe.get_messages()
                if m.topic_published_to == notifications_topic and m.forward_header is not None
            ]
            senders = {m.forward_header.on_behalf_of.id for m in to_user if m.forward_header}
            if {"worker", "reviewer"} <= senders:
                break

        by_sender = {m.forward_header.on_behalf_of.id: m for m in to_user if m.forward_header}
        assert set(by_sender) >= {"worker", "reviewer"}, f"got {[m.model_dump() for m in to_user]}"

        # The proxy's forward keeps the mark the step's route set.
        assert by_sender["worker"].presentation == Presentation.STEP
        # The answer descends from the step but is not one: presentation is never inherited.
        assert by_sender["reviewer"].presentation is None
        assert "presentation" not in by_sender["reviewer"].model_dump()

        # Both carry the user's request in their history: the proxy's entry names the message it was sent in.
        upa = UserProxyAgent.get_user_agent_id(USER)
        for message in by_sender.values():
            asked = [e for e in message.message_history if e.agent.id == upa]
            assert asked and asked[0].origin == wrapper_id.to_int()


class TestAggregatedAnswerKeepsTheTurn:
    """An aggregator sends its result from a state update; the result still answers the user's request."""

    @pytest.fixture
    def guild(self, database):
        first = AgentTag(id="first", name="First")
        second = AgentTag(id="second", name="Second")
        collector = AgentTag(id="collector", name="Collector")

        routes = RoutingSlip(
            steps=[
                RouteBuilder(first).set_destination_topics("collect").set_route_times(-1).build(),
                RouteBuilder(second).set_destination_topics("collect").set_route_times(-1).build(),
                RouteBuilder(collector)
                .on_message_format(AggregatedMessages)
                .set_destination_topics(UserProxyAgent.BROADCAST_TOPIC)
                .set_route_times(-1)
                .build(),
            ]
        )

        builder = GuildBuilder(
            guild_id=f"aggregation_turn_guild{shortuuid.uuid()}",
            guild_name="AggregationTurnGuild",
            guild_description="An aggregated answer",
        )
        for tag in (first, second):
            builder.add_agent_spec(
                AgentBuilder(EchoAgent)
                .set_id(tag.id)
                .set_name(tag.name)
                .set_description(tag.name)
                .add_additional_topic("work")
                .listen_to_default_topic(False)
                .build_spec()
            )
        builder.add_agent_spec(
            AgentBuilder(AggregatingAgent)
            .set_id(collector.id)
            .set_name(collector.name)
            .set_description(collector.name)
            # The echoes send the same payload, so one key collects them; the first completes the correlation.
            .set_properties(AggregatorConf(collector=DictCollector(), aggregator=CountingAggregator(count=1)))
            .add_additional_topic("collect")
            .listen_to_default_topic(False)
            .build_spec()
        )

        guild = builder.set_routes(routes).bootstrap(database, "dummy_org")
        yield guild
        guild.shutdown()

    @pytest.mark.asyncio
    async def test_aggregated_answer_carries_the_users_request(self, guild: Guild, generator: GemstoneGenerator):
        probe: ProbeAgent = guild._add_local_agent(
            AgentBuilder(ProbeAgent)
            .set_id("probe")
            .set_name("Probe")
            .set_description("Probe")
            .add_additional_topic(GuildTopics.SYSTEM_TOPIC)
            .add_additional_topic(UserProxyAgent.get_user_notifications_topic(USER))
            .build_spec()
        )
        probe.publish_dict(
            topic=GuildTopics.SYSTEM_TOPIC,
            payload=UserAgentCreationRequest(user_id=USER, user_name=USER).model_dump(),
            format=UserAgentCreationRequest,
        )
        await asyncio.sleep(2)
        probe.clear_messages()

        request = Message(
            id_obj=generator.get_id(Priority.NORMAL),
            topics="work",
            payload={"question": "why"},
            format=MessageConstants.RAW_JSON_FORMAT,
            sender=AgentTag(id="probe", name="Probe"),
        )
        wrapper_id = probe.publish(topic=UserProxyAgent.get_user_inbox_topic(USER), payload=request)

        notifications_topic = UserProxyAgent.get_user_notifications_topic(USER)
        answers: list[Message] = []
        for _ in range(100):
            await asyncio.sleep(0.1)
            answers = [
                m
                for m in probe.get_messages()
                if m.topic_published_to == notifications_topic
                and m.format == get_qualified_class_name(AggregatedMessages)
            ]
            if answers:
                break

        assert len(answers) == 1
        upa = UserProxyAgent.get_user_agent_id(USER)
        asked = [e for e in answers[0].message_history if e.agent.id == upa]
        assert asked and asked[0].origin == wrapper_id.to_int()
        # Each collected entry names the agent that sent it.
        [entry] = answers[0].payload["messages"]
        assert entry["sender"]["id"] in ("first", "second")
        assert entry["sender"]["name"] == {"first": "First", "second": "Second"}[entry["sender"]["id"]]


class TestWhoAsked:
    """Who asked comes from the message history, which routes can't edit, not from anything a route stamps."""

    @pytest.fixture
    def guild(self, database):
        builder = GuildBuilder(
            guild_id=f"who_asked_guild{shortuuid.uuid()}",
            guild_name="WhoAskedGuild",
            guild_description="Who asked",
        )
        builder.add_agent_spec(
            AgentBuilder(EchoAgent)
            .set_id("worker")
            .set_name("Worker")
            .set_description("Worker")
            .add_additional_topic("work")
            .listen_to_default_topic(False)
            .build_spec()
        )
        guild = builder.set_routes(RoutingSlip(steps=[])).bootstrap(database, "dummy_org")
        yield guild
        guild.shutdown()

    @pytest.mark.asyncio
    async def test_a_routing_slip_that_sets_user_id_does_not_change_who_asked(
        self, guild: Guild, generator: GemstoneGenerator
    ):
        probe: ProbeAgent = guild._add_local_agent(
            AgentBuilder(ProbeAgent)
            .set_id("probe")
            .set_name("Probe")
            .set_description("Probe")
            .add_additional_topic(GuildTopics.SYSTEM_TOPIC)
            .add_additional_topic(UserProxyAgent.get_user_notifications_topic(USER))
            .add_additional_topic(UserProxyAgent.BROADCAST_TOPIC)
            .build_spec()
        )
        probe.publish_dict(
            topic=GuildTopics.SYSTEM_TOPIC,
            payload=UserAgentCreationRequest(user_id=USER, user_name=USER).model_dump(),
            format=UserAgentCreationRequest,
        )
        await asyncio.sleep(2)
        probe.clear_messages()

        # A client-supplied slip whose route claims the request came from someone else.
        spoofing_route = (
            RouteBuilder(AgentTag(id="worker", name="Worker"))
            .set_destination_topics(UserProxyAgent.BROADCAST_TOPIC)
            .set_route_times(-1)
            .set_functional_transformer('({"context": {"user_id": "someone_else"}})')
            .build()
        )
        request = Message(
            id_obj=generator.get_id(Priority.NORMAL),
            topics="work",
            payload={"question": "why"},
            format=MessageConstants.RAW_JSON_FORMAT,
            sender=AgentTag(id="probe", name="Probe"),
            routing_slip=RoutingSlip(steps=[spoofing_route]),
        )
        wrapper_id = probe.publish(topic=UserProxyAgent.get_user_inbox_topic(USER), payload=request)

        notifications_topic = UserProxyAgent.get_user_notifications_topic(USER)
        answers: list[Message] = []
        for _ in range(80):
            await asyncio.sleep(0.1)
            answers = [
                m
                for m in probe.get_messages()
                if m.topic_published_to == notifications_topic and m.forward_header is not None
            ]
            if answers:
                break

        assert answers
        # The stamp is there, on the worker's message the route produced...
        stamped = [
            m
            for m in probe.get_messages()
            if m.topic_published_to == UserProxyAgent.BROADCAST_TOPIC and m.sender.id == "worker"
        ]
        assert stamped and (stamped[0].session_state or {}).get("user_id") == "someone_else"
        # ...and who asked is still the user whose request it was.
        for message in (stamped[0], answers[0]):
            asked = [
                e
                for e in message.message_history
                if e.agent.id and e.agent.id.startswith("upa-") and e.processor != "forward_message_to_user"
            ]
            assert asked[-1].agent.id == UserProxyAgent.get_user_agent_id(USER)
            assert asked[-1].origin == wrapper_id.to_int()
