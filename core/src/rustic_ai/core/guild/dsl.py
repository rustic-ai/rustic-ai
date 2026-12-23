from abc import ABC, abstractmethod
from typing import (
    Annotated,
    Any,
    Dict,
    Generic,
    List,
    Literal,
    Optional,
    Set,
    Type,
    TypeVar,
    Union,
    cast,
)

import jsonata
from pydantic import BaseModel, ConfigDict, Discriminator, Field, Tag, model_validator
import shortuuid

from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import DependencySpec
from rustic_ai.core.guild.metaprog.constants import MetaclassConstants
from rustic_ai.core.messaging.core.message import AgentTag, RoutingSlip
from rustic_ai.core.utils.basic_class_utils import get_class_from_name
from rustic_ai.core.utils.cel_expr import CelExpressionEvaluator
from rustic_ai.core.utils.json_utils import JsonDict


class BaseAgentProps(BaseModel):
    """
    Empty class for Agent properties.
    """

    @classmethod
    def get_qualified_class_name(cls) -> str:
        return f"{cls.__module__}.{cls.__name__}"


class OpaqueProps(BaseAgentProps):
    """
    Fallback container for an agent's properties when the agent's implementation
    class is NOT importable in the current environment.

    Enables isolated per-agent deployments: an environment that has only a subset
    of agent packages installed (e.g. a core-only GuildManagerAgent or API server,
    or a per-agent worker container) can still deserialize, hold, route, and
    re-persist a full GuildSpec without importing agent classes it does not run.
    The raw properties dict is preserved verbatim (``extra="allow"``) so it
    round-trips losslessly back to storage / the wire.

    Only ever produced for agents the current environment does not own; the owning
    environment, which has the class, types the props into the concrete props model.
    """

    model_config = ConfigDict(extra="allow")


APT = TypeVar("APT", bound=BaseAgentProps)


class KeyConstants:
    """
    Constants for keys used in GuildSpec properties.
    """

    EXECUTION_ENGINE = "execution_engine"
    MESSAGING = "messaging"
    BACKEND_MODULE = "backend_module"
    BACKEND_CLASS = "backend_class"
    BACKEND_CONFIG = "backend_config"
    CLIENT_TYPE = "client_type"
    CLIENT_PROPERTIES = "client_properties"
    STATE_MANAGER = "state_manager"
    STATE_MANAGER_CONFIG = "state_manager_config"


class GuildTopics:
    """
    Constants for global values.
    """

    DEFAULT_TOPICS: List[str] = ["default_topic"]

    SYSTEM_TOPIC: str = "system_topic"

    STATE_TOPIC: str = "state_topic"

    GUILD_STATUS_TOPIC: str = "guild_status_topic"

    # The guild manager publishes AgentActivityUpdate here. Not essential: no agent subscribes; the
    # platform's socket does.
    GUILD_ACTIVITY_TOPIC: str = "guild_activity_topic"

    ESSENTIAL_TOPICS: List[str] = [GUILD_STATUS_TOPIC, STATE_TOPIC]

    AGENT_SELF_INBOX_PREFIX: str = "agent_self_inbox"

    AGENT_INBOX_PREFIX: str = "agent_inbox"

    DEAD_LETTER_QUEUE: str = "dead_letter_queue"

    ERROR_TOPIC: str = "error_topic"

    # Runtimes publish typed AgentLaunchEvent facts here; the guild manager records them.
    AGENT_LIFECYCLE_TOPIC: str = "agent_lifecycle_topic"

    @staticmethod
    def get_self_agent_inbox(agent_id: str) -> str:
        """
        Returns the inbox topic for the guild.
        """
        return f"{GuildTopics.AGENT_SELF_INBOX_PREFIX}:{agent_id}"

    @staticmethod
    def get_agent_inbox(agent_id: str) -> str:
        """
        Returns the inbox topic for the agent.
        """
        return f"{GuildTopics.AGENT_INBOX_PREFIX}:{agent_id}"


class RuntimePredicate(ABC, BaseModel):
    predicate_type: str

    @abstractmethod
    def evaluate(self, message: JsonDict, agent_state: JsonDict, guild_state: JsonDict) -> bool:
        pass


