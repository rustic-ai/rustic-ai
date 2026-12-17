"""Launch status bookkeeping for the guild manager.

Pure: no messaging, storage or clocks of its own, so every transition can be tested directly. Both
rustic-ai's and Forge's guild managers drive one of these and persist what it returns.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Optional, Set, Tuple

from rustic_ai.core.agents.system.launch import (
    SILENCE_REASONS,
    AgentLaunchEvent,
    AgentLaunchFailure,
    AgentLaunchPhase,
    CredentialNeed,
    LaunchFailureReason,
    PreparingStage,
    new_launch_id,
)
from rustic_ai.core.guild.agent_ext.mixins.health import Heartbeat, HeartbeatStatus

DEFAULT_LAUNCH_DEADLINE = timedelta(minutes=15)

# Failures of an agent that is still running: its own heartbeats keep coming, and must not clear them.
RUNNING_AGENT_FAILURES = frozenset({LaunchFailureReason.CREDENTIAL_REJECTED, LaunchFailureReason.CREDENTIAL_EXPIRED})

# How many forgotten launch ids are remembered per agent, so their late events stay dropped.
_FORGOTTEN_PER_AGENT = 8


@dataclass
class LaunchRecord:
    launch_id: str
    started_at: datetime
    deadline_at: Optional[datetime]
    phase: AgentLaunchPhase = AgentLaunchPhase.REQUESTED
    failure: Optional[AgentLaunchFailure] = None
    seen: Set[Tuple[str, Optional[str], Optional[int], bool]] = field(default_factory=set)
    # When the phase (or, while preparing, the stage) began, by the manager's clock.
    phase_since: Optional[datetime] = None
    preparing_stage: Optional[PreparingStage] = None

    def __post_init__(self) -> None:
        if self.phase_since is None:
            self.phase_since = self.started_at

    def enter(self, phase: AgentLaunchPhase, now: datetime, stage: Optional[PreparingStage] = None) -> None:
        """Move to ``phase``; its start time moves only when the phase or the stage changes."""
        stage = stage if phase == AgentLaunchPhase.PREPARING else None
        if phase != self.phase or stage != self.preparing_stage:
            self.phase_since = now
        self.phase = phase
        self.preparing_stage = stage

    @property
    def failed_terminally(self) -> bool:
        return self.failure is not None and self.failure.terminal


class LaunchTracker:
    """Tracks the current launch of each agent and turns launch facts into health."""

    def __init__(self, deadline: timedelta = DEFAULT_LAUNCH_DEADLINE):
        self.deadline = deadline
        self._records: Dict[str, LaunchRecord] = {}
        self._forgotten: Dict[str, List[str]] = {}

    # -- starting and adopting launches -------------------------------------------------------

    def begin(self, agent_id: str, now: datetime, launch_id: Optional[str] = None) -> str:
        """Start tracking a new launch of ``agent_id``. Any earlier launch is forgotten."""
        launch_id = launch_id or new_launch_id()
        self._records[agent_id] = LaunchRecord(launch_id=launch_id, started_at=now, deadline_at=now + self.deadline)
        return launch_id

    def adopt_running(self, agent_id: str, now: datetime, launch_id: Optional[str] = None) -> None:
        """Track an agent that is already running (found on restart). No deadline applies."""
        self._records[agent_id] = LaunchRecord(
            launch_id=launch_id or "",
            started_at=now,
            deadline_at=None,
            phase=AgentLaunchPhase.READY,
        )

    def restore(self, agent_id: str, failure: AgentLaunchFailure, now: datetime) -> None:
        """Rebuild a recorded failure after the manager restarts."""
        self._records[agent_id] = LaunchRecord(
            launch_id=failure.launch_id,
            started_at=now,
            deadline_at=None,
            phase=AgentLaunchPhase.FAILED,
            failure=failure,
        )

    def forget(self, agent_id: str) -> None:
        """Stop tracking ``agent_id``. Late events of the forgotten launch stay dropped."""
        record = self._records.pop(agent_id, None)
        if record and record.launch_id:
            self._remember_forgotten(agent_id, record.launch_id)

    def follow_live_launch(self, agent_id: str, requested: str, live: str) -> bool:
        """The platform answered the launch ``requested`` with the agent's live launch ``live``: it
        refused a second copy. The record follows the live launch and keeps its deadline, which
        holds until that launch is reported running. False if the record no longer holds
        ``requested``."""
        record = self._records.get(agent_id)
        if record is None or record.launch_id != requested:
            return False
        if live != requested:
            self._remember_forgotten(agent_id, requested)
            self._unforget(agent_id, live)
            record.launch_id = live
            record.seen.clear()
        return True

    def _remember_forgotten(self, agent_id: str, launch_id: str) -> None:
        forgotten = self._forgotten.setdefault(agent_id, [])
        forgotten.append(launch_id)
        del forgotten[:-_FORGOTTEN_PER_AGENT]

    def _unforget(self, agent_id: str, launch_id: str) -> None:
        forgotten = self._forgotten.get(agent_id)
        if forgotten and launch_id in forgotten:
            forgotten.remove(launch_id)

    def was_forgotten(self, agent_id: str, launch_id: str) -> bool:
        return launch_id in self._forgotten.get(agent_id, ())

    # -- queries ------------------------------------------------------------------------------

    def current_launch(self, agent_id: str) -> Optional[str]:
        record = self._records.get(agent_id)
        return record.launch_id if record else None

    def failure(self, agent_id: str) -> Optional[AgentLaunchFailure]:
        record = self._records.get(agent_id)
        return record.failure if record else None

    def has_failed_terminally(self, agent_id: str) -> bool:
        record = self._records.get(agent_id)
        return bool(record and record.failed_terminally)

    def failed_agents(self) -> List[str]:
        return [agent_id for agent_id, record in self._records.items() if record.failure is not None]

    # -- facts --------------------------------------------------------------------------------

    def apply(self, event: AgentLaunchEvent, now: datetime) -> Optional[Heartbeat]:
        """Apply a launch event. Returns the agent's new heartbeat, or None if the event changes nothing.

        Events for another launch than the agent's current one are stale and dropped. An event
        repeated by two sources (a node and the scheduler, say) is applied once. Some events act
        across those rules: ``adopted`` makes its launch the agent's current one, unless that would
        undo something newer; ``recovered``, and a ``started`` or ``ready`` of the same launch,
        withdraw a failure reached from silence.
        """
        if event.phase == AgentLaunchPhase.ADOPTED:
            return self._adopt(event, now)
        record = self._records.get(event.agent_id)
        if record is None:
            if self.was_forgotten(event.agent_id, event.launch_id):
                # A late event of a launch the manager forgot (the agent was removed or retried).
                return None
            # A launch the manager didn't start (the platform relaunched the agent, or the manager
            # restarted mid-launch). The newest fact wins.
            record = LaunchRecord(launch_id=event.launch_id, started_at=now, deadline_at=now + self.deadline)
            self._records[event.agent_id] = record
        elif record.launch_id and event.launch_id != record.launch_id:
            return None

        if event.phase == AgentLaunchPhase.RECOVERED:
            return self._withdraw(event.agent_id, record, now)
        progress = event.phase in (AgentLaunchPhase.STARTED, AgentLaunchPhase.READY)
        if progress and record.failed_terminally and self._from_silence(record):
            # The launch reports progress itself: the failure was a guess. Applied below as usual.
            self._clear_failure(record, now)

        # The same fact reported by two sources is applied once. A later attempt, or the same reason
        # turning terminal, is a new fact.
        key = (event.phase.value, event.reason.value if event.reason else None, event.attempt, event.terminal)
        if key in record.seen and event.phase != AgentLaunchPhase.PREPARING:
            return None
        record.seen.add(key)

        if record.failed_terminally:
            # Nothing but a new launch revives a terminal failure.
            return None

        record.enter(event.phase, now, event.preparing_stage)

        if event.phase in (AgentLaunchPhase.PREPARING, AgentLaunchPhase.STARTED, AgentLaunchPhase.REQUESTED):
            record.deadline_at = now + self.deadline
            return self._heartbeat(event.agent_id, HeartbeatStatus.STARTING, record, now)

        if event.phase == AgentLaunchPhase.READY:
            record.deadline_at = None
            record.failure = None
            # The agent's own first heartbeat reports OK; until then it is still starting.
            return self._heartbeat(event.agent_id, HeartbeatStatus.STARTING, record, now)

        # A failure of some kind.
        failure = AgentLaunchFailure.from_event(event, received_at=now)
        record.failure = failure
        if event.phase == AgentLaunchPhase.RETRYING and not event.terminal:
            base = failure.next_retry_at or now
            record.deadline_at = max(base, now) + self.deadline
            return self._heartbeat(event.agent_id, HeartbeatStatus.STARTING, record, now)
        if not failure.terminal:
            # A transient failure with no retry announced: the runtime will retry or give up and
            # say so. It is progress, so the deadline restarts, and still bounds the wait.
            record.deadline_at = now + self.deadline
            return self._heartbeat(event.agent_id, HeartbeatStatus.STARTING, record, now)
        record.deadline_at = None
        return self._heartbeat(event.agent_id, HeartbeatStatus.ERROR, record, now)

    def withdraw(self, agent_id: str, now: datetime) -> Optional[Heartbeat]:
        """Withdraw the agent's failure if it was reached from silence: the agent is seen running.

        None when there is nothing to withdraw: no failure, or one that was observed.
        """
        record = self._records.get(agent_id)
        if record is None:
            return None
        return self._withdraw(agent_id, record, now)

    def _withdraw(self, agent_id: str, record: LaunchRecord, now: datetime) -> Optional[Heartbeat]:
        if not self._from_silence(record):
            return None
        self._clear_failure(record, now)
        return self._heartbeat(agent_id, HeartbeatStatus.STARTING, record, now)

    @staticmethod
    def _from_silence(record: LaunchRecord) -> bool:
        return record.failure is not None and record.failure.reason in SILENCE_REASONS

    @staticmethod
    def _clear_failure(record: LaunchRecord, now: datetime) -> None:
        record.failure = None
        record.deadline_at = None
        record.enter(AgentLaunchPhase.READY, now)
        # A second sleep's failure and recovery on the same attempt are new facts.
        record.seen.clear()

    def _adopt(self, event: AgentLaunchEvent, now: datetime) -> Optional[Heartbeat]:
        """The agent runs under the event's launch: it becomes the current one, with no failure or
        deadline, so its heartbeats are accepted and the deadline doesn't stop it.

        None when that could undo something newer: the record already holds the launch (a
        duplicate can't revive a launch that has since failed), or the event names the launch it
        replaces and the record holds another one (a late event can't take over from a launch a
        retry started since)."""
        previous = self._records.get(event.agent_id)
        held = previous.launch_id if previous is not None else ""
        if held == event.launch_id:
            return None
        replaced = event.detail.get("replaced_launch_id")
        if replaced and held and held != replaced:
            return None
        if held:
            self._remember_forgotten(event.agent_id, held)
        self._unforget(event.agent_id, event.launch_id)
        record = LaunchRecord(
            launch_id=event.launch_id,
            started_at=previous.started_at if previous is not None else now,
            deadline_at=None,
            phase=AgentLaunchPhase.READY,
            phase_since=now,
        )
        self._records[event.agent_id] = record
        return self._heartbeat(event.agent_id, HeartbeatStatus.STARTING, record, now)

    def accept_heartbeat(self, agent_id: str, heartbeat: Heartbeat) -> bool:
        """Whether an agent's own heartbeat should update its health.

        Rejected: a heartbeat from another launch, and one from a launch whose terminal failure was
        observed (a process alive for a moment can't undo the failure). A failure reached from
        silence was a guess: the launch's own heartbeat withdraws it. Accepted otherwise; a
        heartbeat without a launch id comes from an older runtime and is taken as today. An accepted
        heartbeat means the agent is up: its deadline and any transient failure are cleared.
        """
        record = self._records.get(agent_id)
        if record is None:
            return True
        if record.failure is not None and record.failure.reason in RUNNING_AGENT_FAILURES:
            # Alive, but unable to work until its credentials are fixed and it is restarted.
            return False
        if heartbeat.launch_id is not None and record.launch_id:
            if heartbeat.launch_id != record.launch_id:
                return False
            if record.failed_terminally and not self._from_silence(record):
                return False
        if self._from_silence(record):
            # A withdrawal: a later failure and recovery on the same attempt are new facts.
            record.seen.clear()
        record.deadline_at = None
        record.failure = None
        record.phase = AgentLaunchPhase.READY
        record.preparing_stage = None
        return True

    def fail_running(
        self,
        agent_id: str,
        reason: LaunchFailureReason,
        message: str,
        now: datetime,
        missing_credentials: Iterable[CredentialNeed] = (),
    ) -> Optional[Heartbeat]:
        """Record a terminal failure of an agent that is running (its credentials were rejected).

        None if the agent has already failed terminally: the first failure stands until a retry.
        """
        record = self._records.get(agent_id)
        if record is None:
            record = LaunchRecord(launch_id="", started_at=now, deadline_at=None, phase=AgentLaunchPhase.READY)
            self._records[agent_id] = record
        if record.failed_terminally:
            return None
        record.deadline_at = None
        record.enter(AgentLaunchPhase.CRASHED, now)
        record.failure = AgentLaunchFailure(
            launch_id=record.launch_id,
            reason=reason,
            terminal=True,
            lifecycle="crashed",
            message=message,
            missing_credentials=list(missing_credentials),
            at=now,
            source="guild_manager",
        )
        return self._heartbeat(agent_id, HeartbeatStatus.ERROR, record, now)

    # -- deadline -----------------------------------------------------------------------------

    def deadline_of(self, agent_id: str) -> Optional[datetime]:
        record = self._records.get(agent_id)
        return record.deadline_at if record else None

    def expire(self, agent_id: str, launch_id: str, now: datetime) -> Optional[Heartbeat]:
        """The deadline check for one launch fired. Returns the failure heartbeat if it expired."""
        record = self._records.get(agent_id)
        if record is None or record.launch_id != launch_id or record.deadline_at is None:
            return None
        if now < record.deadline_at:
            return None
        record.deadline_at = None
        record.enter(AgentLaunchPhase.FAILED, now)
        record.failure = AgentLaunchFailure(
            launch_id=launch_id,
            reason=LaunchFailureReason.LAUNCH_DEADLINE_EXCEEDED,
            terminal=True,
            message="The agent didn't start in time.",
            at=now,
            source="guild_manager",
        )
        return self._heartbeat(agent_id, HeartbeatStatus.ERROR, record, now)

    def expired(self, now: datetime) -> List[Tuple[str, str]]:
        return [
            (agent_id, record.launch_id)
            for agent_id, record in self._records.items()
            if record.deadline_at is not None and now >= record.deadline_at
        ]

    # -- retry --------------------------------------------------------------------------------

    def retry_scope(
        self,
        requested: Optional[Iterable[str]],
        known_agents: Iterable[str],
        own_proxy: Optional[str],
        user_proxies: Iterable[str],
    ) -> Tuple[List[str], Dict[str, str]]:
        """Which agents a retry request covers, and which it refuses and why.

        With no list, or an empty one (the two are the same on the wire): every failed agent except other users' proxies, plus the requester's
        own proxy. An explicit list can't name another user's proxy.
        """
        known = set(known_agents)
        other_proxies = set(user_proxies) - ({own_proxy} if own_proxy else set())
        refused: Dict[str, str] = {}
        requested = list(requested) if requested is not None else []
        if not requested:
            targets = [a for a in self.failed_agents() if a not in other_proxies]
            if own_proxy and own_proxy in known and own_proxy not in targets:
                targets.append(own_proxy)
            return targets, refused
        targets = []
        for agent_id in requested:
            if agent_id not in known:
                refused[agent_id] = "unknown agent"
            elif agent_id in other_proxies:
                refused[agent_id] = "another user's agent"
            else:
                targets.append(agent_id)
        return targets, refused

    # -- helpers ------------------------------------------------------------------------------

    @staticmethod
    def _heartbeat(agent_id: str, status: HeartbeatStatus, record: LaunchRecord, now: datetime) -> Heartbeat:
        return Heartbeat(
            checktime=now,
            checkstatus=status,
            responsetime=now,
            checkmeta={},
            launch_id=record.launch_id or None,
            failure=record.failure,
            launch_phase=record.phase,
            phase_since=record.phase_since,
            preparing_stage=record.preparing_stage,
        )
