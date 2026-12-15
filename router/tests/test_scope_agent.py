import json
from typing import Any, Optional
from unittest.mock import MagicMock

from pydantic import ValidationError
import pytest
from scope_test_routers import CALLS

from rustic_ai.core.agents.utils.user_proxy_agent import UserProxyAgent
from rustic_ai.core.guild.agent import SelfReadyNotification
from rustic_ai.core.guild.agent_ext.depends.llm.models import ChatCompletionRequest
from rustic_ai.core.guild.builders import AgentBuilder
from rustic_ai.core.guild.dsl import AgentSpec, DependencySpec
from rustic_ai.core.messaging.core.message import (
    AgentTag,
    Message,
    Presentation,
    ProcessEntry,
    ProcessStatus,
)
from rustic_ai.core.state.models import StateUpdateFormat
from rustic_ai.core.state.updater.json_merge_patch_updater import (
    JsonMergePatchUpdater,
)
from rustic_ai.core.utils import Priority
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.router import RouteDecision, ScopeAgent, ScopeAgentProps
from rustic_ai.router.agent import (
    answer_text,
    find_asker,
    request_attachments,
    request_text,
)

from rustic_ai.testing.helpers import wrap_agent_for_testing

REQUEST_FORMAT = get_qualified_class_name(ChatCompletionRequest)
DECISION_FORMAT = get_qualified_class_name(RouteDecision)
RESOLVERS = "scope_test_routers"

ROUTES = {
    "routes": [
        {
            "name": "handle",
            "description": "Tracking tasks",
            "examples": ["Add buy milk"],
            "topic": "ORCHESTRATE",
            "rules": [{"regex": r"^(add|list)\b"}],
        },
        {
            "name": "out_of_scope",
            "description": "Carrying a task out",
            "examples": ["Book the dentist"],
            "reply": "I keep your task list; I can't carry tasks out.",
            "rules": [{"keywords": ["book a flight"]}],
        },
        {
            "name": "sources",
            "description": "Reading what the user shares",
            "topic": "READ",
            "rules": [{"has_attachment": True}, {"has_link": True}],
        },
    ],
    "default_route": "handle",
    "min_confidence": 0.7,
    "history_turns": 2,
    "timeout_seconds": 0.5,
}


def scope_spec(router: Optional[DependencySpec] = None, **overrides: Any) -> AgentSpec:
    builder = (
        AgentBuilder(ScopeAgent)
        .set_id("scope")
        .set_name("Request Sorter")
        .set_description("Decides how the app handles each message")
        .set_properties(ScopeAgentProps.model_validate(ROUTES | overrides))
    )
    if router is not None:
        builder = builder.set_dependency_map({"router": router})
    return builder.build_spec()


def scripted(route: str = "", confidence: float = 1.0, **kwargs: Any) -> DependencySpec:
    return DependencySpec(
        class_name=f"{RESOLVERS}.ScriptedRouterResolver",
        properties={"route": route, "confidence": confidence, **kwargs},
    )


def proxy_entry(user: str, origin: int, processor: str = "unwrap_and_forward_message") -> ProcessEntry:
    return ProcessEntry(
        agent=AgentTag(id=UserProxyAgent.get_user_agent_id(user), name=user),
        origin=origin,
        result=origin + 1,
        processor=processor,
    )


def request(generator, content: Any, history: list[ProcessEntry], topic: str = "SCOPE") -> Message:
    return Message(
        id_obj=generator.get_id(Priority.NORMAL),
        topics=[topic],
        sender=AgentTag(id="upa-alice", name="alice"),
        format=REQUEST_FORMAT,
        payload={"messages": [{"role": "user", "content": content}]},
        message_history=history,
    )


def answer(
    generator,
    text: str,
    history: list[ProcessEntry],
    sender: str = "orchestrator",
    presentation: Optional[Presentation] = None,
    error: bool = False,
    status: Optional[ProcessStatus] = None,
) -> Message:
    return Message(
        id_obj=generator.get_id(Priority.NORMAL),
        topics=[UserProxyAgent.BROADCAST_TOPIC],
        sender=AgentTag(id=sender, name=sender),
        format="rustic_ai.core.guild.agent_ext.depends.llm.models.ChatCompletionResponse",
        payload={"choices": [{"message": {"role": "assistant", "content": text}}]},
        message_history=history,
        presentation=presentation,
        is_error_message=error,
        process_status=status,
    )


