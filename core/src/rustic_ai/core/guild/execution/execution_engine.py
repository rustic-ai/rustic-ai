from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Type

from rustic_ai.core.guild.agent import Agent, AgentSpec
from rustic_ai.core.guild.dsl import GuildSpec
from rustic_ai.core.messaging import Client, MessagingConfig, SimpleClient
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name


class ExecutionEngine(ABC):
    """
    Defines the interface for execution engines capable of running agents
    with flexible Messaging initialization.
    """

    def __init__(self, guild_id: str, organization_id: str) -> None:
        self.guild_id = guild_id
        self.organization_id = organization_id

    @abstractmethod
    def run_agent(
        self,
        guild_spec: GuildSpec,
        agent_spec: AgentSpec,
        messaging_config: MessagingConfig,
        machine_id: int,
        client_type: Type[Client] = SimpleClient,
        client_properties: Dict[str, Any] = {},
        default_topic: str = "default_topic",
        launch_id: Optional[str] = None,
    ) -> Optional[Agent]:
        """
        Runs an agent by handling its initialization with the message bus.

        Parameters:
            guild_spec: GuildSpec for which the agent must be run.
            agent_spec: The agent specification or instance to wrap.
                NOTE: Providing an Agent is only supported for testing and should not be used in production.
            messaging_config: MessagingConfig to initialize MessagingInterface for communication between agents.
            machine_id: A unique identifier for the machine generating the ID
            client_type: The type of client to use for the agent.
            client_properties: Properties to initialize the client with.
            default_topic: The default topic to subscribe to.
            launch_id: Identifies this launch in the agent's launch events and heartbeats. The
                engine mints one if none is given.

        If the agent fails to start, its wrapper publishes a typed AgentLaunchEvent on the
        guild's lifecycle topic, whatever the engine. After a failed launch, is_agent_running
        returns False, and stop_agent is a no-op for an agent that isn't running.
        """
        pass  # pragma: no cover

    @abstractmethod
    def get_agents_in_guild(self, guild_id: str) -> Dict[str, AgentSpec]:
        """
        Returns the agents that are currently running in the guild.

        Parameters:
            guild_id: The ID of the guild

        Returns:
            Dict[str, AgentSpec]: A dictionary of agents that are currently running in the guild.
        """
        pass  # pragma: no cover

    @abstractmethod
    def find_agents_by_name(self, guild_id: str, agent_name: str) -> List[AgentSpec]:
        """
        Returns the agents that are currently running in the guild with the specified name.

        Parameters:
            guild_id: The ID of the guild
            agent_name: The name of the agent

        Returns:

            List[AgentSpec]: A list of agents that are currently running in the guild with the specified name.
        """
        pass  # pragma: no cover

    @abstractmethod
    def is_agent_running(self, guild_id: str, agent_id: str) -> bool:
        """
        Checks if an agent is currently running.

        Parameters:
            guild_id: The ID of the guild
            agent_id: The ID of the agent

        Returns:
            bool: True if the agent is running, False otherwise.
        """
        pass  # pragma: no cover

    @abstractmethod
    def stop_agent(self, guild_id: str, agent_id: str) -> None:
        """
        Stops an agent that is currently running.

        Parameters:
            guild_id: The ID of the guild
            agent_id: The ID of the agent
        """
        pass  # pragma: no cover

    def is_launch_running(self, guild_id: str, agent_id: str, launch_id: str) -> bool:
        """
        Checks if one launch of an agent is running: not merely the agent. An engine that tracks
        launch ids answers for ``launch_id`` itself; others answer for the agent.

        Parameters:
            guild_id: The ID of the guild
            agent_id: The ID of the agent
            launch_id: The launch to check
        """
        return self.is_agent_running(guild_id, agent_id)

    def current_launch_id(self, guild_id: str, agent_id: str) -> Optional[str]:
        """
        The launch the engine tracks for an agent. After a launch request it can differ from the
        launch requested: a platform that refuses a second copy of a running agent answers with
        the running launch. None from an engine that doesn't track launch ids.

        Parameters:
            guild_id: The ID of the guild
            agent_id: The ID of the agent
        """
        return None

    def adopt_launch(
        self, guild_id: str, agent_id: str, launch_id: str, replaced_launch_id: Optional[str] = None
    ) -> None:
        """
        The platform reports the agent runs under ``launch_id`` (an ``adopted`` launch event): an
        engine that tracks launch ids takes it as the agent's current one, unless that would undo
        something newer (it holds ``launch_id`` already, or holds a launch other than
        ``replaced_launch_id``). Others ignore it.

        Parameters:
            guild_id: The ID of the guild
            agent_id: The ID of the agent
            launch_id: The launch the agent runs under
            replaced_launch_id: The launch it replaces, when the event names one
        """

    @abstractmethod
    def shutdown(self) -> None:
        """
        Shutdown the execution engine.
        """
        pass  # pragma: no cover

    @classmethod
    def get_qualified_class_name(cls) -> str:
        """
        Returns the qualified name of the execution engine.

        Returns:
            str: The qualified name of the execution engine.
        """
        return get_qualified_class_name(cls)
