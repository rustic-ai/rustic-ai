"""A barrier with a deadline, in a live guild."""

import time
from typing import Any, Callable, Optional

from opentelemetry.sdk.trace import TracerProvider
from pydantic import ValidationError
import pytest
import shortuuid

from rustic_ai.core.agents.commons.message_formats import ErrorMessage
from rustic_ai.core.agents.eip import aggregating_agent
from rustic_ai.core.agents.eip.aggregating_agent import (
    AggregatedMessages,
    AggregatingAgent,
    AggregatorConf,
)
from rustic_ai.core.agents.testutils import ProbeAgent
from rustic_ai.core.guild import Agent, agent
from rustic_ai.core.guild.agent import ProcessContext
from rustic_ai.core.guild.agent_ext.mixins import telemetry
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder, GuildHelper
from rustic_ai.core.guild.dsl import GuildTopics
from rustic_ai.core.messaging.core.message import (
    GuildStackEntry,
    Message,
    RoutingRule,
    RoutingSlip,
)
from rustic_ai.core.state.models import (
    StateFetchRequest,
    StateOwner,
    StateUpdateResponse,
)
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.json_utils import JsonDict

ERROR = get_qualified_class_name(ErrorMessage)


class Worker(Agent):
    """Passes each result on, in the session of its request, as if the request came from another guild."""

    @agent.processor(JsonDict)
    def work(self, ctx: agent.ProcessContext[JsonDict]) -> None:
        ctx.update_context({"asked_by": ctx.payload["request"]})
        ctx._origin_message.origin_guild_stack = [
            GuildStackEntry(guild_id="asker", saga_id=str(ctx.payload["request"]))
        ]
        ctx.send_dict(ctx.payload, format="result")


def wait_until(condition: Callable[[], Any], timeout: float = 10.0) -> bool:
    limit = time.monotonic() + timeout
    while time.monotonic() < limit:
        if condition():
            return True
        time.sleep(0.02)
    return bool(condition())


def settle(seconds: float = 0.4) -> None:
    """Time for a message that must not come."""
    time.sleep(seconds)


def barrier(deadline: Optional[float], count: int = 2, tagged: bool = False, **properties: Any):
    conf: dict[str, Any] = {
        "correlation_id_path": "request",
        "aggregator": {"aggregation_check": "count", "count": count},
        "deadline_seconds": deadline,
    }
    spec = (
        AgentBuilder(AggregatingAgent)
        .set_id("barrier")
        .set_name("barrier")
        .set_description("Waits")
        .set_properties(AggregatorConf.model_validate(conf | properties))
        .add_additional_topic("results")
        .listen_to_default_topic(False)
        .build_spec()
    )
    return spec.model_copy(update={"act_only_when_tagged": tagged})


def routes(tagged: bool = False) -> RoutingSlip:
    to_barrier: dict = {"topics": "results"}
    if tagged:
        to_barrier["recipient_list"] = [{"id": "barrier", "name": "barrier"}]
    steps: list[dict[str, Any]] = [
        {"agent": {"name": "worker"}, "destination": to_barrier},
        {
            "agent": {"name": "barrier"},
            "method_name": "update_local_state_on_update",
            "destination": {"topics": "user"},
        },
    ]
    return RoutingSlip(steps=[RoutingRule.model_validate(step | {"route_times": -1}) for step in steps])


class Live:
    def __init__(self, guild):
        self.guild = guild
        probe = AgentBuilder(ProbeAgent).set_id("probe").set_name("Probe").set_description("Probe")
        for topic in ("user", GuildTopics.ERROR_TOPIC):
            probe.add_additional_topic(topic)
        self.probe = guild._add_local_agent(probe.listen_to_default_topic(False).build_spec())

    def agent(self, agent_id: str):
        return self.guild.execution_engine.agent_tracker.get_agent_wrapper(self.guild.id, agent_id).agent

    @property
    def manager(self):
        return self.agent(GuildHelper.get_manager_agent_id(self.guild.id))

    def result(self, n: int, request: str = "r1") -> None:
        self.probe.publish_dict_with_guild_route("work", {"request": request, "n": n}, format="question")

    def answers(self) -> list[Message]:
        return [m for m in self.probe.get_messages() if m.topic_published_to == "user" and m.format != ERROR]

    def told(self) -> list[tuple]:
        """Each answer as its request, results and whether it is complete."""
        return [
            (m.payload["correlation_id"], [r["data"]["n"] for r in m.payload["messages"]], m.payload["complete"])
            for m in self.answers()
        ]

    def state(self) -> dict:
        request = StateFetchRequest(state_owner=StateOwner.AGENT, guild_id=self.guild.id, agent_id="barrier")
        return self.manager.state_manager.get_state(request).state

    def waits_for(self, *requests: str) -> bool:
        return set(self.state().get("aggregations") or {}) == set(requests)

    def stop_barrier(self):
        spec = self.agent("barrier").agent_spec
        self.manager.guild.remove_agent("barrier")
        return spec

    def restart_barrier(self, spec=None) -> None:
        self.manager.guild._add_local_agent(spec or self.stop_barrier())


