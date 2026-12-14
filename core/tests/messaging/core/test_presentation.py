import json

from rustic_ai.core.messaging.core.message import (
    AgentTag,
    FunctionalTransformer,
    Message,
    MessageConstants,
    MessageRoutable,
    Presentation,
    RoutingRule,
)
from rustic_ai.core.utils import GemstoneGenerator, Priority

# The envelope as rusticai-core 1.5.6 knew it. That core refuses any other key, so a message a newer core sends
# without the newer fields set must carry only these.
MESSAGE_FIELDS_1_5_6 = {
    "sender",
    "topics",
    "recipient_list",
    "payload",
    "format",
    "in_response_to",
    "thread",
    "conversation_id",
    "forward_header",
    "routing_slip",
    "message_history",
    "ttl",
    "is_error_message",
    "traceparent",
    "session_state",
    "topic_published_to",
    "enrich_with_history",
    "process_status",
    "origin_guild_stack",
}
# Computed from the GemstoneID, also sent by 1.5.6.
MESSAGE_COMPUTED_1_5_6 = {"id", "priority", "timestamp", "current_thread_id", "root_thread_id"}

# Every envelope field added since, each left out when unset. A new field belongs here and must be left out when None.
MESSAGE_FIELDS_ADDED = {"presentation"}


def _message(**fields) -> Message:
    return Message(
        id_obj=GemstoneGenerator(1).get_id(Priority.NORMAL),
        topics="topic",
        sender=AgentTag(id="sender", name="Sender"),
        payload={"key": "value"},
        format=MessageConstants.RAW_JSON_FORMAT,
        **fields,
    )


def _rule(**fields) -> RoutingRule:
    return RoutingRule(agent=AgentTag(id="a1", name="Agent"), **fields)


def _routable(**fields) -> MessageRoutable:
    return MessageRoutable(**({"topics": "topic", "priority": Priority.NORMAL, "payload": {"key": "value"}} | fields))


class TestPresentationSerialization:
    def test_unset_presentation_is_left_out_everywhere(self):
        message = _message()
        assert "presentation" not in json.loads(message.to_json())
        assert "presentation" not in message.model_dump()
        assert "presentation" not in message.model_dump(mode="json")
        assert "presentation" not in json.loads(message.model_dump_json())

        for model in (_rule(), _routable()):
            assert "presentation" not in model.model_dump()
            assert "presentation" not in json.loads(model.model_dump_json())

    def test_set_presentation_is_written_and_read_back(self):
        message = _message(presentation=Presentation.STEP)
        data = json.loads(message.to_json())
        assert data["presentation"] == "step"
        assert Message.from_json(message.to_json()).presentation == Presentation.STEP

        rule = _rule(presentation=Presentation.STEP)
        assert RoutingRule.model_validate(rule.model_dump()).presentation == Presentation.STEP
        assert _routable(presentation="step").model_dump(mode="json")["presentation"] == "step"

    def test_a_message_with_new_fields_unset_carries_only_the_older_envelope(self):
        assert set(Message.model_fields) == MESSAGE_FIELDS_1_5_6 | MESSAGE_FIELDS_ADDED
        sent = json.loads(_message().to_json())
        assert set(sent) <= MESSAGE_FIELDS_1_5_6 | MESSAGE_COMPUTED_1_5_6

    def test_unknown_message_fields_are_ignored(self):
        data = json.loads(_message().to_json())
        data["a_later_field"] = {"nested": True}
        parsed = Message.from_json(json.dumps(data))
        assert parsed.payload == {"key": "value"}
        assert "a_later_field" not in parsed.model_dump()

    def test_a_known_envelope_field_set_by_a_route_still_arrives(self):
        rule = RoutingRule.model_validate(
            {"agent": {"id": "a1", "name": "Agent"}, "presentation": "step", "process_status": "running"}
        )
        assert rule.presentation == Presentation.STEP
        assert rule.process_status == "running"


class TestPresentationHash:
    def test_rule_hash_ignores_presentation(self):
        assert _rule().hashid == _rule(presentation=Presentation.STEP).hashid


class TestPresentationTransformer:
    def test_a_transformer_sets_presentation_per_branch(self):
        transformer = FunctionalTransformer(
            handler="""payload.kind = "progress" ? {"presentation": "step"} : {"payload": payload}""",
        )
        origin = _message()

        progress = transformer.transform(
            origin=origin, agent_state={}, guild_state={}, routable=_routable(payload={"kind": "progress"})
        )
        answer = transformer.transform(
            origin=origin, agent_state={}, guild_state={}, routable=_routable(payload={"kind": "answer"})
        )

        assert progress is not None and progress.presentation == Presentation.STEP
        assert answer is not None and answer.presentation is None


class TestProxyForwardKeepsTheErrorFlag:
    def _forward(self, method: str, is_error: bool) -> Message:
        from unittest.mock import MagicMock

        from rustic_ai.core.agents.utils import UserProxyAgent

        ctx = MagicMock()
        ctx.method_name = method
        ctx.message.is_error_message = is_error
        message = _message()
        UserProxyAgent.keep_error_flag_on_forward(MagicMock(), ctx, message)
        return message

    def test_an_error_forwarded_to_the_user_stays_an_error(self):
        assert self._forward("forward_message_to_user", True).is_error_message

    def test_other_forwards_and_sends_are_unchanged(self):
        assert not self._forward("forward_message_to_user", False).is_error_message
        assert not self._forward("unwrap_and_forward_message", True).is_error_message
