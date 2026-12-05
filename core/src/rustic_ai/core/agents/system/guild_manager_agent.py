from datetime import datetime
import logging
from typing import Any, List, Optional

from sqlmodel import Session

from rustic_ai.core.agents.commons.message_formats import ErrorMessage
from rustic_ai.core.agents.system.guild_manager_agent_props import (
    GuildManagerAgentProps,
)
from rustic_ai.core.agents.system.launch import LaunchFailureError, LaunchFailureReason
from rustic_ai.core.agents.system.launch_mixin import KEEP, GuildLaunchMixin
from rustic_ai.core.agents.system.models import (  # noqa: F401  # re-exported: callers import it from here
    AddRoutingRuleRequest,
    AgentGetRequest,
    AgentInfoResponse,
    AgentLaunchRequest,
    AgentLaunchResponse,
    AgentListRequest,
    AgentListResponse,
    AgentRemovalResponse,
    BadInputResponse,
    GuildUpdatedAnnouncement,
    RemoveAgentRequest,
    RemoveRoutingRuleRequest,
    RoutingRuleUpdateResponse,
    RunningAgentListRequest,
    StopGuildRequest,
    StopGuildResponse,
    UserAgentCreationRequest,
    UserAgentCreationResponse,
    UserAgentGetRequest,
)
from rustic_ai.core.agents.utils.user_proxy_agent import UserProxyAgent
from rustic_ai.core.guild import (
    Agent,
    AgentSpec,
    GuildTopics,
    agent,
)
from rustic_ai.core.guild.agent import ProcessContext, SelfReadyNotification, processor
from rustic_ai.core.guild.agent_ext.mixins.health import (
    HealthCheckRequest,
    HealthConstants,
    Heartbeat,
    HeartbeatStatus,
)
from rustic_ai.core.guild.builders import GuildHelper
from rustic_ai.core.guild.dsl import GuildSpec
from rustic_ai.core.guild.guild import Guild
from rustic_ai.core.guild.metastore import (
    AgentModel,
    GuildModel,
    GuildRoutes,
    Metastore,
)

# Re-export AgentStatus and RouteStatus for convenience, though they should ideally come from metastore.models
# (Using imports from metastore models inside methods to avoid potential circular dep issues if any,
# or just import commonly at top)
from rustic_ai.core.guild.metastore.models import AgentStatus, GuildStatus, RouteStatus
from rustic_ai.core.state.manager.state_manager import StateManager
from rustic_ai.core.state.models import (
    StateFetchError,
    StateFetchRequest,
    StateFetchResponse,
    StateOwner,
    StateUpdateError,
    StateUpdateRequest,
    StateUpdateResponse,
)
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.class_utils import get_state_manager
from rustic_ai.core.utils.json_utils import JsonDict
from rustic_ai.core.utils.priority import Priority