@pytest.fixture(autouse=True)
def short_waits(monkeypatch):
    monkeypatch.setattr(aggregating_agent, "RESTART_GRACE_SECONDS", 0.3)
    monkeypatch.setattr(aggregating_agent, "RETRY_SECONDS", 0.5)


@pytest.fixture
def start(database):
    guilds = []

    def _start(spec, tagged: bool = False, guild_id: Optional[str] = None, slip=None, **properties: Any) -> Live:
        worker = AgentBuilder(Worker).set_id("worker").set_name("worker").set_description("Works")
        builder = GuildBuilder(guild_id or f"deadline_{shortuuid.uuid()}", "Deadline", "Waits, but not for ever")
        for name, value in properties.items():
            builder.set_property(name, value)
        builder.add_agent_spec(worker.add_additional_topic("work").listen_to_default_topic(False).build_spec())
        guild = builder.add_agent_spec(spec).set_routes(slip or routes(tagged)).bootstrap(database, "test_org")
        guilds.append(guild)
        return Live(guild)

    yield _start
    for guild in guilds:
        guild.shutdown()


@pytest.mark.parametrize("tagged", [False, True])
@pytest.mark.parametrize("collector", [{"collector_type": "list"}, {"collector_type": "dict", "key_field": "n"}])
def test_what_there_is_is_sent_when_the_deadline_passes(start, collector, tagged):
    live = start(barrier(0.5, tagged=tagged, collector=collector), tagged)
    asked = time.time()
    live.result(1)
    assert wait_until(live.answers)
    assert time.time() - asked >= 0.5
    settle()
    assert live.told() == [("r1", [1], False)]


def test_the_result_belongs_to_its_request(start):
    """Two requests pass their deadlines together, and nothing of one is in the other's result."""
    live = start(barrier(0.5))
    live.result(1, "r1")
    live.result(1, "r2")
    assert wait_until(lambda: len(live.answers()) == 2)
    questions = {m.payload["request"]: m for m in live.probe.get_messages() if m.format == "question"}
    for answer in live.answers():
        request = answer.payload["correlation_id"]
        assert answer.session_state["asked_by"] == request
        assert [entry.saga_id for entry in answer.origin_guild_stack] == [request]
        assert [entry.processor for entry in answer.message_history] == ["work", "update_local_state_on_update"]
        if request in questions:
            assert answer.thread[0] == questions[request].thread[0]
    first, second = live.answers()
    assert first.thread[0] != second.thread[0]


def test_all_results_in_time_are_complete_and_the_deadline_sends_nothing_more(start):
    live = start(barrier(0.6))
    live.result(1)
    live.result(2)
    assert wait_until(live.answers)
    [answer] = live.answers()
    assert answer.session_state["asked_by"] == "r1" and answer.origin_guild_stack[0].saga_id == "r1"
    settle(0.9)
    assert live.told() == [("r1", [1, 2], True)]


def test_later_results_do_not_extend_the_deadline(start):
    live = start(barrier(0.8, count=9))
    asked = time.time()
    for n in range(4):
        live.result(n)
        time.sleep(0.15)
    assert wait_until(live.answers)
    assert time.time() - asked < 1.3
    assert live.told() == [("r1", [0, 1, 2, 3], False)]


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("complete", [False, True])
def test_a_late_result_is_dropped(start, restart, complete):
    live = start(barrier(0.4))
    live.result(1)
    if complete:
        live.result(2)
    assert wait_until(live.answers)
    assert wait_until(lambda: live.waits_for())
    if restart:
        live.restart_barrier()
    live.result(3)
    live.result(4)
    settle(0.8)
    assert len(live.answers()) == 1
    assert live.waits_for() and not live.state().get("aggregation_turns"), "nothing is left behind"


def test_a_restart_keeps_the_deadline(start):
    live = start(barrier(1.0))
    asked = time.time()
    live.result(1)
    assert wait_until(lambda: live.waits_for("r1"))
    live.restart_barrier()
    settle(0.2)
    assert live.answers() == []
    assert wait_until(live.answers)
    assert 1.0 <= time.time() - asked < 1.6
    [answer] = live.answers()
    assert answer.session_state["asked_by"] == "r1" and answer.origin_guild_stack[0].saga_id == "r1"
    settle()
    assert live.told() == [("r1", [1], False)]