def with_state(agent: ScopeAgent, apply: bool = True) -> list[dict]:
    """Capture the agent's state updates, and apply them to its state as the state manager would."""
    patches: list[dict] = []

    def update_state(ctx, update_format, update, **kwargs):
        assert update_format == StateUpdateFormat.JSON_MERGE_PATCH
        patches.append(update)
        if apply:
            agent._state = JsonMergePatchUpdater.apply_update(agent._state or {}, update)

    agent.update_state = MagicMock(side_effect=update_state)  # type: ignore[method-assign]
    return patches


def decision(results: list[Message]) -> RouteDecision:
    decisions = [m for m in results if m.format == DECISION_FORMAT]
    assert len(decisions) == 1, [m.format for m in results]
    return RouteDecision.model_validate(decisions[0].payload)


@pytest.fixture(autouse=True)
def clear_calls():
    CALLS.clear()


class TestDecision:
    def test_a_rule_decides_and_the_router_is_not_asked(self, generator):
        agent, results = wrap_agent_for_testing(scope_spec(scripted("out_of_scope", 1.0)))
        with_state(agent)
        agent._on_message(request(generator, "Add buy milk for tomorrow", [proxy_entry("alice", 101)]))

        d = decision(results)
        assert (d.route, d.source, d.confidence, d.topic, d.reply) == ("handle", "rule", 1.0, "ORCHESTRATE", None)
        assert d.asker == "alice" and d.request_id == "101"
        assert d.request == {"messages": [{"role": "user", "content": "Add buy milk for tomorrow"}]}
        assert d.request_format == REQUEST_FORMAT
        assert CALLS == []

    def test_keywords_attachments_and_links_are_rules(self, generator):
        agent, results = wrap_agent_for_testing(scope_spec(scripted("handle", 1.0)))
        with_state(agent)
        agent._on_message(request(generator, "Please BOOK A FLIGHT to Oslo", [proxy_entry("alice", 1)]))
        agent._on_message(request(generator, "summarize www.example.com/page", [proxy_entry("alice", 2)]))
        parts = [{"type": "text", "text": "what is this"}, {"type": "file_url", "file_url": {"url": "/f/report.pdf"}}]
        agent._on_message(request(generator, parts, [proxy_entry("alice", 3)]))

        routes = [RouteDecision.model_validate(m.payload) for m in results if m.format == DECISION_FORMAT]
        assert [(r.route, r.source) for r in routes] == [
            ("out_of_scope", "rule"),
            ("sources", "rule"),
            ("sources", "rule"),
        ]
        assert routes[0].reply == "I keep your task list; I can't carry tasks out."
        assert CALLS == []

    def test_the_routers_choice_is_taken_above_the_threshold(self, generator):
        agent, results = wrap_agent_for_testing(scope_spec(scripted("out_of_scope", 0.9)))
        with_state(agent)
        agent._on_message(request(generator, "Book the dentist appointment", [proxy_entry("alice", 7)]))

        d = decision(results)
        assert (d.route, d.source, d.confidence, d.router_route) == ("out_of_scope", "router", 0.9, None)
        assert d.reply and d.topic is None
        sent = CALLS[0]
        assert sent.text == "Book the dentist appointment"
        assert [r.name for r in sent.routes] == ["handle", "out_of_scope", "sources"]
        assert sent.routes[1].examples == ["Book the dentist"]

    def test_below_the_threshold_the_default_is_taken_and_the_routers_choice_kept(self, generator):
        agent, results = wrap_agent_for_testing(scope_spec(scripted("out_of_scope", 0.4)))
        with_state(agent)
        agent._on_message(request(generator, "Book the dentist appointment", [proxy_entry("alice", 7)]))

        d = decision(results)
        assert (d.route, d.source, d.confidence, d.router_route) == ("handle", "default", 0.4, "out_of_scope")
        assert d.topic == "ORCHESTRATE"

    @pytest.mark.parametrize(
        "router",
        [
            None,  # not bound
            DependencySpec(class_name="no_such_package.RouterResolver", properties={}),
            DependencySpec(class_name=f"{RESOLVERS}.BrokenResolver", properties={}),
            DependencySpec(class_name=f"{RESOLVERS}.NotARouterResolver", properties={}),
            scripted("handle", 1.0, fail=True),
            scripted("handle", 1.0, delay=2.0),  # over the 0.5 s timeout
            DependencySpec(class_name=f"{RESOLVERS}.SlowResolver", properties={}),
        ],
        ids=["unbound", "cant-be-built", "unresolvable", "not-a-router", "raises", "times-out", "slow-to-resolve"],
    )
    def test_a_router_that_cant_answer_takes_the_default(self, generator, router):
        agent, results = wrap_agent_for_testing(scope_spec(router))
        with_state(agent)
        agent._on_message(request(generator, "Book the dentist appointment", [proxy_entry("alice", 7)]))

        d = decision(results)
        assert (d.route, d.source, d.confidence, d.router_route) == ("handle", "default", 0.0, None)

    def test_a_router_still_busy_with_a_timed_out_call_is_not_asked_again(self, generator):
        agent, results = wrap_agent_for_testing(scope_spec(scripted("out_of_scope", 1.0, delay=2.0)))
        with_state(agent)
        agent._on_message(request(generator, "Book the dentist appointment", [proxy_entry("alice", 7)]))
        agent._on_message(request(generator, "Book a table", [proxy_entry("alice", 8)]))

        routes = [RouteDecision.model_validate(m.payload) for m in results if m.format == DECISION_FORMAT]
        assert [(r.route, r.source) for r in routes] == [("handle", "default"), ("handle", "default")]
        assert len(CALLS) == 1

    def test_an_answer_naming_no_route_takes_the_default(self, generator):
        agent, results = wrap_agent_for_testing(scope_spec(scripted("weather", 0.99)))
        with_state(agent)
        agent._on_message(request(generator, "Will it rain?", [proxy_entry("alice", 7)]))

        d = decision(results)
        assert (d.route, d.source, d.router_route) == ("handle", "default", "weather")

    def test_the_decision_is_recorded_in_the_session_state(self, generator):
        agent, results = wrap_agent_for_testing(scope_spec(scripted("out_of_scope", 0.4)))
        with_state(agent)
        agent._on_message(request(generator, "Book the dentist appointment", [proxy_entry("alice", 7)]))

        sent = [m for m in results if m.format == DECISION_FORMAT][0]
        assert sent.session_state == {
            "scope": {"route": "handle", "router_route": "out_of_scope", "confidence": 0.4, "source": "default"}
        }
        # The router's reason is never sent.
        assert "scripted" not in json.dumps(sent.model_dump(mode="json"))

    def test_the_last_user_proxy_entry_is_who_asked(self, generator):
        agent, results = wrap_agent_for_testing(scope_spec(scripted("handle", 1.0)))
        with_state(agent)
        # A client's own history comes first; the proxy's forward to a user doesn't count.
        history = [
            proxy_entry("mallory", 5),
            proxy_entry("alice", 9),
            proxy_entry("bob", 11, "forward_message_to_user"),
        ]
        agent._on_message(request(generator, "Add eggs", history))

        d = decision(results)
        assert (d.asker, d.request_id) == ("alice", "9")

    def test_a_request_from_no_user_has_no_asker_and_no_history(self, generator):
        agent, results = wrap_agent_for_testing(scope_spec(scripted("handle", 1.0)))
        patches = with_state(agent)
        agent._on_message(request(generator, "Will it rain?", []))

        d = decision(results)
        assert (d.asker, d.request_id, d.route) == (None, None, "handle")
        assert CALLS[0].history == [] and patches == []

    def test_the_agent_loads_its_state_when_ready(self, generator):
        agent, _ = wrap_agent_for_testing(scope_spec())
        agent.request_state = MagicMock()  # type: ignore[method-assign]
        agent._on_message(
            Message(
                id_obj=generator.get_id(Priority.NORMAL),
                topics=[agent._self_inbox],
                sender=agent.get_agent_tag(),
                format=get_qualified_class_name(SelfReadyNotification),
                payload=SelfReadyNotification().model_dump(),
            )
        )
        agent.request_state.assert_called_once()


