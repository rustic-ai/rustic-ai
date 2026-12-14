"""The typed launch protocol of a guild.

A runtime (an execution engine, Forge, ...) reports what happened to an agent's launch with an
``AgentLaunchEvent`` on ``GuildTopics.AGENT_LIFECYCLE_TOPIC``. The guild manager is the only
member that records launch status; it keeps an ``AgentLaunchFailure`` on the agent's heartbeat and
row. Users never reach these messages: the platform's API sends ``RetryAgentLaunchRequest`` on
their behalf.

This module depends on pydantic and core's utilities only, so the health models and every runtime can
import it.
"""

from datetime import datetime, timedelta
from enum import Enum
import secrets
import time
from typing import Dict, FrozenSet, List, Literal, Optional

from pydantic import BaseModel, Field, JsonValue, field_serializer, field_validator

from rustic_ai.core.utils.utc_time import UtcDatetime, utc_now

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
    CREDENTIAL_REJECTED = "credential_rejected"
    CREDENTIAL_EXPIRED = "credential_expired"
    NODE_LOST = "node_lost"


# Failures that can't clear without someone acting. Everything else is retried by the runtime
# within its budget; when the budget runs out the runtime reports the last reason as terminal.
TERMINAL_REASONS: FrozenSet[LaunchFailureReason] = frozenset(
    {
        LaunchFailureReason.LAUNCH_CONFIG_TOO_LARGE,
        LaunchFailureReason.AGENT_CLASS_NOT_FOUND,
        LaunchFailureReason.CREDENTIAL_MISSING,
        LaunchFailureReason.CREDENTIAL_REJECTED,
        LaunchFailureReason.CREDENTIAL_EXPIRED,
        LaunchFailureReason.INVALID_SPEC,
        LaunchFailureReason.AGENT_IMPORT_FAILED,
        LaunchFailureReason.CRASH_LOOP,
        LaunchFailureReason.CRASHED,
        LaunchFailureReason.LAUNCH_DEADLINE_EXCEEDED,
        LaunchFailureReason.SPAWN_REJECTED,
    }
)


# Failures reached from silence rather than observed: a guess the platform withdraws when it sees the
# launch running (a ``recovered`` event). Every other reason is an observation and stands.
SILENCE_REASONS: FrozenSet[LaunchFailureReason] = frozenset(
    {
        LaunchFailureReason.DISPATCH_TIMEOUT,
        LaunchFailureReason.LAUNCH_TIMEOUT,
        LaunchFailureReason.NODE_LOST,
    }
)


class LaunchFailureCause(str, Enum):
    """What went wrong, beside the reason, which says which stage failed. Forge mirrors it.

    The verdict of a failure with a cause is decided from the cause (``FINAL_CAUSES``). A cause this
    core doesn't know is read as ``unknown``.
    """

    DEPENDENCY_UNRESOLVABLE = "dependency_unresolvable"
    PACKAGE_MISMATCH = "package_mismatch"
    CONSENT_REQUIRED = "consent_required"
    DISK_FULL = "disk_full"
    PERMISSION_DENIED = "permission_denied"
    PROGRAM_NOT_RUNNABLE = "program_not_runnable"
    AGENT_ERROR = "agent_error"
    IMAGE_NOT_FOUND = "image_not_found"
    REGISTRY_REFUSED = "registry_refused"
    INVALID_CONTAINER_CONFIG = "invalid_container_config"
    FORGE_MISCONFIGURED = "forge_misconfigured"
    NETWORK = "network"
    TIMEOUT = "timeout"
    SERVICE_ERROR = "service_error"
    RESOURCES_EXHAUSTED = "resources_exhausted"
    RUNTIME_UNREACHABLE = "runtime_unreachable"
    UNKNOWN = "unknown"


