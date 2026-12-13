"""Launch status for a guild manager: the part rustic-ai's and Forge's managers share.

A manager mixes this in and supplies its storage: ``_ensure_agent_row`` and ``_store_status``.
Everything else (launching agents one at a time, applying launch events, the launch deadline,
retries, proxy relaunches, refusing users' proxies, health reports) is here, so the two managers
can't drift apart.
"""

from datetime import timedelta
import logging
import threading
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional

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
    AgentsHealthReport,
    Heartbeat,
    HeartbeatStatus,
)
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder
from rustic_ai.core.guild.dsl import AgentSpec, GuildSpec, GuildTopics
from rustic_ai.core.guild.execution.agent_wrapper import classify_launch_error
from rustic_ai.core.guild.metastore.models import AgentStatus, GuildStatus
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


class GuildLaunchMixin:
    """Launch status for a guild manager. The host is an ``Agent`` with ``state_manager`` and ``guild``."""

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
        )

    def _record(self, ctx: Optional[ProcessContext], agent_id: str, heartbeat: Heartbeat) -> None:
        """Record an agent's health in guild state and its row, then publish the guild's health."""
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
        previous = self._previous_status(agent_id)
        self._cancel_deadline(agent_id)
        self._record(ctx, agent_id, heartbeat)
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
        state = self.state_manager.get_state(
            StateFetchRequest(
                state_owner=StateOwner.GUILD,
                guild_id=self.guild_id,
                agent_id=self.id,
                state_path="agents.health",
            )
        ).state
        raw = ((state or {}).get(agent_id) or {}).get("checkstatus")
        try:
            return HeartbeatStatus(raw) if raw is not None else None
        except ValueError:
            return None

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
