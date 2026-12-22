"""The authoring check: what it names, and the valid specs it must leave alone."""

import json
from typing import Any, ClassVar, Dict, Optional

from pydantic import BaseModel, field_validator
import pytest

from rustic_ai.core.guild import Agent, agent
from rustic_ai.core.guild.builders import GuildBuilder
from rustic_ai.core.guild.dsl import AgentSpec, BaseAgentProps
from rustic_ai.core.guild.spec_check import SpecCheck, SpecCheckError, _sample
from rustic_ai.core.messaging.core.message import RoutingSlip
from rustic_ai.core.utils.basic_class_utils import (
    get_class_from_name,
    get_qualified_class_name,
)
from rustic_ai.core.utils.json_utils import JsonDict

BROKEN = "((("
AGGREGATOR = "rustic_ai.core.agents.eip.aggregating_agent.AggregatingAgent"
SPLITTER = "rustic_ai.core.agents.eip.splitter_agent.SplitterAgent"
USER_PROXY = "rustic_ai.core.agents.utils.user_proxy_agent.UserProxyAgent"


class Tools(BaseModel):
    limit: int = 1


class ListedTools(Tools):
    tools: list[str] = []


class ToolProps(BaseAgentProps):
    toolset: Optional[Tools] = None
    condition: Optional[str] = None
    expression_fields: ClassVar[Dict[str, str]] = {"condition": "jsonata"}

    @field_validator("toolset", mode="before")
    @classmethod
    def load(cls, value: Any) -> Any:
        if isinstance(value, dict):
            kind = value.get("kind")
            return (get_class_from_name(kind) if kind else ListedTools).model_validate(value)
        return value


class ToolAgent(Agent[ToolProps]):
    @agent.processor(JsonDict)
    def work(self, ctx: agent.ProcessContext[JsonDict]) -> None:
        """Does nothing."""

    other_send_names = frozenset({"workflow"})

    def helper(self) -> None:
        """Not a message handler."""


TOOL_AGENT = get_qualified_class_name(ToolAgent)


def spec(*rules: dict, **fields: Any) -> dict:
    worker = {"id": "worker", "name": "Worker", "description": "W", "class_name": TOOL_AGENT}
    return {"id": "g", "name": "G", "description": "G", "agents": [worker | fields], "routes": {"steps": list(rules)}}


def rule(**fields: Any) -> dict:
    return {"agent": {"name": "Worker"}} | fields


def found(a_spec: dict, **known: Any) -> list[str]:
    return [problem.path for problem in SpecCheck(a_spec, **known).problems()]


