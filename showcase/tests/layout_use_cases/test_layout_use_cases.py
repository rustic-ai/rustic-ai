import time

import pytest

from rustic_ai.core import GuildTopics
from rustic_ai.core.agents.testutils import ProbeAgent
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder
from rustic_ai.core.ui_protocol.types import (
    LAYOUT_MAX_TOTAL_PARTS,
    LAYOUT_WIRE_FORMAT,
    LayoutFormat,
    LayoutPartUpdate,
    QuestionFormat,
)
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.showcase import layout_use_cases as cases
from rustic_ai.showcase.layout_use_cases import LayoutUseCasesAgent


def part_ids(layout: dict) -> list:
    ids = []
    for part in layout["parts"]:
        ids.append(part["id"])
        if part.get("format") == "LayoutFormat":
            ids += part_ids(part["data"])
    return ids


def script(name: str) -> list:
    """Every message a use case sends: its start, then what each answer leads to."""
    layout_id, start = cases.USE_CASES[name]
    messages = start()
    for (answered_layout, _), step in cases.AFTER_ANSWER.items():
        if answered_layout == layout_id:
            messages += step()
    return messages


class TestLayoutUseCases:

    @pytest.mark.parametrize("name", list(cases.USE_CASES))
    def test_every_message_is_a_layout_or_a_part_update_of_its_use_case(self, name):
        layout_id, _ = cases.USE_CASES[name]
        messages = script(name)
        assert "parts" in messages[0] and "updateType" not in messages[0]
        for message in messages:
            model = LayoutFormat if "parts" in message else LayoutPartUpdate
            assert model.model_validate(message).update_id == layout_id

    @pytest.mark.parametrize("name", list(cases.USE_CASES))
    def test_a_part_update_names_a_part_the_use_case_has_shown(self, name):
        shown: list = []
        _, start = cases.USE_CASES[name]
        steps = [start] + [step for (lid, _), step in cases.AFTER_ANSWER.items() if lid == cases.USE_CASES[name][0]]
        for step in steps:
            for message in step():
                if "parts" in message:
                    kept = [i for i in shown if i in part_ids(message)]
                    shown = part_ids(message) + [i for i in shown if i not in kept]
                    assert len(part_ids(message)) <= LAYOUT_MAX_TOTAL_PARTS
                else:
                    assert message["partId"] in shown

    @pytest.mark.parametrize("answered", list(cases.AFTER_ANSWER))
    def test_an_answered_part_is_one_the_use_case_shows(self, answered):
        layout_id, part_id = answered
        name = next(n for n, (lid, _) in cases.USE_CASES.items() if lid == layout_id)
        assert any(part_id in part_ids(m) for m in script(name) if "parts" in m)

    def test_what_a_chat_message_leads_to(self):
        assert cases.messages_for({"text": "hello"}) is None
        assert cases.messages_for({"text": "Show me the pump"})[0]["updateId"] == cases.PUMP
        assert cases.messages_for({"data": "Security"})[0]["updateId"] == cases.SECURITY
        typed = {"messages": [{"role": "user", "content": [{"type": "text", "text": "Cooling"}]}]}
        assert cases.messages_for(typed)[0]["updateId"] == cases.COOLING
        assert cases.messages_for({"messages": [{"role": "user", "content": "linamar please"}]})[0]["updateId"] == (
            cases.LINAMAR
        )
        stopped = cases.messages_for({"inReplyTo": cases.PUMP, "partId": "stop-1", "data": "Stop the pump"})
        assert stopped[0]["partId"] == "alarms"
        assert cases.messages_for({"inReplyTo": cases.PUMP, "partId": "bands", "data": 1}) == []

    def test_the_agent_asks_then_plays_and_answers(self, org_id):
        builder = GuildBuilder(
            guild_name="Layout Use Cases Test Guild", guild_description="Test guild for layout use cases"
        ).set_messaging("rustic_ai.core.messaging.backend", "InMemoryMessagingBackend", {})
        builder.add_agent_spec(
            AgentBuilder(LayoutUseCasesAgent)
            .set_id("layout_use_cases_1")
            .set_name("Layout Use Cases")
            .set_description("Plays use cases as layout messages")
            .build_spec()
        )
        guild = builder.launch(org_id)
        probe: ProbeAgent = guild._add_local_agent(
            AgentBuilder(ProbeAgent)
            .set_id("probe_agent")
            .set_name("ProbeAgent")
            .set_description("A probe agent")
            .add_additional_topic(GuildTopics.DEFAULT_TOPICS[0])
            .build_spec()
        )
        try:
            probe.publish_dict(guild.DEFAULT_TOPIC, {"text": "hello"})
            time.sleep(0.5)
            asked = probe.get_messages()
            assert [m.format for m in asked] == [get_qualified_class_name(QuestionFormat)]
            assert asked[0].payload["options"] == list(cases.USE_CASES)

            probe.clear_messages()
            probe.publish_dict(guild.DEFAULT_TOPIC, {"data": "Security"})
            time.sleep(0.5)
            first = probe.get_messages()
            assert [m.format for m in first] == [LAYOUT_WIRE_FORMAT]
            assert part_ids(first[0].payload) == ["request", "first-choice"]

            probe.clear_messages()
            probe.publish_dict(
                guild.DEFAULT_TOPIC, {"inReplyTo": cases.SECURITY, "partId": "first-choice", "data": "Approve"}
            )
            time.sleep(0.5)
            comparison = probe.get_messages()
            assert len(comparison) == 1 and comparison[0].payload["updateType"] == "replace"
            assert {"id": "first-choice"} in comparison[0].payload["parts"]
        finally:
            guild.shutdown()