class TestHistory:
    def test_the_router_gets_only_the_askers_recent_turns_with_their_answers(self, generator):
        agent, results = wrap_agent_for_testing(scope_spec(scripted("handle", 0.9)))
        with_state(agent)
        for rid, (user, text) in enumerate([("alice", "first"), ("bob", "bobs"), ("alice", "second")], start=10):
            agent._on_message(request(generator, text, [proxy_entry(user, rid)]))
            agent._on_message(answer(generator, f"answer to {text}", [proxy_entry(user, rid)]))
        agent._on_message(request(generator, "third", [proxy_entry("alice", 20)]))

        assert [(t.request, t.answer) for t in CALLS[-1].history] == [
            ("first", "answer to first"),
            ("second", "answer to second"),
        ]

    def test_only_the_last_turns_are_kept(self, generator):
        agent, _ = wrap_agent_for_testing(scope_spec(scripted("handle", 0.9)))
        with_state(agent)
        for rid in range(1, 6):
            agent._on_message(request(generator, f"q{rid}", [proxy_entry("alice", rid)]))

        assert sorted(agent._state["history"]["alice"]) == ["4", "5"]
        assert [t.request for t in CALLS[-1].history] == ["q3", "q4"]

    def test_steps_errors_the_users_own_message_and_later_messages_are_not_the_answer(self, generator):
        agent, _ = wrap_agent_for_testing(scope_spec(scripted("handle", 0.9)))
        with_state(agent)
        entry = [proxy_entry("alice", 30)]
        agent._on_message(request(generator, "question", entry))
        agent._on_message(answer(generator, "a step", entry, presentation=Presentation.STEP))
        agent._on_message(answer(generator, "an error", entry, error=True))
        agent._on_message(answer(generator, "a failure", entry, status=ProcessStatus.ERROR))
        agent._on_message(answer(generator, "the users message", entry, sender="upa-alice"))
        agent._on_message(answer(generator, "the answer", entry))
        agent._on_message(answer(generator, "a later message", entry))

        assert agent._state["history"]["alice"]["30"]["answer"] == "the answer"

    def test_an_answer_to_an_unknown_request_is_ignored(self, generator):
        agent, _ = wrap_agent_for_testing(scope_spec(scripted("handle", 0.9)))
        patches = with_state(agent)
        agent._on_message(answer(generator, "an answer", [proxy_entry("alice", 99)]))
        assert patches == []

    def test_a_reply_is_recorded_as_its_turns_answer(self, generator):
        agent, _ = wrap_agent_for_testing(scope_spec(scripted("handle", 0.9)))
        with_state(agent)
        agent._on_message(request(generator, "please book a flight", [proxy_entry("alice", 40)]))
        assert agent._state["history"]["alice"]["40"]["answer"] == "I keep your task list; I can't carry tasks out."

    def test_two_quick_requests_both_keep_their_turn(self, generator):
        agent, _ = wrap_agent_for_testing(scope_spec(scripted("handle", 0.9)))
        # The state manager hasn't answered either update yet.
        patches = with_state(agent, apply=False)
        agent._on_message(request(generator, "one", [proxy_entry("alice", 50)]))
        agent._on_message(request(generator, "two", [proxy_entry("alice", 51)]))

        # Each update is a merge patch keyed by its own request: neither replaces the other.
        assert [set(p["history"]["alice"]) for p in patches] == [{"50"}, {"51"}]
        assert [t.request for t in CALLS[-1].history] == ["one"]
        state: dict = {}
        for patch in patches:
            state = JsonMergePatchUpdater.apply_update(state, patch)
        assert sorted(state["history"]["alice"]) == ["50", "51"]

    def test_a_request_before_the_state_loads_is_decided_with_no_history(self, generator):
        agent, results = wrap_agent_for_testing(scope_spec(scripted("handle", 0.9)))
        with_state(agent, apply=False)
        agent._on_message(request(generator, "first", [proxy_entry("alice", 60)]))

        assert CALLS[0].history == []
        assert decision(results).route == "handle"

    def test_long_turns_are_cut(self, generator):
        agent, _ = wrap_agent_for_testing(scope_spec(scripted("handle", 0.9)))
        with_state(agent)
        agent._on_message(request(generator, "q" * 5000, [proxy_entry("alice", 70)]))
        agent._on_message(answer(generator, "a" * 5000, [proxy_entry("alice", 70)]))
        turn = agent._state["history"]["alice"]["70"]
        assert len(turn["request"]) == 2000 and len(turn["answer"]) == 2000

    def test_history_turns_zero_records_nothing(self, generator):
        agent, _ = wrap_agent_for_testing(scope_spec(scripted("handle", 0.9), history_turns=0))
        patches = with_state(agent)
        agent._on_message(request(generator, "q", [proxy_entry("alice", 80)]))
        agent._on_message(answer(generator, "a", [proxy_entry("alice", 80)]))
        assert patches == [] and CALLS[0].history == []


