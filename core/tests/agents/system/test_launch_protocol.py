"""The typed launch protocol, end to end: wrappers report launches, the manager records them.

Covers rustic-ui #856 / #865: a launch failure must reach the guild manager as a typed fact, be
recorded on the agent's health and row, and be retryable through the platform only. The manager is a
protocol member: users can't reach it through their proxy.
"""

from datetime import datetime, timedelta
import json
import time
from typing import Callable, Dict, List, Optional
import uuid

from pydantic import BaseModel
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlmodel import Session

from rustic_ai.core import GuildTopics, Message, MessagingConfig, Priority
from rustic_ai.core.agents.commons.message_formats import ErrorMessage
from rustic_ai.core.agents.system.launch import (
    SILENCE_REASONS,
    TERMINAL_REASONS,
    AgentCredentialEvent,
    AgentLaunchEvent,
    AgentLaunchFailure,
    AgentLaunchPhase,
    AgentLaunchResult,
    CredentialNeed,
    LaunchFailureCause,
    LaunchFailureReason,
    PlatformSenders,
    RetryAgentLaunchRequest,
    RetryAgentLaunchResponse,
    new_launch_id,
)
from rustic_ai.core.agents.system.launch_tracker import LaunchTracker
from rustic_ai.core.agents.system.models import (
    AgentLaunchRequest,
    AgentLaunchResponse,
    ConflictResponse,
    RemoveAgentRequest,
    UserAgentCreationRequest,
    UserAgentCreationResponse,
)
from rustic_ai.core.agents.testutils import EchoAgent
from rustic_ai.core.agents.testutils.probe_agent import EssentialProbeAgent, ProbeAgent
from rustic_ai.core.agents.utils.user_proxy_agent import UserProxyAgent
from rustic_ai.core.guild import Agent, AgentSpec
from rustic_ai.core.guild.agent_ext.mixins.health import (
    AgentsHealthReport,
    HealthCheckRequest,
    HealthConstants,
    Heartbeat,
    HeartbeatStatus,
)
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder, GuildHelper
from rustic_ai.core.guild.dsl import BaseAgentProps
from rustic_ai.core.guild.execution.multithreaded.multithreaded_exec_engine import (
    MultiThreadedEngine,
)
from rustic_ai.core.guild.execution.sync.sync_exec_engine import SyncExecutionEngine
from rustic_ai.core.guild.guild import Guild
from rustic_ai.core.guild.metastore import AgentModel, GuildModel, Metastore
from rustic_ai.core.guild.metastore.models import AgentStatus, GuildStatus
from rustic_ai.core.messaging.core.message import (
    AgentTag,
    FunctionalTransformer,
    RoutingRule,
)
from rustic_ai.core.utils import GemstoneGenerator
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.utc_time import utc_now

# -- test agents ---------------------------------------------------------------------------------


class ExplodingAgent(Agent[BaseAgentProps]):
    """An agent whose constructor fails, as one with a bad dependency or config would."""

    def __init__(self):
        raise RuntimeError("boom")


class _Settings(BaseModel):
    endpoint: str


class MisconfiguredAgent(Agent[BaseAgentProps]):
    """An agent whose configuration doesn't validate."""

    def __init__(self):
        _Settings.model_validate({"endpoint": None})


class SlowAgent(Agent[BaseAgentProps]):
    """An agent that takes a while to start."""

    def __init__(self):
        time.sleep(2.0)


