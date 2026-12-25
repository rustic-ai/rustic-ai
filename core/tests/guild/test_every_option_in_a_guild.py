"""The options a guild's author can choose, run in a live guild.

Each table below holds a case for every option of one kind. The kinds are listed in `test_every_option_has_a_case`,
which reads the options from the models and fails for one without a case. A new kind has to be added there. Options that
are enums, such as a route's priority, are run straight from the enum.
"""

from itertools import product
import json
import time
from typing import Annotated, Any, Callable, get_args, get_origin

import jsonpatch
import pytest
import shortuuid

from rustic_ai.core.agents.eip.aggregating_agent import (
    AggregatingAgent,
    AggregatorConf,
    CorrelationLocation,
)
from rustic_ai.core.agents.eip.splitter_agent import SplitterAgent, SplitterConf
from rustic_ai.core.agents.testutils import ProbeAgent
from rustic_ai.core.guild import Agent, agent
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder, GuildHelper
from rustic_ai.core.guild.dsl import RuntimePredicateType
from rustic_ai.core.messaging.core.message import (
    ExpressionType,
    Message,
    ProcessStatus,
    RoutingRule,
    RoutingSlip,
)
from rustic_ai.core.state.models import StateFetchRequest, StateOwner, StateUpdateFormat
from rustic_ai.core.utils.json_utils import JsonDict
from rustic_ai.core.utils.priority import Priority

ITEMS = [{"n": 1, "ok": True}, {"n": 2, "ok": False}]

COLLECTORS: dict[str, dict] = {"list": {}, "type": {}, "dict": {"key_field": "n"}}
AGGREGATORS: dict[str, dict] = {
    "count": {"count": 3},
    "jsonata": {"expression": "count = 3"},
    "format_count": {"formats": [{"format": "red", "count": 2}, {"format": "blue"}]},
}
SPLITTERS: dict[str, dict] = {
    "list": {"field_name": "items"},
    "dict": {"field_name": "named"},
    "jsonata": {"expression": "items"},
    "cel": {"expression": 'items.map(i, {"n": i.n, "ok": i.ok})'},
}
FORMAT_SELECTORS: dict[str, dict] = {
    "fixed": {"fixed_format": "part"},
    "list": {"format_list": ["part", "part"]},
    "dict": {"format_dict": {"a": "part"}, "fallback_format": "part"},
    "jsonata": {"jsonata_expr": "'part'"},
    "cel": {"expression": "'part'"},
}
# Each lets the "question" message through, and not the "other" one.
PREDICATES: dict[str, dict] = {
    "jsonata_fn": {"expression": 'message.format = "question"'},
    "cel_fn": {"expression": 'message.format == "question"'},
    "type_equals": {"expected_type": "question"},
}
# Written alike in both languages: neither has a comparison, which JSONata writes with one "=".
TRANSFORMERS: dict[str, dict] = {
    "expression": {"expression": '{"text": text, "flags": [true, {"no": false}]}'},
    "handler": {
        "style": "content_based_router",
        "handler": '{"payload": {"text": payload.text, "flags": [true, {"no": false}], "asked": origin.id}}',
    },
}
COMPARISON = {ExpressionType.JSONATA: "=", ExpressionType.CEL: "=="}
STATE_UPDATES: dict[str, str] = {
    "json-merge-patch": '{"text": payload.text, "yes": true}',
    "json-patch": '{"operations": [{"op": "add", "path": "/text", "value": payload.text},'
    ' {"op": "add", "path": "/yes", "value": true}]}',
}
# Applied to {"a": 1, "b": 2}.
PATCHES: dict[str, tuple[dict, dict]] = {
    "add": ({"path": "/c", "value": None}, {"a": 1, "b": 2, "c": None}),
    "replace": ({"path": "/a", "value": None}, {"a": None, "b": 2}),
    "remove": ({"path": "/a"}, {"b": 2}),
    "move": ({"from": "/a", "path": "/c"}, {"b": 2, "c": 1}),
    "copy": ({"from": "/a", "path": "/c"}, {"a": 1, "b": 2, "c": 1}),
    "test": ({"path": "/a", "value": 1}, {"a": 1, "b": 2}),
}


