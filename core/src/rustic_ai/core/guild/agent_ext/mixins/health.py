from datetime import datetime
from enum import Enum
import logging
from typing import Dict, List, Optional

from pydantic import (
    BaseModel,
    Field,
    JsonValue,
    SerializationInfo,
    computed_field,
    field_serializer,
    field_validator,
)

from rustic_ai.core.agents.system.launch import (
    AgentLaunchFailure,
    AgentLaunchPhase,
    PreparingStage,
)
from rustic_ai.core.guild import agent
from rustic_ai.core.guild.dsl import GuildTopics
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.priority import Priority
from rustic_ai.core.utils.utc_time import UtcDatetime, to_utc, utc_now


class HealthCheckRequest(BaseModel):
    checktime: UtcDatetime = Field(default_factory=utc_now)

    @field_serializer("checktime")
    def serialize_checktime(self, v: datetime, info: SerializationInfo) -> str:
        return v.isoformat()


class HeartbeatStatus(str, Enum):
    OK = "ok"
    WARNING = "warning"
    ERROR = "error"
    BACKLOGGED = "backlogged"
    UNKNOWN = "unknown"
    STARTING = "starting"
    PENDING_LAUNCH = "pending_launch"


class Heartbeat(BaseModel):
    checktime: UtcDatetime
    checkstatus: HeartbeatStatus
    responsetime: UtcDatetime = Field(default_factory=utc_now)
    checkmeta: Dict[str, JsonValue] = {}
    # The launch this heartbeat belongs to. A heartbeat from another launch of the same agent is stale.
    launch_id: Optional[str] = None
    # Set by the guild manager when the agent's launch failed or is being retried.
    failure: Optional[AgentLaunchFailure] = None
    # Set by the guild manager while the agent is launching: the launch's phase, when it began (the
    # manager's clock), and for ``preparing`` what it is doing. An agent's own heartbeat has none.
    launch_phase: Optional[AgentLaunchPhase] = None
    phase_since: Optional[UtcDatetime] = None
    preparing_stage: Optional[PreparingStage] = None

    @field_validator("launch_phase", mode="before")
    @classmethod
    def _read_phase(cls, value: object) -> object:
        # A phase a later runtime adds is unknown here: the heartbeat still reads.
        if isinstance(value, str) and value not in AgentLaunchPhase._value2member_map_:
            return None
        return value

    @field_validator("preparing_stage", mode="before")
    @classmethod
    def _read_stage(cls, value: object) -> object:
        if isinstance(value, str) and value not in PreparingStage._value2member_map_:
            return None
        return value

    @field_serializer("phase_since")
    def serialize_phase_since(self, v: Optional[datetime], info: SerializationInfo) -> Optional[str]:
        return v.isoformat() if v is not None else None

    @field_serializer("checktime")
    def serialize_checktime(self, v: datetime, info: SerializationInfo) -> str:
        return v.isoformat()

    @field_serializer("responsetime")
    def serialize_responsetime(self, v: datetime, info: SerializationInfo) -> str:
        return v.isoformat()


