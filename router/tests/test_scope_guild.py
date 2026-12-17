"""The scope agent in a running guild: the standard decision route, a reply, a forward, and the history it keeps."""

import asyncio

import pytest
from scope_test_routers import CALLS
import shortuuid

from rustic_ai.core import GuildTopics, Priority
from rustic_ai.core.agents.system.models import UserAgentCreationRequest
from rustic_ai.core.agents.testutils import ProbeAgent
from rustic_ai.core.agents.testutils.echo_agent import EchoAgent
from rustic_ai.core.agents.testutils.probe_agent import EssentialProbeAgent
from rustic_ai.core.agents.utils import UserProxyAgent
from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    ChatCompletionRequest,
    ChatCompletionResponse,
)
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder, RouteBuilder
from rustic_ai.core.guild.dsl import DependencySpec
from rustic_ai.core.messaging.core.message import AgentTag, Message, RoutingSlip
from rustic_ai.core.state.models import StateUpdateResponse
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.router import RouteDecision, ScopeAgent, ScopeAgentProps

USER = "scope_user"
REPLY = "I sort requests for this test guild."
RESPONSE_FORMAT = get_qualified_class_name(ChatCompletionResponse)

# The standard decision route from the design: a reply goes to the user, anything else to the route's topic.
DECISION_ROUTE = f"""
($d := $.payload;
 $d.reply
   ? {{"topics": "user_message_broadcast",
      "format": "{RESPONSE_FORMAT}",
      "payload": {{"choices": [{{"message": {{"content": $d.reply}}}}]}},
      "process_status": "completed"}}
   : {{"topics": $d.topic, "format": $d.request_format, "payload": $d.request,
      "forward_header": {{"origin_message_id": $.origin.id, "on_behalf_of": $.origin.sender}}}})
"""

WORKER_ANSWER = f"""
{{"topics": "user_message_broadcast",
  "format": "{RESPONSE_FORMAT}",
  "payload": {{"choices": [{{"message": {{"role": "assistant", "content": "done: " & $.payload.messages[0].content}}}}]}}}}
"""


@pytest.fixture
def guild(database):
    scope = AgentTag(id="scope", name="Request Sorter")
    worker = AgentTag(id="worker", name="Worker")
    routes = RoutingSlip(
        steps=[
            RouteBuilder(UserProxyAgent)
            .from_method(UserProxyAgent.unwrap_and_forward_message)
            .on_message_format(ChatCompletionRequest)
            .set_destination_topics("SCOPE")
            .set_route_times(-1)
            .build(),
            RouteBuilder(scope)
            .on_message_format(RouteDecision)
            .set_route_times(-1)
            .set_functional_transformer(DECISION_ROUTE)
            .build(),
            RouteBuilder(worker).set_route_times(-1).set_functional_transformer(WORKER_ANSWER).build(),
        ]
    )
    props = ScopeAgentProps.model_validate(
        {
            "routes": [
                {
                    "name": "about",
                    "description": "Questions about the guild",
                    "reply": REPLY,
                    "rules": [{"regex": r"^what can you do"}],
                },
                {"name": "work", "description": "Everything else", "topic": "work"},
            ],
            "default_route": "work",
        }
    )
    guild = (
        GuildBuilder(guild_id=f"scope_guild{shortuuid.uuid()}", guild_name="ScopeGuild", guild_description="Scope")
        .add_agent_spec(
            AgentBuilder(ScopeAgent)
            .set_id(scope.id)
            .set_name(scope.name)
            .set_description("Decides how the guild handles each message")
            .add_additional_topic("SCOPE")
            .add_additional_topic(UserProxyAgent.BROADCAST_TOPIC)
            .listen_to_default_topic(False)
            .set_properties(props)
            .set_dependency_map(
                {
                    "router": DependencySpec(
                        class_name="scope_test_routers.ScriptedRouterResolver",
                        properties={"route": "work", "confidence": 0.9},
                    )
                }
            )
            .build_spec()
        )
        .add_agent_spec(
            AgentBuilder(EchoAgent)
            .set_id(worker.id)
            .set_name(worker.name)
            .set_description(worker.name)
            .add_additional_topic("work")
            .listen_to_default_topic(False)
            .build_spec()
        )
        .set_routes(routes)
        .bootstrap(database, "dummy_org")
    )
    yield guild
    guild.shutdown()