def options(union: Any, discriminator: str) -> set[str]:
    """The discriminator's value for each model in a union."""
    if get_origin(union) is Annotated:
        union = get_args(union)[0]
    models = [get_args(m)[0] if get_origin(m) is Annotated else m for m in get_args(union)]
    return {model.model_fields[discriminator].default for model in models}


@pytest.mark.parametrize(
    "cases, defined",
    [
        (COLLECTORS, options(AggregatorConf.model_fields["collector"].annotation, "collector_type")),
        (AGGREGATORS, options(AggregatorConf.model_fields["aggregator"].annotation, "aggregation_check")),
        (SPLITTERS, options(SplitterConf.model_fields["splitter"].annotation, "split_type")),
        (FORMAT_SELECTORS, options(SplitterConf.model_fields["format_selector"].annotation, "strategy")),
        (PREDICATES, options(RuntimePredicateType, "predicate_type")),
        (COMPARISON, set(ExpressionType)),
        (STATE_UPDATES, set(StateUpdateFormat)),
        (["payload", "session"], set(CorrelationLocation)),
        (PATCHES, set(jsonpatch.JsonPatch([]).operations)),
    ],
    ids=[
        "collector",
        "aggregator",
        "splitter",
        "format_selector",
        "predicate",
        "expression",
        "state_update",
        "correlation",
        "patch",
    ],
)
def test_every_option_has_a_case(cases, defined):
    assert set(cases) == defined


class Answerer(Agent):
    @agent.processor(JsonDict)
    def answer(self, ctx: agent.ProcessContext[JsonDict]) -> None:
        ctx.update_context({"said": ctx.payload["text"]})
        ctx.send_dict({"text": ctx.payload["text"]}, format="answer")


