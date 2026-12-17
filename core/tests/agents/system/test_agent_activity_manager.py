"""The guild manager's activity map (launch-verdicts-and-agent-status.md, "How the manager publishes it").

Agents send ``AgentActivity`` to the manager's inbox; the manager keys it by sender, keeps the map,
publishes ``AgentActivityUpdate`` on ``guild_activity_topic`` at the end of a 500 ms window when the
map changed, puts the map in every health report, and checks the guild's health itself.
"""

import os
import time
from typing import Callable, List, Optional
import uuid

from pydantic import BaseModel
import pytest

from rustic_ai.core import GuildTopics, Message, MessagingConfig, Priority
from rustic_ai.core.agents.system.guild_manager_agent import GuildManagerAgent
from rustic_ai.core.agents.system.launch_mixin import GuildHealthCheckTick
from rustic_ai.core.agents.testutils import EchoAgent
from rustic_ai.core.agents.testutils.probe_agent import EssentialProbeAgent, ProbeAgent
from rustic_ai.core.agents.utils.user_proxy_agent import UserProxyAgent
from rustic_ai.core.guild import Agent, AgentSpec
from rustic_ai.core.guild.agent import ProcessContext, processor
from rustic_ai.core.guild.agent_ext.mixins.health import (
    AgentActivity,
    AgentActivityKind,
    AgentActivityUpdate,
    AgentsHealthReport,
    HealthCheckRequest,
    HealthConstants,
    Heartbeat,
    HeartbeatStatus,
)
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder, GuildHelper
from rustic_ai.core.guild.dsl import BaseAgentProps
from rustic_ai.core.guild.execution.sync.sync_exec_engine import SyncExecutionEngine
from rustic_ai.core.guild.guild import Guild
from rustic_ai.core.messaging.core.message import AgentTag
from rustic_ai.core.state.models import StateFetchRequest, StateOwner
from rustic_ai.core.utils import GemstoneGenerator
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.json_utils import JsonDict
from rustic_ai.core.utils.utc_time import utc_now

# -- helpers -------------------------------------------------------------------------------------


class Counter(Agent[BaseAgentProps]):
    """Takes every message and sends nothing."""

    @processor(JsonDict)
    def count(self, ctx: ProcessContext[JsonDict]) -> None:
        pass


