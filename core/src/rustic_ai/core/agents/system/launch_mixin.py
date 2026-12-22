"""Launch status for a guild manager: the part rustic-ai's and Forge's managers share.

A manager mixes this in and supplies its storage: ``_ensure_agent_row`` and ``_store_status``.
Everything else (launching agents one at a time, applying launch events, the launch deadline,
retries, proxy relaunches, refusing users' proxies, health reports) is here, so the two managers
can't drift apart.
"""

from datetime import datetime, timedelta
import logging
import threading
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional

from pydantic import BaseModel, Field

from rustic_ai.core.agents.commons.message_formats import ErrorMessage
from rustic_ai.core.agents.system.launch import (
    SILENCE_REASONS,
    AgentCredentialEvent,
    AgentLaunchEvent,
    AgentLaunchFailure,
    AgentLaunchPhase,
    AgentLaunchResult,
    CredentialNeed,
    LaunchDeadlineCheck,
    LaunchFailureCause,
    LaunchFailureReason,
    RetryAgentLaunchRequest,
    RetryAgentLaunchResponse,
)
from rustic_ai.core.agents.system.launch_tracker import (
    DEFAULT_LAUNCH_DEADLINE,
    LaunchTracker,
)
from rustic_ai.core.agents.system.models import (
    AgentLaunchRequest,
    ConflictResponse,
    UserAgentCreationRequest,
    UserAgentCreationResponse,
)
from rustic_ai.core.agents.utils.user_proxy_agent import (
    UserProxyAgent,
    UserProxyAgentProps,
)
from rustic_ai.core.guild.agent import ProcessContext, ProcessorHelper, processor
from rustic_ai.core.guild.agent_ext.mixins.health import (
    AgentActivity,
    AgentActivityEntry,
    AgentActivityKind,
    AgentActivityUpdate,
    AgentsHealthReport,
    HealthCheckRequest,
    HealthConstants,
    Heartbeat,
    HeartbeatStatus,
)
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder
from rustic_ai.core.guild.dsl import AgentSpec, GuildSpec, GuildTopics
from rustic_ai.core.guild.execution.agent_wrapper import classify_launch_error
from rustic_ai.core.guild.metastore.models import AgentStatus, GuildStatus
from rustic_ai.core.guild.spec_check import SpecCheck
from rustic_ai.core.messaging.core.message import Message
from rustic_ai.core.state.models import (
    StateFetchRequest,
    StateOwner,
    StateUpdateFormat,
    StateUpdateRequest,
)
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.priority import Priority
from rustic_ai.core.utils.utc_time import utc_now


class _Keep:
    """Leave the stored value as it is."""

    def __repr__(self) -> str:  # pragma: no cover
        return "KEEP"


KEEP: Any = _Keep()


def _self_inbox_only(self, msg) -> bool:
    return msg.sender == self.get_agent_tag() and msg.topic_published_to == self._self_inbox


def _now_iso() -> str:
    return utc_now().isoformat()


class ActivityPublishCheck(BaseModel):
    """The guild manager's activity window ended: publish the map if it changed. Self inbox only."""

    # A message's payload can't be empty.
    posted_at: str = Field(default_factory=_now_iso)


class GuildHealthCheckTick(BaseModel):
    """Time for the guild manager's own health check. Self inbox only."""

    posted_at: str = Field(default_factory=_now_iso)


# A heartbeat that differs from the recorded one only in these is unchanged: they differ every time.
_VOLATILE_HEARTBEAT_FIELDS = ("checktime", "responsetime", "checkmeta")