async def ask(probe: ProbeAgent, generator, text: str) -> list[Message]:
    """Send the user's message and wait for the answer the user gets."""
    request = Message(
        id_obj=generator.get_id(Priority.NORMAL),
        topics=GuildTopics.DEFAULT_TOPICS,
        payload={"messages": [{"role": "user", "content": text}]},
        format=get_qualified_class_name(ChatCompletionRequest),
        sender=AgentTag(id="probe", name="Probe"),
    )
    request_id = probe.publish(topic=UserProxyAgent.get_user_inbox_topic(USER), payload=request).to_int()
    notifications = UserProxyAgent.get_user_notifications_topic(USER)
    for _ in range(100):
        await asyncio.sleep(0.1)
        answers = [
            m
            for m in probe.get_messages()
            if m.topic_published_to == notifications
            and m.format == RESPONSE_FORMAT
            and any(e.origin == request_id for e in m.message_history if e.agent.id.startswith("upa-"))
        ]
        if answers:
            return answers
    raise AssertionError(f"no answer to {text!r}")


@pytest.mark.asyncio
async def test_replies_forwards_and_remembers_each_turn(guild, generator):
    CALLS.clear()
    probe: ProbeAgent = guild._add_local_agent(
        AgentBuilder(ProbeAgent)
        .set_id("probe")
        .set_name("Probe")
        .set_description("Probe")
        .add_additional_topic(GuildTopics.SYSTEM_TOPIC)
        .add_additional_topic(UserProxyAgent.get_user_notifications_topic(USER))
        .add_additional_topic("work")
        .build_spec()
    )
    state_probe: EssentialProbeAgent = guild._add_local_agent(
        AgentBuilder(EssentialProbeAgent)
        .set_id("state_probe")
        .set_name("State Probe")
        .set_description("Sees state updates")
        .add_additional_topic(GuildTopics.STATE_TOPIC)
        .build_spec()
    )
    probe.publish_dict(
        topic=GuildTopics.SYSTEM_TOPIC,
        payload=UserAgentCreationRequest(user_id=USER, user_name=USER).model_dump(),
        format=UserAgentCreationRequest,
    )
    await asyncio.sleep(2)

    # The router decides: the request reaches the worker, whose answer carries the decision.
    worked = await ask(probe, generator, "Add milk")
    assert worked[0].forward_header and worked[0].forward_header.on_behalf_of.id == "worker"
    assert worked[0].payload["choices"][0]["message"]["content"] == "done: Add milk"
    assert worked[0].session_state["scope"] == {
        "route": "work",
        "router_route": None,
        "confidence": 0.9,
        "source": "router",
    }

    # The request reaches the worker as the user's, forwarded on their behalf.
    forwarded = [m for m in probe.get_messages() if m.topic_published_to == "work"]
    assert forwarded and forwarded[0].sender.id == "scope"
    assert forwarded[0].forward_header and forwarded[0].forward_header.on_behalf_of.id == f"upa-{USER}"

    # A rule decides: the scope agent's reply is the answer, and the router isn't asked.
    asked = len(CALLS)
    replied = await ask(probe, generator, "what can you do?")
    assert replied[0].forward_header and replied[0].forward_header.on_behalf_of.id == "scope"
    assert replied[0].payload["choices"][0]["message"]["content"] == REPLY
    assert replied[0].process_status == "completed"
    assert len(CALLS) == asked

    # The next request's router sees both turns, with their answers, from the agent's state.
    await asyncio.sleep(0.5)
    await ask(probe, generator, "Add eggs")
    await asyncio.sleep(0.5)
    assert [(t.request, t.answer) for t in CALLS[-1].history] == [
        ("Add milk", "done: Add milk"),
        ("what can you do?", REPLY),
    ]

    # The turns are in the agent's state, as the state manager keeps it.
    updates = [
        StateUpdateResponse.model_validate(m.payload)
        for m in state_probe.get_messages()
        if m.format == get_qualified_class_name(StateUpdateResponse) and m.payload.get("agent_id") == "scope"
    ]
    stored = updates[-1].state["history"][USER]
    assert [(t["request"], t.get("answer")) for t in (stored[rid] for rid in sorted(stored, key=int))] == [
        ("Add milk", "done: Add milk"),
        ("what can you do?", REPLY),
        ("Add eggs", "done: Add eggs"),
    ]
