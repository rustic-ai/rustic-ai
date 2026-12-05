from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from rustic_ai.core.agents.system.launch import AgentLaunchResult  # noqa: F401  (re-exported)
from rustic_ai.core.guild import AgentSpec
from rustic_ai.core.guild.dsl import GuildSpec
from rustic_ai.core.messaging.core.message import RoutingRule


class BadInputResponse(BaseModel):
    """
    A class to represent an error when an invalid guild id is provided.
    """

    status_code: Literal[400] = 400
    status: str = Field(default="Bad Request")
    error_field: str
    message: str


class ConflictResponse(BaseModel):
    """
    A class to represent an error when an agent with the same id already exists.
    """

    status_code: Literal[409] = 409
    status: str = Field(default="Conflict")
    error_field: str
    message: str


class DependencySelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    catalog_key: str
    selector: str


class AgentLaunchRequest(BaseModel):
    """
    A class to represent a request to add an agent to the guild.
    """

    model_config = ConfigDict(extra="forbid")

    agent_spec: AgentSpec
    dependency_selections: dict[str, DependencySelection] = Field(default_factory=dict)


class AgentLaunchResponse(BaseModel):
    """
    A class to represent the response to a request to add an agent to the guild.
    """

    agent_id: str
    status_code: int
    status: str
    agent_name: Optional[str] = None


class AgentListRequest(BaseModel):
    """
    A class to represent a request to list the agents in the guild.
    """

    guild_id: str


class RunningAgentListRequest(BaseModel):
    """
    A class to represent a request to list the running agents in the guild.
    """

    guild_id: str


class AgentGetRequest(BaseModel):
    """
    A class to represent a request to get an agent in the guild.
    """

    guild_id: str
    agent_id: str


class UserAgentCreationRequest(BaseModel):
    """
    A class to represent a request to create a user agent.
    """

    user_id: str
    user_name: str


class UserAgentCreationResponse(BaseModel):
    """
    A class to represent the response to a request to add an agent to the guild.
    """

    user_id: str
    agent_id: str
    status_code: int
    status: str
    topic: str


class UserAgentGetRequest(BaseModel):
    """
    A class to represent a request to get a user agent.
    """

    user_id: str


class AgentInfoResponse(BaseModel):
    """
    A class to represent a member of the guild.
    """

    id: str
    name: str
    description: str
    class_name: str


class AgentListResponse(BaseModel):
    """
    A class to represent the response to a request to list the agents in the guild.
    """

    agents: List[AgentInfoResponse]


class GuildUpdatedAnnouncement(BaseModel):
    """
    A class to represent an announcement that the guild has been updated.
    """

    guild_id: str
    guild_spec: GuildSpec


class StopGuildRequest(BaseModel):
    """
    A class to represent a request to stop the guild.
    The `user_id` field identifies the user who initiated the stop request.
    """

    guild_id: str
    user_id: str


class StopGuildResponse(BaseModel):
    """
    Represents the response sent when a request to stop the guild is received.
    This response is sent before the guild shutdown process begins, acknowledging receipt of the stop request.
    The `user_id` field identifies the user who initiated the stop request.
    """

    user_id: str


class AddRoutingRuleRequest(BaseModel):
    """
    A class to represent a request to add a routing rule to the guild.
    """

    routing_rule: RoutingRule


class RemoveRoutingRuleRequest(BaseModel):
    """
    A class to represent a request to remove a routing rule from the guild.
    """

    rule_hashid: str


class RoutingRuleUpdateResponse(BaseModel):
    """
    Response for routing rule add/remove operations.
    """

    rule_hashid: str
    status_code: int
    status: str
    message: Optional[str] = None


class RemoveAgentRequest(BaseModel):
    """
    A class to represent a request to remove an agent from the guild.
    """

    agent_id: str


class AgentRemovalResponse(BaseModel):
    """
    Response for agent removal operation.
    """

    agent_id: str
    status_code: int
    status: str
    message: Optional[str] = None
