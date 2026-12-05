import logging
import random
from typing import List, Optional

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import Engine
from sqlmodel import Session

from rustic_ai.api_server.guilds.models import GuildRelaunchModel
from rustic_ai.api_server.guilds.schema import GuildSpecResponse
from rustic_ai.core import AgentTag, Message, MessagingInterface, Priority
from rustic_ai.core.agents.system.launch import PlatformSenders, RetryAgentLaunchRequest
from rustic_ai.core.agents.system.models import StopGuildRequest
from rustic_ai.core.agents.utils.user_proxy_agent import UserProxyAgent
from rustic_ai.core.guild import GuildSpec
from rustic_ai.core.guild.builders import GuildBuilder, GuildHelper
from rustic_ai.core.guild.dsl import GuildTopics
from rustic_ai.core.guild.metastore import GuildModel, GuildStore, Metastore
from rustic_ai.core.guild.metastore.models import AgentModel, AgentStatus, GuildStatus
from rustic_ai.core.utils import GemstoneGenerator
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name


class GuildService:

    def create_guild(self, metastore_url: str, guild_spec: GuildSpec, organization_id: str) -> str:
        """
        Creates a new guild and adds it to the database.

        Args:
            metastore_url (str): The URL of the metastore database.
            guild_spec (GuildSpec): The specification of the guild to create.
            organization_id (str): The ID of the organization that owns this guild.

        Returns:
            str: The ID of the created guild.
        """
        if guild_spec.get_messaging() is None:
            default_messaging = GuildHelper.get_default_messaging_config()
            guild_spec.set_messaging(**default_messaging)

        if guild_spec.get_execution_engine() is None:
            guild_spec.set_execution_engine(GuildHelper.get_default_execution_engine())

        guild_spec.dependency_map = GuildHelper.get_guild_dependency_map(guild_spec)

        engine = Metastore.get_engine(metastore_url)
        with Session(engine) as session:
            logging.info(f"Creating new guild : [{guild_spec}]")
            guild_model = GuildModel.from_guild_spec(guild_spec, organization_id)
            guild_model.status = GuildStatus.REQUESTED
            session.add(guild_model)
            # Add the agents to the Metastore
            for position, guild_agent in enumerate(guild_spec.agents):
                agent_model = AgentModel.from_agent_spec(guild_spec.id, guild_agent, position=position)
                session.add(agent_model)
            session.commit()

        guild = GuildBuilder.from_spec(guild_spec).bootstrap(metastore_url, organization_id)

        return guild.id

    def get_guild(self, engine: Engine, guild_id: str) -> Optional[GuildSpecResponse]:
        """
        Retrieves a guild and its agents from the database.

        Args:
            engine (Engine): The database engine.
            guild_id (str): The ID of the guild to retrieve.

        Returns:
            Optional[GuildSpec]: The guild specification if found, None otherwise.
        """
        guild_store = GuildStore(engine)
        guild_model = guild_store.get_guild(guild_id)

        guild_spec = guild_model.to_guild_spec() if guild_model else None

        if guild_spec is None:
            return None

        return GuildSpecResponse(
            **guild_spec.model_dump(),
            status=GuildStatus(guild_model.status) if guild_model else GuildStatus.UNKNOWN,
            last_error=guild_model.last_error if guild_model else None,
        )

    def relaunch_guild(self, guild_id: str, engine: Engine) -> bool:
        with Session(engine) as session:
            guild_model = GuildModel.get_by_id(session, guild_id)
            if guild_model is None:
                raise HTTPException(status_code=404, detail="Guild not found")
            else:
                if guild_model.status in [GuildStatus.STOPPED, GuildStatus.STOPPING]:
                    raise HTTPException(status_code=400, detail="Guild is already stopped")
                guild_spec = guild_model.to_guild_spec()
                guild = GuildHelper.shallow_guild_from_spec(guild_spec, guild_model.organization_id)
                mgr_agent_id = GuildHelper.get_manager_agent_id(guild.id)
                is_guild_running = guild.is_agent_running(mgr_agent_id)
                if not is_guild_running:
                    logging.info(f"Guild {guild.id} is not running. Relaunching it.")
                    # A relaunch is a retry of everything: the manager won't relaunch an agent whose
                    # recorded failure still stands.
                    self._clear_launch_failures(session, guild_model)
                    relaunch_entry = GuildRelaunchModel(guild_id=guild_id)
                    session.add(relaunch_entry)
                    session.commit()
                    GuildBuilder.from_spec(guild_spec).bootstrap(Metastore.get_db_url(), guild_model.organization_id)
                return not is_guild_running

    @staticmethod
    def _clear_launch_failures(
        session: Session,
        guild_model: GuildModel,
        agent_ids: Optional[List[str]] = None,
        requested_by: Optional[str] = None,
    ):
        """Clear recorded launch failures so the manager launches those agents again.

        With ``requested_by``, other users' proxies keep their failures: one user's retry doesn't
        relaunch another user's agent. ``agent_ids`` empty or None means every agent.
        """
        own_proxy = UserProxyAgent.get_user_agent_id(requested_by) if requested_by is not None else None
        proxy_prefix = UserProxyAgent.get_user_agent_id("")
        if guild_model.last_error is not None:
            guild_model.last_error = None
        if guild_model.status == GuildStatus.ERROR:
            guild_model.status = GuildStatus.PENDING_LAUNCH
        session.add(guild_model)
        for row in guild_model.agents:
            if agent_ids and row.id not in agent_ids:
                continue
            if own_proxy is not None and row.id.startswith(proxy_prefix) and row.id != own_proxy:
                continue
            if row.last_error is not None or row.status == AgentStatus.ERROR:
                row.last_error = None
                if row.status == AgentStatus.ERROR:
                    row.status = AgentStatus.PENDING_LAUNCH
                session.add(row)

    @staticmethod
    def _manager_running(guild_model: GuildModel) -> bool:
        guild = GuildHelper.shallow_guild_from_spec(guild_model.to_guild_spec(), guild_model.organization_id)
        return guild.is_agent_running(GuildHelper.get_manager_agent_id(guild.id))

    _gemstone = GemstoneGenerator(random.randint(101, 200))

    @classmethod
    def _publish_to_manager(cls, guild_spec: GuildSpec, payload: BaseModel) -> None:
        """Send a protocol request to the guild's manager as the platform, never as a user."""
        messaging = MessagingInterface(guild_spec.id, GuildHelper.get_messaging_config(guild_spec))
        try:
            messaging.publish(
                None,  # type: ignore[arg-type]  # the sender client is not used by publish
                Message(
                    id_obj=cls._gemstone.get_id(Priority.HIGH),
                    topics=GuildTopics.SYSTEM_TOPIC,
                    sender=AgentTag(id=PlatformSenders.PLATFORM_API, name=PlatformSenders.PLATFORM_API),
                    format=get_qualified_class_name(type(payload)),
                    payload=payload.model_dump(mode="json"),
                ),
            )
        finally:
            messaging.shutdown()

    def retry_guild(
        self, guild_id: str, engine: Engine, requested_by: str, agent_ids: Optional[List[str]] = None
    ) -> str:
        """Retry failed launches: through the running manager, or by relaunching the guild.

        ``requested_by`` comes from the request: this API has no authentication of its own, so the
        deployment in front of it must vouch for the user. An empty ``agent_ids`` means all of them.
        """
        agent_ids = agent_ids or None
        with Session(engine) as session:
            guild_model = GuildModel.get_by_id(session, guild_id)
            if guild_model is None:
                raise HTTPException(status_code=404, detail="Guild not found")
            if guild_model.status in [GuildStatus.STOPPED, GuildStatus.STOPPING]:
                raise HTTPException(status_code=400, detail="Guild is stopped")
            guild_spec = guild_model.to_guild_spec()
            if self._manager_running(guild_model):
                self._publish_to_manager(
                    guild_spec, RetryAgentLaunchRequest(agent_ids=agent_ids, requested_by=requested_by)
                )
                return "requested"
            self._clear_launch_failures(session, guild_model, agent_ids, requested_by)
            session.add(GuildRelaunchModel(guild_id=guild_id))
            session.commit()
            organization_id = guild_model.organization_id
        GuildBuilder.from_spec(guild_spec).bootstrap(Metastore.get_db_url(), organization_id)
        return "relaunched"

    def stop_guild(self, guild_id: str, engine: Engine, user_id: str) -> str:
        """Stop a guild: through its running manager, or directly when no manager is running."""
        with Session(engine) as session:
            guild_model = GuildModel.get_by_id(session, guild_id)
            if guild_model is None:
                raise HTTPException(status_code=404, detail="Guild not found")
            if self._manager_running(guild_model):
                self._publish_to_manager(
                    guild_model.to_guild_spec(), StopGuildRequest(guild_id=guild_id, user_id=user_id)
                )
                return "requested"
            # No manager: nothing in this runtime runs the guild's agents. Record it as stopped.
            guild_model.status = GuildStatus.STOPPED
            session.add(guild_model)
            session.commit()
            return "stopped"
