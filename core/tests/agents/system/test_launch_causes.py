"""Causes and verdicts of launch failures, and the launch phase on heartbeats."""

from datetime import datetime, timedelta, timezone
import errno
import socket
from types import SimpleNamespace

import pytest

from rustic_ai.core.agents.system.launch import (
    AgentLaunchEvent,
    AgentLaunchFailure,
    AgentLaunchPhase,
    LaunchFailureCause,
    LaunchFailureError,
    LaunchFailureReason,
    PreparingStage,
    failure_is_terminal,
)
from rustic_ai.core.agents.system.launch_tracker import LaunchTracker
from rustic_ai.core.guild.agent_ext.mixins.health import (
    AgentsHealthReport,
    Heartbeat,
    HeartbeatStatus,
)
from rustic_ai.core.guild.execution.agent_wrapper import (
    AgentWrapper,
    classify_launch_error,
)

T0 = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
Reason = LaunchFailureReason
Cause = LaunchFailureCause


def _event(phase: AgentLaunchPhase, launch_id: str = "L1", **kw) -> AgentLaunchEvent:
    return AgentLaunchEvent(guild_id="g", agent_id="a", launch_id=launch_id, phase=phase, **kw)


class TestVerdicts:
    @pytest.mark.parametrize(
        "reason, cause, final",
        [
            (Reason.DEPENDENCY_INSTALL_FAILED, Cause.DEPENDENCY_UNRESOLVABLE, True),
            (Reason.DEPENDENCY_INSTALL_FAILED, Cause.PACKAGE_MISMATCH, True),
            (Reason.SPAWN_REJECTED, Cause.CONSENT_REQUIRED, True),
            (Reason.DEPENDENCY_INSTALL_FAILED, Cause.NETWORK, False),
            (Reason.DEPENDENCY_INSTALL_FAILED, Cause.SERVICE_ERROR, False),
            (Reason.INTERNAL_ERROR, Cause.DISK_FULL, True),
            (Reason.EXEC_FAILED, Cause.PROGRAM_NOT_RUNNABLE, True),
            (Reason.EXEC_FAILED, Cause.RESOURCES_EXHAUSTED, False),
            (Reason.AGENT_INIT_FAILED, Cause.AGENT_ERROR, True),
            (Reason.AGENT_INIT_FAILED, Cause.TIMEOUT, False),
            (Reason.IMAGE_UNAVAILABLE, Cause.IMAGE_NOT_FOUND, True),
            (Reason.CONTAINER_CREATE_FAILED, Cause.RUNTIME_UNREACHABLE, False),
            (Reason.INTERNAL_ERROR, Cause.FORGE_MISCONFIGURED, True),
        ],
    )
    def test_a_cause_decides(self, reason, cause, final):
        assert failure_is_terminal(reason, cause) is final

    @pytest.mark.parametrize(
        "reason, final",
        [(Reason.CRASH_LOOP, True), (Reason.CREDENTIAL_MISSING, True), (Reason.DEPENDENCY_INSTALL_FAILED, False)],
    )
    def test_without_a_cause_the_reason_decides(self, reason, final):
        assert failure_is_terminal(reason, None) is final
        assert failure_is_terminal(reason, Cause.UNKNOWN) is final


class TestReadingNewFields:
    def test_an_unknown_cause_reads_as_unknown(self):
        event = AgentLaunchEvent.model_validate(
            {"guild_id": "g", "agent_id": "a", "launch_id": "L", "phase": "failed", "cause": "solar_flare"}
        )
        assert event.cause == Cause.UNKNOWN
        failure = AgentLaunchFailure.model_validate(
            {"launch_id": "L", "reason": "exec_failed", "terminal": False, "cause": "x"}
        )
        assert failure.cause == Cause.UNKNOWN

    def test_an_event_without_the_new_fields_reads_as_before(self):
        event = AgentLaunchEvent.model_validate(
            {"guild_id": "g", "agent_id": "a", "launch_id": "L", "phase": "preparing"}
        )
        assert event.cause is None and event.preparing_stage is None and event.retry_in_s is None

    def test_an_unknown_stage_is_dropped(self):
        assert _event(AgentLaunchPhase.PREPARING, preparing_stage="compiling").preparing_stage is None

    def test_a_heartbeat_with_an_unknown_phase_still_reads(self):
        hb = Heartbeat.model_validate(
            {
                "checktime": T0.isoformat(),
                "checkstatus": "starting",
                "launch_phase": "teleporting",
                "preparing_stage": "x",
            }
        )
        assert hb.launch_phase is None and hb.preparing_stage is None

    def test_the_report_carries_when_it_was_built(self):
        report = AgentsHealthReport(generated_at=T0)
        assert report.model_dump(mode="json")["generated_at"] == T0.isoformat()
        assert AgentsHealthReport.model_validate({"agents": {}}).generated_at is None