# Causes no retry clears. ``unknown`` is not final, but a repeated unknown failure is ended by the
# platform.
FINAL_CAUSES: FrozenSet[LaunchFailureCause] = frozenset(
    {
        LaunchFailureCause.DEPENDENCY_UNRESOLVABLE,
        LaunchFailureCause.PACKAGE_MISMATCH,
        LaunchFailureCause.CONSENT_REQUIRED,
        LaunchFailureCause.DISK_FULL,
        LaunchFailureCause.PERMISSION_DENIED,
        LaunchFailureCause.PROGRAM_NOT_RUNNABLE,
        LaunchFailureCause.AGENT_ERROR,
        LaunchFailureCause.IMAGE_NOT_FOUND,
        LaunchFailureCause.REGISTRY_REFUSED,
        LaunchFailureCause.INVALID_CONTAINER_CONFIG,
        LaunchFailureCause.FORGE_MISCONFIGURED,
    }
)


def failure_is_terminal(reason: Optional[LaunchFailureReason], cause: Optional[LaunchFailureCause]) -> bool:
    """The verdict of a failure: from its cause when it has one other than ``unknown``, else its reason."""
    if cause is not None and cause != LaunchFailureCause.UNKNOWN:
        return cause in FINAL_CAUSES
    return reason in TERMINAL_REASONS


class PreparingStage(str, Enum):
    """What a ``preparing`` launch is doing."""

    PACKAGES = "packages"
    IMAGE = "image"


def _known_cause(value: object) -> object:
    if isinstance(value, str) and value not in LaunchFailureCause._value2member_map_:
        return LaunchFailureCause.UNKNOWN
    return value


def _known_stage(value: object) -> object:
    if isinstance(value, str) and value not in PreparingStage._value2member_map_:
        return None
    return value


class LaunchFailureError(RuntimeError):
    """Raised while constructing an agent when the failure reason is known exactly, with its cause when known."""

    def __init__(self, reason: LaunchFailureReason, message: str, cause: Optional[LaunchFailureCause] = None):
        super().__init__(message)
        self.reason = reason
        self.cause = cause


class AgentLaunchPhase(str, Enum):
    REQUESTED = "requested"
    PREPARING = "preparing"
    STARTED = "started"
    READY = "ready"
    RETRYING = "retrying"
    FAILED = "failed"
    CRASHED = "crashed"
    RECOVERED = "recovered"
    """The platform saw a launch it had failed from silence running: the failure is withdrawn."""
    ADOPTED = "adopted"
    """The agent runs under this launch id; ``detail.replaced_launch_id`` names the one it replaces."""


class CredentialNeed(BaseModel):
    """A credential an agent needs, named for people: never its value."""

    kind: Literal["secret", "oauth"]
    key: Optional[str] = None
    """The secret's key, for a secret."""
    provider: Optional[str] = None
    """The OAuth provider, for an OAuth connection."""
    label: str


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
    cause: Optional[LaunchFailureCause] = None
    """What went wrong, for a failure the runtime classified."""
    terminal: bool = False
    message: str = ""
    attempt: Optional[int] = None
    max_attempts: Optional[int] = None
    next_retry_at: Optional[UtcDatetime] = None
    retry_in_s: Optional[float] = None
    """For a retry, how long until it, so a receiver can time it by its own clock."""
    preparing_stage: Optional[PreparingStage] = None
    """For ``preparing``, what the launch is doing."""
    missing_credentials: List[CredentialNeed] = Field(default_factory=list)
    """For a credential failure, the credentials that are missing, rejected or expired."""
    detail: Dict[str, JsonValue] = Field(default_factory=dict)
    """``scope: node_restart`` marks a retry by the node restarting a crashed process, whose
    attempts are not the launch's."""
    at: UtcDatetime = Field(default_factory=utc_now)
    source: str = "rustic_ai"

    @field_validator("cause", mode="before")
    @classmethod
    def _read_cause(cls, value: object) -> object:
        return _known_cause(value)

    @field_validator("preparing_stage", mode="before")
    @classmethod
    def _read_stage(cls, value: object) -> object:
        return _known_stage(value)

    @property
    def is_node_restart(self) -> bool:
        return self.detail.get("scope") == "node_restart"

    @property
    def is_failure(self) -> bool:
        return self.phase in (AgentLaunchPhase.FAILED, AgentLaunchPhase.CRASHED, AgentLaunchPhase.RETRYING)