def _wait_for(predicate: Callable[[], bool], timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _messages_of(probe, model: type[BaseModel]) -> List[Message]:
    name = get_qualified_class_name(model)
    return [m for m in probe.get_messages() if m.format == name]


def _messaging() -> MessagingConfig:
    return MessagingConfig(
        backend_module="rustic_ai.core.messaging.backend",
        backend_class="InMemoryMessagingBackend",
        backend_config={},
    )


def _spec(cls, agent_id: str) -> AgentSpec:
    return AgentBuilder(cls).set_id(agent_id).set_name(agent_id).set_description(agent_id).build_spec()


def _builder(engine: str = SyncExecutionEngine.get_qualified_class_name(), **props) -> GuildBuilder:
    messaging = _messaging()
    builder = GuildBuilder("launch-" + uuid.uuid4().hex[:10], "Launch protocol", "Launch protocol tests")
    builder.set_messaging(messaging.backend_module, messaging.backend_class, messaging.backend_config)
    builder.set_property("execution_engine", engine)
    for key, value in props.items():
        builder.set_property(key, value)
    return builder


def _row(database: str, guild_id: str, agent_id: str) -> AgentModel:
    with Session(Metastore.get_engine(database)) as session:
        row = AgentModel.get_by_id(session, guild_id, agent_id)
        assert row is not None
        session.expunge(row)
        return row


def _row_or_none(database: str, guild_id: str, agent_id: str) -> Optional[AgentModel]:
    with Session(Metastore.get_engine(database)) as session:
        return AgentModel.get_by_id(session, guild_id, agent_id)


def _guild_row(database: str, guild_id: str) -> GuildModel:
    with Session(Metastore.get_engine(database)) as session:
        row = GuildModel.get_by_id(session, guild_id)
        assert row is not None
        session.expunge(row)
        return row


def _probe(guild: Guild, agent_id: str, *topics: str, essential: bool = False):
    builder = AgentBuilder(EssentialProbeAgent if essential else ProbeAgent).set_id(agent_id).set_name(agent_id)
    builder = builder.set_description("probe")
    # Errors are always routed to the error topic.
    for topic in (*topics, GuildTopics.ERROR_TOPIC):
        builder = builder.add_additional_topic(topic)
    return guild._add_local_agent(builder.build_spec())


# -- LaunchTracker ---------------------------------------------------------------------------------


def _event(agent_id: str, launch_id: str, phase: AgentLaunchPhase, **kw) -> AgentLaunchEvent:
    return AgentLaunchEvent(guild_id="g", agent_id=agent_id, launch_id=launch_id, phase=phase, **kw)


class TestLaunchTracker:
    def test_launch_ids_are_unique_and_sortable(self):
        first = new_launch_id()
        time.sleep(0.002)
        second = new_launch_id()
        assert len(first) == 26 and first != second and first < second

    def test_terminal_failure_reports_error_and_sticks(self):
        tracker = LaunchTracker()
        now = datetime.now()
        launch = tracker.begin("a", now)
        hb = tracker.apply(
            _event("a", launch, AgentLaunchPhase.FAILED, reason=LaunchFailureReason.CREDENTIAL_MISSING, terminal=True),
            now,
        )
        assert hb is not None and hb.checkstatus == HeartbeatStatus.ERROR
        assert hb.failure is not None and hb.failure.reason == LaunchFailureReason.CREDENTIAL_MISSING
        assert hb.launch_id == launch
        assert tracker.has_failed_terminally("a") and tracker.deadline_of("a") is None
        # Nothing but a new launch revives it: not a late "ready", not a heartbeat of the same launch.
        assert tracker.apply(_event("a", launch, AgentLaunchPhase.READY), now) is None
        stale_hb = Heartbeat(checktime=now, checkstatus=HeartbeatStatus.OK, checkmeta={}, launch_id=launch)
        assert tracker.accept_heartbeat("a", stale_hb) is False

    def test_events_of_another_launch_are_dropped(self):
        tracker = LaunchTracker()
        now = datetime.now()
        old = tracker.begin("a", now)
        new = tracker.begin("a", now)
        assert tracker.apply(_event("a", old, AgentLaunchPhase.FAILED, terminal=True), now) is None
        hb_old = Heartbeat(checktime=now, checkstatus=HeartbeatStatus.OK, checkmeta={}, launch_id=old)
        assert tracker.accept_heartbeat("a", hb_old) is False
        hb_new = Heartbeat(checktime=now, checkstatus=HeartbeatStatus.OK, checkmeta={}, launch_id=new)
        assert tracker.accept_heartbeat("a", hb_new) is True

    def test_heartbeat_without_launch_id_is_accepted(self):
        tracker = LaunchTracker()
        now = datetime.now()
        tracker.begin("a", now)
        assert tracker.accept_heartbeat("a", Heartbeat(checktime=now, checkstatus=HeartbeatStatus.OK, checkmeta={}))
        assert tracker.deadline_of("a") is None

    def test_repeated_events_apply_once(self):
        tracker = LaunchTracker()
        now = datetime.now()
        launch = tracker.begin("a", now)
        failed = _event("a", launch, AgentLaunchPhase.FAILED, reason=LaunchFailureReason.CRASHED, terminal=True)
        assert tracker.apply(failed, now) is not None
        assert tracker.apply(failed.model_copy(update={"source": "scheduler"}), now) is None

    def test_retrying_keeps_starting_and_extends_deadline(self):
        tracker = LaunchTracker(deadline=timedelta(minutes=1))
        now = datetime.now()
        launch = tracker.begin("a", now)
        later = now + timedelta(minutes=5)
        hb = tracker.apply(
            _event("a", launch, AgentLaunchPhase.RETRYING, reason=LaunchFailureReason.IMAGE_UNAVAILABLE, attempt=2),
            later,
        )
        assert hb is not None and hb.checkstatus == HeartbeatStatus.STARTING
        assert hb.failure is not None and hb.failure.attempt == 2 and not hb.failure.terminal
        assert tracker.deadline_of("a") == later + timedelta(minutes=1)

    def test_preparing_events_push_the_deadline(self):
        tracker = LaunchTracker(deadline=timedelta(seconds=10))
        now = datetime.now()
        launch = tracker.begin("a", now)
        tracker.apply(_event("a", launch, AgentLaunchPhase.PREPARING), now + timedelta(seconds=8))
        tracker.apply(_event("a", launch, AgentLaunchPhase.PREPARING), now + timedelta(seconds=16))
        assert tracker.expire("a", launch, now + timedelta(seconds=20)) is None
        assert tracker.expire("a", launch, now + timedelta(seconds=27)) is not None

    def test_deadline_expiry(self):
        tracker = LaunchTracker(deadline=timedelta(seconds=10))
        now = datetime.now()
        launch = tracker.begin("a", now)
        assert tracker.expire("a", launch, now + timedelta(seconds=5)) is None
        assert tracker.expire("a", "other-launch", now + timedelta(seconds=11)) is None
        hb = tracker.expire("a", launch, now + timedelta(seconds=11))
        assert hb is not None and hb.checkstatus == HeartbeatStatus.ERROR
        assert hb.failure.reason == LaunchFailureReason.LAUNCH_DEADLINE_EXCEEDED and hb.failure.terminal

    def test_retry_scope(self):
        tracker = LaunchTracker()
        now = datetime.now()
        for agent_id in ["a", "upa-me", "upa-other"]:
            launch = tracker.begin(agent_id, now)
            tracker.apply(_event(agent_id, launch, AgentLaunchPhase.FAILED, terminal=True), now)
        known = ["a", "b", "upa-me", "upa-other"]
        proxies = ["upa-me", "upa-other"]
        targets, refused = tracker.retry_scope(None, known, "upa-me", proxies)
        assert sorted(targets) == ["a", "upa-me"] and refused == {}
        targets, refused = tracker.retry_scope(["b", "upa-other", "zzz"], known, "upa-me", proxies)
        assert targets == ["b"] and set(refused) == {"upa-other", "zzz"}

    def test_later_attempts_and_the_final_failure_apply(self):
        tracker = LaunchTracker()
        now = datetime.now()
        launch = tracker.begin("a", now)
        reason = LaunchFailureReason.EXEC_FAILED
        for attempt in (1, 2):
            hb = tracker.apply(
                _event("a", launch, AgentLaunchPhase.RETRYING, reason=reason, attempt=attempt, max_attempts=3), now
            )
            assert hb is not None and hb.failure.attempt == attempt and hb.checkstatus == HeartbeatStatus.STARTING
        # The same reason, now terminal, is the final fact and must not be taken for a repeat.
        final = tracker.apply(
            _event("a", launch, AgentLaunchPhase.FAILED, reason=reason, attempt=3, max_attempts=3, terminal=True), now
        )
        assert final is not None and final.checkstatus == HeartbeatStatus.ERROR
        assert tracker.has_failed_terminally("a")

    def test_same_reason_turning_terminal_applies(self):
        tracker = LaunchTracker()
        now = datetime.now()
        launch = tracker.begin("a", now)
        reason = LaunchFailureReason.NODE_UNAVAILABLE
        assert tracker.apply(_event("a", launch, AgentLaunchPhase.FAILED, reason=reason), now) is not None
        hb = tracker.apply(_event("a", launch, AgentLaunchPhase.FAILED, reason=reason, terminal=True), now)
        assert hb is not None and hb.checkstatus == HeartbeatStatus.ERROR

    def test_transient_failure_extends_the_deadline(self):
        tracker = LaunchTracker(deadline=timedelta(minutes=1))
        now = datetime.now()
        launch = tracker.begin("a", now)
        later = now + timedelta(seconds=50)
        hb = tracker.apply(_event("a", launch, AgentLaunchPhase.FAILED, reason=LaunchFailureReason.EXEC_FAILED), later)
        assert hb is not None and hb.checkstatus == HeartbeatStatus.STARTING
        assert tracker.deadline_of("a") == later + timedelta(minutes=1)

    def test_late_events_after_forget_are_dropped(self):
        tracker = LaunchTracker()
        now = datetime.now()
        launch = tracker.begin("a", now)
        tracker.forget("a")
        late = _event("a", launch, AgentLaunchPhase.FAILED, reason=LaunchFailureReason.CRASHED, terminal=True)
        assert tracker.apply(late, now) is None
        assert tracker.current_launch("a") is None and tracker.failed_agents() == []
        # A launch the manager never saw (the platform relaunched it) is still adopted.
        assert tracker.apply(_event("a", "other", AgentLaunchPhase.STARTED), now) is not None

    # -- evidence withdraws a failure from silence (agent-state-authority.md) -------------------

    def test_recovered_withdraws_a_failure_from_silence(self):
        tracker = LaunchTracker()
        now = datetime.now()
        launch = tracker.begin("a", now)
        failed = _event(
            "a", launch, AgentLaunchPhase.FAILED, reason=LaunchFailureReason.DISPATCH_TIMEOUT, terminal=True, attempt=1
        )
        assert tracker.apply(failed, now).checkstatus == HeartbeatStatus.ERROR
        hb = tracker.apply(_event("a", launch, AgentLaunchPhase.RECOVERED), now)
        assert hb is not None and hb.failure is None and hb.checkstatus == HeartbeatStatus.STARTING
        assert tracker.failure("a") is None and tracker.deadline_of("a") is None
        ok = Heartbeat(checktime=now, checkstatus=HeartbeatStatus.OK, checkmeta={}, launch_id=launch)
        assert tracker.accept_heartbeat("a", ok) is True, "the recovered launch's heartbeats are accepted"
        # A second sleep on the same attempt fails and recovers again.
        assert tracker.apply(failed, now) is not None
        assert tracker.apply(_event("a", launch, AgentLaunchPhase.RECOVERED), now) is not None
        assert tracker.failure("a") is None

    def test_recovered_leaves_an_observed_failure_standing(self):
        tracker = LaunchTracker()
        now = datetime.now()
        launch = tracker.begin("a", now)
        tracker.apply(
            _event("a", launch, AgentLaunchPhase.FAILED, reason=LaunchFailureReason.AGENT_INIT_FAILED, terminal=True),
            now,
        )
        assert tracker.apply(_event("a", launch, AgentLaunchPhase.RECOVERED), now) is None
        assert tracker.has_failed_terminally("a")
        assert tracker.withdraw("a", now) is None

    def test_node_lost_is_silence(self):
        assert LaunchFailureReason.NODE_LOST in SILENCE_REASONS
        assert LaunchFailureReason.LAUNCH_DEADLINE_EXCEEDED not in SILENCE_REASONS
        assert not (SILENCE_REASONS & TERMINAL_REASONS)

    def test_a_heartbeat_of_the_same_launch_withdraws_a_failure_from_silence(self):
        tracker = LaunchTracker()
        now = datetime.now()
        launch = tracker.begin("a", now)
        tracker.apply(
            _event("a", launch, AgentLaunchPhase.FAILED, reason=LaunchFailureReason.DISPATCH_TIMEOUT, terminal=True),
            now,
        )
        other = Heartbeat(checktime=now, checkstatus=HeartbeatStatus.OK, checkmeta={}, launch_id="other")
        assert tracker.accept_heartbeat("a", other) is False, "another launch's heartbeat withdraws nothing"
        assert tracker.has_failed_terminally("a")
        ok = Heartbeat(checktime=now, checkstatus=HeartbeatStatus.OK, checkmeta={}, launch_id=launch)
        assert tracker.accept_heartbeat("a", ok) is True
        assert tracker.failure("a") is None and tracker.deadline_of("a") is None

    def test_a_heartbeat_leaves_a_deadline_failure_standing(self):
        tracker = LaunchTracker(deadline=timedelta(seconds=1))
        now = datetime.now()
        launch = tracker.begin("a", now)
        assert tracker.expire("a", launch, now + timedelta(seconds=2)) is not None
        ok = Heartbeat(checktime=now, checkstatus=HeartbeatStatus.OK, checkmeta={}, launch_id=launch)
        assert tracker.accept_heartbeat("a", ok) is False, "launch_deadline_exceeded is an observation"
        assert tracker.has_failed_terminally("a")

    @pytest.mark.parametrize("phase", [AgentLaunchPhase.STARTED, AgentLaunchPhase.READY])
    def test_started_or_ready_of_the_same_launch_withdraws_a_failure_from_silence(self, phase):
        tracker = LaunchTracker()
        now = datetime.now()
        launch = tracker.begin("a", now)
        tracker.apply(_event("a", launch, phase, attempt=1), now)
        tracker.apply(
            _event(
                "a",
                launch,
                AgentLaunchPhase.FAILED,
                reason=LaunchFailureReason.LAUNCH_TIMEOUT,
                terminal=True,
                attempt=1,
            ),
            now,
        )
        assert tracker.apply(_event("a", "other", phase, attempt=1), now) is None
        hb = tracker.apply(_event("a", launch, phase, attempt=1), now)
        assert hb is not None and hb.failure is None and hb.checkstatus == HeartbeatStatus.STARTING
        assert tracker.failure("a") is None
        if phase == AgentLaunchPhase.STARTED:
            assert tracker.deadline_of("a") == now + tracker.deadline, "a starting launch is bounded again"
        else:
            assert tracker.deadline_of("a") is None

    def test_ready_leaves_an_observed_failure_standing(self):
        tracker = LaunchTracker()
        now = datetime.now()
        launch = tracker.begin("a", now)
        tracker.apply(
            _event("a", launch, AgentLaunchPhase.FAILED, reason=LaunchFailureReason.CRASHED, terminal=True), now
        )
        assert tracker.apply(_event("a", launch, AgentLaunchPhase.READY), now) is None
        assert tracker.apply(_event("a", launch, AgentLaunchPhase.STARTED), now) is None
        assert tracker.has_failed_terminally("a")

    def test_adopted_for_the_launch_held_changes_nothing(self):
        tracker = LaunchTracker()
        now = datetime.now()
        launch = tracker.begin("a", now)
        tracker.apply(
            _event("a", launch, AgentLaunchPhase.FAILED, reason=LaunchFailureReason.CRASHED, terminal=True), now
        )
        duplicate = _event("a", launch, AgentLaunchPhase.ADOPTED, detail={"replaced_launch_id": "refused"})
        assert tracker.apply(duplicate, now) is None, "a duplicate can't revive a launch that has since failed"
        assert tracker.has_failed_terminally("a") and tracker.current_launch("a") == launch

    def test_a_late_adopted_cannot_take_over_from_a_newer_launch(self):
        tracker = LaunchTracker()
        now = datetime.now()
        refused = tracker.begin("a", now)
        newer = tracker.begin("a", now)  # the user's Retry started a newer launch since
        late = _event("a", "running", AgentLaunchPhase.ADOPTED, detail={"replaced_launch_id": refused})
        assert tracker.apply(late, now) is None
        assert tracker.current_launch("a") == newer and tracker.deadline_of("a") is not None
        ok = Heartbeat(checktime=now, checkstatus=HeartbeatStatus.OK, checkmeta={}, launch_id=newer)
        assert tracker.accept_heartbeat("a", ok) is True

    def test_adopted_applies_when_the_record_holds_no_launch(self):
        tracker = LaunchTracker()
        now = datetime.now()
        tracker.adopt_running("a", now)  # found running on restart: no launch id known
        hb = tracker.apply(_event("a", "running", AgentLaunchPhase.ADOPTED, detail={"replaced_launch_id": "x"}), now)
        assert hb is not None and tracker.current_launch("a") == "running"
        hb = tracker.apply(_event("b", "running", AgentLaunchPhase.ADOPTED, detail={"replaced_launch_id": "x"}), now)
        assert hb is not None and tracker.current_launch("b") == "running"

    def test_the_live_launch_a_spawn_reply_names_replaces_the_requested_one(self):
        tracker = LaunchTracker()
        now = datetime.now()
        requested = tracker.begin("a", now)
        deadline = tracker.deadline_of("a")
        assert tracker.follow_live_launch("a", requested, "live") is True
        assert tracker.current_launch("a") == "live"
        assert tracker.deadline_of("a") == deadline, "the deadline holds until the live launch is reported running"
        assert tracker.apply(_event("a", requested, AgentLaunchPhase.FAILED, terminal=True), now) is None
        assert tracker.follow_live_launch("a", requested, "other") is False, "only the launch it requested"
        assert tracker.current_launch("a") == "live"

    def test_adopted_makes_its_launch_current(self):
        tracker = LaunchTracker()
        now = datetime.now()
        retried = tracker.begin("a", now)
        tracker.apply(
            _event("a", retried, AgentLaunchPhase.FAILED, reason=LaunchFailureReason.LAUNCH_TIMEOUT, terminal=True),
            now,
        )
        hb = tracker.apply(
            _event("a", "running", AgentLaunchPhase.ADOPTED, detail={"replaced_launch_id": retried}), now
        )
        assert hb is not None and hb.launch_id == "running" and hb.failure is None
        assert tracker.current_launch("a") == "running"
        assert tracker.deadline_of("a") is None, "the manager's deadline doesn't stop the adopted launch"
        ok = Heartbeat(checktime=now, checkstatus=HeartbeatStatus.OK, checkmeta={}, launch_id="running")
        assert tracker.accept_heartbeat("a", ok) is True
        stale = _event("a", retried, AgentLaunchPhase.FAILED, reason=LaunchFailureReason.CRASHED, terminal=True)
        assert tracker.apply(stale, now) is None, "the replaced launch's late events are dropped"

    def test_an_empty_retry_list_means_all(self):
        tracker = LaunchTracker()
        now = datetime.now()
        for agent_id in ["a", "upa-other"]:
            launch = tracker.begin(agent_id, now)
            tracker.apply(_event(agent_id, launch, AgentLaunchPhase.FAILED, terminal=True), now)
        known = ["a", "upa-me", "upa-other"]
        proxies = ["upa-me", "upa-other"]
        assert tracker.retry_scope([], known, "upa-me", proxies) == tracker.retry_scope(None, known, "upa-me", proxies)
        targets, _ = tracker.retry_scope([], known, "upa-me", proxies)
        assert sorted(targets) == ["a", "upa-me"]

    def test_failure_round_trips_as_json(self):
        failure = AgentLaunchFailure(
            launch_id="L",
            reason=LaunchFailureReason.CRASH_LOOP,
            terminal=True,
            next_retry_at=datetime.now(),
        )
        restored = AgentLaunchFailure.model_validate(json.loads(json.dumps(failure.model_dump())))
        assert restored.reason == LaunchFailureReason.CRASH_LOOP and restored.next_retry_at is not None

    # -- health ------------------------------------------------------------------------------------

    def test_missing_credentials_travel_with_the_failure(self):
        need = CredentialNeed(kind="secret", key="ANTHROPIC_API_KEY", label="Anthropic API key")
        event = _event(
            "a",
            "L1",
            AgentLaunchPhase.FAILED,
            reason=LaunchFailureReason.CREDENTIAL_MISSING,
            terminal=True,
            missing_credentials=[need],
        )
        failure = AgentLaunchFailure.from_event(event)
        assert failure.missing_credentials == [need]
        again = AgentLaunchFailure.model_validate(json.loads(json.dumps(failure.model_dump(mode="json"))))
        assert again.missing_credentials == [need]

    def test_a_failure_stored_before_missing_credentials_still_reads(self):
        stored = {"launch_id": "L1", "reason": "crashed", "terminal": True}
        assert AgentLaunchFailure.model_validate(stored).missing_credentials == []

    def test_a_running_agent_with_rejected_credentials_stays_failed(self):
        tracker = LaunchTracker()
        now = datetime.now()
        tracker.begin("a", now, "L1")
        assert tracker.accept_heartbeat("a", Heartbeat(checktime=now, checkstatus=HeartbeatStatus.OK, launch_id="L1"))
        heartbeat = tracker.fail_running("a", LaunchFailureReason.CREDENTIAL_REJECTED, "rejected", now)
        assert heartbeat is not None and heartbeat.checkstatus == HeartbeatStatus.ERROR
        assert heartbeat.failure.lifecycle == "crashed" and heartbeat.failure.terminal
        # Its own heartbeats keep coming, and don't clear the failure; a second report changes nothing.
        assert not tracker.accept_heartbeat(
            "a", Heartbeat(checktime=now, checkstatus=HeartbeatStatus.OK, launch_id="L1")
        )
        assert not tracker.accept_heartbeat("a", Heartbeat(checktime=now, checkstatus=HeartbeatStatus.OK))
        assert tracker.fail_running("a", LaunchFailureReason.CREDENTIAL_REJECTED, "again", now) is None
        assert tracker.failed_agents() == ["a"]
        # A new launch starts clean.
        tracker.begin("a", now, "L2")
        assert tracker.accept_heartbeat("a", Heartbeat(checktime=now, checkstatus=HeartbeatStatus.OK, launch_id="L2"))

    def test_credential_messages_are_bounded(self):
        event = AgentCredentialEvent.rejected("g", "a", "llm", 401, "x" * 2000)
        assert len(event.message) == 500 and event.reason == LaunchFailureReason.CREDENTIAL_REJECTED


def test_guild_health_ignores_user_agents():
    now = datetime.now()
    ok = Heartbeat(checktime=now, checkstatus=HeartbeatStatus.OK, checkmeta={})
    err = Heartbeat(checktime=now, checkstatus=HeartbeatStatus.ERROR, checkmeta={})
    report = AgentsHealthReport(agents={"a": ok, "upa-u": err}, user_agents=["upa-u"])
    assert report.guild_health == HeartbeatStatus.OK
    assert AgentsHealthReport(agents={"a": ok, "upa-u": err}).guild_health == HeartbeatStatus.ERROR
    # Only proxies: their health is the guild's.
    assert AgentsHealthReport(agents={"upa-u": err}, user_agents=["upa-u"]).guild_health == HeartbeatStatus.ERROR
    # The report stays JSON-safe with a failure attached.
    failed = Heartbeat(
        checktime=now,
        checkstatus=HeartbeatStatus.ERROR,
        checkmeta={},
        failure=AgentLaunchFailure(launch_id="L", reason=LaunchFailureReason.CRASHED, terminal=True),
    )
    json.dumps(AgentsHealthReport(agents={"a": failed}).model_dump())


# -- wrappers report launches -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "engine_class",
    [SyncExecutionEngine.get_qualified_class_name(), MultiThreadedEngine.get_qualified_class_name()],
)
class TestWrapperLaunchEvents:
    @pytest.fixture
    def guild(self, org_id, engine_class):
        guild = Guild(
            id="wrap-" + uuid.uuid4().hex[:10],
            name="Wrapper events",
            description="Wrapper events",
            execution_engine_clz=engine_class,
            messaging_config=_messaging(),
            organization_id=org_id,
        )
        yield guild
        guild.shutdown()

    def _launch(self, guild: Guild, spec: AgentSpec, launch_id: str) -> None:
        try:
            guild.launch_agent(spec, launch_id=launch_id)
        except Exception:
            pass  # the sync engine re-raises; the event is what matters

    def _events(self, probe, agent_id: str) -> List[AgentLaunchEvent]:
        return [
            AgentLaunchEvent.model_validate(m.payload)
            for m in _messages_of(probe, AgentLaunchEvent)
            if m.payload["agent_id"] == agent_id
        ]

    def test_ready_event_carries_the_launch_id(self, guild):
        probe = _probe(guild, "probe", GuildTopics.AGENT_LIFECYCLE_TOPIC)
        launch_id = new_launch_id()
        guild.launch_agent(_spec(EchoAgent, "echo"), launch_id=launch_id)
        assert _wait_for(lambda: any(e.phase == AgentLaunchPhase.READY for e in self._events(probe, "echo")))
        (ready,) = [e for e in self._events(probe, "echo") if e.phase == AgentLaunchPhase.READY]
        assert ready.launch_id == launch_id and ready.guild_id == guild.id

    def test_constructor_failure_is_reported_and_forgotten(self, guild):
        probe = _probe(guild, "probe", GuildTopics.AGENT_LIFECYCLE_TOPIC)
        launch_id = new_launch_id()
        self._launch(guild, _spec(ExplodingAgent, "boom"), launch_id)
        assert _wait_for(lambda: bool(self._events(probe, "boom")))
        (event,) = self._events(probe, "boom")
        assert event.phase == AgentLaunchPhase.FAILED
        assert event.reason == LaunchFailureReason.AGENT_INIT_FAILED
        assert event.cause == LaunchFailureCause.AGENT_ERROR
        assert event.terminal and event.launch_id == launch_id and "boom" in event.message
        assert _wait_for(lambda: not guild.execution_engine.is_agent_running(guild.id, "boom"))
        guild.execution_engine.stop_agent(guild.id, "boom")  # idempotent after a failed launch
        guild.execution_engine.stop_agent(guild.id, "boom")

    def test_missing_class_is_an_import_failure(self, guild):
        probe = _probe(guild, "probe", GuildTopics.AGENT_LIFECYCLE_TOPIC)
        spec = AgentSpec(id="ghost", name="ghost", description="ghost", class_name="no_such_module.GhostAgent")
        self._launch(guild, spec, new_launch_id())
        assert _wait_for(lambda: bool(self._events(probe, "ghost")))
        assert self._events(probe, "ghost")[0].reason == LaunchFailureReason.AGENT_IMPORT_FAILED
        assert _wait_for(lambda: not guild.execution_engine.is_agent_running(guild.id, "ghost"))

    def test_invalid_properties_are_an_invalid_spec(self, guild):
        probe = _probe(guild, "probe", GuildTopics.AGENT_LIFECYCLE_TOPIC)
        spec = _spec(MisconfiguredAgent, "bad")
        self._launch(guild, spec, new_launch_id())
        assert _wait_for(lambda: bool(self._events(probe, "bad")))
        assert self._events(probe, "bad")[0].reason == LaunchFailureReason.INVALID_SPEC

    def test_other_agents_keep_running(self, guild):
        probe = _probe(guild, "probe", GuildTopics.AGENT_LIFECYCLE_TOPIC)
        self._launch(guild, _spec(ExplodingAgent, "boom"), new_launch_id())
        guild.launch_agent(_spec(EchoAgent, "echo"), launch_id=new_launch_id())
        assert _wait_for(lambda: guild.execution_engine.is_agent_running(guild.id, "echo"))
        assert _wait_for(lambda: any(e.phase == AgentLaunchPhase.READY for e in self._events(probe, "echo")))