class TestRetryTimes:
    def test_a_retry_is_timed_by_the_receivers_clock(self):
        sender_time = T0 + timedelta(minutes=10)  # the sender's clock is ten minutes ahead
        event = _event(
            AgentLaunchPhase.RETRYING, reason=Reason.DEPENDENCY_INSTALL_FAILED, next_retry_at=sender_time, retry_in_s=40
        )
        failure = AgentLaunchFailure.from_event(event, received_at=T0)
        assert failure.next_retry_at == T0 + timedelta(seconds=40)

    def test_without_retry_in_s_the_time_is_kept(self):
        event = _event(AgentLaunchPhase.RETRYING, reason=Reason.NODE_LOST, next_retry_at=T0)
        assert AgentLaunchFailure.from_event(event, received_at=T0 + timedelta(hours=1)).next_retry_at == T0

    def test_a_node_restart_shows_no_attempts(self):
        event = _event(
            AgentLaunchPhase.RETRYING,
            reason=Reason.CRASHED,
            attempt=3,
            max_attempts=10,
            detail={"scope": "node_restart"},
        )
        failure = AgentLaunchFailure.from_event(event, received_at=T0)
        assert failure.attempt is None and failure.max_attempts is None
        leader = _event(AgentLaunchPhase.RETRYING, reason=Reason.EXEC_FAILED, attempt=2, max_attempts=5)
        assert AgentLaunchFailure.from_event(leader).attempt == 2

    def test_the_cause_is_kept_on_the_failure(self):
        event = _event(
            AgentLaunchPhase.FAILED,
            reason=Reason.DEPENDENCY_INSTALL_FAILED,
            cause=Cause.DEPENDENCY_UNRESOLVABLE,
            terminal=True,
        )
        assert AgentLaunchFailure.from_event(event).cause == Cause.DEPENDENCY_UNRESOLVABLE


class _Boom(Exception):
    pass


class TestClassifyingAgentStartup:
    def test_an_exception_in_the_constructor_is_an_agent_error(self):
        assert classify_launch_error(ValueError("bad")) == (Reason.AGENT_INIT_FAILED, Cause.AGENT_ERROR)

    @pytest.mark.parametrize(
        "error, cause",
        [
            (ConnectionRefusedError("refused"), Cause.NETWORK),
            (socket.gaierror("no such host"), Cause.NETWORK),
            (OSError(errno.ENETUNREACH, "unreachable"), Cause.NETWORK),
            (TimeoutError("slow"), Cause.TIMEOUT),
            (OSError(errno.ETIMEDOUT, "timed out"), Cause.TIMEOUT),
        ],
    )
    def test_network_errors_and_timeouts_can_clear(self, error, cause):
        assert classify_launch_error(error) == (Reason.AGENT_INIT_FAILED, cause)

    def test_a_network_error_raised_from_is_found(self):
        try:
            try:
                raise ConnectionResetError("reset")
            except ConnectionResetError as inner:
                raise _Boom("client setup failed") from inner
        except _Boom as error:
            assert classify_launch_error(error) == (Reason.AGENT_INIT_FAILED, Cause.NETWORK)

    def test_final_reasons_need_no_cause(self):
        assert classify_launch_error(ImportError("nope")) == (Reason.AGENT_IMPORT_FAILED, None)
        assert classify_launch_error(LaunchFailureError(Reason.CREDENTIAL_MISSING, "key")) == (
            Reason.CREDENTIAL_MISSING,
            None,
        )

    def test_a_launch_failure_error_carries_its_cause(self):
        error = LaunchFailureError(Reason.SPAWN_REJECTED, "an effect is not agreed", cause=Cause.CONSENT_REQUIRED)
        assert classify_launch_error(error) == (Reason.SPAWN_REJECTED, Cause.CONSENT_REQUIRED)
        assert classify_launch_error(LaunchFailureError(Reason.SPAWN_REJECTED, "refused")) == (
            Reason.SPAWN_REJECTED,
            None,
        )

    def test_a_runtime_that_retries_takes_the_causes_verdict(self):
        retried, once = SimpleNamespace(launch_retried_by_runtime=True), SimpleNamespace(
            launch_retried_by_runtime=False
        )
        terminal = AgentWrapper._is_terminal
        assert terminal(retried, AgentLaunchPhase.FAILED, Reason.AGENT_INIT_FAILED, Cause.AGENT_ERROR)
        assert not terminal(retried, AgentLaunchPhase.FAILED, Reason.AGENT_INIT_FAILED, Cause.NETWORK)
        # An engine that launches once: every failure is final.
        assert terminal(once, AgentLaunchPhase.FAILED, Reason.AGENT_INIT_FAILED, Cause.NETWORK)