@pytest.mark.parametrize(
    "a_spec, path",
    [
        pytest.param(spec(rule(route_time=5)), "routes.steps[0].route_time", id="route_setting"),
        pytest.param(
            spec(rule(destination={"topic": "x"})), "routes.steps[0].destination.topic", id="destination_setting"
        ),
        pytest.param(spec(listen_to_default_topics=False), "agents[0].listen_to_default_topics", id="agent_setting"),
        pytest.param(spec(resources={"cpus": 1}), "agents[0].resources.cpus", id="resource_setting"),
        pytest.param(spec(properties={"tools": []}), "agents[0].properties.tools", id="property"),
        pytest.param(spec() | {"guild_state": {}}, "guild_state", id="guild_setting"),
        pytest.param(spec(rule(transformer={"handler": BROKEN})), "routes.steps[0].transformer.handler", id="handler"),
        pytest.param(
            spec(rule(transformer={"expression": BROKEN})), "routes.steps[0].transformer.expression", id="expression"
        ),
        pytest.param(
            spec(rule(agent_state_update={"state_update": BROKEN})),
            "routes.steps[0].agent_state_update.state_update",
            id="agent_state",
        ),
        pytest.param(
            spec(rule(guild_state_update={"state_update": BROKEN})),
            "routes.steps[0].guild_state_update.state_update",
            id="guild_state",
        ),
        pytest.param(
            spec(rule(transformer={"expression": "a", "expression_type": "jq"})),
            "routes.steps[0].transformer.expression",
            id="expression_type",
        ),
        pytest.param(
            spec(predicates={"work": {"predicate_type": "jsonata_fn", "expression": BROKEN}}),
            "agents[0].predicates.work.expression",
            id="jsonata_predicate",
        ),
        pytest.param(
            spec(predicates={"work": {"predicate_type": "cel_fn", "expression": BROKEN}}),
            "agents[0].predicates.work.expression",
            id="cel_predicate",
        ),
        pytest.param(spec(properties={"condition": BROKEN}), "agents[0].properties.condition", id="in_a_property"),
        pytest.param(
            spec(
                class_name=AGGREGATOR,
                properties={"aggregator": {"aggregation_check": "jsonata", "expression": BROKEN}},
            ),
            "agents[0].properties.aggregator.expression",
            id="barrier_condition",
        ),
        pytest.param(
            spec(
                class_name=SPLITTER,
                properties={
                    "splitter": {"split_type": "cel", "expression": BROKEN},
                    "format_selector": {"strategy": "fixed", "fixed_format": "x"},
                },
            ),
            "agents[0].properties.splitter.expression",
            id="splitter",
        ),
        pytest.param(spec({"agent": {"name": "Wroker"}}), "routes.steps[0].agent", id="agent_name"),
        pytest.param(spec({"agent": {"id": "nobody"}}), "routes.steps[0].agent", id="agent_id"),
        pytest.param(spec({"agent": {"id": "worker", "name": "Other"}}), "routes.steps[0].agent", id="id_and_name"),
        pytest.param(spec({"agent_type": AGGREGATOR}), "routes.steps[0].agent_type", id="agent_type"),
        pytest.param(spec(rule(method_name="wrok")), "routes.steps[0].method_name", id="method"),
        pytest.param(
            spec({"agent_type": TOOL_AGENT, "method_name": "wrok"}), "routes.steps[0].method_name", id="type_method"
        ),
        pytest.param(
            spec({"agent_type": USER_PROXY, "method_name": "nope"}),
            "routes.steps[0].method_name",
            id="platform_method",
        ),
        pytest.param(
            spec(predicates={"helper": {"predicate_type": "jsonata_fn", "expression": "true"}}),
            "agents[0].predicates.helper",
            id="predicate_method",
        ),
        pytest.param(
            spec(rule(transformer={"style": "simple", "handler": "{}"})),
            "routes.steps[0].transformer.style",
            id="simple_with_handler",
        ),
        pytest.param(
            spec(rule(transformer={"style": "content_based_router", "expression": "a"})),
            "routes.steps[0].transformer.style",
            id="router_with_expression",
        ),
    ],
)
def test_a_mistake_is_named_once(a_spec, path):
    assert found(a_spec) == [path]


@pytest.mark.parametrize(
    "a_spec",
    [
        pytest.param(spec(rule(transformer={"handler": "{}"})), id="handler_without_a_style"),
        pytest.param(spec({"agent_type": "rustic_ai.core.agents.*"}), id="agent_type_pattern"),
        pytest.param(spec({"agent_type": USER_PROXY, "method_name": "unwrap_and_forward_message"}), id="platform"),
        pytest.param(spec({"agent": {"id": "upa-someone"}}), id="a_users_proxy"),
        pytest.param(spec({"agent": {"name": " Worker "}}), id="name_with_spaces"),
        pytest.param(spec(properties={"_forge": 1}), id="launchers_property"),
        pytest.param(spec(properties={"toolset": {"tools": ["a"]}}), id="class_picked_by_a_validator"),
        pytest.param(
            spec(properties={"toolset": {"kind": get_qualified_class_name(ListedTools), "tools": []}}), id="kind"
        ),
        pytest.param(spec(class_name="not.installed.Agent", properties={"any": 1}), id="class_not_installed"),
        pytest.param(spec() | {"configuration": {}, "configuration_schema": {}}, id="launch_settings"),
    ],
)
def test_a_valid_spec_has_no_problems(a_spec):
    assert found(a_spec) == []


def test_a_close_name_is_suggested():
    [problem] = SpecCheck(spec(rule(route_time=5))).problems()
    assert "did you mean 'route_times'?" in problem.message