# -- the manager ---------------------------------------------------------------------------------


class TestGuildManagerLaunches:
    def test_manager_carries_no_spec_and_relaunch_does_not_nest(self, database, org_id):
        builder = _builder().add_agent_spec(_spec(EchoAgent, "echo"))
        guild = builder.bootstrap(database, org_id)
        manager_id = GuildHelper.get_manager_agent_id(guild.id)
        try:
            assert _wait_for(lambda: _row(database, guild.id, "echo").status == AgentStatus.RUNNING)
            manager_row = _row(database, guild.id, manager_id)
            assert set(manager_row.properties) == {"database_url", "organization_id"}
            assert "guild_spec" not in manager_row.spec_data["properties"]
        finally:
            guild.shutdown()

        sizes = []
        for _ in range(3):
            stored = _guild_row(database, guild.id)
            with Session(Metastore.get_engine(database)) as session:
                spec = GuildModel.get_by_id(session, guild.id).to_guild_spec()
            sizes.append(len(spec.model_dump_json()))
            relaunched = GuildBuilder.from_spec(spec).bootstrap(database, stored.organization_id)
            try:
                assert _wait_for(lambda: _row(database, guild.id, "echo").status == AgentStatus.RUNNING)
            finally:
                relaunched.shutdown()
        assert len(set(sizes)) == 1, sizes
        assert set(_row(database, guild.id, manager_id).properties) == {"database_url", "organization_id"}

    def test_legacy_manager_row_is_healed(self, database, org_id):
        builder = _builder().add_agent_spec(_spec(EchoAgent, "echo"))
        spec = builder.build_spec()
        manager_id = GuildHelper.get_manager_agent_id(spec.id)
        legacy = AgentSpec(
            id=manager_id,
            name=GuildHelper.get_manager_agent_name(spec.id),
            description="legacy manager",
            class_name="rustic_ai.core.agents.system.guild_manager_agent.GuildManagerAgent",
            properties={"database_url": database, "organization_id": org_id, "guild_spec": spec.model_dump()},
        )
        with Session(Metastore.get_engine(database)) as session:
            model = GuildModel.from_guild_spec(spec, org_id)
            session.add(model)
            session.add(AgentModel.from_agent_spec(spec.id, spec.agents[0], position=0))
            legacy_row = AgentModel.from_agent_spec(spec.id, legacy, position=1)
            # Written by an older release, whose props kept the copy.
            legacy_row.properties = {**legacy_row.properties, "guild_spec": spec.model_dump(mode="json")}
            legacy_row.spec_data = {
                **legacy_row.spec_data,
                "properties": {**legacy_row.spec_data["properties"], "guild_spec": spec.model_dump(mode="json")},
            }
            session.add(legacy_row)
            session.commit()
        assert "guild_spec" in _row(database, spec.id, manager_id).properties

        with Session(Metastore.get_engine(database)) as session:
            stored_spec = GuildModel.get_by_id(session, spec.id).to_guild_spec()
        guild = GuildBuilder.from_spec(stored_spec).bootstrap(database, org_id)
        try:
            row = _row(database, spec.id, manager_id)
            assert "guild_spec" not in row.properties
            assert "guild_spec" not in row.spec_data["properties"]
            assert _wait_for(lambda: _row(database, spec.id, "echo").status == AgentStatus.RUNNING)
        finally:
            guild.shutdown()

    def test_failed_agent_is_recorded_and_others_run(self, database, org_id):
        builder = _builder().add_agent_spec(_spec(EchoAgent, "echo")).add_agent_spec(_spec(ExplodingAgent, "boom"))
        guild = builder.bootstrap(database, org_id)
        try:
            probe = _probe(guild, "observer", GuildTopics.GUILD_STATUS_TOPIC, essential=True)
            assert _wait_for(lambda: _row(database, guild.id, "boom").status == AgentStatus.ERROR)
            row = _row(database, guild.id, "boom")
            failure = AgentLaunchFailure.model_validate(row.last_error)
            assert failure.reason == LaunchFailureReason.AGENT_INIT_FAILED and failure.terminal
            assert _wait_for(lambda: _row(database, guild.id, "echo").status == AgentStatus.RUNNING)
            assert _wait_for(lambda: _guild_row(database, guild.id).status == GuildStatus.ERROR)
            # One agent's failure isn't the manager's: its own row says it runs.
            manager_row = _row(database, guild.id, GuildHelper.get_manager_agent_id(guild.id))
            assert manager_row.status == AgentStatus.RUNNING and manager_row.last_error is None

            # The next report (any heartbeat triggers one) carries the failure.
            probe.clear_messages()
            ping = _probe(guild, "ping")
            ping.publish(HealthConstants.HEARTBEAT_TOPIC, HealthCheckRequest())
            assert _wait_for(lambda: bool(_messages_of(probe, AgentsHealthReport)))
            report = AgentsHealthReport.model_validate(_messages_of(probe, AgentsHealthReport)[-1].payload)
            assert report.agents["boom"].checkstatus == HeartbeatStatus.ERROR
            assert report.agents["boom"].failure.reason == LaunchFailureReason.AGENT_INIT_FAILED
        finally:
            guild.shutdown()

    def test_retry_uses_a_new_launch(self, database, org_id):
        builder = _builder().add_agent_spec(_spec(ExplodingAgent, "boom"))
        guild = builder.bootstrap(database, org_id)
        try:
            assert _wait_for(lambda: _row(database, guild.id, "boom").status == AgentStatus.ERROR)
            first = AgentLaunchFailure.model_validate(_row(database, guild.id, "boom").last_error)

            platform = _probe(guild, PlatformSenders.PLATFORM_API, GuildTopics.SYSTEM_TOPIC)
            platform.publish(GuildTopics.SYSTEM_TOPIC, RetryAgentLaunchRequest(requested_by="u1"))
            assert _wait_for(lambda: bool(_messages_of(platform, RetryAgentLaunchResponse)))
            response = RetryAgentLaunchResponse.model_validate(
                _messages_of(platform, RetryAgentLaunchResponse)[0].payload
            )
            assert response.retried == ["boom"]

            def relaunched_and_failed():
                row = _row(database, guild.id, "boom")
                return row.last_error is not None and row.last_error["launch_id"] != first.launch_id

            assert _wait_for(relaunched_and_failed)
        finally:
            guild.shutdown()

    def test_evidence_withdraws_a_failure_from_silence(self, database, org_id):
        guild = _builder().add_agent_spec(_spec(EchoAgent, "echo")).bootstrap(database, org_id)
        try:
            assert _wait_for(lambda: _row(database, guild.id, "echo").status == AgentStatus.RUNNING)
            observer = _probe(guild, "observer", GuildTopics.GUILD_STATUS_TOPIC, essential=True)
            ping = _probe(guild, "ping")
            ping.publish(HealthConstants.HEARTBEAT_TOPIC, HealthCheckRequest())
            assert _wait_for(lambda: bool(_messages_of(observer, AgentsHealthReport)))
            report = AgentsHealthReport.model_validate(_messages_of(observer, AgentsHealthReport)[-1].payload)
            launch_id = report.agents["echo"].launch_id
            assert launch_id

            platform = _probe(guild, "forge", GuildTopics.AGENT_LIFECYCLE_TOPIC)
            platform.publish(
                GuildTopics.AGENT_LIFECYCLE_TOPIC,
                AgentLaunchEvent(
                    guild_id=guild.id,
                    agent_id="echo",
                    launch_id=launch_id,
                    phase=AgentLaunchPhase.FAILED,
                    reason=LaunchFailureReason.DISPATCH_TIMEOUT,
                    terminal=True,
                ),
            )
            assert _wait_for(lambda: _row(database, guild.id, "echo").status == AgentStatus.ERROR)

            platform.publish(
                GuildTopics.AGENT_LIFECYCLE_TOPIC,
                AgentLaunchEvent(
                    guild_id=guild.id, agent_id="echo", launch_id=launch_id, phase=AgentLaunchPhase.RECOVERED
                ),
            )
            assert _wait_for(lambda: _row(database, guild.id, "echo").last_error is None)
            ping.publish(HealthConstants.HEARTBEAT_TOPIC, HealthCheckRequest())
            assert _wait_for(lambda: _row(database, guild.id, "echo").status == AgentStatus.RUNNING)
        finally:
            guild.shutdown()

    @staticmethod
    def _fail_from_silence(guild: Guild, database: str) -> str:
        """Fail the running echo agent's launch with dispatch_timeout; returns the launch id."""
        observer = _probe(guild, "observer", GuildTopics.GUILD_STATUS_TOPIC, essential=True)
        ping = _probe(guild, "ping")
        ping.publish(HealthConstants.HEARTBEAT_TOPIC, HealthCheckRequest())
        assert _wait_for(lambda: bool(_messages_of(observer, AgentsHealthReport)))
        report = AgentsHealthReport.model_validate(_messages_of(observer, AgentsHealthReport)[-1].payload)
        launch_id = report.agents["echo"].launch_id
        assert launch_id
        platform = _probe(guild, "forge", GuildTopics.AGENT_LIFECYCLE_TOPIC)
        platform.publish(
            GuildTopics.AGENT_LIFECYCLE_TOPIC,
            AgentLaunchEvent(
                guild_id=guild.id,
                agent_id="echo",
                launch_id=launch_id,
                phase=AgentLaunchPhase.FAILED,
                reason=LaunchFailureReason.DISPATCH_TIMEOUT,
                terminal=True,
            ),
        )
        assert _wait_for(lambda: _row(database, guild.id, "echo").status == AgentStatus.ERROR)
        return launch_id

    def test_the_launchs_own_heartbeat_withdraws_a_failure_from_silence(self, database, org_id):
        guild = _builder().add_agent_spec(_spec(EchoAgent, "echo")).bootstrap(database, org_id)
        try:
            assert _wait_for(lambda: _row(database, guild.id, "echo").status == AgentStatus.RUNNING)
            self._fail_from_silence(guild, database)
            _probe(guild, "ping2").publish(HealthConstants.HEARTBEAT_TOPIC, HealthCheckRequest())
            assert _wait_for(lambda: _row(database, guild.id, "echo").status == AgentStatus.RUNNING)
            assert _row(database, guild.id, "echo").last_error is None
        finally:
            guild.shutdown()

    @pytest.mark.parametrize("failed_launch_runs", [True, False])
    def test_retry_withdraws_only_when_the_failed_launch_runs(self, database, org_id, failed_launch_runs):
        guild = _builder().add_agent_spec(_spec(EchoAgent, "echo")).bootstrap(database, org_id)
        try:
            assert _wait_for(lambda: _row(database, guild.id, "echo").status == AgentStatus.RUNNING)
            launch_id = self._fail_from_silence(guild, database)
            manager = _manager(guild)
            asked = []

            def is_launch_running(guild_id: str, agent_id: str, launch: str) -> bool:
                asked.append((guild_id, agent_id, launch))
                return failed_launch_runs

            # The engine lists the agent either way: only the failed launch's own status decides.
            manager.guild.execution_engine.is_launch_running = is_launch_running
            platform = _probe(guild, PlatformSenders.PLATFORM_API, GuildTopics.SYSTEM_TOPIC)
            platform.publish(GuildTopics.SYSTEM_TOPIC, RetryAgentLaunchRequest(requested_by="u1"))
            assert _wait_for(lambda: bool(_messages_of(platform, RetryAgentLaunchResponse)))
            response = RetryAgentLaunchResponse.model_validate(
                _messages_of(platform, RetryAgentLaunchResponse)[0].payload
            )
            assert response.retried == ["echo"]
            assert asked == [(guild.id, "echo", launch_id)]
            current = manager.launch_tracker.current_launch("echo")
            if failed_launch_runs:
                assert current == launch_id, "withdrawn: nothing stopped or started"
            else:
                assert current != launch_id, "relaunched under a new launch id"
        finally:
            guild.shutdown()

    def test_a_launch_follows_the_live_launch_the_engine_names(self, database, org_id, monkeypatch):
        guild = _builder().add_agent_spec(_spec(EchoAgent, "echo")).bootstrap(database, org_id)
        try:
            assert _wait_for(lambda: _row(database, guild.id, "echo").status == AgentStatus.RUNNING)
            manager = _manager(guild)
            # A platform that refused a second copy: nothing new starts, and the engine names the
            # launch that runs.
            monkeypatch.setattr(manager.guild, "launch_agent", lambda spec, launch_id=None: None)
            engine = manager.guild.execution_engine
            engine.current_launch_id = lambda guild_id, agent_id: "live" if agent_id == "late" else None
            spec = _spec(EchoAgent, "late")
            manager.guild.register_agent(spec)
            assert manager._start_launch(None, spec) is True
            assert manager.launch_tracker.current_launch("late") == "live"
            assert manager.launch_tracker.deadline_of("late") is not None
        finally:
            guild.shutdown()

    def test_a_heartbeat_of_the_live_launch_named_later_is_followed(self, database, org_id, monkeypatch):
        """A spawn resent after the store came back is answered with the agent's live launch after
        run_agent returned: the manager follows that launch from its first heartbeat."""
        guild = _builder().add_agent_spec(_spec(EchoAgent, "echo")).bootstrap(database, org_id)
        try:
            assert _wait_for(lambda: _row(database, guild.id, "echo").status == AgentStatus.RUNNING)
            manager = _manager(guild)
            monkeypatch.setattr(manager.guild, "launch_agent", lambda spec, launch_id=None: None)
            engine = manager.guild.execution_engine
            named: Dict[str, str] = {}
            engine.current_launch_id = lambda guild_id, agent_id: named.get(agent_id)
            spec = _spec(EchoAgent, "late")
            manager.guild.register_agent(spec)
            assert manager._start_launch(None, spec) is True
            requested = manager.launch_tracker.current_launch("late")
            heartbeat = Heartbeat(checktime=utc_now(), checkstatus=HeartbeatStatus.OK, checkmeta={}, launch_id="live")
            # Before the engine names it, another launch's heartbeat is ignored.
            assert manager._follow_engine_launch("late", "live") is False
            named["late"] = "live"
            assert manager._follow_engine_launch("late", "live") is True
            assert manager.launch_tracker.current_launch("late") == "live"
            assert manager.launch_tracker.accept_heartbeat("late", heartbeat) is True
            # A late heartbeat of the replaced launch is not followed back.
            assert manager._follow_engine_launch("late", requested) is False
            assert manager.launch_tracker.current_launch("late") == "live"
        finally:
            guild.shutdown()

    def test_restart_keeps_terminal_failures(self, database, org_id):
        builder = _builder().add_agent_spec(_spec(ExplodingAgent, "boom"))
        guild = builder.bootstrap(database, org_id)
        try:
            assert _wait_for(lambda: _row(database, guild.id, "boom").status == AgentStatus.ERROR)
            first = _row(database, guild.id, "boom").last_error
        finally:
            guild.shutdown()
        with Session(Metastore.get_engine(database)) as session:
            spec = GuildModel.get_by_id(session, guild.id).to_guild_spec()
        again = GuildBuilder.from_spec(spec).bootstrap(database, org_id)
        try:
            time.sleep(0.5)
            # Not relaunched: the recorded failure stands until someone retries.
            assert _row(database, guild.id, "boom").last_error == first
            assert _row(database, guild.id, "boom").status == AgentStatus.ERROR
        finally:
            again.shutdown()

    def test_launch_deadline(self, database, org_id):
        builder = _builder(MultiThreadedEngine.get_qualified_class_name(), launch_deadline_seconds=0.5)
        guild = builder.add_agent_spec(_spec(SlowAgent, "slow")).bootstrap(database, org_id)
        try:
            assert _wait_for(lambda: _row(database, guild.id, "slow").last_error is not None, timeout=15)
            failure = AgentLaunchFailure.model_validate(_row(database, guild.id, "slow").last_error)
            assert failure.reason == LaunchFailureReason.LAUNCH_DEADLINE_EXCEEDED
            assert _row(database, guild.id, "slow").status == AgentStatus.ERROR
        finally:
            guild.shutdown()

    def test_member_can_launch_agents(self, database, org_id):
        guild = _builder().bootstrap(database, org_id)
        try:
            member = _probe(guild, "member", GuildTopics.SYSTEM_TOPIC)
            time.sleep(0.3)
            member.publish(GuildTopics.SYSTEM_TOPIC, AgentLaunchRequest(agent_spec=_spec(EchoAgent, "added")))
            assert _wait_for(lambda: bool(_messages_of(member, AgentLaunchResponse)))
            assert (
                AgentLaunchResponse.model_validate(_messages_of(member, AgentLaunchResponse)[0].payload).status_code
                == 201
            )
            assert _wait_for(lambda: _row(database, guild.id, "added").status == AgentStatus.RUNNING)
        finally:
            guild.shutdown()

    def test_requester_hears_the_agent_is_ready(self, database, org_id):
        guild = _builder().bootstrap(database, org_id)
        try:
            member = _probe(guild, "member", GuildTopics.SYSTEM_TOPIC)
            time.sleep(0.3)
            member.publish(GuildTopics.SYSTEM_TOPIC, AgentLaunchRequest(agent_spec=_spec(EchoAgent, "added")))
            assert _wait_for(lambda: bool(_messages_of(member, AgentLaunchResult)))
            results = _messages_of(member, AgentLaunchResult)
            result = AgentLaunchResult.model_validate(results[0].payload)
            assert result.outcome == "ready" and result.agent_name == "added" and result.failure is None
            response = AgentLaunchResponse.model_validate(_messages_of(member, AgentLaunchResponse)[0].payload)
            assert response.agent_name == "added" and response.status == "Agent launch requested"
            time.sleep(0.5)
            # Answered once: later heartbeats don't repeat it.
            assert len(_messages_of(member, AgentLaunchResult)) == 1
            assert results[0].in_response_to is not None
        finally:
            guild.shutdown()

    def test_requester_hears_why_a_launch_failed_and_the_retry(self, database, org_id):
        guild = _builder().bootstrap(database, org_id)
        try:
            member = _probe(guild, "member", GuildTopics.SYSTEM_TOPIC)
            time.sleep(0.3)
            member.publish(GuildTopics.SYSTEM_TOPIC, AgentLaunchRequest(agent_spec=_spec(ExplodingAgent, "boom")))
            assert _wait_for(lambda: bool(_messages_of(member, AgentLaunchResult)))
            result = AgentLaunchResult.model_validate(_messages_of(member, AgentLaunchResult)[0].payload)
            assert result.outcome == "failed"
            assert result.failure is not None and result.failure.reason == LaunchFailureReason.AGENT_INIT_FAILED
            # One message about the failure, not an error as well.
            assert not _messages_of(member, ErrorMessage)
            assert not _messages_of(member, AgentLaunchResponse)

            platform = _probe(guild, PlatformSenders.PLATFORM_API, GuildTopics.SYSTEM_TOPIC)
            platform.publish(GuildTopics.SYSTEM_TOPIC, RetryAgentLaunchRequest(agent_ids=["boom"], requested_by="u1"))
            # The retry's outcome reaches the original requester too.
            assert _wait_for(lambda: len(_messages_of(member, AgentLaunchResult)) == 2)
            second = AgentLaunchResult.model_validate(_messages_of(member, AgentLaunchResult)[1].payload)
            assert second.launch_id != result.launch_id and second.outcome == "failed"
        finally:
            guild.shutdown()

    def test_agents_launched_with_the_guild_send_no_outcome(self, database, org_id):
        guild = _builder().add_agent_spec(_spec(ExplodingAgent, "boom")).bootstrap(database, org_id)
        try:
            observer = _probe(guild, "observer", GuildTopics.SYSTEM_TOPIC, GuildTopics.DEFAULT_TOPICS[0])
            assert _wait_for(lambda: _row(database, guild.id, "boom").status == AgentStatus.ERROR)
            time.sleep(0.3)
            assert not _messages_of(observer, AgentLaunchResult)
        finally:
            guild.shutdown()

    def test_rejected_credentials_fail_a_running_agent_until_it_is_restarted(self, database, org_id):
        guild = _builder().bootstrap(database, org_id)
        try:
            manager = _manager(guild)
            agent = _probe(guild, "worker", GuildTopics.AGENT_LIFECYCLE_TOPIC)
            other = _probe(guild, "other", GuildTopics.AGENT_LIFECYCLE_TOPIC)
            manager.guild.register_agent(agent.get_spec())
            manager.guild.register_agent(other.get_spec())
            time.sleep(0.3)

            # Only an agent can report its own credentials.
            other.publish(
                GuildTopics.AGENT_LIFECYCLE_TOPIC,
                AgentCredentialEvent.rejected(guild.id, "worker", None, 401, "nope"),
            )
            time.sleep(0.3)
            assert manager.launch_tracker.failure("worker") is None

            agent.publish(
                GuildTopics.AGENT_LIFECYCLE_TOPIC,
                AgentCredentialEvent.rejected(guild.id, "worker", "llm", 401, "invalid x-api-key"),
            )
            assert _wait_for(lambda: manager.launch_tracker.failure("worker") is not None)
            failure = manager.launch_tracker.failure("worker")
            assert failure.reason == LaunchFailureReason.CREDENTIAL_REJECTED and failure.terminal
            assert "llm" in failure.message and "HTTP 401" in failure.message
            assert "invalid x-api-key" not in failure.message
            assert _wait_for(lambda: _guild_row(database, guild.id).status == GuildStatus.ERROR)
            assert _row_or_none(database, guild.id, "worker") is None or (
                _row(database, guild.id, "worker").status == AgentStatus.ERROR
            )
        finally:
            guild.shutdown()

    def test_removing_an_agent_clears_its_health(self, database, org_id):
        guild = _builder().add_agent_spec(_spec(ExplodingAgent, "boom")).bootstrap(database, org_id)
        try:
            assert _wait_for(lambda: _guild_row(database, guild.id).status == GuildStatus.ERROR)
            observer = _probe(guild, "observer", GuildTopics.GUILD_STATUS_TOPIC, essential=True)
            member = _probe(guild, "member", GuildTopics.SYSTEM_TOPIC)
            time.sleep(0.3)
            member.publish(GuildTopics.SYSTEM_TOPIC, RemoveAgentRequest(agent_id="boom"))
            assert _wait_for(lambda: bool(_messages_of(observer, AgentsHealthReport)))
            report = AgentsHealthReport.model_validate(_messages_of(observer, AgentsHealthReport)[-1].payload)
            assert "boom" not in report.agents
            assert _wait_for(lambda: _guild_row(database, guild.id).status != GuildStatus.ERROR)
        finally:
            guild.shutdown()


