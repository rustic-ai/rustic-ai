from unittest.mock import MagicMock

from rustic_ai.core.agents.system.launch import AgentCredentialEvent, LaunchFailureReason
from rustic_ai.core.guild.agent_ext.depends.llm.credentials import report_rejected_credentials
from rustic_ai.core.guild.dsl import GuildTopics
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name


def _ctx():
    ctx = MagicMock()
    ctx.agent.guild_id = "g1"
    ctx.agent.id = "writer"
    return ctx


def test_a_rejected_key_is_reported_on_the_lifecycle_topic():
    ctx = _ctx()
    assert report_rejected_credentials(ctx, 401, "invalid x-api-key", dependency_key="llm")
    kwargs = ctx._direct_send.call_args.kwargs
    assert kwargs["topics"] == [GuildTopics.AGENT_LIFECYCLE_TOPIC]
    assert kwargs["format"] == get_qualified_class_name(AgentCredentialEvent)
    event = AgentCredentialEvent.model_validate(kwargs["payload"])
    assert (event.guild_id, event.agent_id, event.dependency_key, event.status_code) == ("g1", "writer", "llm", 401)
    assert event.reason == LaunchFailureReason.CREDENTIAL_REJECTED


def test_forbidden_is_a_rejection_too():
    assert report_rejected_credentials(_ctx(), 403, "forbidden")


def test_other_errors_are_not_credential_problems():
    for status in (400, 429, 500, None):
        ctx = _ctx()
        assert not report_rejected_credentials(ctx, status, "nope")
        ctx._direct_send.assert_not_called()


def test_a_failure_to_report_does_not_raise():
    ctx = _ctx()
    ctx._direct_send.side_effect = RuntimeError("bus down")
    assert not report_rejected_credentials(ctx, 401, "invalid")