class AgentLaunchFailure(_Dated):
    """What the guild manager records about a launch that failed or is being retried."""

    launch_id: str
    reason: LaunchFailureReason
    cause: Optional[LaunchFailureCause] = None
    terminal: bool
    lifecycle: Literal["launch_failed", "crashed"] = "launch_failed"
    message: str = ""
    attempt: Optional[int] = None
    max_attempts: Optional[int] = None
    next_retry_at: Optional[UtcDatetime] = None
    missing_credentials: List[CredentialNeed] = Field(default_factory=list)
    at: UtcDatetime = Field(default_factory=utc_now)
    source: str = "rustic_ai"

    @field_validator("cause", mode="before")
    @classmethod
    def _read_cause(cls, value: object) -> object:
        return _known_cause(value)

    @classmethod
    def from_event(cls, event: AgentLaunchEvent, received_at: Optional[datetime] = None) -> "AgentLaunchFailure":
        """The failure an event reports. With ``received_at``, a retry's time is rebased onto the
        receiver's clock from ``retry_in_s``. A node's restart of a crashed process keeps no attempt
        numbers: they count the node's restarts, not the launch's attempts."""
        next_retry_at = event.next_retry_at
        if received_at is not None and event.retry_in_s is not None:
            next_retry_at = received_at + timedelta(seconds=max(event.retry_in_s, 0.0))
        restart = event.is_node_restart
        return cls(
            launch_id=event.launch_id,
            reason=event.reason or LaunchFailureReason.INTERNAL_ERROR,
            cause=event.cause,
            terminal=event.terminal,
            lifecycle="crashed" if event.phase == AgentLaunchPhase.CRASHED else "launch_failed",
            message=event.message,
            attempt=None if restart else event.attempt,
            max_attempts=None if restart else event.max_attempts,
            next_retry_at=next_retry_at,
            missing_credentials=list(event.missing_credentials),
            at=event.at,
            source=event.source,
        )


class AgentLaunchResult(BaseModel):
    """The outcome of an ``AgentLaunchRequest``, sent to whoever asked once it is known.

    ``ready`` when the agent's first heartbeat arrives; ``failed`` with the failure otherwise.
    """

    agent_id: str
    agent_name: Optional[str] = None
    launch_id: Optional[str] = None
    outcome: Literal["ready", "failed"]
    failure: Optional[AgentLaunchFailure] = None


CREDENTIAL_MESSAGE_LIMIT = 500


class AgentCredentialEvent(BaseModel):
    """A running agent's report that a provider rejected its credentials, on the lifecycle topic.

    The agent names only its dependency; the platform knows which credentials that dependency uses.
    """

    guild_id: str
    agent_id: str
    dependency_key: Optional[str] = None
    reason: Literal[LaunchFailureReason.CREDENTIAL_REJECTED, LaunchFailureReason.CREDENTIAL_EXPIRED] = (
        LaunchFailureReason.CREDENTIAL_REJECTED
    )
    status_code: Optional[int] = None
    message: str = Field(default="", max_length=CREDENTIAL_MESSAGE_LIMIT)

    @classmethod
    def rejected(
        cls, guild_id: str, agent_id: str, dependency_key: Optional[str], status_code: Optional[int], message: str
    ) -> "AgentCredentialEvent":
        return cls(
            guild_id=guild_id,
            agent_id=agent_id,
            dependency_key=dependency_key,
            status_code=status_code,
            message=(message or "")[:CREDENTIAL_MESSAGE_LIMIT],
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
