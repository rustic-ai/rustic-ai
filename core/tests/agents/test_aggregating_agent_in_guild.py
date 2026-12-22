"""AggregatingAgent in a running guild, where the guild manager applies its state updates.

The unit tests in test_aggregating_agent.py replace update_state with a mock, so they can't see what the updates do
to the stored state. The strict xfail tests reproduce known issues: when one is fixed its test fails as an unexpected
pass, and the marker comes off.
"""

import time
from typing import Any, Callable

import pytest
import shortuuid

from rustic_ai.core.agents.eip.aggregating_agent import (
    AggregatedMessages,
    AggregatingAgent,
    AggregatorConf,
    CorrelationLocation,
    CountingAggregator,
    DictCollector,
    FormatCountAggregator,
    FormatWithCount,
    ListCollector,
    TypeCollector,
)
from rustic_ai.core.agents.testutils import ProbeAgent
from rustic_ai.core.guild import Agent, agent
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder, RouteBuilder
from rustic_ai.core.messaging.core.message import (
    AgentTag,
    Message,
    RoutingSlip,
)
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.json_utils import JsonDict

RESULTS = "results"
WORK = "work"
ANSWERS = "default_topic"
RESULT_FORMAT = "test.CheckResult"
AGGREGATED = get_qualified_class_name(AggregatedMessages)

LAST_ROUND = 5


class RoundsAgent(Agent):
    """Answers each round with the next one, and stops by itself at LAST_ROUND so that no test loops for ever."""

    @agent.processor(JsonDict)
    def next_round(self, ctx: agent.ProcessContext[JsonDict]) -> None:
        if ctx.payload["round"] < LAST_ROUND:
            ctx.send_dict({"round": ctx.payload["round"] + 1}, format=RESULT_FORMAT)


