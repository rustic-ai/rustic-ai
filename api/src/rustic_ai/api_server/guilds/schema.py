from typing import List, Literal, Optional

from pydantic import BaseModel

from rustic_ai.core.guild.dsl import GuildSpec
from rustic_ai.core.guild.metastore.models import GuildStatus


class IdInfo(BaseModel):
    id: str


class LaunchGuildReq(BaseModel):
    spec: GuildSpec
    org_id: str


class GuildSpecResponse(GuildSpec):
    """
    Response for a guild specification that describes its name, description, agents, routes, and status.
    """

    status: GuildStatus
    last_error: Optional[dict] = None


class RelaunchResponse(BaseModel):
    is_relaunching: bool


class RetryGuildReq(BaseModel):
    """Relaunch agents whose launch failed. With no ``agent_ids``, every failed agent and the user's own proxy."""

    requested_by: str
    agent_ids: Optional[List[str]] = None


class StopGuildReq(BaseModel):
    user_id: str


class GuildActionResponse(BaseModel):
    """How the request was carried out: sent to the running guild manager, or done directly."""

    mode: Literal["requested", "relaunched", "stopped"]