def test_a_deadline_that_passed_while_it_was_down_fires_soon_after(start):
    live = start(barrier(0.5))
    live.result(1)
    assert wait_until(lambda: live.waits_for("r1"))
    spec = live.stop_barrier()
    time.sleep(0.7)
    assert live.answers() == []
    live.restart_barrier(spec)
    assert wait_until(live.answers, timeout=2)
    settle()
    assert live.told() == [("r1", [1], False)]


def test_a_request_completes_after_a_restart(start):
    live = start(barrier(5.0))
    live.result(1)
    assert wait_until(lambda: live.waits_for("r1"))
    live.restart_barrier()
    live.result(2)
    assert wait_until(live.answers)
    assert live.told() == [("r1", [1, 2], True)]


def test_the_whole_guild_restarts(start, tmp_path):
    """Its state is on disk, as in Forge, and the new process has nothing in memory."""
    state = {
        "state_manager": "rustic_ai.core.state.manager.diskcache_state_manager.DiskCacheStateManager",
        "state_manager_config": {"cache_dir": str(tmp_path)},
    }
    guild_id = f"deadline_{shortuuid.uuid()}"
    live = start(barrier(1.0), guild_id=guild_id, **state)
    live.result(1)
    assert wait_until(lambda: live.waits_for("r1"))
    live.guild.shutdown()

    again = start(barrier(1.0), guild_id=guild_id, **state)
    assert wait_until(again.answers)
    settle()
    assert again.told() == [("r1", [1], False)]


def test_each_request_has_its_own_deadline(start):
    live = start(barrier(0.6))
    live.result(1, "r1")
    time.sleep(0.4)
    live.result(1, "r2")
    assert wait_until(live.answers)
    assert live.told() == [("r1", [1], False)]
    live.result(2, "r2")
    assert wait_until(lambda: len(live.answers()) == 2)
    settle(0.8)
    assert live.told() == [("r1", [1], False), ("r2", [1, 2], True)]


def test_a_condition_that_fails_still_has_its_deadline(start):
    condition = {"aggregation_check": "jsonata", "expression": "$uppercas('x')"}
    live = start(barrier(0.4, aggregator=condition))
    live.result(1)
    assert wait_until(live.answers)
    assert live.told() == [("r1", [1], False)]
    errors = [m for m in live.probe.get_messages() if m.format == ERROR]
    assert [m.payload["error_type"] for m in errors] == ["CONDITION_FAILED"]


def test_a_request_saved_before_the_barrier_had_a_deadline(start):
    live = start(barrier(None))
    live.result(1)
    assert wait_until(lambda: live.waits_for("r1"))
    assert "received" not in live.state()["aggregation_turns"]["r1"]
    live.stop_barrier()
    live.restart_barrier(barrier(0.5))
    assert wait_until(live.answers)
    assert live.told() == [("r1", [1], False)]
    assert live.answers()[0].session_state["asked_by"] == "r1"


def test_old_records_are_forgotten(start, monkeypatch):
    monkeypatch.setattr(aggregating_agent, "FINISHED_RETENTION_SECONDS", 0.3)
    live = start(barrier(5.0, count=1))
    live.result(1, "r1")
    assert wait_until(lambda: "r1" in live.state().get("aggregation_finished", {}))
    time.sleep(0.4)
    live.result(1, "r2")
    assert wait_until(lambda: set(live.state()["aggregation_finished"]) == {"r2"})
    assert live.agent("barrier")._processed_correlations == {"r2"}


def test_without_a_deadline_nothing_else_is_kept(start):
    live = start(barrier(None))
    live.result(1)
    assert wait_until(lambda: live.waits_for("r1"))
    settle()
    assert live.answers() == [] and live.agent("barrier")._timer is None
    live.result(2)
    assert wait_until(live.answers)
    assert live.told() == [("r1", [1, 2], True)]
    assert wait_until(lambda: live.waits_for())
    assert "aggregation_finished" not in live.state()


@pytest.mark.parametrize("seconds", [0, -1, float("inf"), float("nan")])
def test_a_deadline_is_a_positive_time(seconds):
    with pytest.raises(ValidationError):
        AggregatorConf(deadline_seconds=seconds)