def _wait_for(predicate: Callable[[], bool], timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _messages_of(probe, model: type[BaseModel]) -> List[Message]:
    name = get_qualified_class_name(model)
    return [m for m in probe.get_messages() if m.format == name]


def _builder(*agent_ids: str) -> GuildBuilder:
    messaging = MessagingConfig(
        backend_module="rustic_ai.core.messaging.backend",
        backend_class="InMemoryMessagingBackend",
        backend_config={},
    )
    builder = GuildBuilder("activity-" + uuid.uuid4().hex[:10], "Activity", "Activity tests")
    builder.set_messaging(messaging.backend_module, messaging.backend_class, messaging.backend_config)
    builder.set_property("execution_engine", SyncExecutionEngine.get_qualified_class_name())
    for agent_id in agent_ids:
        # One echo only: two would answer each other for ever.
        builder.add_agent_spec(_spec(EchoAgent if agent_id == "echo" else Counter, agent_id))
    return builder


def _spec(cls, agent_id: str) -> AgentSpec:
    return AgentBuilder(cls).set_id(agent_id).set_name(agent_id).set_description(agent_id).build_spec()


def _manager(guild: Guild) -> GuildManagerAgent:
    wrapper = guild.execution_engine.agent_tracker.get_agent_wrapper(
        guild.id, GuildHelper.get_manager_agent_id(guild.id)
    )
    assert _wait_for(lambda: getattr(wrapper.agent, "guild", None) is not None)
    return wrapper.agent


def _probe(guild: Guild, agent_id: str, *topics: str, essential: bool = False):
    builder = AgentBuilder(EssentialProbeAgent if essential else ProbeAgent).set_id(agent_id).set_name(agent_id)
    builder = builder.set_description("probe")
    for topic in topics:
        builder = builder.add_additional_topic(topic)
    return guild._add_local_agent(builder.build_spec())


class _Sender:
    """Sends what an agent would send the manager, from the agent's own id generator."""

    def __init__(self, manager: GuildManagerAgent, agent_id: str):
        self.manager = manager
        self.tag = AgentTag(id=agent_id, name=agent_id)
        self.generator = GemstoneGenerator(7)

    def _deliver(self, topic: str, payload: BaseModel, msg_id: Optional[int] = None) -> Message:
        message = Message(
            id_obj=(
                self.generator.get_id(Priority.HIGH) if msg_id is None else GemstoneGenerator(7).get_id_from_int(msg_id)
            ),
            topics=topic,
            sender=self.tag,
            format=get_qualified_class_name(type(payload)),
            payload=payload.model_dump(mode="json"),
        )
        message.topic_published_to = topic
        self.manager._on_message(message)
        return message

    def activity(self, kind: str, reason: Optional[str] = None, launch_id: Optional[str] = None, **kw) -> Message:
        payload = AgentActivity.model_validate({"kind": kind, "reason": reason, "launch_id": launch_id})
        return self._deliver(self.manager._inbox, payload, **kw)

    def raw_activity(self, data: JsonDict) -> Message:
        message = Message(
            id_obj=self.generator.get_id(Priority.HIGH),
            topics=self.manager._inbox,
            sender=self.tag,
            format=get_qualified_class_name(AgentActivity),
            payload=data,
        )
        message.topic_published_to = self.manager._inbox
        self.manager._on_message(message)
        return message

    def heartbeat(self, status: HeartbeatStatus = HeartbeatStatus.OK, **kw) -> Message:
        hb = Heartbeat(checktime=utc_now(), checkstatus=status, checkmeta=kw.pop("checkmeta", {}))
        return self._deliver(HealthConstants.HEARTBEAT_TOPIC, hb, **kw)


@pytest.fixture
def running(database, org_id):
    guild = _builder("echo", "other").bootstrap(database, org_id)
    manager = _manager(guild)
    assert _wait_for(lambda: all(manager.guild.is_agent_running(a) for a in ("echo", "other")))
    yield guild, manager
    guild.shutdown()


def _kind(manager: GuildManagerAgent, agent_id: str) -> Optional[AgentActivityKind]:
    entry = manager._activity_snapshot().get(agent_id)
    return entry.kind if entry else None


def _waits(manager: GuildManagerAgent) -> dict:
    return manager.state_manager.get_state(
        StateFetchRequest(
            state_owner=StateOwner.GUILD,
            guild_id=manager.guild_id,
            agent_id=manager.id,
            state_path=manager.WAITS_STATE_PATH,
        )
    ).state


# -- the map -------------------------------------------------------------------------------------


def test_an_agents_message_turns_it_working_then_idle_published_once(running):
    guild, manager = running
    watcher = _probe(guild, "watcher", GuildTopics.GUILD_ACTIVITY_TOPIC)
    sender = _probe(guild, "sender")
    sender.publish_dict(GuildTopics.DEFAULT_TOPICS[0], {"hello": "world"})

    # Working then Idle within milliseconds: one update, at the end of the window, with the last.
    assert _wait_for(lambda: bool(_messages_of(watcher, AgentActivityUpdate)))
    time.sleep(manager.ACTIVITY_PUBLISH_WINDOW_SECONDS * 2)
    updates = _messages_of(watcher, AgentActivityUpdate)
    assert len(updates) == 1
    update = AgentActivityUpdate.model_validate(updates[0].payload)
    assert update.activity["echo"].kind == AgentActivityKind.IDLE
    assert "sender" not in update.activity and "watcher" not in update.activity  # not members
    assert updates[0].payload["activity"]["echo"]["reason"] is None
    assert update.generated_at.tzinfo is not None


def test_a_burst_is_published_once_at_the_end_of_its_window_with_its_last_change(running):
    guild, manager = running
    watcher = _probe(guild, "watcher", GuildTopics.GUILD_ACTIVITY_TOPIC)
    echo = _Sender(manager, "echo")
    started = time.monotonic()
    echo.activity("working")
    echo.activity("waiting_for_user", reason="Solve it")
    echo.activity("working")
    _Sender(manager, "other").activity("working")
    assert _messages_of(watcher, AgentActivityUpdate) == []  # held until the window ends
    assert _wait_for(lambda: bool(_messages_of(watcher, AgentActivityUpdate)))
    assert time.monotonic() - started >= manager.ACTIVITY_PUBLISH_WINDOW_SECONDS * 0.9
    time.sleep(manager.ACTIVITY_PUBLISH_WINDOW_SECONDS * 2)
    updates = _messages_of(watcher, AgentActivityUpdate)
    assert len(updates) == 1
    activity = AgentActivityUpdate.model_validate(updates[0].payload).activity
    assert activity["echo"].kind == AgentActivityKind.WORKING and activity["echo"].reason is None
    assert activity["other"].kind == AgentActivityKind.WORKING

    # An event that leaves the map as published sends nothing.
    echo.activity("working")
    time.sleep(manager.ACTIVITY_PUBLISH_WINDOW_SECONDS * 2)
    assert len(_messages_of(watcher, AgentActivityUpdate)) == 1


def test_a_blip_inside_one_window_sends_nothing_and_keeps_the_published_since(running):
    guild, manager = running
    watcher = _probe(guild, "watcher", GuildTopics.GUILD_ACTIVITY_TOPIC)
    echo = _Sender(manager, "echo")
    echo.activity("idle")
    assert _wait_for(lambda: len(_messages_of(watcher, AgentActivityUpdate)) == 1)
    published = AgentActivityUpdate.model_validate(_messages_of(watcher, AgentActivityUpdate)[0].payload)
    time.sleep(manager.ACTIVITY_PUBLISH_WINDOW_SECONDS * 2)

    # Idle, Working, Idle inside one window: nothing anyone saw changed.
    echo.activity("working")
    echo.activity("idle")
    time.sleep(manager.ACTIVITY_PUBLISH_WINDOW_SECONDS * 3)
    assert len(_messages_of(watcher, AgentActivityUpdate)) == 1
    assert manager._activity_snapshot()["echo"].since == published.activity["echo"].since


def test_since_is_the_managers_receipt_time_and_kept_while_the_kind_holds(running):
    _, manager = running
    echo = _Sender(manager, "echo")
    before = utc_now()
    echo.activity("working")
    since = manager._activity_snapshot()["echo"].since
    assert since >= before
    echo.activity("waiting_for_user", reason="first")
    waiting_since = manager._activity_snapshot()["echo"].since
    echo.activity("waiting_for_user", reason="second")
    entry = manager._activity_snapshot()["echo"]
    assert entry.since == waiting_since and entry.reason == "second"


def test_an_event_that_isnt_newer_is_dropped(running):
    _, manager = running
    echo = _Sender(manager, "echo")
    first = echo.activity("working")
    echo.activity("idle")
    echo.activity("working", msg_id=first.id)  # a replay of an older id
    assert _kind(manager, "echo") == AgentActivityKind.IDLE


def test_only_members_count_and_never_a_user_proxy(running):
    _, manager = running
    _Sender(manager, "stranger").activity("working")
    proxy_id = UserProxyAgent.get_user_agent_id("u1")
    _Sender(manager, proxy_id).activity("working")
    _Sender(manager, manager.id).activity("working")
    assert manager._activity_snapshot() == {}


def test_an_unknown_kind_reads_as_absent_and_launch_id_may_be_none(running):
    _, manager = running
    echo = _Sender(manager, "echo")
    echo.raw_activity({"kind": "dancing", "message_id": 1})
    assert _kind(manager, "echo") is None
    echo.raw_activity({"kind": "working", "message_id": 2, "launch_id": None})
    assert _kind(manager, "echo") == AgentActivityKind.WORKING


def test_another_launchs_event_is_dropped(running):
    _, manager = running
    manager.launch_tracker.adopt_running("echo", utc_now(), launch_id="current-launch")
    echo = _Sender(manager, "echo")
    echo.activity("working", launch_id="old-launch")
    assert _kind(manager, "echo") is None
    echo.activity("working", launch_id="current-launch")
    assert _kind(manager, "echo") == AgentActivityKind.WORKING


# -- clearing ------------------------------------------------------------------------------------


def test_a_heartbeat_newer_than_the_last_event_clears_working(running):
    _, manager = running
    echo = _Sender(manager, "echo")
    working = echo.activity("working")
    # Compared with the event's own id, not the id of the message it names (the user's): a
    # heartbeat newer than that message but older than the event doesn't clear it.
    echo.heartbeat(msg_id=working.id - 1)
    assert _kind(manager, "echo") == AgentActivityKind.WORKING
    echo.heartbeat()
    assert _kind(manager, "echo") == AgentActivityKind.IDLE


def test_an_error_heartbeat_clears_working(running):
    _, manager = running
    echo = _Sender(manager, "echo")
    echo.activity("working")
    echo.heartbeat(HeartbeatStatus.ERROR)
    assert _kind(manager, "echo") is None


def test_removing_an_agent_clears_its_activity(running):
    _, manager = running
    _Sender(manager, "echo").activity("working")
    manager._forget_agent_health(_ctx(manager), "echo")
    assert _kind(manager, "echo") is None


def test_a_new_launch_clears_activity(running):
    _, manager = running
    _Sender(manager, "echo").activity("waiting_for_user", reason="Solve it")
    assert "echo" in _waits(manager)
    manager._stop_agent_quietly("echo")
    manager._start_launch(None, manager.guild.get_agent("echo"))
    assert _kind(manager, "echo") is None
    assert "echo" not in _waits(manager)


def _ctx(manager: GuildManagerAgent) -> ProcessContext:
    message = Message(
        id_obj=GemstoneGenerator(5).get_id(Priority.NORMAL),
        topics=manager._self_inbox,
        sender=manager.get_agent_tag(),
        payload={"tick": 1},
    )
    return manager._make_process_context(message, "test", dict, [], [], [])


# -- heartbeats that change nothing --------------------------------------------------------------


def test_a_heartbeat_that_differs_only_in_its_times_and_meta_writes_nothing(running, monkeypatch):
    guild, manager = running
    observer = _probe(guild, "observer", GuildTopics.GUILD_STATUS_TOPIC, essential=True)
    echo = _Sender(manager, "echo")
    echo.heartbeat(checkmeta={"observed_latency": 1.0})

    writes: List[object] = []
    rows: List[object] = []
    real_update, real_store = manager.state_manager.update_state, manager._store_status

    def update_state(request):
        writes.append(request)
        return real_update(request)

    def store_status(*args, **kwargs):
        rows.append(args)
        return real_store(*args, **kwargs)

    monkeypatch.setattr(manager.state_manager, "update_state", update_state)
    monkeypatch.setattr(manager, "_store_status", store_status)
    observer.clear_messages()

    time.sleep(0.01)
    echo.heartbeat(checkmeta={"observed_latency": 99.0, "qos_latency": 5})
    assert writes == [] and rows == []
    assert _messages_of(observer, AgentsHealthReport) == []

    # A change still records and reports.
    echo.heartbeat(HeartbeatStatus.BACKLOGGED)
    assert writes and rows
    assert _messages_of(observer, AgentsHealthReport)


# -- the health report ---------------------------------------------------------------------------


def test_a_clients_health_check_gets_a_report_with_activity_and_no_update(running):
    guild, manager = running
    observer = _probe(guild, "observer", GuildTopics.GUILD_STATUS_TOPIC, essential=True)
    client = _probe(guild, "sys_comms_socket:u1")
    client.publish(GuildTopics.GUILD_STATUS_TOPIC, HealthCheckRequest())
    assert _wait_for(lambda: bool(_messages_of(observer, AgentsHealthReport)))
    raw = _messages_of(observer, AgentsHealthReport)[-1].payload
    assert raw["activity"] == {}  # always sent, empty when nothing is active

    observer.clear_messages()
    _Sender(manager, "echo").activity("working")
    client.publish(GuildTopics.GUILD_STATUS_TOPIC, HealthCheckRequest())
    assert _wait_for(lambda: bool(_messages_of(observer, AgentsHealthReport)))
    report = AgentsHealthReport.model_validate(_messages_of(observer, AgentsHealthReport)[-1].payload)
    assert report.activity["echo"].kind == AgentActivityKind.WORKING
    time.sleep(manager.ACTIVITY_PUBLISH_WINDOW_SECONDS * 2)
    # The essential topics carry no activity update: only guild_activity_topic does.
    assert _messages_of(observer, AgentActivityUpdate) == []


def test_a_report_without_activity_leaves_the_key_out():
    assert "activity" not in AgentsHealthReport().model_dump()
    assert "activity" not in AgentsHealthReport.model_validate({"agents": {}}).model_dump(mode="json")
    assert AgentsHealthReport(activity={}).model_dump(mode="json")["activity"] == {}


# -- the manager's own health check --------------------------------------------------------------


def test_the_manager_checks_health_itself(database, org_id, monkeypatch):
    monkeypatch.setattr(GuildManagerAgent, "HEALTH_CHECK_INTERVAL_SECONDS", 0.3)
    guild = _builder("echo").bootstrap(database, org_id)
    try:
        manager = _manager(guild)
        listener = _probe(guild, "listener", HealthConstants.HEARTBEAT_TOPIC, essential=True)
        echo = _Sender(manager, "echo")
        echo.activity("working")

        def checks() -> List[Message]:
            return [m for m in _messages_of(listener, HealthCheckRequest) if m.sender.id == manager.id]

        assert _wait_for(lambda: len(checks()) >= 2, timeout=5)
        # The echo agent answered: its heartbeat is newer than its last event, so Working cleared
        # with no client connected.
        assert _wait_for(lambda: _kind(manager, "echo") == AgentActivityKind.IDLE, timeout=5)
    finally:
        guild.shutdown()


def test_the_check_tick_is_self_inbox_only(running):
    _, manager = running
    before = manager._health_check_timer
    _Sender(manager, "echo")._deliver(manager._self_inbox, GuildHealthCheckTick())
    assert manager._health_check_timer is before


# -- open waits ----------------------------------------------------------------------------------


def test_an_open_wait_is_kept_in_guild_state_and_read_back(running):
    _, manager = running
    echo = _Sender(manager, "echo")
    echo.activity("waiting_for_user", reason="Solve the CAPTCHA")
    stored = _waits(manager)
    assert stored["echo"]["kind"] == "waiting_for_user" and stored["echo"]["reason"] == "Solve the CAPTCHA"
    since = manager._activity_snapshot()["echo"].since

    # A manager that restarts reads it back and keeps it while the agent runs that launch.
    manager._init_activity_state()
    assert manager._activity_snapshot()["echo"].kind == AgentActivityKind.WAITING_FOR_USER
    manager._settle_restored_waits(manager.guild)
    entry = manager._activity_snapshot()["echo"]
    assert entry.kind == AgentActivityKind.WAITING_FOR_USER and entry.since == since
    assert entry.reason == "Solve the CAPTCHA"

    # The end of the wait leaves guild state.
    echo.activity("working")
    assert "echo" not in _waits(manager)


def test_a_restored_wait_of_a_launch_no_longer_current_is_dropped(running):
    _, manager = running
    manager.launch_tracker.adopt_running("echo", utc_now(), launch_id="first")
    _Sender(manager, "echo").activity("waiting_for_user", reason="Solve it", launch_id="first")
    manager._init_activity_state()
    manager.launch_tracker.adopt_running("echo", utc_now(), launch_id="second")
    manager._settle_restored_waits(manager.guild)
    assert _kind(manager, "echo") is None
    assert _waits(manager) == {}


def test_a_restored_wait_of_an_agent_not_running_is_dropped(running):
    _, manager = running
    _Sender(manager, "echo").activity("waiting_for_user", reason="Solve it")
    manager._init_activity_state()
    manager._stop_agent_quietly("echo")
    manager._settle_restored_waits(manager.guild)
    assert _kind(manager, "echo") is None


# -- load ----------------------------------------------------------------------------------------


@pytest.mark.skipif(not os.environ.get("RUSTIC_AI_LOAD_TESTS"), reason="load test: set RUSTIC_AI_LOAD_TESTS=1")
def test_load_300_agents(database, org_id, monkeypatch):
    # A local Guild gives each agent its own id-generator machine id, which must stay below 256, so a
    # single in-process guild can't hold 300 agents; RUSTIC_AI_LOAD_AGENTS sets the count.
    agents = int(os.environ.get("RUSTIC_AI_LOAD_AGENTS", "250"))
    builder = _builder()
    for i in range(agents):
        builder.add_agent_spec(_spec(Counter, f"a{i}"))
    started = time.monotonic()
    guild = builder.bootstrap(database, org_id)
    try:
        manager = _manager(guild)
        assert _wait_for(lambda: all(manager.guild.is_agent_running(f"a{i}") for i in range(agents)), timeout=300)
        print(f"\nbootstrap of {agents} agents: {time.monotonic() - started:.1f} s")

        # Every agent answers a first check, which settles each one's health.
        manager._send_to_self(GuildHealthCheckTick())

        events = {"n": 0}
        real_set = manager._set_activity

        def counting_set(*a, **k):
            events["n"] += 1
            return real_set(*a, **k)

        monkeypatch.setattr(manager, "_set_activity", counting_set)
        sender = _probe(guild, "sender")
        started = time.monotonic()
        rounds = 3
        for _ in range(rounds):
            sender.publish_dict(GuildTopics.DEFAULT_TOPICS[0], {"work": 1})
        elapsed = time.monotonic() - started
        print(f"{rounds} messages to {agents} agents with activity: {elapsed:.2f} s, {events['n']} map changes")
        assert events["n"] == rounds * agents * 2

        # Unchanged heartbeats: no state writes, no rows, no reports, no entries parsed.
        writes: List[object] = []
        reports: List[object] = []
        real_update = manager.state_manager.update_state
        real_report = manager._send_health_report

        def update_state(request):
            writes.append(request)
            return real_update(request)

        def send_health_report(ctx, report):
            reports.append(report)
            return real_report(ctx, report)

        monkeypatch.setattr(manager.state_manager, "update_state", update_state)
        monkeypatch.setattr(manager, "_send_health_report", send_health_report)
        started = time.monotonic()
        manager._send_to_self(GuildHealthCheckTick())
        print(f"one health check round of {agents} unchanged heartbeats: {time.monotonic() - started:.2f} s")
        assert writes == [] and reports == []
    finally:
        guild.shutdown()