class TestLaunchFields:
    def with_form(self, **field: Any) -> dict:
        a_spec = spec(rule(transformer={"handler": "$.payload.n > {{limit}} ? {}"}), name="{{who}}")
        a_spec["routes"]["steps"][0]["agent"] = {"name": "{{who}}"}
        return a_spec | {
            "configuration_schema": {"properties": {"limit": field, "who": {"type": "string"}}},
        }

    @pytest.mark.parametrize(
        "field",
        [{"type": "integer"}, {"type": "number", "default": 0}, {"type": "boolean"}, {"enum": [1, 2]}],
        ids=["integer", "default", "boolean", "enum"],
    )
    def test_an_unquoted_field_is_filled_in(self, field):
        assert found(self.with_form(**field)) == []

    def test_the_configuration_comes_first(self):
        a_spec = self.with_form(type="integer") | {"configuration": {"limit": "((("}}
        assert found(a_spec) == ["routes.steps[0].transformer.handler"]

    def test_agents_are_chosen_by_the_name_as_written(self):
        a_spec = self.with_form(type="integer")
        a_spec["agents"][0]["properties"] = {"tools": []}
        check = SpecCheck(a_spec)
        assert [p.agent for p in check.agent_problems(["{{who}}"])] == ["sample"]
        assert check.agent_problems(["Someone else"]) == []


def test_a_launchers_own_settings_are_allowed():
    a_spec = spec(forge_extra_deps=["x"], resources={"secrets": ["KEY"]})
    assert found(a_spec) == ["agents[0].forge_extra_deps", "agents[0].resources.secrets"]
    assert found(a_spec, known_fields={"AgentSpec": ["forge_extra_deps"], "ResourceSpec": ["secrets"]}) == []


class TestValidateDeployable:
    def test_it_raises_with_every_problem(self):
        a_spec = spec(rule(route_time=5), rule(method_name="wrok"), listen=True)
        with pytest.raises(SpecCheckError) as raised:
            GuildBuilder.from_spec_json(json.dumps(a_spec)).validate_deployable()
        assert [p.path for p in raised.value.problems] == [
            "agents[0].listen",
            "routes.steps[0].route_time",
            "routes.steps[1].method_name",
        ]

    def test_an_agent_added_to_the_builder_counts(self):
        builder = GuildBuilder._from_spec_dict(spec({"agent": {"name": "Late"}}))
        builder.add_agent_spec(AgentSpec(name="Late", description="L", class_name=TOOL_AGENT))
        assert len(builder.validate_deployable().agents) == 2

    def test_a_good_spec_is_returned(self):
        assert GuildBuilder._from_spec_dict(spec(rule())).validate_deployable().agents[0].name == "Worker"

    def test_replaced_routes_are_not_checked(self):
        builder = GuildBuilder._from_spec_dict(spec(rule(route_time=5)))
        assert builder.set_routes(RoutingSlip()).validate_deployable().name


GATEWAY = {"input_formats": ["a"], "output_formats": ["b"]}


@pytest.mark.parametrize(
    "a_spec",
    [
        spec(rule(agent={"name": "Gateway"})) | {"gateway": GATEWAY},
        spec(rule(agent={"id": "gateway"})) | {"gateway": GATEWAY},
        spec(rule(agent={"id": "g1#manager_agent"})),
        spec(rule(agent={"name": "GuildManagerAgent4g1"})),
        spec(rule(method_name="workflow")),
        spec() | {"routes": RoutingSlip()},
    ],
)
def test_what_the_platform_or_the_agent_adds_is_known(a_spec):
    assert found(a_spec) == []


def test_a_gateway_that_is_off_is_no_agent():
    a_spec = spec(rule(agent={"name": "Gateway"})) | {"gateway": GATEWAY | {"enabled": False}}
    assert found(a_spec) == ["routes.steps[0].agent"]


@pytest.mark.parametrize(
    "field, sample",
    [
        ({"anyOf": [{"type": "null"}, {"type": "integer"}]}, 1),
        ({"type": "object", "properties": {"limit": {"type": "number"}}}, {"limit": 1}),
        ({"type": "array", "items": {"type": "string"}}, ["sample"]),
    ],
)
def test_samples_have_the_shape_of_the_field(field, sample):
    assert _sample(field) == sample
