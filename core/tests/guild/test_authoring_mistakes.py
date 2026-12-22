"""What loading and checking a spec does with an author's mistakes, and with what the docs say it accepts.

The strict xfail tests reproduce known issues: when one is fixed its test fails as an unexpected pass, and the marker
comes off. The tests without a marker are controls, which show that the neighbouring check works.
"""

import json
import logging
import warnings

from jsonata.jexception import JException
from pydantic import BaseModel, ValidationError
import pytest

from rustic_ai.core import Priority
from rustic_ai.core.guild.builders import GuildBuilder
from rustic_ai.core.messaging.core.message import (
    AgentTag,
    ExpressionError,
    Message,
    MessageRoutable,
    RoutingRule,
)
from rustic_ai.core.ui_protocol import types as ui_types
from rustic_ai.core.utils import GemstoneGenerator

BROKEN = "((("

AGGREGATING_AGENT = "rustic_ai.core.agents.eip.aggregating_agent.AggregatingAgent"


def agent_spec(**fields) -> dict:
    return (
        {"id": "a", "name": "A", "description": "A", "class_name": AGGREGATING_AGENT}
        | {"properties": {"aggregator": {"aggregation_check": "count", "count": 1}}}
        | fields
    )


def rule(**fields) -> dict:
    return {"agent": {"id": "a"}} | fields


def what_the_check_says(agent: dict, step: dict, caplog) -> str:
    """Everything the authoring check tells the author: an error, warnings and the log."""
    spec = {"id": "g", "name": "G", "description": "G", "agents": [agent], "routes": {"steps": [step]}}
    said = []
    with warnings.catch_warnings(record=True) as caught, caplog.at_level(logging.WARNING):
        warnings.simplefilter("always")
        try:
            GuildBuilder._from_spec_dict(spec).validate_deployable()
        except (ValidationError, ValueError) as e:
            said.append(str(e))
    return "\n".join(said + [str(w.message) for w in caught] + [caplog.text])


class TestMisspelledKeys:
    """Loading tolerates unknown keys on purpose (an older core reads a newer spec). The check should name them."""

    def test_a_wrong_property_value_is_reported(self, caplog):
        bad = agent_spec(properties={"aggregator": {"aggregation_check": "count", "count": "many"}})
        assert "count" in what_the_check_says(bad, rule(), caplog)

    @pytest.mark.parametrize(
        "agent, step, key",
        [
            pytest.param(agent_spec(), rule(route_time=5), "route_time", id="route"),
            pytest.param(agent_spec(listen_to_default_topics=False), rule(), "listen_to_default_topics", id="agent"),
            pytest.param(
                agent_spec(
                    properties={"aggregator": {"aggregation_check": "count", "count": 1}, "correlation_path": "id"}
                ),
                rule(),
                "correlation_path",
                id="agent_property",
            ),
        ],
    )
    def test_the_check_names_a_misspelled_key(self, agent, step, key, caplog):
        said = what_the_check_says(agent, step, caplog)
        # The right names contain some of the wrong ones ("route_time" is in "route_times").
        assert key in said.replace("route_times", "")


class TestBrokenExpressions:
    """Loading refuses one in a transformer. The check names it wherever the expression is."""

    @pytest.mark.parametrize("field", ["handler", "expression"])
    def test_in_a_transformer(self, field):
        with pytest.raises(Exception, match="(?i)expected|invalid"):
            RoutingRule.model_validate(rule(transformer={field: BROKEN}))

    @pytest.mark.parametrize("field", ["agent_state_update", "guild_state_update"])
    def test_in_a_state_update(self, field, caplog):
        said = what_the_check_says(agent_spec(), rule(**{field: {"state_update": BROKEN}}), caplog)
        assert f"{field}.state_update: broken expression" in said

    def test_in_a_predicate(self, caplog):
        predicates = {"collect_message": {"predicate_type": "jsonata_fn", "expression": BROKEN}}
        said = what_the_check_says(agent_spec(predicates=predicates), rule(), caplog)
        assert "predicates.collect_message.expression (agent A): broken expression" in said

    def test_in_an_aggregator_condition(self, caplog):
        properties = {"aggregator": {"aggregation_check": "jsonata", "expression": BROKEN}}
        said = what_the_check_says(agent_spec(properties=properties), rule(), caplog)
        assert "properties.aggregator.expression (agent A): broken expression" in said