def wait_until(condition: Callable[[], bool], timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


def barrier(agent_id: str, **config: Any):
    conf = AggregatorConf(correlation_location=CorrelationLocation.PAYLOAD, correlation_id_path="request", **config)
    return (
        AgentBuilder(AggregatingAgent)
        .set_id(agent_id)
        .set_name(agent_id)
        .set_description(agent_id)
        .set_properties(conf)
        .add_additional_topic(RESULTS)
        .listen_to_default_topic(False)
        .build_spec()
    )


@pytest.fixture
def start_guild(database):
    """Starts a guild with these agents and routes, and returns a probe that hears its topics."""
    guilds = []

    def start(agents, routes=None) -> ProbeAgent:
        builder = GuildBuilder(f"barrier_guild_{shortuuid.uuid()}", "Barrier Guild", "Waits for results")
        for spec in agents:
            builder.add_agent_spec(spec)
        if routes:
            builder.set_routes(RoutingSlip(steps=routes))
        guild = builder.bootstrap(database, "test_org")
        guilds.append(guild)
        return guild._add_local_agent(
            AgentBuilder(ProbeAgent)
            .set_id("probe")
            .set_name("Probe")
            .set_description("Probe")
            .add_additional_topic(WORK)
            .build_spec()
        )

    yield start
    for guild in guilds:
        guild.shutdown()


def answers(probe: ProbeAgent, agent_id: str) -> list[Message]:
    return [m for m in probe.get_messages() if m.sender.id == agent_id and m.format == AGGREGATED]


def send_results(probe: ProbeAgent, *checks: str) -> None:
    for check in checks:
        probe.publish_dict(topic=RESULTS, payload={"request": "r1", "check": check}, format=RESULT_FORMAT)


def checks_in(answer: Message) -> list[str]:
    return sorted(entry["data"]["check"] for entry in answer.payload["messages"])


class TestBarrierCompletes:
    """
    Each case runs beside a control barrier that is known to work. Once the control has answered, every result has been
    delivered and the manager is applying state, so a barrier that stays silent is at fault itself.
    """

    @pytest.mark.parametrize(
        "config",
        [
            pytest.param(
                {"collector": ListCollector(), "aggregator": CountingAggregator(count=2)},
                id="list",
                marks=pytest.mark.xfail(
                    strict=True,
                    raises=AssertionError,
                    reason="Appending at '/-' to state that starts as an object stores {'-': latest}, not a list",
                ),
            ),
            pytest.param(
                {"aggregator": CountingAggregator(count=2)},
                id="default_collector",
                marks=pytest.mark.xfail(
                    strict=True, raises=AssertionError, reason="The default collector is ListCollector, as above"
                ),
            ),
            pytest.param(
                {"collector": TypeCollector(), "aggregator": CountingAggregator(count=2)},
                id="type",
                marks=pytest.mark.xfail(
                    strict=True, raises=AssertionError, reason="TypeCollector appends at '/<type>/-', as ListCollector"
                ),
            ),
            pytest.param(
                {
                    "collector": DictCollector(key_field="check"),
                    "aggregator": FormatCountAggregator(formats=[FormatWithCount(format=RESULT_FORMAT, count=2)]),
                },
                id="format_count",
                marks=pytest.mark.xfail(
                    strict=True,
                    raises=AssertionError,
                    reason="FormatCountAggregator reads 'format', but collected messages hold their format as 'type'",
                ),
            ),
        ],
    )
    def test_barrier_answers_once_with_every_result(self, start_guild, config):
        control = barrier("control", collector=DictCollector(key_field="check"), aggregator=CountingAggregator(count=2))
        probe = start_guild([control, barrier("subject", **config)])

        send_results(probe, "length", "shouting")

        if not wait_until(lambda: bool(answers(probe, "control"))):
            pytest.fail("the control barrier didn't answer, so this run says nothing", pytrace=False)
        assert checks_in(answers(probe, "control")[0]) == ["length", "shouting"]

        wait_until(lambda: bool(answers(probe, "subject")), timeout=2)
        assert [checks_in(answer) for answer in answers(probe, "subject")] == [["length", "shouting"]]


def test_barrier_stays_silent_when_a_branch_never_reports(start_guild):
    """
    Today's behaviour, not the wanted one: there is no timeout, and nothing tells the guild that a branch is missing.
    Once a barrier can have a deadline, add a test for it beside this one.
    """
    probe = start_guild(
        [
            barrier("waiting", collector=DictCollector(key_field="check"), aggregator=CountingAggregator(count=2)),
            barrier("control", collector=DictCollector(key_field="check"), aggregator=CountingAggregator(count=1)),
        ]
    )

    send_results(probe, "length")

    assert wait_until(lambda: bool(answers(probe, "control")))
    time.sleep(1)
    assert answers(probe, "waiting") == []


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="A barrier sends its result with a fresh copy of the guild's routes, so route_times starts again",
)
def test_route_times_bounds_a_loop_through_a_barrier(start_guild):
    """The worker's one route may fire once per request, so the barrier should hand back one round."""
    worker = AgentTag(id="worker", name="Worker")
    collector = AgentTag(id="collector", name="Collector")
    probe = start_guild(
        [
            AgentBuilder(RoundsAgent)
            .set_id("worker")
            .set_name("Worker")
            .set_description("Answers with the next round")
            .add_additional_topic(WORK)
            .listen_to_default_topic(False)
            .build_spec(),
            AgentBuilder(AggregatingAgent)
            .set_id("collector")
            .set_name("Collector")
            .set_description("Passes each round on")
            .set_properties(
                AggregatorConf(
                    correlation_id_path="round",
                    collector=DictCollector(key_field="round"),
                    aggregator=CountingAggregator(count=1),
                )
            )
            .add_additional_topic(RESULTS)
            .listen_to_default_topic(False)
            .build_spec(),
        ],
        routes=[
            RouteBuilder(worker).set_destination_topics(RESULTS).set_route_times(1).build(),
            RouteBuilder(collector)
            .set_destination_topics(WORK)
            .set_route_times(1)
            .set_functional_transformer(f'{{"format": "{RESULT_FORMAT}", "payload": $.payload.messages[0].data}}')
            .build(),
        ],
    )

    def rounds_from_barrier() -> list[int]:
        return [m.payload["round"] for m in probe.get_messages() if m.sender.id == "collector"]

    probe.publish_dict_with_guild_route(topic=WORK, payload={"round": 1}, format=RESULT_FORMAT)

    if not wait_until(lambda: bool(rounds_from_barrier())):
        pytest.fail("the first round never came back, so this run says nothing", pytrace=False)
    wait_until(lambda: LAST_ROUND in rounds_from_barrier(), timeout=3)
    assert rounds_from_barrier() == [2]