class GuildLaunchMixin:
    """Launch status for a guild manager. The host is an ``Agent`` with ``state_manager`` and ``guild``.

    It also keeps every agent's activity (Working, Idle, Waiting for you) from the ``AgentActivity``
    events agents send to its inbox, and publishes the map on ``guild_activity_topic``.
    """

    # A manager handles protocol messages only; it reports no activity of its own.
    reports_activity = False

    # The activity window: a change is published at the end of it, at most once per window.
    ACTIVITY_PUBLISH_WINDOW_SECONDS: float = 0.5
    # The manager's own health check, sent while the guild runs, so liveness and clearing a stale
    # Working never depend on a client being connected.
    HEALTH_CHECK_INTERVAL_SECONDS: float = 60.0
    # Where open waits are kept in guild state, so a restarted manager still reports them.
    WAITS_STATE_PATH = "agents.waits"

    _activity_timer: Optional[threading.Timer]
    _health_check_timer: Optional[threading.Timer]

    if TYPE_CHECKING:  # what the host Agent provides
        from rustic_ai.core.guild.guild import Guild
        from rustic_ai.core.state.manager.state_manager import StateManager

        id: str
        guild_id: str
        guild: Optional[Guild]
        state_manager: StateManager

        @classmethod
        def get_qualified_class_name(cls) -> str: ...

        @property
        def guild_spec(self) -> GuildSpec: ...

        def get_spec(self) -> AgentSpec: ...

        def _send_to_self(self, *args: Any, **kwargs: Any) -> Any: ...

    # -- set up ---------------------------------------------------------------------------------

    def _init_launch_state(self, guild_spec: GuildSpec) -> None:
        self._guild_lifecycle_lock = threading.RLock()
        self._shutting_down = False
        self._is_shutdown = False
        self._deadline_timers: Dict[str, threading.Timer] = {}
        self.launch_triggered = False
        # The AgentLaunchRequest each requested agent's outcome answers. Kept after a failure, so
        # the outcome of a retry reaches whoever asked; dropped once the agent is up or removed.
        self._pending_launch_replies: Dict[str, Message] = {}
        deadline_seconds = guild_spec.properties.get("launch_deadline_seconds")
        self.launch_tracker = LaunchTracker(
            timedelta(seconds=float(deadline_seconds)) if deadline_seconds else DEFAULT_LAUNCH_DEADLINE
        )
        # The health last recorded for each agent, as JSON, so a heartbeat is compared without
        # reading guild state. Filled from state on the first miss.
        self._recorded_health: Dict[str, dict] = {}
        self._init_activity_state()
        self._check_spec(guild_spec)

    def _check_spec(self, guild_spec: GuildSpec) -> None:
        """Logs the spec's mistakes and keeps them in guild state. They never stop the guild: it may
        have run with them for a long time. The settings a stored spec has lost can't be found here."""
        try:
            problems = SpecCheck(guild_spec.model_dump()).problems()
            for problem in problems:
                logging.warning("Guild %s: %s", guild_spec.id, problem)
            self.state_manager.update_state(
                StateUpdateRequest(
                    state_owner=StateOwner.GUILD,
                    guild_id=guild_spec.id,
                    agent_id=self.id,
                    update_path="spec_check",
                    # Written when there are none too, or those of an earlier start would stay.
                    state_update={"problems": [problem.model_dump() for problem in problems]},
                )
            )
        except Exception:
            logging.exception("Could not check the spec of guild %s; starting it all the same", guild_spec.id)

    def _initial_health(self, guild_spec: GuildSpec, stored_failures: Dict[str, Any]) -> Dict[str, dict]:
        """Every agent's health before launch. A terminal failure recorded earlier survives a
        restart: the agent isn't relaunched until someone retries it."""
        now = utc_now()
        health: Dict[str, dict] = {}
        for agent_spec in guild_spec.agents:
            if agent_spec.id == self.id:
                continue
            failure = self._stored_failure(stored_failures.get(agent_spec.id))
            if failure is not None and failure.terminal:
                self.launch_tracker.restore(agent_spec.id, failure, now)
                health[agent_spec.id] = Heartbeat(
                    checktime=now,
                    checkstatus=HeartbeatStatus.ERROR,
                    checkmeta={},
                    launch_id=failure.launch_id,
                    failure=failure,
                ).model_dump()
            else:
                entry = Heartbeat(checktime=now, checkstatus=HeartbeatStatus.PENDING_LAUNCH, checkmeta={}).model_dump()
                entry["status"] = AgentStatus.PENDING_LAUNCH
                health[agent_spec.id] = entry
        return health

    @staticmethod
    def _stored_failure(data: Optional[Any]) -> Optional[AgentLaunchFailure]:
        if not data:
            return None
        try:
            return AgentLaunchFailure.model_validate(data)
        except Exception:
            logging.warning(f"Ignoring an unreadable stored launch failure: {data}")
            return None

    def _stop_launching(self) -> None:
        """No more launches from here on, and no deadline checks."""
        # Set before taking the lock: a launch in progress holds it, and the launch loop must see
        # the flag as soon as that launch returns, before it can start the next one.
        self._shutting_down = True
        with self._guild_lifecycle_lock:
            timers = list(self._deadline_timers.values())
            self._deadline_timers.clear()
            for own in (self._activity_timer, self._health_check_timer):
                if own is not None:
                    timers.append(own)
            self._activity_timer = None
            self._health_check_timer = None
        for timer in timers:
            timer.cancel()

    # -- storage hooks --------------------------------------------------------------------------

    def _ensure_agent_row(self, agent_spec: AgentSpec) -> None:
        raise NotImplementedError

    def _mark_self_running(self) -> None:
        """Record the manager's own row as running. No heartbeat ever records it: the manager
        doesn't receive its own, and it isn't in the guild's health."""
        self._store_status(self.id, AgentStatus.RUNNING, None, last_error=None)

    def _store_status(
        self,
        agent_id: str,
        agent_status: Optional[str],
        guild_status: Optional[str],
        last_error: Any = KEEP,
    ) -> None:
        """Store an agent's status and last launch failure, and the guild's status.

        ``None`` statuses are left as they are; so is ``last_error`` when ``KEEP``. Clearing the
        last error of an agent in ``ERROR`` moves it back to ``PENDING_LAUNCH``. A stopping or
        stopped guild keeps its status.
        """
        raise NotImplementedError

    def _on_agent_heartbeat(
        self, ctx: ProcessContext, agent_id: str, previous: Optional[HeartbeatStatus], heartbeat: Heartbeat
    ) -> None:
        """Called after an accepted heartbeat is recorded."""

    # -- members --------------------------------------------------------------------------------

    def _user_agent_ids(self, health_ids: Iterable[str] = ()) -> List[str]:
        """Every user proxy the guild knows: registered ones, and those only its health still lists.

        A proxy whose launch failed is unregistered, but its health entry stays; it is still a
        user's agent, not one the guild needs.
        """
        agents = self.guild.list_agents() if self.guild is not None else self.guild_spec.agents
        ids = [a.id for a in agents if a.class_name == UserProxyAgent.get_qualified_class_name()]
        prefix = UserProxyAgent.get_user_agent_id("")
        ids.extend(i for i in health_ids if i.startswith(prefix) and i not in ids)
        return ids

    def _is_member(self, agent_id: str) -> bool:
        if self.guild is not None:
            return self.guild.get_agent(agent_id) is not None
        return any(a.id == agent_id for a in self.guild_spec.agents)

    # -- launching ------------------------------------------------------------------------------

    def _launch_agents(self, ctx: ProcessContext, guild_spec: GuildSpec, organization_id: str) -> bool:
        """Launch the guild's agents one at a time. False if a shutdown arrived first.

        Every agent is registered before any is launched, so each one starts with the whole
        guild's spec. One agent failing to launch doesn't stop the others; its failure is recorded.
        """
        candidate = GuildBuilder.from_spec(guild_spec).load(organization_id)
        candidate.register_agent(self.get_spec())

        # Ready delivery can overlap wrapper shutdown. Adopt the guild atomically so anything
        # launched after the hook is still released by it.
        with self._guild_lifecycle_lock:
            rejected = self._shutting_down
            if not rejected:
                self.guild = candidate
        if rejected:
            candidate.shutdown()
            return False

        now = utc_now()
        for agent_spec in guild_spec.agents:
            if agent_spec.id == self.id:
                continue
            if self._shutting_down:
                return False
            if self.launch_tracker.has_failed_terminally(agent_spec.id):
                logging.info(f"Not relaunching {agent_spec.id}: its last launch failed and needs a retry")
                continue
            if candidate.is_agent_running(agent_spec.id):
                self.launch_tracker.adopt_running(agent_spec.id, now)
                continue
            self._start_launch(ctx, agent_spec)
        self._settle_restored_waits(candidate)
        self._schedule_health_check()
        return True

    def _add_agent(self, agent_spec: AgentSpec, ctx: Optional[ProcessContext] = None) -> bool:
        """Add an agent to the guild (registry and store) and launch it. False if the launch failed."""
        if self.guild is None:
            raise RuntimeError("Guild is not initialized")
        self.guild.register_agent(agent_spec)
        self._ensure_agent_row(agent_spec)
        return self._launch_unless_running(ctx, agent_spec)

    def _launch_unless_running(self, ctx: Optional[ProcessContext], agent_spec: AgentSpec) -> bool:
        """Launch a registered agent, or adopt it if it is already running: a second launch of a
        running agent would start a duplicate (or, on a runtime that refuses one, fail it)."""
        if self.guild is None:
            raise RuntimeError("Guild is not initialized")
        if self.guild.is_agent_running(agent_spec.id):
            self.launch_tracker.adopt_running(agent_spec.id, utc_now())
            return True
        return self._start_launch(ctx, agent_spec)

    def _start_launch(self, ctx: Optional[ProcessContext], agent_spec: AgentSpec) -> bool:
        """Launch one agent under a new launch id. False if the launch raised (the failure is recorded)."""
        if self.guild is None:
            raise RuntimeError("Guild is not initialized")
        now = utc_now()
        launch_id = self.launch_tracker.begin(agent_spec.id, now)
        self._clear_activity(agent_spec.id)
        self._set_health(
            agent_spec.id,
            Heartbeat(checktime=now, checkstatus=HeartbeatStatus.STARTING, checkmeta={}, launch_id=launch_id),
        )
        self._store_status(agent_spec.id, None, None, last_error=None)
        try:
            with self._guild_lifecycle_lock:
                if self._shutting_down:
                    return False
                self.guild.launch_agent(agent_spec, launch_id=launch_id)
        except Exception as error:
            reason, cause = classify_launch_error(error)
            logging.error(f"Agent {agent_spec.id} failed to launch ({reason.value}): {error}")
            # The wrapper usually reported this already; the tracker applies it once.
            self._apply_failure(
                ctx,
                agent_spec,
                launch_id,
                reason,
                f"{agent_spec.name} could not start: {type(error).__name__}: {error}",
                cause=cause,
            )
            return False
        live = self.guild.execution_engine.current_launch_id(self.guild_id, agent_spec.id)
        if live and self.launch_tracker.follow_live_launch(agent_spec.id, launch_id, live):
            # The platform refused a second copy and answered with the launch that runs.
            launch_id = live
        self._schedule_deadline(agent_spec.id, launch_id)
        return True

    def _apply_failure(
        self,
        ctx: Optional[ProcessContext],
        agent_spec: AgentSpec,
        launch_id: str,
        reason: LaunchFailureReason,
        message: str,
        missing_credentials: Iterable[CredentialNeed] = (),
        cause: Optional[LaunchFailureCause] = None,
    ) -> None:
        self._apply_launch_event(
            ctx,
            AgentLaunchEvent(
                guild_id=self.guild_id,
                agent_id=agent_spec.id,
                launch_id=launch_id,
                phase=AgentLaunchPhase.FAILED,
                reason=reason,
                cause=cause,
                terminal=True,
                message=message[:500],
                missing_credentials=list(missing_credentials),
                source="guild_manager",
            ),
        )

    def _fail_launch(
        self,
        ctx: Optional[ProcessContext],
        agent_spec: AgentSpec,
        reason: LaunchFailureReason,
        message: str,
        missing_credentials: Iterable[CredentialNeed] = (),
    ) -> None:
        """Record a launch that fails before it starts (its credentials are missing, say)."""
        self._cancel_deadline(agent_spec.id)
        launch_id = self.launch_tracker.begin(agent_spec.id, utc_now())
        self._apply_failure(ctx, agent_spec, launch_id, reason, message, missing_credentials)

    def _stop_agent_quietly(self, agent_id: str) -> None:
        if self.guild is None:
            return
        try:
            self.guild.execution_engine.stop_agent(self.guild_id, agent_id)
        except Exception:
            logging.exception(f"Could not stop agent {agent_id}")

    # -- the launch deadline --------------------------------------------------------------------

    def _schedule_deadline(self, agent_id: str, launch_id: str) -> None:
        deadline = self.launch_tracker.deadline_of(agent_id)
        if deadline is None:
            return
        delay = max(0.0, (deadline - utc_now()).total_seconds()) + 0.05

        def fire():
            with self._guild_lifecycle_lock:
                if self._shutting_down or self._deadline_timers.get(agent_id) is not timer:
                    return
                del self._deadline_timers[agent_id]
            try:
                self._send_to_self(LaunchDeadlineCheck(agent_id=agent_id, launch_id=launch_id))
            except Exception:
                logging.exception(f"Could not post the launch deadline check for {agent_id}")

        # A private timer, not SchedulerMixin: that one's handlers would let any member schedule
        # messages into the manager.
        timer = threading.Timer(delay, fire)
        timer.daemon = True
        with self._guild_lifecycle_lock:
            if self._shutting_down:
                return
            previous = self._deadline_timers.get(agent_id)
            self._deadline_timers[agent_id] = timer
        if previous is not None:
            previous.cancel()
        timer.start()

    def _cancel_deadline(self, agent_id: str) -> None:
        with self._guild_lifecycle_lock:
            timer = self._deadline_timers.pop(agent_id, None)
        if timer is not None:
            timer.cancel()

    @processor(LaunchDeadlineCheck, predicate=_self_inbox_only, handle_essential=True)
    def on_launch_deadline(self, ctx: ProcessContext[LaunchDeadlineCheck]) -> None:
        check = ctx.payload
        heartbeat = self.launch_tracker.expire(check.agent_id, check.launch_id, utc_now())
        if heartbeat is None:
            if self.launch_tracker.current_launch(check.agent_id) == check.launch_id:
                # Progress pushed the deadline out.
                self._schedule_deadline(check.agent_id, check.launch_id)
            return
        logging.error(f"Agent {check.agent_id} did not start before its launch deadline")
        self._stop_agent_quietly(check.agent_id)
        self._record(ctx, check.agent_id, heartbeat)
        self._on_launch_outcome(check.agent_id, heartbeat.failure)

    # -- recording status -----------------------------------------------------------------------

    @staticmethod
    def _row_status(status: HeartbeatStatus) -> str:
        if status in (HeartbeatStatus.OK, HeartbeatStatus.WARNING, HeartbeatStatus.BACKLOGGED):
            return AgentStatus.RUNNING
        if status == HeartbeatStatus.STARTING:
            return AgentStatus.STARTING
        if status == HeartbeatStatus.PENDING_LAUNCH:
            return AgentStatus.PENDING_LAUNCH
        return AgentStatus.ERROR

    @staticmethod
    def _guild_status(health: HeartbeatStatus) -> str:
        return {
            HeartbeatStatus.OK: GuildStatus.RUNNING,
            HeartbeatStatus.WARNING: GuildStatus.WARNING,
            HeartbeatStatus.STARTING: GuildStatus.STARTING,
            HeartbeatStatus.BACKLOGGED: GuildStatus.BACKLOGGED,
            HeartbeatStatus.UNKNOWN: GuildStatus.UNKNOWN,
            HeartbeatStatus.ERROR: GuildStatus.ERROR,
        }.get(health, GuildStatus.UNKNOWN)

    def _set_health(self, agent_id: str, heartbeat: Heartbeat) -> None:
        self._recorded_health[agent_id] = heartbeat.model_dump(mode="json")
        self.state_manager.update_state(
            StateUpdateRequest(
                state_owner=StateOwner.GUILD,
                guild_id=self.guild_id,
                agent_id=self.id,
                update_path=f'agents.health["{agent_id}"]',
                state_update=heartbeat.model_dump(),
            )
        )

    def _health_report(self) -> Optional[AgentsHealthReport]:
        state = self.state_manager.get_state(
            StateFetchRequest(
                state_owner=StateOwner.GUILD,
                guild_id=self.guild_id,
                agent_id=self.id,
                state_path="agents.health",
            )
        ).state
        if not state:
            return None
        return AgentsHealthReport(
            agents={k: Heartbeat.model_validate(v) for k, v in state.items()},
            user_agents=self._user_agent_ids(state.keys()),
            generated_at=utc_now(),
            activity=self._activity_snapshot(),
        )

    def _record(self, ctx: Optional[ProcessContext], agent_id: str, heartbeat: Heartbeat) -> None:
        """Record an agent's health in guild state and its row, then publish the guild's health."""
        if self._row_status(heartbeat.checkstatus) != AgentStatus.RUNNING:
            # An error, or a row leaving Ready: whatever it was doing is over.
            self._clear_activity(agent_id)
        self._set_health(agent_id, heartbeat)
        report = self._health_report()
        failure = heartbeat.failure
        if failure is not None and failure.terminal:
            last_error: Any = failure.model_dump(mode="json")
        elif heartbeat.checkstatus != HeartbeatStatus.ERROR:
            last_error = None
        else:
            last_error = KEEP
        self._store_status(
            agent_id,
            self._row_status(heartbeat.checkstatus),
            self._guild_status(report.guild_health) if report else None,
            last_error=last_error,
        )
        if ctx is not None and report is not None:
            self._send_health_report(ctx, report)

    def _publish_health(self, ctx: ProcessContext) -> None:
        """Publish the guild's health report and keep the guild's status in step with it."""
        report = self._health_report()
        if report is None:
            return
        self._store_status(self.id, None, self._guild_status(report.guild_health))
        self._send_health_report(ctx, report)

    def _send_health_report(self, ctx: ProcessContext, report: AgentsHealthReport) -> None:
        ctx._direct_send(
            priority=Priority.NORMAL,
            format=get_qualified_class_name(AgentsHealthReport),
            payload=report.model_dump(),
            topics=[GuildTopics.GUILD_STATUS_TOPIC],
        )

    def _follow_engine_launch(self, agent_id: str, launch_id: Optional[str]) -> bool:
        """Follow ``launch_id`` when the execution engine names it as the agent's live launch and
        the record still holds the launch it replaced: a spawn sent after run_agent returned (resent
        once the store came back) was answered with the launch that runs. True if followed."""
        if self.guild is None or not launch_id:
            return False
        current = self.launch_tracker.current_launch(agent_id)
        if not current or current == launch_id:
            return False
        if self.guild.execution_engine.current_launch_id(self.guild_id, agent_id) != launch_id:
            return False
        return self.launch_tracker.follow_live_launch(agent_id, current, launch_id)

    def _apply_launch_event(self, ctx: Optional[ProcessContext], event: AgentLaunchEvent) -> None:
        self._follow_engine_launch(event.agent_id, event.launch_id)
        failed_terminally = self.launch_tracker.has_failed_terminally(event.agent_id)
        heartbeat = self.launch_tracker.apply(event, utc_now())
        if heartbeat is None:
            return
        self._clear_activity(event.agent_id)
        if event.phase in (AgentLaunchPhase.RECOVERED, AgentLaunchPhase.ADOPTED):
            self._settle_withdrawn(ctx, event.agent_id, heartbeat)
            if event.phase == AgentLaunchPhase.ADOPTED and self.guild is not None:
                replaced = event.detail.get("replaced_launch_id")
                self.guild.execution_engine.adopt_launch(
                    self.guild_id, event.agent_id, event.launch_id, replaced if isinstance(replaced, str) else None
                )
            return
        if heartbeat.checkstatus == HeartbeatStatus.ERROR:
            self._cancel_deadline(event.agent_id)
        self._record(ctx, event.agent_id, heartbeat)
        if heartbeat.failure is not None and heartbeat.failure.terminal:
            self._on_launch_outcome(event.agent_id, heartbeat.failure)
        elif failed_terminally:
            # A started or ready of the same launch withdrew a failure from silence. The deadline
            # bounds a launch that is starting again; its first heartbeat answers a pending request.
            self._schedule_deadline(event.agent_id, event.launch_id)

    def _settle_withdrawn(self, ctx: Optional[ProcessContext], agent_id: str, heartbeat: Heartbeat) -> None:
        """A failure was withdrawn, or the agent adopted: it runs. Its deadline goes, and a pending
        launch request, answered failed, is now answered ready."""
        self._cancel_deadline(agent_id)
        self._record(ctx, agent_id, heartbeat)
        self._on_launch_outcome(agent_id, None)

    # -- protocol messages ----------------------------------------------------------------------

    @processor(
        AgentLaunchEvent,
        predicate=lambda self, msg: msg.topic_published_to == GuildTopics.AGENT_LIFECYCLE_TOPIC,
    )
    def on_agent_launch_event(self, ctx: ProcessContext[AgentLaunchEvent]) -> None:
        """A runtime's fact about one launch of one agent."""
        event = ctx.payload
        if event.guild_id != self.guild_id or event.agent_id == self.id:
            return
        if not self._is_member(event.agent_id):
            # A late event for an agent the guild has removed (or never had).
            logging.info(f"Ignoring a launch event for {event.agent_id}: not a member of the guild")
            return
        self._apply_launch_event(ctx, event)

    @processor(Heartbeat, handle_essential=True)
    def update_agent_status(self, ctx: ProcessContext[Heartbeat]) -> None:
        """An agent's own heartbeat."""
        heartbeat: Heartbeat = ctx.payload
        agent_id = ctx.message.sender.id
        self._follow_engine_launch(agent_id, heartbeat.launch_id)
        if not self.launch_tracker.accept_heartbeat(agent_id, heartbeat):
            logging.info(
                f"Ignoring a heartbeat from {agent_id} of launch {heartbeat.launch_id}: "
                "not its current launch, or its failure stands until a retry"
            )
            return
        recorded = self._recorded_health_of(agent_id)
        previous = self._status_of(recorded)
        self._cancel_deadline(agent_id)
        self._activity_on_heartbeat(agent_id, ctx.message.id, heartbeat)
        if not self._same_health(recorded, heartbeat):
            self._record(ctx, agent_id, heartbeat)
        # else: nothing changed but the times, so no state, row or report is written.
        if self._row_status(heartbeat.checkstatus) == AgentStatus.RUNNING:
            self._on_launch_outcome(agent_id, None)
        self._on_agent_heartbeat(ctx, agent_id, previous, heartbeat)

    @processor(
        AgentCredentialEvent,
        predicate=lambda self, msg: msg.topic_published_to == GuildTopics.AGENT_LIFECYCLE_TOPIC,
    )
    def on_agent_credential_event(self, ctx: ProcessContext[AgentCredentialEvent]) -> None:
        """A running agent's report that a provider rejected its credentials.

        The agent can't work until its credentials are fixed and it restarts, so it is recorded as
        failed; a retry restarts it.
        """
        event = ctx.payload
        if event.guild_id != self.guild_id or event.agent_id == self.id or ctx.message.sender.id != event.agent_id:
            return
        if not self._is_member(event.agent_id):
            return
        what = f"its {event.dependency_key} credentials" if event.dependency_key else "its credentials"
        verb = "expired" if event.reason == LaunchFailureReason.CREDENTIAL_EXPIRED else "were rejected"
        # The provider's own text can echo the request, so only its status code is kept.
        message = f"{what[0].upper()}{what[1:]} {verb}" + (f" (HTTP {event.status_code})" if event.status_code else "")
        heartbeat = self.launch_tracker.fail_running(
            event.agent_id, LaunchFailureReason(event.reason), message, utc_now()
        )
        if heartbeat is None:
            return
        self._record(ctx, event.agent_id, heartbeat)

    def _health_ids(self) -> List[str]:
        state = self.state_manager.get_state(
            StateFetchRequest(
                state_owner=StateOwner.GUILD,
                guild_id=self.guild_id,
                agent_id=self.id,
                state_path="agents.health",
            )
        ).state
        return list((state or {}).keys())

    def _previous_status(self, agent_id: str) -> Optional[HeartbeatStatus]:
        return self._status_of(self._recorded_health_of(agent_id))

    @staticmethod
    def _status_of(recorded: Optional[dict]) -> Optional[HeartbeatStatus]:
        raw = (recorded or {}).get("checkstatus")
        try:
            return HeartbeatStatus(raw) if raw is not None else None
        except ValueError:
            return None

    def _recorded_health_of(self, agent_id: str) -> Optional[dict]:
        """The health last recorded for an agent, as JSON. Read from guild state once, then kept."""
        if agent_id not in self._recorded_health:
            state = self.state_manager.get_state(
                StateFetchRequest(
                    state_owner=StateOwner.GUILD,
                    guild_id=self.guild_id,
                    agent_id=self.id,
                    state_path="agents.health",
                )
            ).state
            for known_id, entry in (state or {}).items():
                if known_id not in self._recorded_health and isinstance(entry, dict):
                    self._recorded_health[known_id] = self._as_json(entry)
        return self._recorded_health.get(agent_id)

    @staticmethod
    def _as_json(entry: dict) -> dict:
        extra = {k: v for k, v in entry.items() if k not in Heartbeat.model_fields}
        try:
            return {**extra, **Heartbeat.model_validate(entry).model_dump(mode="json")}
        except Exception:
            return dict(entry)

    @staticmethod
    def _same_health(recorded: Optional[dict], heartbeat: Heartbeat) -> bool:
        """Whether a heartbeat leaves the recorded status, launch and failure as they were."""
        if recorded is None:
            return False

        def significant(entry: dict) -> dict:
            return {k: v for k, v in entry.items() if k not in _VOLATILE_HEARTBEAT_FIELDS}

        return significant(recorded) == significant(heartbeat.model_dump(mode="json"))

    @processor(RetryAgentLaunchRequest)
    def retry_agent_launch(self, ctx: ProcessContext[RetryAgentLaunchRequest]) -> None:
        """Relaunch agents whose launch failed. Sent by the platform on a user's behalf."""
        if self.guild is None:
            # Still starting: it launches every agent once it is up, so there is nothing to retry yet.
            ctx.send(RetryAgentLaunchResponse(retried=[], refused={}))
            return

        request = ctx.payload
        known = [a.id for a in self.guild.list_agents() if a.id != self.id]
        targets, refused = self.launch_tracker.retry_scope(
            request.agent_ids,
            known,
            own_proxy=UserProxyAgent.get_user_agent_id(request.requested_by),
            user_proxies=self._user_agent_ids(self._health_ids()),
        )
        retried: List[str] = []
        for agent_id in targets:
            spec = self.guild.get_agent(agent_id)
            if spec is None:
                refused[agent_id] = "unknown agent"
                continue
            failure = self.launch_tracker.failure(agent_id)
            if failure is None and self.guild.is_agent_running(agent_id):
                refused[agent_id] = "already running"
                continue
            if (
                failure is not None
                and failure.reason in SILENCE_REASONS
                and self.guild.execution_engine.is_launch_running(self.guild_id, agent_id, failure.launch_id)
            ):
                # A failure reached from silence, and the failed launch itself is running: the
                # failure is withdrawn, and nothing is stopped or started.
                heartbeat = self.launch_tracker.withdraw(agent_id, utc_now())
                if heartbeat is not None:
                    self._settle_withdrawn(ctx, agent_id, heartbeat)
                    retried.append(agent_id)
                    continue
            self._stop_agent_quietly(agent_id)
            self._start_launch(ctx, spec)
            retried.append(agent_id)

        ctx.send(RetryAgentLaunchResponse(retried=retried, refused=refused))
        self._publish_health(ctx)

    # -- answering launch requests --------------------------------------------------------------

    def _remember_launch_request(self, agent_id: str, message: Message) -> None:
        """Answer this AgentLaunchRequest with the agent's outcome once it is known."""
        self._pending_launch_replies[agent_id] = message

    def _on_launch_outcome(self, agent_id: str, failure: Optional[AgentLaunchFailure]) -> None:
        """Send the outcome of a requested launch to whoever requested it, along the request's routes.

        Launch facts carry no routing slip of their own, so the reply is sent in the context of the
        stored request: its thread, routing slip and session state.
        """
        message = self._pending_launch_replies.get(agent_id)
        if message is None:
            return
        if failure is None:
            del self._pending_launch_replies[agent_id]
        spec = self.guild.get_agent(agent_id) if self.guild is not None else None
        result = AgentLaunchResult(
            agent_id=agent_id,
            agent_name=spec.name if spec is not None else None,
            launch_id=self.launch_tracker.current_launch(agent_id) or None,
            outcome="failed" if failure is not None else "ready",
            failure=failure,
        )
        try:
            cls = type(self)
            ctx = self._make_process_context(  # type: ignore[attr-defined]
                message,
                "launch_agent",
                AgentLaunchRequest,
                ProcessorHelper.get_on_send_fixtures(cls),
                ProcessorHelper.get_on_error_fixtures(cls),
                ProcessorHelper.get_message_mod_fixtures(cls),
            )
            ctx.send(result)
        except Exception:
            logging.exception(f"Could not send the launch outcome of {agent_id}")

    def _forget_agent_health(self, ctx: ProcessContext, agent_id: str) -> None:
        """Drop a removed agent from the guild's health, so its failure no longer counts."""
        self._pending_launch_replies.pop(agent_id, None)
        self._clear_activity(agent_id)
        self._recorded_health.pop(agent_id, None)
        if agent_id in self._health_ids():
            pointer = "/" + agent_id.replace("~", "~0").replace("/", "~1")
            self.state_manager.update_state(
                StateUpdateRequest(
                    state_owner=StateOwner.GUILD,
                    guild_id=self.guild_id,
                    agent_id=self.id,
                    update_path="agents.health",
                    update_format=StateUpdateFormat.JSON_PATCH,
                    state_update={"operations": [{"op": "remove", "path": pointer}]},
                )
            )
        self._publish_health(ctx)

    # -- users' proxies -------------------------------------------------------------------------

    def _user_proxy_spec(self, user_id: str, user_name: str) -> AgentSpec:
        return (
            AgentBuilder(UserProxyAgent)
            .set_id(UserProxyAgent.get_user_agent_id(user_id))
            .set_name(user_name)
            .set_description(f"Agent for user {user_id}")
            .set_properties(
                UserProxyAgentProps(
                    user_id=user_id,
                    conversation_history_size=self.guild_spec.properties.get("conversation_history_size", 0),
                )
            )
            .add_additional_topic(UserProxyAgent.get_user_inbox_topic(user_id))
            .add_additional_topic(UserProxyAgent.get_user_outbox_topic(user_id))
            .add_additional_topic(UserProxyAgent.get_user_system_notifications_topic(user_id))
            .add_additional_topic(UserProxyAgent.get_user_system_requests_topic(user_id))
            .add_additional_topic(GuildTopics.GUILD_STATUS_TOPIC)
            .add_additional_topic(UserProxyAgent.BROADCAST_TOPIC)
            .build_spec()
        )

    def _create_or_relaunch_user_agent(self, ctx: ProcessContext[UserAgentCreationRequest]) -> bool:
        """Launch a user's proxy, or relaunch it if it isn't running. True if a launch was requested."""
        if self.guild is None:
            raise RuntimeError("Guild is not initialized")

        uacr = ctx.payload
        user_id = uacr.user_id
        proxy_id = UserProxyAgent.get_user_agent_id(user_id)
        existing = self.guild.get_agent(proxy_id)
        if existing is not None and self.guild.is_agent_running(proxy_id):
            logging.error(f"Agent for user {user_id} already exists")
            ctx.send(ConflictResponse(error_field="user_id", message=f"Agent for user {user_id} already exists"))
            return False

        if existing is not None:
            # Registered but not running: its launch failed, it crashed, or its node went away.
            self._stop_agent_quietly(proxy_id)
        spec = self._user_proxy_spec(user_id, uacr.user_name)
        if not self._add_agent(spec, ctx):
            # Unregistered, so the next request launches it afresh.
            try:
                self.guild.remove_agent(proxy_id)
            except Exception:
                logging.exception(f"Could not unregister proxy {proxy_id}")
            failure = self.launch_tracker.failure(proxy_id)
            ctx.send_error(
                ErrorMessage(
                    agent_type=self.get_qualified_class_name(),
                    error_type="AGENT_LAUNCH_FAILED",
                    error_message=failure.message if failure else f"Agent for user {user_id} could not start",
                )
            )
            return False

        ctx.send(
            UserAgentCreationResponse(
                user_id=user_id,
                agent_id=proxy_id,
                status_code=201,
                status="Agent launch requested",
                topic=UserProxyAgent.get_user_inbox_topic(user_id),
            )
        )
        return True

    # -- activity -------------------------------------------------------------------------------

    def _init_activity_state(self) -> None:
        self._activity_lock = threading.RLock()
        # Each agent's current activity, keyed by agent id. Working and Idle live only here.
        self._activity: Dict[str, AgentActivityEntry] = {}
        # The id of the newest activity event (or newer heartbeat) taken for each agent: an
        # event that isn't newer is dropped.
        self._activity_last_id: Dict[str, int] = {}
        # The launch each open wait belongs to, as persisted with it.
        self._wait_launch: Dict[str, Optional[str]] = {}
        # The map as last published, to publish only when it changed.
        self._published_activity: Optional[Dict[str, Any]] = None
        self._activity_timer = None
        self._health_check_timer = None
        self._restored_waits: List[str] = []
        self._restore_waits()

    def _activity_snapshot(self) -> Dict[str, AgentActivityEntry]:
        with self._activity_lock:
            return {agent_id: entry.model_copy() for agent_id, entry in self._activity.items()}

    def _is_user_proxy(self, agent_id: str) -> bool:
        if agent_id.startswith(UserProxyAgent.get_user_agent_id("")):
            return True
        spec = self.guild.get_agent(agent_id) if self.guild is not None else None
        return spec is not None and spec.class_name == UserProxyAgent.get_qualified_class_name()

    @processor(AgentActivity, predicate=lambda self, msg: msg.topic_published_to == self._inbox)
    def on_agent_activity(self, ctx: ProcessContext[AgentActivity]) -> None:
        """An agent's report of what it is doing. Keyed by its sender: members only, no proxies."""
        sender = ctx.message.sender.id
        if not sender or sender == self.id or self._is_user_proxy(sender) or not self._is_member(sender):
            return
        event = ctx.payload
        if event.kind is None:
            return  # a kind this core doesn't know reads as absent
        current = self.launch_tracker.current_launch(sender)
        if event.launch_id and current and event.launch_id != current:
            return  # another launch's event
        now = utc_now()
        with self._activity_lock:
            last = self._activity_last_id.get(sender)
            if last is not None and ctx.message.id <= last:
                return  # not newer than what is held
            self._activity_last_id[sender] = ctx.message.id
            reason = event.reason if event.kind == AgentActivityKind.WAITING_FOR_USER else None
            self._set_activity(sender, event.kind, reason, now, event.launch_id)

    def _set_activity(
        self,
        agent_id: str,
        kind: AgentActivityKind,
        reason: Optional[str],
        now: datetime,
        launch_id: Optional[str] = None,
    ) -> None:
        """Hold an agent's activity. ``since`` changes only when the kind does. Under the lock."""
        previous = self._activity.get(agent_id)
        if previous is not None and previous.kind == kind and previous.reason == reason:
            return
        since = previous.since if previous is not None and previous.kind == kind else now
        self._activity[agent_id] = AgentActivityEntry(kind=kind, since=since, reason=reason)
        was_waiting = previous is not None and previous.kind == AgentActivityKind.WAITING_FOR_USER
        if kind == AgentActivityKind.WAITING_FOR_USER:
            self._wait_launch[agent_id] = launch_id
            self._persist_waits()
        elif was_waiting:
            self._wait_launch.pop(agent_id, None)
            self._persist_waits()
        self._schedule_activity_publish()

    def _clear_activity(self, agent_id: str) -> None:
        """Forget an agent's activity: a new launch, a launch event, an error, removal."""
        with self._activity_lock:
            entry = self._activity.pop(agent_id, None)
            self._activity_last_id.pop(agent_id, None)
            if entry is None:
                return
            if entry.kind == AgentActivityKind.WAITING_FOR_USER:
                self._wait_launch.pop(agent_id, None)
                self._persist_waits()
            self._schedule_activity_publish()

    def _activity_on_heartbeat(self, agent_id: str, message_id: int, heartbeat: Heartbeat) -> None:
        """A heartbeat newer than the agent's last activity event means it is between messages."""
        with self._activity_lock:
            if agent_id not in self._activity:
                return
            if heartbeat.checkstatus == HeartbeatStatus.ERROR:
                self._clear_activity(agent_id)
                return
            last = self._activity_last_id.get(agent_id)
            if last is not None and message_id <= last:
                return
            self._activity_last_id[agent_id] = message_id
            self._set_activity(agent_id, AgentActivityKind.IDLE, None, utc_now())

    # -- publishing activity --------------------------------------------------------------------

    def _schedule_activity_publish(self) -> None:
        """Start the window on the first change after a publish; the map goes out at its end."""
        with self._activity_lock:
            if self._activity_timer is not None or getattr(self, "_shutting_down", False):
                return

            def fire() -> None:
                with self._activity_lock:
                    if self._activity_timer is not timer or self._shutting_down:
                        return
                try:
                    self._send_to_self(ActivityPublishCheck())
                except Exception:
                    logging.exception("Could not post the activity publish check")
                    with self._activity_lock:
                        if self._activity_timer is timer:
                            self._activity_timer = None

            timer = threading.Timer(self.ACTIVITY_PUBLISH_WINDOW_SECONDS, fire)
            timer.daemon = True
            self._activity_timer = timer
        timer.start()

    @processor(ActivityPublishCheck, predicate=_self_inbox_only, handle_essential=True)
    def publish_activity(self, ctx: ProcessContext[ActivityPublishCheck]) -> None:
        with self._activity_lock:
            self._activity_timer = None
            # A state that left and came back inside the window never showed: the agent keeps the
            # `since` it was last published with, so the blip sends no frame and elapsed time
            # doesn't restart.
            for agent_id, entry in self._activity.items():
                shown = (self._published_activity or {}).get(agent_id)
                if shown and shown.get("kind") == entry.kind.value and shown.get("reason") == entry.reason:
                    entry.since = datetime.fromisoformat(shown["since"])
            snapshot = self._activity_snapshot()
            serialized = {k: v.model_dump(mode="json") for k, v in snapshot.items()}
            if serialized == self._published_activity:
                return
            self._published_activity = serialized
        update = AgentActivityUpdate(activity=snapshot, generated_at=utc_now())
        ctx._direct_send(
            priority=Priority.NORMAL,
            format=get_qualified_class_name(AgentActivityUpdate),
            payload=update.model_dump(mode="json"),
            topics=[GuildTopics.GUILD_ACTIVITY_TOPIC],
        )

    # -- health checks --------------------------------------------------------------------------

    @processor(HealthCheckRequest, handle_essential=True)
    def publish_health_snapshot(self, ctx: ProcessContext[HealthCheckRequest]) -> None:
        """A client asked how the guild is: answer with one full report, so a chat just opened has
        the current state. Heartbeats that change nothing publish none."""
        if ctx.message.sender.id == self.id or self._shutting_down:
            return
        report = self._health_report()
        if report is not None:
            self._send_health_report(ctx, report)

    def _schedule_health_check(self) -> None:
        with self._guild_lifecycle_lock:
            if self._shutting_down:
                return

            def fire() -> None:
                with self._guild_lifecycle_lock:
                    if self._shutting_down or self._health_check_timer is not timer:
                        return
                    self._health_check_timer = None
                try:
                    self._send_to_self(GuildHealthCheckTick())
                except Exception:
                    logging.exception("Could not post the guild's health check")
                    self._schedule_health_check()

            timer = threading.Timer(self.HEALTH_CHECK_INTERVAL_SECONDS, fire)
            timer.daemon = True
            previous = self._health_check_timer
            self._health_check_timer = timer
        if previous is not None:
            previous.cancel()
        timer.start()

    @processor(GuildHealthCheckTick, predicate=_self_inbox_only, handle_essential=True)
    def send_guild_health_check(self, ctx: ProcessContext[GuildHealthCheckTick]) -> None:
        """The manager's own health check: every agent answers with a heartbeat."""
        try:
            ctx._direct_send(
                priority=Priority.NORMAL,
                format=get_qualified_class_name(HealthCheckRequest),
                payload=HealthCheckRequest().model_dump(),
                topics=[HealthConstants.HEARTBEAT_TOPIC],
            )
        finally:
            self._schedule_health_check()

    # -- open waits in guild state --------------------------------------------------------------

    def _persist_waits(self) -> None:
        """Write every open wait to guild state. Waits are rare, so this costs little. Under the lock."""
        waits: Dict[str, Any] = {}
        for agent_id, entry in self._activity.items():
            if entry.kind != AgentActivityKind.WAITING_FOR_USER:
                continue
            waits[agent_id] = {
                **entry.model_dump(mode="json"),
                "launch_id": self._wait_launch.get(agent_id),
                "message_id": self._activity_last_id.get(agent_id),
            }
        try:
            self.state_manager.update_state(
                StateUpdateRequest(
                    state_owner=StateOwner.GUILD,
                    guild_id=self.guild_id,
                    agent_id=self.id,
                    update_path="agents",
                    update_format=StateUpdateFormat.JSON_PATCH,
                    state_update={"operations": [{"op": "add", "path": "/waits", "value": waits}]},
                )
            )
        except Exception:
            logging.exception("Could not keep the open waits in guild state")

    def _restore_waits(self) -> None:
        """Read back the open waits a previous manager kept. Settled once agents are launched."""
        try:
            stored = self.state_manager.get_state(
                StateFetchRequest(
                    state_owner=StateOwner.GUILD,
                    guild_id=self.guild_id,
                    agent_id=self.id,
                    state_path=self.WAITS_STATE_PATH,
                )
            ).state
        except Exception:
            logging.exception("Could not read the open waits from guild state")
            return
        known = {a.id for a in self.guild_spec.agents}
        for agent_id, data in (stored or {}).items():
            if agent_id not in known or not isinstance(data, dict):
                continue
            try:
                entry = AgentActivityEntry.model_validate(data)
            except Exception:
                logging.warning(f"Ignoring an unreadable open wait of {agent_id}: {data}")
                continue
            if entry.kind != AgentActivityKind.WAITING_FOR_USER:
                continue
            self._activity[agent_id] = entry
            launch_id = data.get("launch_id")
            self._wait_launch[agent_id] = launch_id if isinstance(launch_id, str) else None
            message_id = data.get("message_id")
            if isinstance(message_id, int):
                self._activity_last_id[agent_id] = message_id
            self._restored_waits.append(agent_id)

    def _settle_restored_waits(self, guild: "Guild") -> None:
        """Keep a restored wait only while its agent runs the launch that opened it."""
        with self._activity_lock:
            restored, self._restored_waits = self._restored_waits, []
            changed = False
            for agent_id in restored:
                entry = self._activity.get(agent_id)
                if entry is None or entry.kind != AgentActivityKind.WAITING_FOR_USER:
                    continue  # already cleared (a new launch)
                wait_launch = self._wait_launch.get(agent_id)
                live = guild.execution_engine.current_launch_id(self.guild_id, agent_id)
                current = live or self.launch_tracker.current_launch(agent_id)
                stale = not guild.is_agent_running(agent_id) or (
                    wait_launch is not None and bool(current) and current != wait_launch
                )
                if stale:
                    self._activity.pop(agent_id, None)
                    self._activity_last_id.pop(agent_id, None)
                    self._wait_launch.pop(agent_id, None)
                    changed = True
            if changed or restored:
                self._persist_waits()
            if self._activity:
                self._schedule_activity_publish()