class JSONataPredicate(RuntimePredicate):
    predicate_type: Literal["jsonata_fn"] = "jsonata_fn"
    expression: str

    def evaluate(self, message: JsonDict, agent_state: JsonDict, guild_state: JsonDict) -> bool:
        expr = jsonata.Jsonata(self.expression)
        result = expr.evaluate({"message": message, "agent_state": agent_state, "guild_state": guild_state})

        # Make sure we return a boolean
        if result:
            return True
        else:
            return False


class CelPredicate(RuntimePredicate):
    predicate_type: Literal["cel_fn"] = "cel_fn"
    expression: str

    def evaluate(self, message: JsonDict, agent_state: JsonDict, guild_state: JsonDict) -> bool:
        evaluator = CelExpressionEvaluator()
        result = evaluator.eval(
            self.expression, {"message": message, "agent_state": agent_state, "guild_state": guild_state}
        )

        # Make sure we return a boolean
        if result:
            return True
        else:
            return False


class TypeEqualsPredicate(RuntimePredicate):
    predicate_type: Literal["type_equals"] = "type_equals"
    expected_type: str
    """The message's format, such as a payload model's qualified class name."""

    def evaluate(self, message: JsonDict, agent_state: JsonDict, guild_state: JsonDict) -> bool:
        return message.get("format") == self.expected_type


def predicate_type_discriminator(value: Any) -> str:
    if isinstance(value, dict):
        if "predicate_type" in value:
            return value["predicate_type"]
        else:
            return "jsonata_fn"
    return getattr(value, "predicate_type", "jsonata_fn")


RuntimePredicateType = Annotated[
    Union[
        Annotated[JSONataPredicate, Tag("jsonata_fn")],
        Annotated[CelPredicate, Tag("cel_fn")],
        Annotated[TypeEqualsPredicate, Tag("type_equals")],
    ],
    Field(discriminator=Discriminator(predicate_type_discriminator)),
]


class ResourceSpec(BaseModel):
    """
    A specification for the resources required by an agent.

    Attributes:
        num_cpus (Optional[int | float]): The number of CPUs required by the agent.
        num_gpus (Optional[int | float]): The number of GPUs required by the agent.
        custom_resources (Optional[Dict[str, int | float]]): A dictionary of custom resources required by the agent.
    """

    num_cpus: Optional[int | float] = Field(default=None)
    num_gpus: Optional[int | float] = Field(default=None)
    custom_resources: Dict[str, int | float] = Field(default_factory=dict)


class QOSSpec(BaseModel):
    """
    A specification for the Quality of Service (QoS) settings for an agent.

    Attributes:
        timeout (Optional[int]): The timeout for the agent's operations in seconds.
        retry_count (Optional[int]): The number of retries for the agent's operations.
        latency (Optional[int]): The maximum acceptable latency for the agent's operations in milliseconds.
    """

    timeout: Optional[int] = None
    retry_count: Optional[int] = None
    latency: Optional[int] = None