class AgentsHealthReport(BaseModel):
    agents: Dict[str, Heartbeat] = Field(default_factory=dict)
    # Agents that belong to one user (their proxies). Each user's client checks its own; one user's
    # proxy doesn't decide the guild's health for everyone.
    user_agents: List[str] = Field(default_factory=list)
    # When the manager built the report, by its own clock: every time in the report is measured
    # against it, never against the reader's clock.
    generated_at: Optional[UtcDatetime] = None

    @field_serializer("generated_at")
    def serialize_generated_at(self, v: Optional[datetime], info: SerializationInfo) -> Optional[str]:
        return v.isoformat() if v is not None else None

    @computed_field  # type: ignore[misc]
    @property
    def guild_health(self) -> HeartbeatStatus:
        excluded = set(self.user_agents)
        statuses = [hb.checkstatus for agent_id, hb in self.agents.items() if agent_id not in excluded]
        if not statuses:
            # A guild whose only members are user proxies: fall back to them, as before.
            statuses = [hb.checkstatus for hb in self.agents.values()]
        if not statuses:
            return HeartbeatStatus.UNKNOWN
        if all(status == HeartbeatStatus.OK for status in statuses):
            return HeartbeatStatus.OK
        if any(status == HeartbeatStatus.ERROR for status in statuses):
            return HeartbeatStatus.ERROR
        if any(status == HeartbeatStatus.BACKLOGGED for status in statuses):
            return HeartbeatStatus.BACKLOGGED
        if any(status == HeartbeatStatus.WARNING for status in statuses):
            return HeartbeatStatus.WARNING
        if any(status == HeartbeatStatus.UNKNOWN for status in statuses):
            return HeartbeatStatus.UNKNOWN
        if any(status == HeartbeatStatus.STARTING for status in statuses):
            return HeartbeatStatus.STARTING
        return HeartbeatStatus.UNKNOWN

    @field_serializer("agents")
    def serialize_agents(self, v: Dict[str, Heartbeat], info: SerializationInfo) -> Dict[str, JsonValue]:
        return {k: v.model_dump(mode="json") for k, v in v.items()}


class HealthConstants:
    HEARTBEAT_TOPIC = "heartbeat"


if HealthConstants.HEARTBEAT_TOPIC not in GuildTopics.ESSENTIAL_TOPICS:
    GuildTopics.ESSENTIAL_TOPICS.append(HealthConstants.HEARTBEAT_TOPIC)


class HealthMixin:

    @agent.processor(HealthCheckRequest, handle_essential=True)
    def send_heartbeat(self, ctx: agent.ProcessContext[HealthCheckRequest]):
        hr = self.healthcheck(ctx.payload.checktime)
        ctx._direct_send(
            priority=Priority.HIGH,
            topics=[HealthConstants.HEARTBEAT_TOPIC],
            payload=hr.model_dump(),
            format=get_qualified_class_name(Heartbeat),
            recipient_list=[],
            in_response_to=ctx.message.id,
        )

    def healthcheck(self, checktime: datetime) -> Heartbeat:
        checktime = to_utc(checktime)  # a caller may still pass a naive time

        checkmeta: dict = {}
        if isinstance(self, agent.Agent):
            logging.info(f"Healthcheck for {self.get_agent_tag()}")
            status = HeartbeatStatus.OK
            checkmeta = {}
            if isinstance(self, agent.Agent):
                qos_latency = self.agent_spec.qos.latency
                time_now = utc_now()
                msg_latency = (time_now - checktime).total_seconds() * 1000  # Convert to milliseconds
                if qos_latency and msg_latency > qos_latency:
                    status = HeartbeatStatus.BACKLOGGED

                checkmeta["qos_latency"] = qos_latency

            checkmeta["observed_latency"] = msg_latency

        return Heartbeat(
            checktime=checktime,
            checkstatus=status,
            checkmeta=checkmeta,
            launch_id=getattr(self, "_launch_id", None),
        )

    @agent.processor(
        agent.SelfReadyNotification,
        predicate=lambda self, msg: msg.sender == self.get_agent_tag() and msg.topic_published_to == self._self_inbox,
        handle_essential=True,
    )
    def send_first_heartbeat(self, ctx: agent.ProcessContext[agent.SelfReadyNotification]):
        """
        Sends the first heartbeat when the agent is ready.
        """
        if not isinstance(self, agent.Agent):
            return

        logging.info(f"Received SelfReadyNotification[{self.name}] from {ctx.message.id}")
        logging.info(f"{ctx.message.model_dump()}")

        logging.info(f"Sending first heartbeat for {self.get_agent_tag()}")

        hr = self.healthcheck(utc_now())
        ctx._direct_send(
            priority=Priority.HIGH,
            topics=[HealthConstants.HEARTBEAT_TOPIC],
            payload=hr.model_dump(),
            format=get_qualified_class_name(Heartbeat),
            recipient_list=[],
            in_response_to=ctx.message.id,
        )
