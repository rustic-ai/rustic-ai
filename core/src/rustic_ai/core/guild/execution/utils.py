from typing import Any, Dict, Optional, Type

from rustic_ai.core.guild.agent import Agent
from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import (
    DependencyResolver,
    DependencySpec,
)
from rustic_ai.core.guild.dsl import AgentSpec, GuildSpec, OpaqueProps
from rustic_ai.core.guild.g2g.boundary_agent import BoundaryAgent
from rustic_ai.core.messaging.core.client import Client
from rustic_ai.core.messaging.core.messaging_interface import MessagingInterface
from rustic_ai.core.utils.class_utils import get_agent_class
from rustic_ai.core.utils.gemstone_id import GemstoneGenerator


def build_agent_from_spec(
    agent_spec: AgentSpec,
    guild_spec: GuildSpec,
    dependencies: Dict[str, DependencySpec],
    client_class: Type[Client],
    client_props: Dict[str, Any],
    machine_id: int,
    organization_id: Optional[str] = None,
) -> Agent:

    # Spec deserialization is tolerant by default: an agent whose class (or a nested
    # plugin/toolset class referenced by its props) is not importable has its props
    # degraded to an opaque container, so environments can hold/route peers they do not
    # run and a core-only GuildManagerAgent can ship specs onward. This is the point
    # where an agent is instantiated in the environment that actually runs it. If the
    # props are still opaque here, something was missing when the spec was loaded, so
    # re-validate strictly: this rebuilds the real typed props using the classes
    # installed here (e.g. a spec that arrived opaque from a core-only manager), and
    # fails fast with a clear error if this environment is genuinely missing something
    # the agent it is about to run requires. A spec whose props are already typed is
    # left untouched so any live plugin instances it carries keep their identity.
    if isinstance(agent_spec.properties, OpaqueProps):
        agent_spec = AgentSpec.model_validate(agent_spec.model_dump(), context={"require_agent_class": True})

    agent_class = get_agent_class(agent_spec.class_name)

    # Initialize the agent's dependencies from processors
    agent_deps = agent_class.list_all_dependencies()

    dependency_resolvers = {
        dep.dependency_key: load_dependency_resolver(dependencies, dep.dependency_key) for dep in agent_deps
    }

    # Also load additional dependencies from agent spec (for plugins)
    for dep_key in agent_spec.additional_dependencies:
        if dep_key not in dependency_resolvers:
            dependency_resolvers[dep_key] = load_dependency_resolver(dependencies, dep_key)

    # Create the agent instance
    new_agent = agent_class.__new__(agent_class)
    Agent.__init__(
        self=new_agent,
        agent_spec=agent_spec,
        guild_spec=guild_spec,
        dependency_resolvers=dependency_resolvers,
        client_class=client_class,
        client_props=client_props.copy(),
        id_generator=GemstoneGenerator(machine_id),
        organization_id=organization_id,
        dependency_specs=dependencies,
    )

    # These resolver instances were constructed for this runtime agent.
    # Directly injected/test-owned dependencies are not implicitly owned.
    new_agent._owned_dependency_resolvers = tuple(dependency_resolvers.values())

    if "__init__" in agent_class.__dict__:  # Only call custom __init__ if defined in this class
        agent_class.__init__(self=new_agent)

    return new_agent


def load_dependency_resolver(dependencies: Dict[str, DependencySpec], name: str) -> DependencyResolver:
    """
    Loads the dependency resolver for the given name.

    Args:
        dependencies (Dict[str, DependencySpec]): The agent's dependencies.
        name (str): The name of the dependency resolver.

    Returns:
        DependencyResolver: The dependency resolver for the agent.
    """
    if name in dependencies:
        resolver = dependencies[name].to_resolver()
        resolver.set_dependency_specs(dependencies)
        return resolver
    else:  # pragma: no cover
        raise ValueError(f"Dependency {name} not found in agent dependencies.")


def subscribe_agent_with_messaging(
    agent: Agent,
    messaging: MessagingInterface,
    organization_id: Optional[str] = None,
) -> None:
    """
    Subscribes the agent's client to the messaging system and registers it.

    For BoundaryAgents with subscribe_to_shared_inbox=True, also subscribes to
    the guild's inbox in the shared (organization) namespace.

    Args:
        agent (Agent): The agent whose client is being subscribed.
        messaging (MessagingInterface): The messaging interface to use.
        organization_id (Optional[str]): The organization ID for shared namespace subscriptions.
    """
    client = agent._client
    messaging.register_client(client)

    # Subscribe to guild-namespace topics
    for topic in agent.subscribed_topics:
        messaging.subscribe(topic, client)
        agent.logger.debug(f"Client [{agent.name}:{agent.id}] registered and subscribed to topic: {topic}")

    if isinstance(agent, BoundaryAgent) and agent.subscribe_to_shared_inbox:
        if not organization_id:
            agent.logger.warning(
                f"BoundaryAgent [{agent.name}] has subscribe_to_shared_inbox=True but no organization_id provided. "
                "Skipping shared namespace subscription."
            )
            return

        # Activate shared namespace and subscribe to guild inbox
        inbox_topic = f"guild_inbox:{agent.guild_id}"
        messaging.activate_shared_namespace(organization_id)
        messaging.subscribe_shared(inbox_topic, client)
        agent.logger.debug(
            f"Client [{agent.name}:{agent.id}] subscribed to shared inbox: {inbox_topic} "
            f"in namespace: {organization_id}"
        )
