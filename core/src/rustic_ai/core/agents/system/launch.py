"""The typed launch protocol of a guild.

A runtime (an execution engine, Forge, ...) reports what happened to an agent's launch with an
``AgentLaunchEvent`` on ``GuildTopics.AGENT_LIFECYCLE_TOPIC``. The guild manager is the only
member that records launch status; it keeps an ``AgentLaunchFailure`` on the agent's heartbeat and
row. Users never reach these messages: the platform's API sends ``RetryAgentLaunchRequest`` on
their behalf.

This module depends on pydantic only, so the health models and every runtime can import it.
"""

from datetime import datetime
from enum import Enum
import secrets
import time
from typing import Dict, FrozenSet, List, Literal, Optional

from pydantic import BaseModel, Field, JsonValue, field_serializer

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def new_launch_id() -> str:
    """A ULID: 48 bits of milliseconds then 80 random bits, Crockford base32, sortable by time."""
    value = (int(time.time() * 1000) << 80) | secrets.randbits(80)
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


class LaunchFailureReason(str, Enum):
    """The registry of launch failure reasons. Forge mirrors it; a contract test keeps them equal."""

    LAUNCH_CONFIG_TOO_LARGE = "launch_config_too_large"
    EXEC_FAILED = "exec_failed"
    AGENT_CLASS_NOT_FOUND = "agent_class_not_found"
    CREDENTIAL_MISSING = "credential_missing"
    INVALID_SPEC = "invalid_spec"
    AGENT_IMPORT_FAILED = "agent_import_failed"
    AGENT_INIT_FAILED = "agent_init_failed"
    DEPENDENCY_INSTALL_FAILED = "dependency_install_failed"
    IMAGE_UNAVAILABLE = "image_unavailable"
    CONTAINER_CREATE_FAILED = "container_create_failed"
    CRASH_LOOP = "crash_loop"
    CRASHED = "crashed"
    SANDBOX_UNAVAILABLE = "sandbox_unavailable"
    NODE_UNAVAILABLE = "node_unavailable"
    DISPATCH_TIMEOUT = "dispatch_timeout"
    LAUNCH_TIMEOUT = "launch_timeout"
    LAUNCH_DEADLINE_EXCEEDED = "launch_deadline_exceeded"
    SPAWN_REJECTED = "spawn_rejected"
    INTERNAL_ERROR = "internal_error"


# Failures that can't clear without someone acting. Everything else is retried by the runtime
# within its budget; when the budget runs out the runtime reports the last reason as terminal.
TERMINAL_REASONS: FrozenSet[LaunchFailureReason] = frozenset(
    {
        LaunchFailureReason.LAUNCH_CONFIG_TOO_LARGE,
        LaunchFailureReason.AGENT_CLASS_NOT_FOUND,
        LaunchFailureReason.CREDENTIAL_MISSING,
        LaunchFailureReason.INVALID_SPEC,
        LaunchFailureReason.AGENT_IMPORT_FAILED,
        LaunchFailureReason.CRASH_LOOP,
        LaunchFailureReason.CRASHED,
        LaunchFailureReason.LAUNCH_DEADLINE_EXCEEDED,
        LaunchFailureReason.SPAWN_REJECTED,
    }
)


class LaunchFailureError(RuntimeError):
    """Raised while constructing an agent when the failure reason is known exactly."""

    def __init__(self, reason: LaunchFailureReason, message: str):
        super().__init__(message)
        self.reason = reason


class AgentLaunchPhase(str, Enum):
    REQUESTED = "requested"
    PREPARING = "preparing"
    STARTED = "started"
    READY = "ready"
    RETRYING = "retrying"
    FAILED = "failed"
    CRASHED = "crashed"


class _Dated(BaseModel):
    @field_serializer("at", "next_retry_at", check_fields=False)
    def _serialize_dates(self, v: Optional[datetime]) -> Optional[str]:
        return v.isoformat() if v is not None else None


class AgentLaunchEvent(_Dated):
    """A fact about one launch of one agent, published by the runtime that launched it."""

    guild_id: str
    agent_id: str
    launch_id: str
    phase: AgentLaunchPhase
    reason: Optional[LaunchFailureReason] = None
    terminal: bool = False
    message: str = ""
    attempt: Optional[int] = None
    max_attempts: Optional[int] = None
    next_retry_at: Optional[datetime] = None
    detail: Dict[str, JsonValue] = Field(default_factory=dict)
    at: datetime = Field(default_factory=datetime.now)
    source: str = "rustic_ai"

    @property
    def is_failure(self) -> bool:
        return self.phase in (AgentLaunchPhase.FAILED, AgentLaunchPhase.CRASHED, AgentLaunchPhase.RETRYING)


class AgentLaunchFailure(_Dated):
    """What the guild manager records about a launch that failed or is being retried."""

    launch_id: str
    reason: LaunchFailureReason
    terminal: bool
    lifecycle: Literal["launch_failed", "crashed"] = "launch_failed"
    message: str = ""
    attempt: Optional[int] = None
    max_attempts: Optional[int] = None
    next_retry_at: Optional[datetime] = None
    at: datetime = Field(default_factory=datetime.now)
    source: str = "rustic_ai"

    @classmethod
    def from_event(cls, event: AgentLaunchEvent) -> "AgentLaunchFailure":
        return cls(
            launch_id=event.launch_id,
            reason=event.reason or LaunchFailureReason.INTERNAL_ERROR,
            terminal=event.terminal,
            lifecycle="crashed" if event.phase == AgentLaunchPhase.CRASHED else "launch_failed",
            message=event.message,
            attempt=event.attempt,
            max_attempts=event.max_attempts,
            next_retry_at=event.next_retry_at,
            at=event.at,
            source=event.source,
        )


class RetryAgentLaunchRequest(BaseModel):
    """Sent by the platform, never by a user's proxy: relaunch agents whose launch failed.

    With no ``agent_ids``, the guild's failed agents are retried, plus ``requested_by``'s own proxy.
    """

    agent_ids: Optional[List[str]] = None
    requested_by: str


class RetryAgentLaunchResponse(BaseModel):
    retried: List[str] = Field(default_factory=list)
    refused: Dict[str, str] = Field(default_factory=dict)


class LaunchDeadlineCheck(BaseModel):
    """The guild manager's own timer, posted to its self inbox."""

    agent_id: str
    launch_id: str


# Fixed sender ids for platform-originated protocol requests. The authenticated user, if any,
# travels in the payload (``requested_by``, ``user_id``), never as the sender.
class PlatformSenders:
    GATEWAY = "gateway"
    PLATFORM_API = "platform_api"
    PLATFORM_CLI = "platform_cli"

    ALL: FrozenSet[str] = frozenset({GATEWAY, PLATFORM_API, PLATFORM_CLI})
