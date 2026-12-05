"""Reporting a provider's rejection of an agent's credentials.

A 401 or 403 from an LLM provider means the key or connection the agent was started with doesn't
work. The agent can't fix that itself; it tells the guild manager, which records the failure so
the platform can ask for a new credential and restart the agent.
"""

import logging
from typing import TYPE_CHECKING, Optional

from rustic_ai.core.agents.system.launch import AgentCredentialEvent
from rustic_ai.core.guild.agent_ext.depends.llm.models import ResponseCodes
from rustic_ai.core.guild.dsl import GuildTopics
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.priority import Priority

if TYPE_CHECKING:  # pragma: no cover
    from rustic_ai.core.guild.agent import ProcessContext

CREDENTIAL_STATUS_CODES = frozenset({ResponseCodes.AUTHENTICATION_ERROR, ResponseCodes.PERMISSION_DENIED_ERROR})


def is_credential_rejection(status_code: Optional[int]) -> bool:
    return status_code is not None and status_code in CREDENTIAL_STATUS_CODES


def report_rejected_credentials(
    ctx: "ProcessContext",
    status_code: Optional[int],
    message: str,
    dependency_key: Optional[str] = None,
) -> bool:
    """Tell the guild manager that a provider rejected this agent's credentials. True if reported.

    Only a 401 or 403 is reported; any other status is the caller's to handle as it does today.
    """
    if not is_credential_rejection(status_code):
        return False
    agent = ctx.agent
    try:
        event = AgentCredentialEvent.rejected(agent.guild_id, agent.id, dependency_key, status_code, message)
        ctx._direct_send(
            priority=Priority.NORMAL,
            format=get_qualified_class_name(AgentCredentialEvent),
            payload=event.model_dump(mode="json"),
            topics=[GuildTopics.AGENT_LIFECYCLE_TOPIC],
        )
    except Exception:
        logging.exception(f"Could not report the rejected credentials of {agent.id}")
        return False
    return True