def route(transformer: dict, payload: dict) -> MessageRoutable | None:
    """What a rule with this transformer makes of a message with this payload."""
    origin = Message(
        id_obj=GemstoneGenerator(1).get_id(Priority.NORMAL),
        topics="questions",
        topic_published_to="questions",
        sender=AgentTag(id="user"),
        payload={"text": "why"},
    )
    routable = MessageRoutable(topics="questions", priority=Priority.NORMAL, payload=payload)
    return RoutingRule.model_validate(rule(transformer=transformer)).apply(origin, {}, {}, routable, False)


class TestCelTransformers:
    """docs/index.md offers CEL for transformers."""

    @pytest.mark.xfail(strict=True, raises=JException, reason="Every transformer is parsed as JSONata at load")
    @pytest.mark.parametrize(
        "transformer",
        [
            pytest.param({"handler": '{"payload": {"same": payload.a == 1}}'}, id="handler"),
            pytest.param({"expression": '{"same": a == 1}'}, id="expression"),
        ],
    )
    def test_a_cel_comparison_is_accepted(self, transformer):
        RoutingRule.model_validate(rule(transformer={"expression_type": "cel"} | transformer))

    # The two below use CEL that is also valid JSONata, so that they get past the load check above.

    @pytest.mark.xfail(
        strict=True,
        raises=ExpressionError,
        reason="The origin's id doesn't fit CEL's signed 64-bit integer: 'overflow'",
    )
    def test_a_cel_handler_runs(self):
        routed = route({"expression_type": "cel", "handler": '{"payload": {"copy": payload.a}}'}, {"a": 1})
        assert routed is not None
        assert routed.payload == {"copy": 1}

    @pytest.mark.xfail(
        strict=True, raises=AssertionError, reason="A CEL boolean is an int, and is written to JSON as 1"
    )
    def test_a_cel_boolean_stays_a_boolean_in_the_message(self):
        routed = route({"expression_type": "cel", "expression": '{"same": true}'}, {"a": 1})
        assert routed is not None
        assert json.loads(routed.model_dump_json())["payload"]["same"] is True


class TestRouteHandlerInput:
    def test_the_handler_sees_the_origins_payload(self):
        routed = route(
            {"style": "content_based_router", "handler": '{"payload": {"seen": $.origin.payload.text}}'}, {"a": 1}
        )
        assert routed is not None and routed.payload == {"seen": "why"}

    @pytest.mark.xfail(
        strict=True, raises=AssertionError, reason="'topic' is asked for, but messages have 'topic_published_to'"
    )
    def test_the_handler_sees_the_origins_topic(self):
        handler = '{"payload": {"seen": $exists($.origin.topic) ? $.origin.topic : "missing"}}'
        routed = route({"style": "content_based_router", "handler": handler}, {"a": 1})
        assert routed is not None
        assert routed.payload == {"seen": "questions"}


@pytest.mark.parametrize(
    "transformer",
    [
        pytest.param({"style": "simple", "handler": '{"payload": {}}'}, id="simple_with_handler"),
        pytest.param({"style": "content_based_router", "expression": "payload"}, id="router_with_expression"),
    ],
)
def test_the_check_names_a_style_that_contradicts_the_transformer(transformer, caplog):
    assert "transformer.style" in what_the_check_says(agent_spec(), rule(transformer=transformer), caplog)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Studio shows this format, but core doesn't define it")
@pytest.mark.parametrize("name", ["MarkdownFormat", "PromptsFormat", "PerspectiveFormat", "TextCarouselFormat"])
def test_every_format_studio_shows_has_a_class(name):
    defined = getattr(ui_types, name, None)
    assert isinstance(defined, type) and issubclass(defined, BaseModel)