class TestPhaseOnHeartbeats:
    def test_each_transition_carries_its_phase_stage_and_start(self):
        tracker = LaunchTracker()
        launch = tracker.begin("a", T0)
        hb = tracker.apply(_event(AgentLaunchPhase.REQUESTED, launch), T0)
        assert hb.launch_phase == AgentLaunchPhase.REQUESTED and hb.phase_since == T0

        t1 = T0 + timedelta(seconds=5)
        hb = tracker.apply(_event(AgentLaunchPhase.PREPARING, launch, preparing_stage=PreparingStage.PACKAGES), t1)
        assert (hb.launch_phase, hb.preparing_stage, hb.phase_since) == (
            AgentLaunchPhase.PREPARING,
            PreparingStage.PACKAGES,
            t1,
        )
        # The same stage again keeps its start; a new stage starts anew.
        hb = tracker.apply(
            _event(AgentLaunchPhase.PREPARING, launch, preparing_stage=PreparingStage.PACKAGES),
            t1 + timedelta(seconds=60),
        )
        assert hb.phase_since == t1
        t2 = T0 + timedelta(minutes=2)
        hb = tracker.apply(_event(AgentLaunchPhase.PREPARING, launch, preparing_stage=PreparingStage.IMAGE), t2)
        assert hb.preparing_stage == PreparingStage.IMAGE and hb.phase_since == t2

        t3 = T0 + timedelta(minutes=3)
        hb = tracker.apply(_event(AgentLaunchPhase.STARTED, launch), t3)
        assert hb.launch_phase == AgentLaunchPhase.STARTED and hb.preparing_stage is None and hb.phase_since == t3
        assert hb.checkstatus == HeartbeatStatus.STARTING

        t4 = T0 + timedelta(minutes=4)
        hb = tracker.apply(_event(AgentLaunchPhase.READY, launch), t4)
        assert hb.launch_phase == AgentLaunchPhase.READY and hb.phase_since == t4

    def test_a_retry_carries_its_cause_and_receipt_time(self):
        tracker = LaunchTracker()
        launch = tracker.begin("a", T0)
        hb = tracker.apply(
            _event(
                AgentLaunchPhase.RETRYING,
                launch,
                reason=Reason.DEPENDENCY_INSTALL_FAILED,
                cause=Cause.NETWORK,
                attempt=2,
                max_attempts=5,
                retry_in_s=15,
                next_retry_at=T0 + timedelta(hours=3),
            ),
            T0,
        )
        assert hb.launch_phase == AgentLaunchPhase.RETRYING
        assert hb.failure.cause == Cause.NETWORK and hb.failure.next_retry_at == T0 + timedelta(seconds=15)
        assert tracker.deadline_of("a") == T0 + timedelta(seconds=15) + tracker.deadline

    def test_an_adopted_launch_is_ready_from_now(self):
        tracker = LaunchTracker()
        tracker.begin("a", T0)
        later = T0 + timedelta(minutes=5)
        hb = tracker.apply(_event(AgentLaunchPhase.ADOPTED, "L2"), later)
        assert hb.launch_phase == AgentLaunchPhase.READY and hb.phase_since == later