class AgentSpec(BaseModel, Generic[APT]):
    """
    A specification for an agent that describes its name, description, and properties.

    Attributes:
        name (str): The name of the agent.
        description (str): A description of the agent.
        class_name (str): The name of the class of the agent.
        additional_topics (List[str]): A list of additional topics to which the agent should subscribe.
        properties (APT): The properties of the agent.
        listen_to_default_topic (bool): Whether the agent should listen to the default topic.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    id: str = Field(default_factory=shortuuid.uuid)
    name: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=1)
    class_name: str
    additional_topics: List[str] = []
    properties: APT = Field(default_factory=lambda: BaseAgentProps())  # type: ignore
    listen_to_default_topic: bool = True

    act_only_when_tagged: bool = False

    predicates: Dict[str, RuntimePredicateType] = Field(
        default_factory=dict,
        description="A mapping of functions to their runtime predicates.",
    )

    # A mapping for guild's dependency to resolver class
    dependency_map: Dict[str, DependencySpec] = {}

    # Additional dependencies to load for this agent beyond what the agent class declares.
    # Useful for plugins that require dependencies not declared on the agent's processors.
    # The resolvers must be defined in either the agent's or guild's dependency_map.
    additional_dependencies: List[str] = Field(default_factory=list)

    # Resource configuration for the agent useful for execution engines that support it
    resources: ResourceSpec = Field(default_factory=ResourceSpec)

    # Quality of Service (QoS) settings for the agent
    qos: QOSSpec = Field(default_factory=QOSSpec)

    _subscribed_topics: Set[str] = set()

    @property
    def props(self) -> APT:
        assert self.properties is not None, f"Agent type {self.class_name} does not have properties defined."
        return self.properties

    @property
    def subscribed_topics(self) -> Set[str]:
        if not self._subscribed_topics:
            topics: Set[str] = set(self.additional_topics)
            if self.listen_to_default_topic:
                topics.update(set(GuildTopics.DEFAULT_TOPICS))

            topics.add(GuildTopics.get_self_agent_inbox(self.id))
            topics.add(GuildTopics.get_agent_inbox(self.id))

            topics.update(set(GuildTopics.ESSENTIAL_TOPICS))
            self._subscribed_topics = topics
        return self._subscribed_topics

    @model_validator(mode="before")
    @classmethod
    def pre_build_validator(cls, data, info):

        if not isinstance(data, dict):
            # Revalidation from an already-built instance — nothing to resolve.
            return data

        # Property coercion must not replace values inside the caller's message
        # payload. The original serialized spec remains valid for routing/replay.
        data = dict(data)
        class_name = data.get("class_name")
        agent_class: Type

        if not class_name:
            raise ValueError("class_name is required")

        # Strict resolution is opt-in via a validation context; the default is
        # tolerant. Tolerance lets an environment that lacks an agent's package
        # (a core-only GuildManagerAgent or API server, or an isolated per-agent
        # worker container) still deserialize, hold, route, and re-persist a full
        # GuildSpec without importing agent classes it does not run. Pass
        # ``context={"require_agent_class": True}`` (e.g. from CI/authoring, where
        # all classes are installed) to restore fail-fast behaviour.
        require_class = bool(info.context.get("require_agent_class")) if info and info.context else False

        try:
            agent_class = get_class_from_name(class_name)

            # Loading the class from the string to avoid circular imports
            agent_base_class = get_class_from_name("rustic_ai.core.guild.Agent")
        except ImportError as e:
            # The agent's package is not importable in this environment. This is
            # the isolation signal: degrade the properties to a lossless opaque
            # container instead of failing, unless strict resolution was requested.
            if require_class:
                raise ValueError(f"Agent class '{class_name}' is not importable in this environment") from e
            data["properties"] = cls._to_opaque_props(data.get("properties"))
            return data
        except Exception as e:
            # Malformed name, or module present but attribute missing — a genuine
            # spec error, not an isolation artifact.
            raise ValueError(f"Invalid class name: {class_name}") from e

        if not issubclass(agent_class, agent_base_class):
            raise ValueError(f"Class {class_name} is not a subclass of Agent")

        properties_type: Type[BaseAgentProps] = (
            agent_class.__annotations__[MetaclassConstants.AGENT_PROPS_TYPE] or BaseAgentProps
        )

        properties = data.get("properties")

        if properties_type != BaseAgentProps:
            if not properties or type(properties) is BaseAgentProps:
                data["properties"] = properties_type()
            elif properties and isinstance(properties, dict):
                try:
                    data["properties"] = properties_type.model_validate(properties)
                except ImportError as e:
                    # A nested class referenced by the props (e.g. a toolset/plugin
                    # ``kind`` or a ``ToolSpec.parameter_class``) is not importable
                    # here — typically a peer agent's plugin package. Degrade the whole
                    # props subtree to a lossless opaque container unless strict
                    # resolution was requested. Genuine prop errors surface as
                    # ValidationError (pydantic wraps ValueError/AssertionError, not
                    # ImportError) and still propagate.
                    if require_class:
                        raise ValueError(
                            f"A class referenced by the properties of '{class_name}' "
                            f"is not importable in this environment"
                        ) from e
                    data["properties"] = cls._to_opaque_props(properties)
            elif not isinstance(properties, properties_type):
                raise ValueError(f"Properties must be an instance of {properties_type}")
        elif isinstance(properties, dict) and all(str(key).startswith("_") for key in properties):
            # Keys starting with an underscore are reserved for launchers, such as the dependency
            # profiles Forge records on agents with launch choices. Agents with properties drop
            # them like any unknown key, so agents without properties accept and drop them too.
            data["properties"] = BaseAgentProps()
        elif properties and type(properties) is not BaseAgentProps:
            raise ValueError(f"Agent {class_name} does not accept properties")

        return data

    @staticmethod
    def _to_opaque_props(properties) -> "OpaqueProps":
        """Coerce raw properties into an OpaqueProps without importing the agent class."""
        if properties is None:
            return OpaqueProps()
        if isinstance(properties, OpaqueProps):
            return properties
        if isinstance(properties, dict):
            return OpaqueProps.model_validate(properties)
        if isinstance(properties, BaseModel):
            return OpaqueProps.model_validate(properties.model_dump())
        raise ValueError("properties must be a dict or BaseModel when the agent class is unavailable")

    @classmethod
    def get_pydantic_generic_type(cls) -> Type[BaseAgentProps]:
        margs = cls.__pydantic_generic_metadata__["args"]
        if len(margs) >= 1:
            gt = margs[0]
        else:
            gt = BaseAgentProps
        return cast(Type[BaseAgentProps], gt)


class GatewayConfig(BaseModel):
    """
    Configuration for the automatic GatewayAgent.
    """

    enabled: bool = True
    input_formats: List[str]
    output_formats: List[str]
    returned_formats: List[str] = Field(default_factory=list)


class GuildSpec(BaseModel):
    """
    A specification for a guild that describes its name, description, and agents.

    Attributes:
        name (str): The name of the guild.
        description (str): A description of the guild.
        properties (Dict[str, Any]): The properties of the guild.
        agents (list[AgentSpec]): A list of agents in the guild.
        dependency_map (Dict[str, DependencySpec]): A mapping for guild's dependency to resolver class.
        routes (RoutingSlip): The routes to be attached to every message coming in the guild.
        gateway (Optional[GatewayConfig]): Configuration for the automatic GatewayAgent.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    id: str = Field(default_factory=shortuuid.uuid)
    name: Annotated[str, Field(min_length=1, max_length=64)]
    description: Annotated[str, Field(min_length=1)]
    properties: Dict[str, Any] = {}
    agents: list[AgentSpec] = []

    # A mapping for guild's dependency to resolver class
    dependency_map: Dict[str, DependencySpec] = {}

    routes: RoutingSlip = Field(default_factory=RoutingSlip)

    gateway: Optional[GatewayConfig] = None

    def add_agent_spec(self, agent: AgentSpec):
        if agent not in self.agents:
            self.agents.append(agent)
        else:
            raise ValueError(f"Agent {agent.name} already exists in guild")

    def set_execution_engine(self, execution_engine: str):
        self.properties[KeyConstants.EXECUTION_ENGINE] = execution_engine

    def set_messaging(self, backend_module: str, backend_class: str, backend_config: dict = {}):
        self.properties[KeyConstants.MESSAGING] = {}

        self.properties[KeyConstants.MESSAGING][KeyConstants.BACKEND_MODULE] = backend_module
        self.properties[KeyConstants.MESSAGING][KeyConstants.BACKEND_CLASS] = backend_class
        self.properties[KeyConstants.MESSAGING][KeyConstants.BACKEND_CONFIG] = backend_config

    def get_execution_engine(self) -> Optional[str]:
        return self.properties.get("execution_engine", None)  # pragma: no cover

    def get_messaging(self) -> Optional[dict]:
        return self.properties.get(KeyConstants.MESSAGING, None)  # pragma: no cover

    def get_guild_agents(self) -> List[AgentTag]:
        return [AgentTag(id=agent.id, name=agent.name) for agent in self.agents]