class GuildManagerAgent(Agent[GuildManagerAgentProps], GuildLaunchMixin):
    """The guild's protocol member: launches its agents and keeps their launch and health status.

    It isn't a user interface: it takes and sends typed protocol messages only, never chat text.
    """

    guild_spec: GuildSpec
    launch_triggered: bool

    def __init__(self):
        props = self.agent_spec.props
        if props.guild_spec is not None:
            logging.warning(
                "GuildManagerAgentProps.guild_spec is deprecated and ignored; the spec is read from the metastore"
            )
        self.organization_id = props.organization_id
        self.database_url = props.database_url
        self.engine = Metastore.get_engine(self.database_url)

        guild_id = self.guild_spec.id
        with Session(self.engine) as session:
            guild_model = GuildModel.get_by_id(session, guild_id)
            if guild_model is None:
                raise LaunchFailureError(
                    LaunchFailureReason.INVALID_SPEC,
                    f"Guild {guild_id} is not stored; it must be stored before its manager starts",
                )

            own_row = AgentModel.get_by_id(session, guild_id, self.id)
            if own_row is not None and GuildHelper.heal_manager_row(own_row):
                session.add(own_row)

            guild_model.status = GuildStatus.STARTING
            # The manager is up, so a recorded failure to start it no longer stands.
            guild_model.last_error = None
            session.add(guild_model)
            session.commit()
            session.refresh(guild_model)
            # The stored spec is the guild's spec of record; the runtime one may lack later changes.
            self.guild_spec = guild_model.to_guild_spec()
            stored_failures = {row.id: row.last_error for row in guild_model.agents if row.last_error}

        self.original_guild_spec = self.guild_spec
        self.state_manager: StateManager = get_state_manager(
            GuildHelper.get_state_manager(self.guild_spec), GuildHelper.get_state_mgr_config(self.guild_spec)
        )
        self._init_launch_state(self.guild_spec)

        logging.info(f"Guild Manager is initializing guild {guild_id}")

        # Stale health isn't kept: it settles once agents launch and report.
        self.agent_health: JsonDict = self._initial_health(self.guild_spec, stored_failures)
        self.state_manager.update_state(
            StateUpdateRequest(
                state_owner=StateOwner.GUILD,
                guild_id=self.guild_id,
                agent_id=self.id,
                update_path="agents.health",
                state_update=self.agent_health,
            )
        )

        self.guild: Optional[Guild] = None

    def on_shutdown(self) -> None:
        """Release the actors owned by the bootstrapped manager's inner guild."""
        self._stop_launching()
        with self._guild_lifecycle_lock:
            guild = getattr(self, "guild", None)
        if guild is not None:
            guild.shutdown()
        self._is_shutdown = True

    # -- storage --------------------------------------------------------------------------------

    def _ensure_agent_row(self, agent_spec: AgentSpec) -> None:
        with Session(self.engine) as session:
            if AgentModel.get_by_id(session, self.guild_id, agent_spec.id) is None:
                session.add(
                    AgentModel.from_agent_spec(
                        self.guild_id, agent_spec, position=AgentModel.next_position(session, self.guild_id)
                    )
                )
                session.commit()

    def _store_status(
        self,
        agent_id: str,
        agent_status: Optional[str],
        guild_status: Optional[str],
        last_error: Any = KEEP,
    ) -> None:
        with Session(self.engine) as session:
            agent_model = AgentModel.get_by_id(session, self.guild_id, agent_id)
            if agent_model is not None and agent_model.status != AgentStatus.DELETED:
                if agent_status is not None:
                    agent_model.status = agent_status
                if last_error is not KEEP:
                    agent_model.last_error = last_error
                    if last_error is None and agent_model.status == AgentStatus.ERROR:
                        agent_model.status = AgentStatus.PENDING_LAUNCH
                session.add(agent_model)
            if guild_status is not None:
                guild_model = GuildModel.get_by_id(session, self.guild_id)
                if guild_model and guild_model.status not in (GuildStatus.STOPPING, GuildStatus.STOPPED):
                    guild_model.status = guild_status
                    session.add(guild_model)
            session.commit()

    def _announce_guild_refresh(self, ctx: ProcessContext) -> None:
        """
        Announces a guild refresh to all agents.
        """
        with Session(self.engine) as session:
            guild_model = GuildModel.get_by_id(session, self.guild_id)

            if not guild_model:  # pragma: no cover
                logging.error(f"Guild not found: {self.guild_id}")
                ctx.send_error(
                    ErrorMessage(
                        agent_type=self.get_qualified_class_name(),
                        error_type="GUILD_UPDATE_ANNOUNCEMENT_FAILED",
                        error_message=f"Guild not found in Database: {self.guild_id}",
                    )
                )
                return

            guild_spec = guild_model.to_guild_spec()
            self.guild_spec = guild_spec

        guild_updated_announcement = GuildUpdatedAnnouncement(guild_id=self.guild_id, guild_spec=guild_spec)
        ctx._direct_send(
            priority=Priority.NORMAL,
            format=get_qualified_class_name(GuildUpdatedAnnouncement),
            payload=guild_updated_announcement.model_dump(),
            topics=[GuildTopics.GUILD_STATUS_TOPIC],
        )

        guild_state = self.state_manager.get_state(
            StateFetchRequest(state_owner=StateOwner.GUILD, guild_id=self.guild_id)
        )

        ctx._direct_send(
            priority=Priority.NORMAL,
            format=get_qualified_class_name(StateFetchResponse),
            payload=guild_state.model_dump(),
            topics=[GuildTopics.GUILD_STATUS_TOPIC],
        )

    def _launch_guild_agents(self, ctx: ProcessContext) -> None:
        if self.launch_triggered:
            return  # Indicates that the guild is already launching or launched
        self.launch_triggered = True

        with Session(self.engine) as session:
            guild_model = GuildModel.get_by_id(session, self.guild_id)
            if guild_model is None:  # pragma: no cover - checked in __init__
                raise RuntimeError(f"Guild {self.guild_id} is not stored")
            guild_spec = guild_model.to_guild_spec()

        logging.info(f"Guild Manager is launching guild {self.guild_id}")
        self._ensure_agent_row(self.get_spec())
        self._mark_self_running()
        if not self._launch_agents(ctx, guild_spec, self.organization_id):
            return
        self._publish_health(ctx)

        # Already-running agents answer with a heartbeat.
        ctx._direct_send(
            priority=Priority.NORMAL,
            format=get_qualified_class_name(HealthCheckRequest),
            payload=HealthCheckRequest().model_dump(),
            topics=[HealthConstants.HEARTBEAT_TOPIC],
        )

    @processor(
        SelfReadyNotification,
        predicate=lambda self, msg: msg.sender == self.get_agent_tag() and msg.topic_published_to == self._self_inbox,
        handle_essential=True,
    )
    def launch_guild_agents(self, ctx: ProcessContext[SelfReadyNotification]) -> None:
        """
        Launches the guild agents.
        """
        self._launch_guild_agents(ctx)

    @processor(AgentLaunchRequest)
    def launch_agent(self, ctx: ProcessContext[AgentLaunchRequest]) -> None:
        """
        Adds a member to the guild.
        """
        aar = ctx.payload
        if self.guild is None:
            raise RuntimeError("Guild is not initialized")

        if not self._add_agent(aar.agent_spec, ctx):
            failure = self.launch_tracker.failure(aar.agent_spec.id)
            ctx.send_error(
                ErrorMessage(
                    agent_type=self.get_qualified_class_name(),
                    error_type="AGENT_LAUNCH_FAILED",
                    error_message=failure.message if failure else f"Agent {aar.agent_spec.id} could not start",
                )
            )
            self._announce_guild_refresh(ctx)
            return

        agent_addition_response = AgentLaunchResponse(
            agent_id=aar.agent_spec.id,
            status_code=201,
            status="Agent launched successfully",
        )
        ctx.send(agent_addition_response)

        # Announce Guild refresh to all agents
        self._announce_guild_refresh(ctx)

    @processor(RemoveAgentRequest)
    def remove_agent(self, ctx: ProcessContext[RemoveAgentRequest]) -> None:
        """
        Removes a member from the guild.
        """
        rar = ctx.payload
        if self.guild is None:
            raise RuntimeError("Guild is not initialized")

        try:
            self.guild.remove_agent(rar.agent_id)
        except ValueError as e:
            # If agent not found in running guild, check DB and try to remove anyway to ensure consistency
            logging.warning(f"Agent {rar.agent_id} not found in running guild: {e}")
        self.launch_tracker.forget(rar.agent_id)
        self._cancel_deadline(rar.agent_id)

        with Session(self.engine) as session:
            agent_model = AgentModel.get_by_id(session, self.guild_id, rar.agent_id)
            if agent_model:
                agent_model.status = AgentStatus.DELETED
                session.add(agent_model)
                session.commit()
            else:
                ctx.send_error(
                    ErrorMessage(
                        agent_type=self.get_qualified_class_name(),
                        error_type="AGENT_NOT_FOUND",
                        error_message=f"Agent {rar.agent_id} not found in guild {self.guild_id}",
                    )
                )
                return

        # Update health state to indicate removal (optional, or just rely on spec refresh)
        # self.state_manager.update_state(...)

        agent_removal_response = AgentRemovalResponse(
            agent_id=rar.agent_id,
            status_code=200,
            status="Agent removed successfully",
        )
        ctx.send(agent_removal_response)

        # Announce Guild refresh to all agents
        self._announce_guild_refresh(ctx)

    @processor(AddRoutingRuleRequest)
    def add_routing_rule(self, ctx: ProcessContext[AddRoutingRuleRequest]) -> None:
        """
        Adds a routing rule to the guild.
        """
        arr = ctx.payload
        if self.guild is None:
            raise RuntimeError("Guild is not initialized")

        rule = arr.routing_rule

        # Update persistent store
        with Session(self.engine) as session:
            guild_route = GuildRoutes.from_routing_rule(
                self.guild_id, rule, position=GuildRoutes.next_position(session, self.guild_id)
            )
            guild_route.status = RouteStatus.ACTIVE
            session.add(guild_route)
            session.commit()
            session.refresh(guild_route)

        # Update in-memory guild
        self.guild.routes.add_step(rule)

        response = RoutingRuleUpdateResponse(
            rule_hashid=rule.hashid,
            status_code=201,
            status="Routing rule added successfully",
        )
        ctx.send(response)

        self._announce_guild_refresh(ctx)

    @processor(RemoveRoutingRuleRequest)
    def remove_routing_rule(self, ctx: ProcessContext[RemoveRoutingRuleRequest]) -> None:
        """
        Removes a routing rule from the guild by its hashid.
        """
        rrr = ctx.payload
        if self.guild is None:
            raise RuntimeError("Guild is not initialized")

        target_hashid = rrr.rule_hashid
        rule_removed = False

        # Update persistent store
        with Session(self.engine) as session:
            guild_model = GuildModel.get_by_id(session, self.guild_id)
            if guild_model and guild_model.routes:
                for db_route in guild_model.routes:
                    # Convert back to RoutingRule to compute hashid
                    # This is slightly inefficient but ensures consistency with the property logic
                    temp_rule = db_route.to_routing_rule()
                    if temp_rule.hashid == target_hashid:
                        db_route.status = RouteStatus.DELETED
                        session.add(db_route)
                        rule_removed = True
                        break

            if rule_removed:
                session.commit()

        if not rule_removed:
            ctx.send_error(
                ErrorMessage(
                    agent_type=self.get_qualified_class_name(),
                    error_type="RULE_NOT_FOUND",
                    error_message=f"Routing rule with hashid {target_hashid} not found",
                )
            )
            return

        # Update in-memory guild (reconstruct list excluding the target)
        self.guild.routes.steps = [step for step in self.guild.routes.steps if step.hashid != target_hashid]

        response = RoutingRuleUpdateResponse(
            rule_hashid=target_hashid,
            status_code=200,
            status="Routing rule removed successfully",
        )
        ctx.send(response)

        self._announce_guild_refresh(ctx)

    @processor(AgentListRequest)
    def list_agents(self, ctx: ProcessContext[AgentListRequest]) -> None:
        """
        Lists the agents in the guild.
        """
        alr = ctx.payload
        if self.guild is None:
            raise RuntimeError("Guild is not initialized")

        if alr.guild_id == self.guild_id:
            agent_list = self.guild.list_agents()

            agents: List[AgentInfoResponse] = []

            for guild_agent in agent_list:
                agents.append(
                    AgentInfoResponse(
                        id=guild_agent.id,
                        name=guild_agent.name,
                        description=guild_agent.description,
                        class_name=guild_agent.class_name,
                    )
                )

            agent_list_response = AgentListResponse(agents=agents)

            ctx.send(agent_list_response)
        else:  # pragma: no cover
            logging.error(f"Invalid guild id: {alr.guild_id}")
            ctx.send(
                BadInputResponse(
                    error_field="guild_id",
                    message=f"Invalid guild id: {alr.guild_id}",
                )
            )

    @processor(RunningAgentListRequest)
    def list_running_agents(self, ctx: ProcessContext[RunningAgentListRequest]) -> None:
        alr = ctx.payload
        if self.guild is None:
            raise RuntimeError("Guild is not initialized")

        if alr.guild_id == self.guild_id:
            agent_list = self.guild.list_all_running_agents()

            agents: List[AgentInfoResponse] = []

            for guild_agent in agent_list:
                agents.append(
                    AgentInfoResponse(
                        id=guild_agent.id,
                        name=guild_agent.name,
                        description=guild_agent.description,
                        class_name=guild_agent.class_name,
                    )
                )

            agent_list_response = AgentListResponse(agents=agents)

            ctx.send(agent_list_response)
        else:  # pragma: no cover
            logging.error(f"Invalid guild id: {alr.guild_id}")
            ctx.send(
                BadInputResponse(
                    error_field="guild_id",
                    message=f"Invalid guild id: {alr.guild_id}",
                )
            )

    @processor(AgentGetRequest)
    def get_agent(self, ctx: ProcessContext[AgentGetRequest]) -> None:
        """
        Gets an agent in the guild.
        """
        agr = ctx.payload
        if self.guild is None:
            raise RuntimeError("Guild is not initialized")

        if agr.guild_id == self.guild_id:
            guild_agent = self.guild.get_agent(agr.agent_id)

            if guild_agent:
                agent_response = AgentInfoResponse(
                    id=guild_agent.id,
                    name=guild_agent.name,
                    description=guild_agent.description,
                    class_name=guild_agent.class_name,
                )

                ctx.send(agent_response)
            else:  # pragma: no cover
                logging.error(f"Invalid agent id: {agr.agent_id}")
                ctx.send(
                    BadInputResponse(
                        error_field="agent_id",
                        message=f"Invalid agent id: {agr.agent_id}",
                    )
                )
        else:
            logging.error(f"Invalid guild id: {agr.guild_id}")
            ctx.send(
                BadInputResponse(
                    error_field="guild_id",
                    message=f"Invalid guild id: {agr.guild_id}",
                )
            )

    @processor(UserAgentCreationRequest)
    def create_user_agent(self, ctx: agent.ProcessContext[UserAgentCreationRequest]) -> None:
        """
        Creates a user's proxy agent, or relaunches it if it isn't running.
        """
        if self._create_or_relaunch_user_agent(ctx):
            self._announce_guild_refresh(ctx)

    @processor(UserAgentGetRequest)
    def get_user_agent(self, ctx: ProcessContext[UserAgentGetRequest]) -> None:
        """
        Gets a user agent.
        """

        uagr = ctx.payload
        user_id = uagr.user_id

        if self.guild is None:
            raise RuntimeError("Guild is not initialized")

        user_agent = self.guild.get_agent(UserProxyAgent.get_user_agent_id(user_id))

        if user_agent:
            agent_response = AgentInfoResponse(
                id=user_agent.id,
                name=user_agent.name,
                description=user_agent.description,
                class_name=user_agent.class_name,
            )

            ctx.send(agent_response)
        else:
            logging.error(f"Invalid user id: {user_id}")
            ctx.send(
                BadInputResponse(
                    error_field="user_id",
                    message=f"Invalid user id: {user_id}",
                )
            )

    @processor(StateFetchRequest, handle_essential=True)
    def get_state_handler(self, ctx: ProcessContext[StateFetchRequest]) -> None:
        """
        Gets the state of an agent or the guild.
        """
        sfr = ctx.payload

        if self.guild is None:
            raise RuntimeError("Guild is not initialized")

        try:
            state = self.state_manager.get_state(sfr)
            ctx._direct_send(
                priority=Priority.NORMAL,
                format=get_qualified_class_name(StateFetchResponse),
                payload=state.model_dump(),
                topics=[GuildTopics.STATE_TOPIC],
            )
        except Exception as e:
            ctx.send_error(StateFetchError(state_fetch_request=sfr, error=str(e)))

    @processor(StateUpdateRequest, handle_essential=True)
    def update_state_handler(self, ctx: ProcessContext[StateUpdateRequest]) -> None:
        """
        Updates the state of an agent or the guild.
        """
        if getattr(self, "_shutting_down", False) and getattr(self, "_is_shutdown", False):
            logging.info(f"Guild Manager {self.id} is shutting down")
            return

        sur = ctx.payload

        if self.guild is None:
            raise RuntimeError("Guild is not initialized")

        try:
            state_update = self.state_manager.update_state(sur)
            ctx._direct_send(
                priority=Priority.NORMAL,
                format=get_qualified_class_name(StateUpdateResponse),
                payload=state_update.model_dump(),
                topics=[GuildTopics.STATE_TOPIC],
            )
        except Exception as e:
            ctx.send_error(StateUpdateError(state_update_request=sur, error=str(e)))

    @processor(StopGuildRequest, handle_essential=True)
    def stop_guild(self, ctx: ProcessContext[StopGuildRequest]) -> None:
        """
        Stops all the agents in the guild.
        """
        logging.info(f"Stopping guild {self.guild_id}")
        ctx._direct_send(
            priority=Priority.NORMAL,
            format=get_qualified_class_name(StopGuildResponse),
            payload=StopGuildResponse(user_id=ctx.payload.user_id).model_dump(),
            topics=[GuildTopics.GUILD_STATUS_TOPIC],
        )

        self._stop_launching()

        if self.guild is None:
            raise RuntimeError("Guild is not initialized")

        if ctx.payload.guild_id == self.guild_id:
            with Session(self.engine) as session:
                guild_model = GuildModel.get_by_id(session, self.guild_id)
                if guild_model:
                    guild_model.status = GuildStatus.STOPPING
                    session.add(guild_model)
                    session.commit()

            for agent_spec in self.guild.list_agents():
                if agent_spec.id != self.id:
                    self.guild.remove_agent(agent_spec.id)

            with Session(self.engine) as session:
                guild_model = GuildModel.get_by_id(session, self.guild_id)
                if guild_model:
                    guild_model.status = GuildStatus.STOPPED
                    session.add(guild_model)
                    session.commit()

            self.guild.remove_agent(self.id)

            logging.info(f"Guild {self.guild_id} stopped")

        self._is_shutdown = True

    @processor(HealthCheckRequest, handle_essential=True)
    def send_heartbeat(self, ctx: ProcessContext[HealthCheckRequest]):

        if getattr(self, "_shutting_down", False) and getattr(self, "_is_shutdown", False):
            logging.info(f"Guild Manager {self.id} is shutting down")
            return

        checkmeta: dict = {}
        if isinstance(self, Agent):
            logging.info(f"Healthcheck from Guild Manager -- {self.get_agent_tag()}")
            status = HeartbeatStatus.OK
            checkmeta = {}
            qos_latency = self.agent_spec.qos.latency
            time_now = datetime.now()
            checktime = ctx.payload.checktime
            msg_latency = (time_now - checktime).total_seconds() * 1000  # Convert to milliseconds
            if qos_latency and msg_latency > qos_latency:
                status = HeartbeatStatus.BACKLOGGED

            checkmeta["qos_latency"] = qos_latency
            checkmeta["observed_latency"] = msg_latency

        hr = Heartbeat(
            checktime=checktime, checkstatus=status, checkmeta=checkmeta, launch_id=getattr(self, "_launch_id", None)
        )
        ctx.send(hr)

        # Trigger a guild launch, in case we missed the self ready notification
        if not self.launch_triggered:
            self._launch_guild_agents(ctx)