def wait_until(condition: Callable[[], Any], timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return bool(condition())


def an_agent(agent_class, name: str, properties: Any = None, **settings: Any):
    builder = AgentBuilder(agent_class).set_id(name).set_name(name).set_description(name)
    if properties:
        builder.set_properties(properties)
    built = builder.add_additional_topic("ask").listen_to_default_topic(False).build_spec()
    return built.model_copy(update=settings)


def route(name: str, **fields: Any) -> RoutingRule:
    return RoutingRule.model_validate(
        {"agent": {"name": name}, "destination": {"topics": "user"}, "route_times": -1} | fields
    )


class Live:
    def __init__(self, guild):
        spec = AgentBuilder(ProbeAgent).set_id("probe").set_name("Probe").set_description("Probe")
        self.probe = guild._add_local_agent(
            spec.add_additional_topic("user").listen_to_default_topic(False).build_spec()
        )
        self.guild = guild
        self.manager = self.agent(GuildHelper.get_manager_agent_id(guild.id))

    def agent(self, agent_id: str):
        return self.guild.execution_engine.agent_tracker.get_agent_wrapper(self.guild.id, agent_id).agent

    def ask(self, payload: dict, message_format: str = "question") -> None:
        self.probe.publish_dict_with_guild_route("ask", payload, format=message_format)

    def heard(self) -> list[Message]:
        return [m for m in self.probe.get_messages() if m.topic_published_to == "user"]

    def state(self, owner: StateOwner) -> dict:
        agent_id = "answerer" if owner == StateOwner.AGENT else None
        request = StateFetchRequest(state_owner=owner, guild_id=self.manager.guild_id, agent_id=agent_id)
        return self.manager.state_manager.get_state(request).state


@pytest.fixture
def start(database):
    guilds = []

    def _start(agents: list, *routes: RoutingRule) -> Live:
        builder = GuildBuilder(f"options_{shortuuid.uuid()}", "Options", "Runs one option")
        for spec in agents:
            builder.add_agent_spec(spec)
        guild = builder.set_routes(RoutingSlip(steps=list(routes))).bootstrap(database, "test_org")
        guilds.append(guild)
        return Live(guild)

    yield _start
    for guild in guilds:
        guild.shutdown()


@pytest.mark.parametrize("collector, aggregator", list(product(COLLECTORS, AGGREGATORS)))
def test_a_barrier_completes(start, collector, aggregator):
    barrier = {
        "correlation_id_path": "request",
        "collector": {"collector_type": collector} | COLLECTORS[collector],
        "aggregator": {"aggregation_check": aggregator} | AGGREGATORS[aggregator],
    }
    live = start([an_agent(AggregatingAgent, "barrier", barrier)], route("barrier"))
    for n, colour in enumerate(["red", "blue", "red"]):
        live.ask({"request": "r/1", "n": n}, colour)
    assert wait_until(live.heard)
    time.sleep(0.2)
    [answer] = live.heard()
    assert answer.payload["correlation_id"] == "r/1"
    order = [0, 2, 1] if collector == "type" else [0, 1, 2]
    assert [m["data"]["n"] for m in answer.payload["messages"]] == order


@pytest.mark.parametrize("collector", COLLECTORS)
def test_a_barrier_counts_a_redelivered_message_once(start, collector):
    """A broker delivers a message again when the agent's process stops before it says it is done."""
    properties = {
        "correlation_id_path": "request",
        "collector": {"collector_type": collector} | COLLECTORS[collector],
        "aggregator": {"aggregation_check": "count", "count": 2},
    }
    live = start([an_agent(AggregatingAgent, "barrier", properties)], route("barrier"))
    barrier = live.agent("barrier")
    collect = barrier._on_message
    barrier._on_message = lambda message: (collect(message), collect(message))[0]
    live.ask({"request": "r1", "n": 1}, "red")
    time.sleep(0.3)
    assert live.heard() == []
    live.ask({"request": "r1", "n": 2}, "red")
    assert wait_until(live.heard)
    assert [m["data"]["n"] for m in live.heard()[0].payload["messages"]] == [1, 2]


@pytest.mark.parametrize("location, path", [("payload", "text"), ("session", "said")])
def test_a_barrier_finds_the_correlation(start, location, path):
    """The answerer also keeps what it was told in the session, as "said"."""
    properties = {
        "correlation_location": location,
        "correlation_id_path": path,
        "aggregator": {"aggregation_check": "count", "count": 2},
    }
    barrier = an_agent(AggregatingAgent, "barrier", properties, additional_topics=["answers"])
    to_barrier = route("answerer", destination={"topics": "answers"})
    live = start([an_agent(Answerer, "answerer"), barrier], to_barrier, route("barrier"))
    for text in ("r1", "r2", "r1"):
        live.ask({"text": text})
    assert wait_until(live.heard)
    assert [m.payload["correlation_id"] for m in live.heard()] == ["r1"]


@pytest.mark.parametrize("priority", Priority)
def test_a_route_sets_the_priority(start, priority):
    destination = {"topics": "user", "priority": priority}
    live = start([an_agent(Answerer, "answerer")], route("answerer", destination=destination))
    live.ask({"text": "hi"})
    assert wait_until(live.heard)
    assert live.heard()[0].priority == priority


@pytest.mark.parametrize("status", ProcessStatus)
def test_a_route_sets_the_status(start, status):
    live = start([an_agent(Answerer, "answerer")], route("answerer", process_status=status))
    live.ask({"text": "hi"})
    assert wait_until(live.heard)
    assert live.heard()[0].process_status == status


@pytest.mark.parametrize(
    "splitter, selector",
    [(s, f) for s, f in product(SPLITTERS, FORMAT_SELECTORS) if (f == "dict") == (s == "dict")]
    + [("dict", f) for f in FORMAT_SELECTORS if f != "dict"],
)
def test_a_splitter_sends_every_part(start, splitter, selector):
    conf = {
        "splitter": {"split_type": splitter} | SPLITTERS[splitter],
        "format_selector": {"strategy": selector} | FORMAT_SELECTORS[selector],
    }
    live = start([an_agent(SplitterAgent, "splitter", conf)], route("splitter"))
    live.ask({"items": ITEMS, "named": {"a": ITEMS[0], "b": ITEMS[1]}, "my-key": 1})
    assert wait_until(lambda: len(live.heard()) == 2)
    parts: list[dict] = ITEMS
    if splitter == "dict" and selector != "dict":
        parts = [{"a": ITEMS[0]}, {"b": ITEMS[1]}]
    # Compared as JSON: in Python, True == 1.
    assert [json.dumps(m.payload, sort_keys=True) for m in live.heard()] == [json.dumps(p) for p in parts]
    assert {m.format for m in live.heard()} == {"part"}


@pytest.mark.parametrize("predicate", PREDICATES)
def test_a_predicate_chooses_messages(start, predicate):
    settings = {"answer": {"predicate_type": predicate} | PREDICATES[predicate]}
    spec = an_agent(Answerer, "answerer")
    live = start([type(spec).model_validate(spec.model_dump() | {"predicates": settings})], route("answerer"))
    live.ask({"text": "no"}, "other")
    live.ask({"text": "yes"})
    assert wait_until(live.heard)
    assert [m.payload for m in live.heard()] == [{"text": "yes"}]


@pytest.mark.parametrize("kind, language", list(product(TRANSFORMERS, ExpressionType)))
def test_a_transformer_changes_the_message(start, kind, language):
    live = start(
        [an_agent(Answerer, "answerer")],
        route("answerer", transformer={"expression_type": language} | TRANSFORMERS[kind]),
    )
    live.ask({"text": "hi"})
    assert wait_until(live.heard)
    [answer] = live.heard()
    if kind == "handler":
        assert answer.payload.pop("asked") == answer.in_response_to
    assert json.dumps(answer.payload) == '{"text": "hi", "flags": [true, {"no": false}]}'


@pytest.mark.parametrize("kind, language", list(product(TRANSFORMERS, ExpressionType)))
def test_a_transformer_can_compare(start, kind, language):
    text = "text" if kind == "expression" else "payload.text"
    made = f'{{"same": {text} {COMPARISON[language]} "hi"}}'
    transformer = {kind: made if kind == "expression" else f'{{"payload": {made}}}'}
    if kind == "handler":
        transformer["style"] = "content_based_router"
    live = start(
        [an_agent(Answerer, "answerer")], route("answerer", transformer={"expression_type": language} | transformer)
    )
    live.ask({"text": "hi"})
    assert wait_until(live.heard)
    assert live.heard()[0].payload["same"] is True


@pytest.mark.parametrize("language, update_format, owner", list(product(ExpressionType, StateUpdateFormat, StateOwner)))
def test_a_route_updates_the_state(start, language, update_format, owner):
    update = {
        "expression_type": language,
        "update_format": update_format,
        "state_update": STATE_UPDATES[update_format],
    }
    live = start([an_agent(Answerer, "answerer")], route("answerer", **{f"{owner}_state_update": update}))
    live.ask({"text": "hi"})
    assert wait_until(lambda: "text" in live.state(owner))
    kept = {key: live.state(owner)[key] for key in ("text", "yes")}
    assert json.dumps(kept) == '{"text": "hi", "yes": true}'


@pytest.mark.parametrize("operation, language", list(product(PATCHES, ExpressionType)))
def test_a_patch_operation_changes_the_state(start, operation, language):
    given, expected = PATCHES[operation]
    operations = [
        {"op": "add", "path": "/a", "value": 1},
        {"op": "add", "path": "/b", "value": 2},
        {"op": operation} | given,
        {"op": "add", "path": "/done", "value": 1},
    ]
    update = {
        "expression_type": language,
        "update_format": "json-patch",
        "state_update": json.dumps({"operations": operations}),
    }
    live = start([an_agent(Answerer, "answerer")], route("answerer", agent_state_update=update))
    live.ask({"text": "hi"})
    assert wait_until(lambda: "done" in live.state(StateOwner.AGENT))
    assert live.state(StateOwner.AGENT) == expected | {"done": 1}
