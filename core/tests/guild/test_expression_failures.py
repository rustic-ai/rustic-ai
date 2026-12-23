"""An expression that fails in a running guild: what still arrives, and who hears of the failure."""

import logging
import time
from typing import Any, Callable

import pytest
import shortuuid

from rustic_ai.core.agents.commons.message_formats import ErrorMessage
from rustic_ai.core.agents.eip.aggregating_agent import (
    AggregatingAgent,
    AggregatorConf,
    CorrelationLocation,
    DictCollector,
    JsonataAggregator,
)
from rustic_ai.core.agents.eip.basic_wiring_agent import BasicWiringAgent
from rustic_ai.core.agents.system import launch_mixin
from rustic_ai.core.agents.system.guild_manager_agent import GuildManagerAgent
from rustic_ai.core.agents.testutils import ProbeAgent
from rustic_ai.core.guild import Agent, agent
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder, GuildHelper
from rustic_ai.core.guild.dsl import GuildTopics, JSONataPredicate
from rustic_ai.core.guild.g2g import (
    EnvoyAgent,
    EnvoyAgentProps,
    GatewayAgent,
    GatewayAgentProps,
)
from rustic_ai.core.messaging.core.message import Message, RoutingRule, RoutingSlip
from rustic_ai.core.state.models import StateFetchRequest, StateOwner
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.json_utils import JsonDict

ERROR = get_qualified_class_name(ErrorMessage)
FAILS = "$uppercas('x')"
SECRET = "my-secret"


class Answerer(Agent):
    @agent.processor(JsonDict)
    def answer(self, ctx: agent.ProcessContext[JsonDict]) -> None:
        ctx.send_dict({"text": SECRET}, format="answer")


class Recoverer(Agent):
    @agent.processor(JsonDict)
    def answer(self, ctx: agent.ProcessContext[JsonDict]) -> None:
        try:
            ctx.send_dict({"text": SECRET}, format="answer")
        except RuntimeError:
            ctx.send_dict({"text": "sorry"}, format="apology")


