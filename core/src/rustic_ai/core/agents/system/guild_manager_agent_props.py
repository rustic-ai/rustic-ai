from typing import Optional

from pydantic import Field

from rustic_ai.core.guild.dsl import BaseAgentProps, GuildSpec


class GuildManagerAgentProps(BaseAgentProps):
    """
    A class to represent the properties of the guild manager agent.

    The manager is a protocol member of its guild. It reads the guild's spec from the metastore,
    where bootstrap stores it before the manager starts; it doesn't carry a copy in its own
    properties, because its own row is part of the guild and the copy would be fed back into every
    agent's spec.
    """

    database_url: str
    organization_id: str
    # Deprecated and ignored: older bootstraps sent the guild spec here.
    guild_spec: Optional[GuildSpec] = Field(default=None, exclude=True)