def fails_once(function: Callable) -> Callable:
    calls: list[int] = []

    def wrapper(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("The bus is down")
        return function(*args, **kwargs)

    return wrapper


def test_a_result_that_could_not_be_sent_is_sent_later(start, monkeypatch):
    live = start(barrier(0.6))
    live.result(1, "r1")
    live.result(1, "r2")
    assert wait_until(lambda: live.waits_for("r1", "r2"))
    send = ProcessContext.send
    failing = fails_once(send)
    monkeypatch.setattr(
        ProcessContext,
        "send",
        lambda ctx, payload, *args, **kwargs: (failing if isinstance(payload, AggregatedMessages) else send)(
            ctx, payload, *args, **kwargs
        ),
    )
    assert wait_until(lambda: len(live.answers()) == 2)
    settle(0.8)
    assert sorted(live.told()) == [("r1", [1], False), ("r2", [1], False)]
    assert live.waits_for()


def test_a_request_that_could_not_be_removed_is_removed_later(start, monkeypatch):
    live = start(barrier(0.6))
    live.result(1)
    assert wait_until(lambda: live.waits_for("r1"))
    monkeypatch.setattr(AggregatingAgent, "update_state", fails_once(AggregatingAgent.update_state))
    assert wait_until(live.answers)
    assert wait_until(lambda: live.waits_for())
    settle()
    assert live.told() == [("r1", [1], False)]
    assert "r1" in live.state()["aggregation_finished"]


def test_a_tick_that_could_not_be_posted_is_posted_later(start, monkeypatch):
    live = start(barrier(0.6))
    live.result(1)
    assert wait_until(lambda: live.waits_for("r1"))
    agent_ = live.agent("barrier")
    monkeypatch.setattr(agent_, "_send_to_self", fails_once(agent_._send_to_self))
    assert wait_until(live.answers)
    assert live.told() == [("r1", [1], False)]


def test_a_part_of_another_agents_state_is_not_the_barriers(start):
    live = start(barrier(0.8))
    live.result(1)
    assert wait_until(lambda: live.waits_for("r1"))
    request = StateFetchRequest(
        state_owner=StateOwner.AGENT, guild_id=live.guild.id, agent_id="worker", state_path="anything"
    )
    live.probe.publish(GuildTopics.STATE_TOPIC, request)
    assert wait_until(live.answers)
    assert live.told() == [("r1", [1], False)]


def test_an_old_update_after_a_restart_is_not_the_current_state(start, monkeypatch):
    """A broker can deliver updates again that the barrier had read, before the saved state it asks for arrives."""
    live = start(barrier(0.4))
    live.result(1)
    assert wait_until(lambda: live.waits_for("r1"))
    old = StateUpdateResponse(
        state_owner=StateOwner.AGENT,
        guild_id=live.guild.id,
        agent_id="barrier",
        state=live.state(),
        timestamp=0,
        version=1,
    )
    assert wait_until(live.answers)
    assert wait_until(lambda: live.waits_for())
    spec = live.stop_barrier()

    monkeypatch.setattr(aggregating_agent, "RETRY_SECONDS", 1.0)
    ask = AggregatingAgent.request_state
    asked: list = []
    monkeypatch.setattr(
        AggregatingAgent, "request_state", lambda self, ctx: ask(self, ctx) if asked else asked.append(1)
    )
    live.restart_barrier(spec)
    assert wait_until(lambda: asked)
    live.probe.publish(GuildTopics.STATE_TOPIC, old)
    settle(0.6)
    assert len(live.answers()) == 1
    assert wait_until(lambda: live.agent("barrier")._loaded_at is not None)
    settle(0.6)
    assert live.told() == [("r1", [1], False)]


@pytest.mark.parametrize("count", [1, 2])
def test_a_route_sees_the_same_origin_either_way(start, count):
    slip = routes()
    slip.steps[1] = RoutingRule.model_validate(
        {
            "agent": {"name": "barrier"},
            "origin_filter": {
                "origin_message_format": get_qualified_class_name(StateUpdateResponse),
                "origin_topic": GuildTopics.STATE_TOPIC,
            },
            "destination": {"topics": "user"},
            "route_times": -1,
        }
    )
    live = start(barrier(0.5), slip=slip)
    for n in range(count):
        live.result(n)
    assert wait_until(live.answers)
    assert live.told() == [("r1", list(range(count)), count == 2)]


@pytest.mark.parametrize("count", [1, 2])
def test_the_result_stays_in_the_trace_of_its_request(start, monkeypatch, count):
    monkeypatch.setattr(telemetry, "OTEL_TRACER", TracerProvider().get_tracer("test"))
    live = start(barrier(0.5))
    live.result(1)
    assert wait_until(lambda: live.waits_for("r1"))
    trace_id = live.state()["aggregation_turns"]["r1"]["traceparent"].split("-")[1]
    if count == 2:
        live.result(2)
    assert wait_until(live.answers)
    assert live.answers()[0].traceparent.split("-")[1] == trace_id


def test_only_so_many_records_are_kept(start, monkeypatch):
    monkeypatch.setattr(aggregating_agent, "FINISHED_LIMIT", 2)
    live = start(barrier(5.0, count=1))
    for n in range(4):
        live.result(1, f"r{n}")
        assert wait_until(lambda: f"r{n}" in live.state().get("aggregation_finished", {}))
    assert set(live.state()["aggregation_finished"]) == {"r2", "r3"}
