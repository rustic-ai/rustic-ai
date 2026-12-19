"""
EnvoyAgent for sending cross-guild messages.

The EnvoyAgent represents a 1-1 connection to another guild. Each EnvoyAgent
instance is configured with a specific target_guild and forwards all messages
it receives to that guild via ctx.forward_out().

Session state is automatically preserved across the cross-guild boundary using
the saga pattern. When a message with session_state is forwarded, the state is
saved to guild_state via StateRefresherMixin.update_guild_state() with a saga_id.
When the response returns, GatewayAgent restores the session_state from guild_state,
enabling continuations to resume with their original context.

Formats listed in request_formats are tracked requests: they expect an answer. For each one the
envoy marks its stack entry as waiting for an answer (reply_expected) and writes a pending entry in
guild state. The GatewayAgent decides each pending request once: by its answer, by the runtime's
RemoteRequestFailed for a target that is down, or by reply_deadline_seconds passing. The envoy
always forwards; it doesn't need to know whether the target is up. Other formats are forwarded
as they always were.
"""

import time
from typing import List, Optional
import uuid

from pydantic import Field

from rustic_ai.core.guild import agent
from rustic_ai.core.guild.g2g.boundary_agent import BoundaryAgent, BoundaryAgentProps
from rustic_ai.core.guild.g2g.boundary_context import (
    BoundaryContext,
    get_pending_state_key,
)
from rustic_ai.core.guild.g2g.models import REMOTE_REQUEST_FAILED_FORMAT
from rustic_ai.core.messaging import GuildStackEntry
from rustic_ai.core.utils import JsonDict


class EnvoyAgentProps(BoundaryAgentProps):
    """
    Properties for EnvoyAgent.

    Each EnvoyAgent represents a 1-1 connection to a specific external guild.

    Attributes:
        target_guild: The ID of the guild this envoy forwards messages to. Required.
        formats_to_forward: List of message format strings to forward. Required.
        request_formats: Forwarded formats that expect an answer. Only these are tracked: marked as
            waiting for an answer, recorded as pending, and failed with a RemoteRequestFailed if the
            target is down or the deadline passes. Empty tracks nothing.
        reply_deadline_seconds: How long the gateway waits for an answer to a tracked request before
            failing it. A progress reply starts it again. None (the default) waits forever.
    """

    target_guild: str = Field(
        description="The ID of the guild this envoy forwards messages to.",
    )

    formats_to_forward: List[str] = Field(
        min_length=1,
        description="List of message format strings to forward. Required.",
    )

    request_formats: List[str] = Field(
        default_factory=list,
        description="Forwarded formats that expect an answer. Only these are tracked. Empty tracks nothing.",
    )

    reply_deadline_seconds: Optional[float] = Field(
        default=None,
        gt=0,
        description=(
            "Seconds to wait for an answer to a tracked request before failing it with a RemoteRequestFailed. "
            "A progress reply starts it again. None waits forever."
        ),
    )


class EnvoyAgent(BoundaryAgent[EnvoyAgentProps]):
    """
    Envoy agent that forwards messages to a specific external guild.

    Each EnvoyAgent represents a 1-1 connection to another guild. The target guild
    is configured via EnvoyAgentProps.target_guild.

    Does NOT subscribe to shared inbox. Listens to internal topics and forwards
    all received messages to the configured target guild via ctx.forward_out().

    Session state is automatically preserved: if the incoming message has session_state,
    it is saved to guild_state before forwarding. When the response returns, GatewayAgent
    restores the session_state, enabling seamless continuation across guild boundaries.

    Filter by message format using formats_to_forward property. Formats in request_formats are
    tracked; see the module docstring.
    """

    @property
    def subscribe_to_shared_inbox(self) -> bool:
        return False

    def _should_forward(self, msg) -> bool:
        """Check if message format matches the filter."""
        if not self.config or not self.config.formats_to_forward:
            return False

        if "*" in self.config.formats_to_forward:
            # A RemoteRequestFailed answers this guild's own request; it never goes to another guild.
            return msg.format != REMOTE_REQUEST_FAILED_FORMAT

        return msg.format in self.config.formats_to_forward

    @agent.processor(
        JsonDict,
        predicate=lambda self, msg: self._should_forward(msg),
    )
    def handle_outbound(self, ctx: BoundaryContext) -> None:
        """Forward message to the configured target guild.

        If the message has session_state, it will be automatically preserved
        via the saga pattern: saved to guild state and restored when the response returns.
        """
        target_guild = self.config.target_guild

        if ctx.message.format not in self.config.request_formats:
            # forward_out handles saga state persistence internally using ctx.get_context()
            ctx.forward_out(target_guild, ctx.message)
            return

        # A tracked request gets a saga id, with or without session state, so the gateway can match
        # what comes back to it. The pending entry is written in the same update as the saga state.
        message = ctx.message
        saga_id = str(uuid.uuid4())
        forwarded_stack = list(message.origin_guild_stack) + [
            GuildStackEntry(guild_id=self.guild_id, saga_id=saga_id, reply_expected=True)
        ]
        pending: JsonDict = {
            "envoy_id": self.id,
            "target_guild": target_guild,
            "request_id": message.id,
            "request_format": message.format,
            "thread": list(message.thread),
            "priority": message.priority.value,
            "origin_guild_stack": [entry.model_dump() for entry in forwarded_stack],
            "forwarded_at": time.time(),
            "reply_deadline_seconds": self.config.reply_deadline_seconds,
        }
        ctx.forward_out(
            target_guild,
            message,
            saga_id=saga_id,
            reply_expected=True,
            extra_guild_state={get_pending_state_key(saga_id): pending},
        )