def wait_until(condition: Callable[[], Any], timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return bool(condition())


def an_agent(agent_class, name: str, topic: str, properties: Any = None, **settings: Any):
    builder = AgentBuilder(agent_class).set_id(name).set_name(name).set_description(name)
    if properties:
        builder.set_properties(properties)
    built = builder.add_additional_topic(topic).listen_to_default_topic(False).build_spec()
    return built.model_copy(update=settings)


def route(name: str = "answerer", message_format: str = "answer", to: str = "user", **fields: Any) -> RoutingRule:
    settings: dict[str, Any] = {
        "agent": {"name": name},
        "message_format": message_format,
        "destination": {"topics": to},
        "route_times": -1,
    }
    return RoutingRule.model_validate(settings | fields)


def handler(expression: str) -> dict:
    return {"transformer": {"style": "content_based_router", "handler": expression}}


class Heard:
    def __init__(self, probe: ProbeAgent, manager: GuildManagerAgent):
        self.probe = probe
        self.manager = manager

    def ask(self, topic: str = "ask") -> None:
        self.probe.publish_dict_with_guild_route(topic, {"q": 1}, format="question")

    def on(self, topic: str) -> list[Message]:
        return [m for m in self.probe.get_messages() if m.topic_published_to == topic]

    def errors(self, topic: str = GuildTopics.ERROR_TOPIC) -> list[str]:
        return [m.payload["error_type"] for m in self.on(topic) if m.format == ERROR]


@pytest.fixture
def start(database):
    guilds = []

    def _start(agents: list, *routes: RoutingRule) -> Heard:
        builder = GuildBuilder(f"failures_{shortuuid.uuid()}", "Failures", "Expressions that fail")
        for spec in agents:
            builder.add_agent_spec(spec)
        guild = builder.set_routes(RoutingSlip(steps=list(routes))).bootstrap(database, "test_org")
        guilds.append(guild)
        probe = AgentBuilder(ProbeAgent).set_id("probe").set_name("Probe").set_description("Probe")
        for topic in ("user", "other", GuildTopics.ERROR_TOPIC):
            probe.add_additional_topic(topic)
        manager = guild.execution_engine.agent_tracker.get_agent_wrapper(
            guild.id, GuildHelper.get_manager_agent_id(guild.id)
        ).agent
        return Heard(guild._add_local_agent(probe.listen_to_default_topic(False).build_spec()), manager)

    yield _start
    for guild in guilds:
        guild.shutdown()


ANSWERER = an_agent(Answerer, "answerer", "ask")
ERROR_ROUTE = route(message_format=ERROR, process_status="error")


def recorded_problems(heard: Heard) -> list[dict]:
    manager = heard.manager
    request = StateFetchRequest(state_owner=StateOwner.GUILD, guild_id=manager.guild_id)
    return manager.state_manager.get_state(request).state["spec_check"]["problems"]


def settle() -> None:
    """Time for a message that must not come."""
    time.sleep(0.5)


class TestRouting:
    def test_a_routing_failure_reaches_the_guilds_routes(self, start):
        heard = start([ANSWERER], route(**handler(FAILS)), ERROR_ROUTE)
        heard.ask()
        assert wait_until(lambda: heard.errors() and heard.errors("user"))
        settle()
        assert heard.errors() == heard.errors("user") == ["ROUTE_FAILED"]
        [told] = heard.on("user")
        assert told.is_error_message and told.process_status == "error"
        assert "answerer.answer" in told.payload["error_message"]

    @pytest.mark.parametrize("expression", ["text", FAILS])
    def test_a_payload_expression_that_makes_no_payload(self, start, expression):
        """One that gives text, not an object, stops neither the other routes nor hides its failure."""
        heard = start([ANSWERER], route(transformer={"expression": expression}), route(to="other"), ERROR_ROUTE)
        heard.ask()
        assert wait_until(lambda: heard.errors() and heard.on("other"))
        settle()
        assert heard.on("user") == [] and heard.errors() == ["ROUTE_FAILED"]
        assert SECRET not in str([m.payload for m in heard.on(GuildTopics.ERROR_TOPIC)])

    def test_a_failure_inside_a_cel_object_reaches_the_guilds_routes(self, start):
        """CEL puts the error into the object it makes, instead of failing."""
        transformer = {"expression_type": "cel", "expression": '{"a": text.missing}'}
        heard = start([ANSWERER], route(transformer=transformer), ERROR_ROUTE)
        heard.ask()
        assert wait_until(lambda: heard.errors() and heard.errors("user"))
        assert heard.errors() == ["ROUTE_FAILED"]

    def test_a_failure_before_a_send_that_raises_is_not_told_of_a_later_one(self, start, monkeypatch):
        """The agent handles the exception and answers another way; that answer has not failed."""
        prepare = agent.ProcessContext._prepare_and_send_message

        def breaks(self, payload, format, new_thread, forwarding, error_message, step, *rest):
            if step.message_format == "answer" and step.destination.topics == "other":
                raise RuntimeError("no connection")
            return prepare(self, payload, format, new_thread, forwarding, error_message, step, *rest)

        monkeypatch.setattr(agent.ProcessContext, "_prepare_and_send_message", breaks)
        reports = []
        report = agent.ProcessContext._report_expression_failures

        def seen(self, failures, delivered, error_message):
            reports.append([f.error_type for f in failures])
            return report(self, failures, delivered, error_message)

        monkeypatch.setattr(agent.ProcessContext, "_report_expression_failures", seen)
        heard = start([an_agent(Recoverer, "answerer", "ask")], route(**handler(FAILS)), route(to="other"))
        heard.ask()
        assert wait_until(lambda: heard.errors())
        settle()
        assert heard.errors() == ["ROUTE_FAILED"]
        assert [r for r in reports if r] == [["ROUTE_FAILED"]]

    def test_another_route_that_delivers_keeps_it_from_the_guilds_routes(self, start):
        heard = start([ANSWERER], route(**handler(FAILS)), route(to="other"), ERROR_ROUTE)
        heard.ask()
        assert wait_until(lambda: heard.errors() and heard.on("other"))
        settle()
        assert heard.on("user") == [] and heard.errors() == ["ROUTE_FAILED"]

    def test_a_transformer_that_gives_nothing_drops_the_message_silently(self, start):
        heard = start([ANSWERER], route(**handler("$.payload.missing")), route(to="other"), ERROR_ROUTE)
        heard.ask()
        assert wait_until(lambda: heard.on("other"))
        settle()
        assert heard.on("user") == [] and heard.errors() == []

    def test_the_error_does_not_quote_the_message(self, start, caplog):
        # The failure's own text does: "could not convert string to float: 'my-secret'".
        with caplog.at_level(logging.ERROR):
            heard = start([ANSWERER], route(**handler('{"payload": {"n": $number($.payload.text)}}')))
            heard.ask()
            assert wait_until(heard.errors)
        assert SECRET not in heard.on(GuildTopics.ERROR_TOPIC)[0].payload["error_message"]
        assert SECRET in caplog.text


@pytest.mark.parametrize("update", ["guild_state_update", "agent_state_update"])
def test_the_answer_still_arrives_when_a_state_update_fails(start, update):
    failing: dict[str, Any] = {update: {"state_update": FAILS}}
    heard = start([ANSWERER], route(**failing), ERROR_ROUTE)
    heard.ask()
    assert wait_until(lambda: heard.errors() and heard.on("user"))
    settle()
    assert [m.payload for m in heard.on("user")] == [{"text": SECRET}]
    assert heard.errors() == ["STATE_UPDATE_FAILED"]


def test_a_failed_predicate_is_reported_on_the_error_topic(start):
    silent = an_agent(Answerer, "silent", "ask", predicates={"answer": JSONataPredicate(expression=FAILS)})
    heard = start([ANSWERER, silent], route(), route("silent", ERROR))
    heard.ask()
    assert wait_until(lambda: heard.errors() and heard.on("user"))
    settle()
    assert [m.format for m in heard.on("user")] == ["answer"] and heard.errors() == ["PREDICATE_FAILED"]


def test_a_failed_barrier_condition_is_reported_once_for_a_request(start):
    barrier = an_agent(AggregatingAgent, "barrier", "results").model_copy(
        update={
            "properties": AggregatorConf(
                correlation_location=CorrelationLocation.PAYLOAD,
                correlation_id_path="request",
                collector=DictCollector(key_field="id"),
                aggregator=JsonataAggregator(expression=FAILS),
            )
        }
    )
    heard = start([barrier], route("barrier", ERROR))
    for request in ("r1", "r2"):
        for result in ("a", "b", "c"):
            message = {"request": request, "id": result}
            heard.probe.publish_dict("results", message, format="result", session_state={"request_id": request})
    assert wait_until(lambda: len(heard.errors()) == 2)
    settle()
    errors = heard.on(GuildTopics.ERROR_TOPIC)
    assert heard.errors() == ["CONDITION_FAILED"] * 2 and heard.on("user") == []
    assert sorted(str((m.session_state or {}).get("request_id")) for m in errors) == ["r1", "r2"]


class TestErrorsNeverCauseErrors:
    def test_a_broken_route_for_errors(self, start):
        heard = start([ANSWERER], route(**handler(FAILS)), route(message_format=ERROR, **handler(FAILS)))
        heard.ask()
        assert wait_until(heard.errors)
        settle()
        assert heard.errors() == ["ROUTE_FAILED"]

    def test_a_wiring_agent_that_sends_errors_on_as_ordinary_messages(self, start):
        """The wiring agent drops is_error_message, so only the mark in the history stops this loop."""
        wire = an_agent(BasicWiringAgent, "wire", "wired")
        heard = start(
            [ANSWERER, wire],
            route(**handler(FAILS)),
            route(message_format=ERROR, to="wired"),
            route("wire", ERROR, to="ask"),
        )
        heard.ask()
        assert wait_until(heard.errors)
        settle()
        assert heard.errors() == ["ROUTE_FAILED"]

    def test_a_predicate_that_fails_on_a_marked_message(self, start):
        """As a gateway passes an error on to another guild: an ordinary message with the history kept."""
        wire = an_agent(BasicWiringAgent, "wire", GuildTopics.ERROR_TOPIC)
        silent = an_agent(Answerer, "silent", "ask", predicates={"answer": JSONataPredicate(expression=FAILS)})
        heard = start([silent, wire], route("wire", ERROR, to="ask"))
        heard.ask()
        assert wait_until(heard.errors)
        settle()
        assert heard.errors() == ["PREDICATE_FAILED"]


def test_an_error_passed_between_two_guilds_by_their_gateways_stays_one_error(database):
    """Each guild sends the other its errors, and each fails on what it gets: only the history mark,
    which gateways keep, ends that."""
    backend: tuple[str, str, dict] = ("rustic_ai.core.messaging.backend", "InMemoryMessagingBackend", {})
    guilds, probes = [], []
    for name in ("first", "second"):
        broken = an_agent(Answerer, "answerer", "ask", predicates={"answer": JSONataPredicate(expression=FAILS)})
        builder = GuildBuilder(f"{name}_{shortuuid.uuid()}", name, "Asks the other").set_messaging(*backend)
        builder.add_agent_spec(broken).add_agent_spec(an_agent(BasicWiringAgent, "wire", GuildTopics.ERROR_TOPIC))
        builder.set_routes(RoutingSlip(steps=[route("wire", ERROR, to="outbound"), route("Gateway", ERROR, to="ask")]))
        guilds.append(builder.bootstrap(database, "test_org"))
    try:
        for guild, other in (guilds, guilds[::-1]):
            gateway = GatewayAgentProps(input_formats=[ERROR], output_formats=[], returned_formats=[])
            envoy = EnvoyAgentProps(target_guild=other.id, formats_to_forward=[ERROR])
            guild._add_local_agent(an_agent(GatewayAgent, "Gateway", "gateway_in", properties=gateway))
            guild._add_local_agent(an_agent(EnvoyAgent, "Envoy", "outbound", properties=envoy))
            probe = AgentBuilder(ProbeAgent).set_id("probe").set_name("Probe").set_description("Probe")
            for topic in ("ask", GuildTopics.ERROR_TOPIC):
                probe.add_additional_topic(topic)
            probes.append(guild._add_local_agent(probe.listen_to_default_topic(False).build_spec()))
        probes[0].publish_dict_with_guild_route("ask", {"q": 1}, format="question")

        def errors(probe, topic):
            return [m for m in probe.get_messages() if m.format == ERROR and m.topic_published_to == topic]

        assert wait_until(lambda: errors(probes[1], "ask")), "the error crosses to the other guild"
        settle()
        assert len(errors(probes[0], GuildTopics.ERROR_TOPIC)) == 1
        assert errors(probes[1], GuildTopics.ERROR_TOPIC) == []
    finally:
        for guild in guilds:
            guild.shutdown()


def test_a_guild_with_mistakes_opens_and_warns(start, caplog):
    with caplog.at_level(logging.WARNING):
        heard = start([ANSWERER], route(), route("nobody"))
        heard.ask()
        assert wait_until(lambda: heard.on("user"))
    assert "no agent in the guild has name 'nobody'" in caplog.text
    assert [p["path"] for p in recorded_problems(heard)] == ["routes.steps[1].agent"]


def test_a_guild_without_mistakes_records_none(start):
    assert recorded_problems(start([ANSWERER], route())) == []


def test_a_check_that_fails_does_not_stop_the_guild(start, monkeypatch):
    monkeypatch.setattr(launch_mixin, "SpecCheck", None)
    heard = start([ANSWERER], route())
    heard.ask()
    assert wait_until(lambda: heard.on("user"))