# -- the proxy and the manager --------------------------------------------------------------------


class TestProxyAndManager:
    def _guild_with_user(self, database, org_id, user: str, builder: Optional[GuildBuilder] = None):
        guild = (builder or _builder()).bootstrap(database, org_id)
        probe = _probe(
            guild,
            "gateway-probe",
            GuildTopics.SYSTEM_TOPIC,
            UserProxyAgent.get_user_notifications_topic(user),
            "default_topic",
        )
        time.sleep(0.3)
        probe.publish(GuildTopics.SYSTEM_TOPIC, UserAgentCreationRequest(user_id=user, user_name=user))
        assert _wait_for(lambda: bool(_messages_of(probe, UserAgentCreationResponse)))
        created = UserAgentCreationResponse.model_validate(_messages_of(probe, UserAgentCreationResponse)[0].payload)
        assert created.status_code == 201
        assert _wait_for(lambda: guild_running(guild, UserProxyAgent.get_user_agent_id(user)))
        probe.clear_messages()
        return guild, probe

    def _send_as_user(self, probe, user: str, topics, payload: BaseModel, fmt: Optional[str] = None) -> None:
        gemgen = GemstoneGenerator(77)
        msg_id = gemgen.get_id(Priority.NORMAL)
        inner = Message(
            id_obj=msg_id,
            topics=topics,
            sender=AgentTag(id=user, name=user),
            payload=payload.model_dump(),
            format=fmt or get_qualified_class_name(type(payload)),
        )
        probe.publish_dict(
            topic=UserProxyAgent.get_user_inbox_topic(user),
            payload=inner.model_dump(),
            format=Message,
            msg_id=msg_id,
        )

    def test_proxy_still_forwards_conversation(self, database, org_id):
        user = "u" + uuid.uuid4().hex[:6]
        guild, probe = self._guild_with_user(database, org_id, user)
        try:

            class Hello(BaseModel):
                text: str

            self._send_as_user(probe, user, "default_topic", Hello(text="hi"))
            assert _wait_for(
                lambda: any(
                    m.topic_published_to == "default_topic" and m.payload.get("text") == "hi"
                    for m in probe.get_messages()
                )
            )
            assert not _messages_of(probe, ErrorMessage)
        finally:
            guild.shutdown()

    def test_guild_route_from_a_user_proxy_can_launch_agents(self, database, org_id):
        """``/add-agent``: the guild routes what a user's proxy sends to ``system_topic``.

        The user names only a conversation topic; the route the guild declares makes it an
        ``AgentLaunchRequest``. That is the guild's design, so the manager accepts it.
        """
        user = "u" + uuid.uuid4().hex[:6]
        route = RoutingRule(
            agent_type=UserProxyAgent.get_qualified_class_name(),
            message_format="tests.AddAgent",
            transformer=FunctionalTransformer(
                handler=(
                    '{"topics": "system_topic", "format": "%s", "payload": {"agent_spec": {"id": payload.agent_id, '
                    '"name": payload.agent_id, "description": "added by a user", "class_name": "%s"}}}'
                )
                % (get_qualified_class_name(AgentLaunchRequest), EchoAgent.get_qualified_class_name()),
            ),
            route_times=-1,
        )
        guild, probe = self._guild_with_user(database, org_id, user, _builder().add_route(route))
        try:

            class AddAgent(BaseModel):
                agent_id: str

            self._send_as_user(probe, user, "default_topic", AddAgent(agent_id="added"), fmt="tests.AddAgent")
            assert _wait_for(lambda: _row_or_none(database, guild.id, "added") is not None)
            assert _wait_for(lambda: guild_running(guild, "added"))
            assert not _messages_of(probe, ErrorMessage)
        finally:
            guild.shutdown()

    def test_requests_from_a_proxy_id_are_protocol_requests(self, database, org_id):
        guild = _builder().bootstrap(database, org_id)
        try:
            proxy_like = _probe(guild, UserProxyAgent.get_user_agent_id("alice"), GuildTopics.SYSTEM_TOPIC)
            time.sleep(0.3)
            proxy_like.publish(GuildTopics.SYSTEM_TOPIC, AgentLaunchRequest(agent_spec=_spec(EchoAgent, "x")))
            assert _wait_for(lambda: bool(_messages_of(proxy_like, AgentLaunchResponse)))
            assert _wait_for(lambda: _row_or_none(database, guild.id, "x") is not None)
        finally:
            guild.shutdown()

    def test_late_events_for_a_removed_agent_are_ignored(self, database, org_id):
        guild = _builder().add_agent_spec(_spec(EchoAgent, "echo")).bootstrap(database, org_id)
        try:
            manager = _manager(guild)
            assert _wait_for(lambda: guild_running(guild, "echo"))
            launch = manager.launch_tracker.current_launch("echo")
            manager.guild.remove_agent("echo")
            manager.launch_tracker.forget("echo")
            member = _probe(guild, "runtime", GuildTopics.AGENT_LIFECYCLE_TOPIC)
            time.sleep(0.3)
            member.publish(
                GuildTopics.AGENT_LIFECYCLE_TOPIC,
                AgentLaunchEvent(
                    guild_id=guild.id,
                    agent_id="echo",
                    launch_id=launch or "L",
                    phase=AgentLaunchPhase.FAILED,
                    reason=LaunchFailureReason.CRASHED,
                    terminal=True,
                ),
            )
            time.sleep(0.5)
            assert manager.launch_tracker.failure("echo") is None
            assert _guild_row(database, guild.id).status != GuildStatus.ERROR
        finally:
            guild.shutdown()

    def test_user_agents_include_unregistered_proxies(self, database, org_id):
        guild = _builder().bootstrap(database, org_id)
        try:
            manager = _manager(guild)
            ids = manager._user_agent_ids(["upa-ghost", "some-agent"])
            assert "upa-ghost" in ids and "some-agent" not in ids
        finally:
            guild.shutdown()

    def test_creating_a_proxy_relaunches_one_that_is_down(self, database, org_id):
        user = "u" + uuid.uuid4().hex[:6]
        guild, probe = self._guild_with_user(database, org_id, user)
        proxy_id = UserProxyAgent.get_user_agent_id(user)
        try:
            probe.publish(GuildTopics.SYSTEM_TOPIC, UserAgentCreationRequest(user_id=user, user_name=user))
            assert _wait_for(lambda: bool(_messages_of(probe, ConflictResponse)))
            probe.clear_messages()

            manager_engine = _manager(guild).guild.execution_engine
            manager_engine.stop_agent(guild.id, proxy_id)
            assert not manager_engine.is_agent_running(guild.id, proxy_id)

            probe.publish(GuildTopics.SYSTEM_TOPIC, UserAgentCreationRequest(user_id=user, user_name=user))
            assert _wait_for(lambda: bool(_messages_of(probe, UserAgentCreationResponse)))
            response = UserAgentCreationResponse.model_validate(
                _messages_of(probe, UserAgentCreationResponse)[0].payload
            )
            assert response.status_code == 201 and response.status == "Agent launch requested"
            assert _wait_for(lambda: manager_engine.is_agent_running(guild.id, proxy_id))
        finally:
            guild.shutdown()