class TestProperties:
    @pytest.mark.parametrize(
        "change, message",
        [
            (
                {"routes": [{"name": "a", "topic": "A", "reply": "hi"}], "default_route": "a"},
                "exactly one of reply or topic",
            ),
            ({"routes": [{"name": "a"}], "default_route": "a"}, "exactly one of reply or topic"),
            ({"default_route": "nowhere"}, "default_route 'nowhere' names no route"),
            (
                {"routes": [{"name": "a", "topic": "A", "rules": [{"regex": "("}]}], "default_route": "a"},
                "doesn't compile",
            ),
            ({"routes": [{"name": "a", "topic": "A", "rules": [{}]}], "default_route": "a"}, "exactly one of regex"),
            ({"routes": [{"name": "a", "topic": "A"}, {"name": "a", "topic": "B"}], "default_route": "a"}, "unique"),
            ({"min_confidence": 1.5}, "min_confidence"),
            ({"routes": [{"name": "a", "reply": ""}], "default_route": "a"}, "reply"),
        ],
    )
    def test_a_properties_error_names_it(self, change, message):
        with pytest.raises(ValidationError) as error:
            ScopeAgentProps.model_validate(ROUTES | change)
        assert message in str(error.value)

    def test_an_agent_spec_with_bad_properties_is_refused(self):
        with pytest.raises(ValidationError, match="names no route"):
            AgentSpec.model_validate(
                {
                    "id": "scope",
                    "name": "Request Sorter",
                    "description": "Decides",
                    "class_name": "rustic_ai.router.agent.ScopeAgent",
                    "properties": ROUTES | {"default_route": "nowhere"},
                }
            )


class TestReading:
    def test_text_attachments_and_answers(self):
        payload = {
            "messages": [
                {"role": "user", "content": "earlier"},
                {"role": "assistant", "content": "reply"},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "look"},
                        {"type": "text", "text": "here"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                        {"type": "file_url", "file_url": {"url": "/uploads/My%20Notes.md"}},
                        {
                            "type": "file_url",
                            "file_url": {"url": "/x/abc", "name": "deck", "mime_type": "application/pdf"},
                        },
                    ],
                },
            ]
        }
        assert request_text(payload) == "look\nhere"
        assert [(a.name, a.type) for a in request_attachments(payload)] == [
            ("image", "image/png"),
            ("My Notes.md", "text/markdown"),
            ("deck", "application/pdf"),
        ]
        assert answer_text({"choices": [{"message": {"content": "hi"}}]}) == "hi"
        assert answer_text({"text": "hello"}) == "hello"
        assert answer_text({"rows": []}) is None

    def test_find_asker_with_no_history(self, generator):
        assert find_asker(request(generator, "x", [])) == (None, None)