def _manager(guild: Guild):
    wrapper = guild.execution_engine.agent_tracker.get_agent_wrapper(
        guild.id, GuildHelper.get_manager_agent_id(guild.id)
    )
    assert _wait_for(lambda: getattr(wrapper.agent, "guild", None) is not None)
    return wrapper.agent


def guild_running(guild: Guild, agent_id: str) -> bool:
    manager = _manager(guild)
    return manager.guild.execution_engine.is_agent_running(guild.id, agent_id)


# -- bootstrap and the metastore ------------------------------------------------------------------


def test_manager_launch_failure_marks_the_guild(database, org_id, monkeypatch):
    builder = _builder().add_agent_spec(_spec(EchoAgent, "echo"))
    original = Guild.launch_agent

    def fail_manager(self, agent_spec, *args, **kwargs):
        if agent_spec.id.endswith("#manager_agent"):
            raise RuntimeError("manager cannot start")
        return original(self, agent_spec, *args, **kwargs)

    monkeypatch.setattr(Guild, "launch_agent", fail_manager)
    spec_id = builder.build_spec().id
    with pytest.raises(RuntimeError):
        builder.bootstrap(database, org_id)
    row = _guild_row(database, spec_id)
    assert row.status == GuildStatus.ERROR
    assert AgentLaunchFailure.model_validate(row.last_error).terminal


def test_failed_relaunch_marks_the_manager_row(database, org_id, monkeypatch):
    builder = _builder().add_agent_spec(_spec(EchoAgent, "echo"))
    guild = builder.bootstrap(database, org_id)
    manager_id = GuildHelper.get_manager_agent_id(guild.id)
    try:
        assert _wait_for(lambda: _row(database, guild.id, manager_id).status == AgentStatus.RUNNING)
    finally:
        guild.shutdown()

    original = Guild.launch_agent

    def fail_manager(self, agent_spec, *args, **kwargs):
        if agent_spec.id == manager_id:
            raise RuntimeError("manager cannot start")
        return original(self, agent_spec, *args, **kwargs)

    monkeypatch.setattr(Guild, "launch_agent", fail_manager)
    with pytest.raises(RuntimeError):
        builder.bootstrap(database, org_id)
    manager_row = _row(database, guild.id, manager_id)
    assert manager_row.status == AgentStatus.ERROR
    failure = AgentLaunchFailure.model_validate(manager_row.last_error)
    assert failure.terminal
    assert failure == AgentLaunchFailure.model_validate(_guild_row(database, guild.id).last_error)


def test_manager_row_says_running_once_the_manager_is_up(database, org_id):
    guild = _builder().add_agent_spec(_spec(EchoAgent, "echo")).bootstrap(database, org_id)
    try:
        manager_id = GuildHelper.get_manager_agent_id(guild.id)
        assert _wait_for(lambda: _row(database, guild.id, manager_id).status == AgentStatus.RUNNING)
        assert _row(database, guild.id, manager_id).last_error is None
        assert _wait_for(lambda: _row(database, guild.id, "echo").status == AgentStatus.RUNNING)
        assert _wait_for(lambda: _guild_row(database, guild.id).status == GuildStatus.RUNNING)
    finally:
        guild.shutdown()


def test_missing_last_error_columns_are_added(tmp_path):
    url = f"sqlite:///{tmp_path / 'legacy.db'}"
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE guilds (id VARCHAR PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE agents (id VARCHAR PRIMARY KEY)"))
    Metastore.add_missing_columns(engine)
    Metastore.add_missing_columns(engine)  # idempotent
    inspector = inspect(engine)
    assert "last_error" in {c["name"] for c in inspector.get_columns("guilds")}
    assert "last_error" in {c["name"] for c in inspector.get_columns("agents")}
