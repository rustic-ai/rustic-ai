"""Finds an author's mistakes in a guild spec: the ones that load without a word and then do nothing.

Loading stays tolerant, so that an older core can read a newer spec. This check is where the mistakes
are named. It works on the spec as written, a dictionary, because a parsed spec has already dropped
the settings it doesn't know.

``GuildBuilder.validate_deployable()`` and Forge's ``app pack`` fail on what it finds. A guild manager
logs it when the guild starts, and opens the guild all the same.
"""

from difflib import get_close_matches
import json
import logging
from typing import (
    Any,
    Callable,
    Collection,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Type,
)

from jsonata import Jsonata
from jsonata.jexception import JException
from pydantic import AliasChoices, AliasPath, BaseModel

from rustic_ai.core.guild.dsl import (
    AgentSpec,
    BaseAgentProps,
    DependencySpec,
    GatewayConfig,
    GuildSpec,
)
from rustic_ai.core.guild.metaprog.agent_annotations import AgentAnnotations
from rustic_ai.core.guild.metaprog.constants import MetaclassConstants
from rustic_ai.core.messaging.core.message import (
    ExpressionType,
    RoutingRule,
    TransformationType,
)
from rustic_ai.core.utils.basic_class_utils import get_class_from_name
from rustic_ai.core.utils.cel_expr import CelExpressionEvaluator

# Agents the platform adds to every guild: routes may name them though the spec doesn't list them.
# Matched by the class's own name, since Forge has its own guild manager.
PLATFORM_AGENTS = frozenset({"UserProxyAgent", "GuildManagerAgent", "GatewayAgent"})

USER_PROXY_ID_PREFIX = "upa-"
MANAGER_ID_SUFFIX = "#manager_agent"
MANAGER_NAME_PREFIX = "GuildManagerAgent4"

# The agent a guild gets for its ``gateway`` settings.
AUTOMATIC_GATEWAY = {"id": "gateway", "name": "Gateway"}

# What a blueprint carries for its launch form, beside the guild's own settings.
LAUNCH_SETTINGS = frozenset({"configuration", "configuration_schema"})

# Where a routing rule holds expressions.
RULE_EXPRESSIONS = (
    ("transformer", "expression"),
    ("transformer", "handler"),
    ("agent_state_update", "state_update"),
    ("guild_state_update", "state_update"),
)

PREDICATE_LANGUAGES = {"jsonata_fn": ExpressionType.JSONATA, "cel_fn": ExpressionType.CEL}

KnownFields = Mapping[str, Collection[str]]


class SpecProblem(BaseModel):
    """A mistake in a spec: where it is, which agent it concerns, and what is wrong."""

    path: str
    message: str
    agent: Optional[str] = None

    def __str__(self) -> str:
        concerning = f" (agent {self.agent})" if self.agent else ""
        return f"{self.path}{concerning}: {self.message}"


class SpecCheckError(ValueError):
    """A spec with problems. ``problems`` lists them all."""

    def __init__(self, problems: Sequence[SpecProblem]):
        self.problems = list(problems)
        super().__init__("The guild spec has problems:\n" + "\n".join(f"- {problem}" for problem in problems))


def expression_problem(expression: Any, language: Any) -> Optional[str]:
    """What is wrong with an expression's syntax, or None. An empty one is no expression."""
    if not expression or not isinstance(expression, str):
        return None
    try:
        if language == ExpressionType.CEL:
            CelExpressionEvaluator().compile(expression)
        elif language == ExpressionType.JSONATA:
            errors = Jsonata(expression).errors
            if errors:
                return f"broken expression: {errors}"
        else:
            return f"unknown expression type {language!r}; use 'jsonata' or 'cel'"
    except Exception as e:
        return f"broken expression: {e}"
    return None


class SpecCheck:
    """Checks one guild spec.

    Args:
        spec: The spec as written. Launch fields in it (``{{name}}``) are filled in from its
            ``configuration`` and, for the rest, from ``configuration_schema``: a default or a sample.
        known_fields: Settings a launcher adds to core's models, by model name, such as
            ``{"AgentSpec": ["forge_extra_deps"]}``.
    """

    def __init__(self, spec: Mapping[str, Any], known_fields: Optional[KnownFields] = None):
        self._known_fields = known_fields or {}
        self._spec = spec
        # The names as written, which is what a launcher knows the agents by.
        self._written_names = [_name(agent) for agent in _dicts(spec.get("agents"))]
        fill = _launch_field_filler(spec)
        self._agents = [fill(agent) for agent in _dicts(spec.get("agents"))]
        self._rules = [fill(rule) for rule in _dicts(_as_dict(_plain(spec.get("routes"))).get("steps"))]

    def problems(self) -> List[SpecProblem]:
        """Everything the check can find in this environment."""
        return self.guild_problems() + self.agent_problems()

    def guild_problems(self) -> List[SpecProblem]:
        """What can be found without the agents' classes."""
        problems = self._guild_settings()
        for i, agent in enumerate(self._agents):
            problems += self._agent_settings(f"agents[{i}]", agent)
        for i, rule in enumerate(self._rules):
            path = f"routes.steps[{i}]"
            problems += self._rule_expressions(path, rule)
            problems += self._unknown_rule_settings(path, rule)
            problems += self._rule_agent(path, rule)
            if _is_platform_class(rule.get("agent_type")):
                problems += self._rule_method(path, rule, rule["agent_type"], None)
        return problems

    def agent_problems(self, names: Optional[Collection[str]] = None) -> List[SpecProblem]:
        """What needs the agents' classes: their properties and methods.

        Args:
            names: Check only the agents with these names, as written in the spec. All by default.
                An agent whose class this environment can't import isn't checked.
        """
        wanted = None if names is None else {name.strip() for name in names}
        chosen = [i for i, name in enumerate(self._written_names) if wanted is None or name in wanted]
        problems: List[SpecProblem] = []
        for i in chosen:
            agent = self._agents[i]
            agent_class = _importable(agent.get("class_name"))
            if agent_class is None:
                continue
            problems += self._agent_properties(f"agents[{i}].properties", agent, agent_class)
            for method in _as_dict(agent.get("predicates")):
                if not _is_handler(agent_class, method):
                    problems.append(
                        SpecProblem(
                            path=f"agents[{i}].predicates.{method}",
                            agent=_name(agent),
                            message=f"{agent_class.__name__} has no message handler {method!r}",
                        )
                    )

        classes = {self._agents[i].get("class_name") for i in chosen}
        for i, rule in enumerate(self._rules):
            path = f"routes.steps[{i}]"
            if rule.get("agent"):
                for j in chosen:
                    if _tag_matches(rule["agent"], self._agents[j]):
                        problems += self._rule_method(
                            path, rule, self._agents[j].get("class_name"), _name(self._agents[j])
                        )
                        break
            elif rule.get("agent_type") in classes and not _is_platform_class(rule.get("agent_type")):
                problems += self._rule_method(path, rule, rule["agent_type"], None)
        return problems

    def unknown_settings(self) -> List[SpecProblem]:
        """Only the settings nothing reads, which a parsed spec no longer has."""
        problems = self._guild_settings()
        for i, agent in enumerate(self._agents):
            problems += self._unknown_agent_settings(f"agents[{i}]", agent)
            agent_class = _importable(agent.get("class_name"))
            if agent_class is not None:
                problems += self._unknown_properties(f"agents[{i}].properties", agent, agent_class)[1]
        for i, rule in enumerate(self._rules):
            problems += self._unknown_rule_settings(f"routes.steps[{i}]", rule)
        return problems

    # -- the guild and its agents ---------------------------------------------------------------

    def _guild_settings(self) -> List[SpecProblem]:
        problems = self._unknown_names(GuildSpec, self._spec, "", LAUNCH_SETTINGS)
        routes = self._spec.get("routes")
        if isinstance(routes, dict):
            problems += self._unknown_names(GuildSpec.model_fields["routes"].annotation, routes, "routes")
        if isinstance(self._spec.get("gateway"), dict):
            problems += self._unknown_names(GatewayConfig, self._spec["gateway"], "gateway")
        for key, dependency in _as_dict(self._spec.get("dependency_map")).items():
            if isinstance(dependency, dict):
                problems += self._unknown_names(DependencySpec, dependency, f"dependency_map.{key}")
        return problems

    def _agent_settings(self, path: str, agent: Dict[str, Any]) -> List[SpecProblem]:
        problems = self._unknown_agent_settings(path, agent)
        for method, predicate in _as_dict(agent.get("predicates")).items():
            if not isinstance(predicate, dict):
                continue
            language = PREDICATE_LANGUAGES.get(predicate.get("predicate_type", "jsonata_fn"))
            wrong = expression_problem(predicate.get("expression"), language) if language else None
            if wrong:
                problems.append(
                    SpecProblem(path=f"{path}.predicates.{method}.expression", agent=_name(agent), message=wrong)
                )
        return problems

    def _unknown_agent_settings(self, path: str, agent: Dict[str, Any]) -> List[SpecProblem]:
        # Its properties need its class; without them any agent parses anywhere.
        plain = {key: value for key, value in agent.items() if key != "properties"}
        try:
            parsed: Any = AgentSpec.model_validate(plain | {"class_name": "unread.Agent"})
        except Exception:
            parsed = None
        if parsed is None:
            found = self._unknown_names(AgentSpec, plain, path)
        else:
            found = self._unknown(plain, parsed, path)
        return _concerning(found, _name(agent))

    def _agent_properties(self, path: str, agent: Dict[str, Any], agent_class: Type) -> List[SpecProblem]:
        parsed, problems = self._unknown_properties(path, agent, agent_class)
        if parsed is not None:
            for where, expression, language in _expressions(parsed, path):
                wrong = expression_problem(expression, language)
                if wrong:
                    problems.append(SpecProblem(path=where, agent=_name(agent), message=wrong))
        return problems

    def _unknown_properties(
        self, path: str, agent: Dict[str, Any], agent_class: Type
    ) -> Tuple[Optional[BaseModel], List[SpecProblem]]:
        properties = agent.get("properties")
        if not isinstance(properties, dict):
            return None, []
        props_type: Type[BaseModel] = (
            getattr(agent_class, "__annotations__", {}).get(MetaclassConstants.AGENT_PROPS_TYPE) or BaseAgentProps
        )
        try:
            # Parsing picks the classes of plugins and toolsets, so each is checked against its own.
            parsed = props_type.model_validate(properties)
        except Exception as e:
            # A sample value or a package missing here can do this. Properties that are really wrong are
            # no silent mistake: the guild doesn't load with them.
            logging.debug("Could not read the properties of %s to check them: %s", _name(agent), e)
            return None, _concerning(self._unknown_names(props_type, properties, path), _name(agent))
        return parsed, _concerning(self._unknown(properties, parsed, path), _name(agent))

    # -- routes ---------------------------------------------------------------------------------

    def _rule_expressions(self, path: str, rule: Dict[str, Any]) -> List[SpecProblem]:
        problems = []
        for part, field in RULE_EXPRESSIONS:
            settings = _as_dict(rule.get(part))
            wrong = expression_problem(settings.get(field), settings.get("expression_type", ExpressionType.JSONATA))
            if wrong:
                problems.append(SpecProblem(path=f"{path}.{part}.{field}", message=wrong))

        transformer = _as_dict(rule.get("transformer"))
        style = transformer.get("style")
        # The field decides which transformer runs. The style is reported only when it says otherwise.
        if style == TransformationType.SIMPLE and "handler" in transformer and "expression" not in transformer:
            problems.append(
                SpecProblem(
                    path=f"{path}.transformer.style",
                    message=f"'{style}' transforms with 'expression', but this one has a 'handler'",
                )
            )
        elif style == TransformationType.CBR and "expression" in transformer and "handler" not in transformer:
            problems.append(
                SpecProblem(
                    path=f"{path}.transformer.style",
                    message=f"'{style}' transforms with 'handler', but this one has an 'expression'",
                )
            )
        return problems

    def _unknown_rule_settings(self, path: str, rule: Dict[str, Any]) -> List[SpecProblem]:
        # A broken expression would stop the rule from parsing, and is reported on its own.
        readable = dict(rule)
        for part, field in RULE_EXPRESSIONS:
            settings = readable.get(part)
            if isinstance(settings, dict) and field in settings:
                readable[part] = settings | {field: "true"}
        try:
            parsed = RoutingRule.model_validate(readable)
        except (Exception, JException):
            return self._unknown_names(RoutingRule, rule, path)
        return self._unknown(readable, parsed, path)

    def _rule_agent(self, path: str, rule: Dict[str, Any]) -> List[SpecProblem]:
        tag = rule.get("agent")
        if isinstance(tag, dict) and (tag.get("id") or tag.get("name")):
            agent_id, agent_name = str(tag.get("id") or ""), str(tag.get("name") or "")
            if agent_id.startswith(USER_PROXY_ID_PREFIX) or agent_id.endswith(MANAGER_ID_SUFFIX):
                return []
            if agent_name.startswith(MANAGER_NAME_PREFIX):
                return []
            gateway = _as_dict(_plain(self._spec.get("gateway")))
            automatic = [AUTOMATIC_GATEWAY] if gateway and gateway.get("enabled", True) else []
            if not any(_tag_matches(tag, agent) for agent in [*self._agents, *automatic]):
                called = " and ".join(f"{key} {tag[key]!r}" for key in ("id", "name") if tag.get(key))
                return [SpecProblem(path=f"{path}.agent", message=f"no agent in the guild has {called}")]
        agent_type = rule.get("agent_type")
        if isinstance(agent_type, str) and agent_type and not _is_platform_class(agent_type):
            classes = {str(agent.get("class_name")) for agent in self._agents}
            # A pattern may be meant for the platform's agents, or ones that join later.
            is_pattern = any(token in agent_type for token in "*?[")
            if not is_pattern and agent_type not in classes:
                return [
                    SpecProblem(path=f"{path}.agent_type", message=f"no agent in the guild has the class {agent_type}")
                ]
        return []

    def _rule_method(self, path: str, rule: Dict[str, Any], class_name: Any, agent: Optional[str]) -> List[SpecProblem]:
        method = rule.get("method_name")
        agent_class = _importable(class_name) if method else None
        if agent_class is None or callable(getattr(agent_class, str(method), None)):
            return []
        if method in getattr(agent_class, "other_send_names", ()):
            return []
        return [
            SpecProblem(
                path=f"{path}.method_name", agent=agent, message=f"{agent_class.__name__} has no method {method!r}"
            )
        ]

    # -- unknown settings -----------------------------------------------------------------------

    def _unknown(self, written: Any, parsed: Any, path: str) -> List[SpecProblem]:
        """The settings in ``written`` that ``parsed``, which was made from it, doesn't have."""
        problems: List[SpecProblem] = []
        if isinstance(parsed, BaseModel) and isinstance(written, dict):
            problems += self._unknown_names(type(parsed), written, path)
            for field in type(parsed).model_fields:
                for name in _names_of(type(parsed), field):
                    if name in written:
                        problems += self._unknown(written[name], getattr(parsed, field, None), f"{path}.{name}")
        elif isinstance(parsed, dict) and isinstance(written, dict):
            for key, value in written.items():
                problems += self._unknown(value, parsed.get(key), f"{path}.{key}")
        elif isinstance(parsed, (list, tuple)) and isinstance(written, list) and len(parsed) == len(written):
            for i, (value, item) in enumerate(zip(written, parsed)):
                problems += self._unknown(value, item, f"{path}[{i}]")
        return problems

    def _unknown_names(
        self, model: Any, written: Mapping[str, Any], path: str, allowed: Collection[str] = ()
    ) -> List[SpecProblem]:
        """The settings in ``written`` that ``model`` has no field for, at this level only."""
        if not (isinstance(model, type) and issubclass(model, BaseModel)) or model.model_config.get("extra") == "allow":
            return []
        known: Set[str] = {name for field in model.model_fields for name in _names_of(model, field)}
        # "kind" names the class to use, whether or not that class keeps it.
        known |= set(allowed) | {"kind"} | set(self._known_fields.get(model.__name__, ()))
        problems = []
        for key in written:
            # Keys that begin with an underscore are reserved for launchers.
            if not isinstance(key, str) or key in known or key.startswith("_"):
                continue
            close = get_close_matches(key, known - {"kind"}, n=1, cutoff=0.8)
            hint = f"; did you mean {close[0]!r}?" if close else ""
            problems.append(SpecProblem(path=f"{path}.{key}".lstrip("."), message=f"unknown setting{hint}"))
        return problems


def _names_of(model: Type[BaseModel], field: str) -> Iterator[str]:
    info = model.model_fields[field]
    yield field
    for alias in (info.alias, info.validation_alias):
        choices = alias.choices if isinstance(alias, AliasChoices) else [alias]
        for choice in choices:
            first = choice.path[0] if isinstance(choice, AliasPath) else choice
            if isinstance(first, str) and first != field:
                yield first


def _expressions(parsed: Any, path: str) -> Iterator[Tuple[str, Any, Any]]:
    """Every expression the models under ``parsed`` declare in ``expression_fields``."""
    if isinstance(parsed, BaseModel):
        for field, language in getattr(type(parsed), "expression_fields", {}).items():
            yield f"{path}.{field}", getattr(parsed, field, None), language
        for field in type(parsed).model_fields:
            yield from _expressions(getattr(parsed, field, None), f"{path}.{field}")
    elif isinstance(parsed, dict):
        for key, value in parsed.items():
            yield from _expressions(value, f"{path}.{key}")
    elif isinstance(parsed, (list, tuple)):
        for i, value in enumerate(parsed):
            yield from _expressions(value, f"{path}[{i}]")


def _launch_field_filler(spec: Mapping[str, Any]) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
    """Fills launch fields in as launching does, with a sample where the form has no default."""
    # Building a guild checks it, so the builders import this module.
    from rustic_ai.core.guild.builders import (
        CONFIGURATION_RENDERED_PROPERTY,
        render_json_template,
    )

    rendered = _as_dict(spec.get("properties")).get(CONFIGURATION_RENDERED_PROPERTY) is True
    schema = _as_dict(_as_dict(spec.get("configuration_schema")).get("properties"))
    values = {name: _sample(field) for name, field in schema.items() if isinstance(field, dict)}
    values |= {key: value for key, value in _as_dict(spec.get("configuration")).items() if value is not None}
    if rendered or not values:
        return lambda part: part

    def fill(part: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return json.loads(render_json_template(json.dumps(part), values))
        except Exception as e:
            logging.debug("Could not fill in launch fields to check them: %s", e)
            return part

    return fill


def _sample(field: Dict[str, Any]) -> Any:
    if field.get("default") is not None:
        return field["default"]
    if field.get("enum"):
        return field["enum"][0]
    for choice in _dicts(field.get("anyOf") or field.get("oneOf")):
        if choice.get("type") != "null":
            return _sample(choice)
    kind = field.get("type")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), None)
    if kind == "object":
        return {name: _sample(inner) for name, inner in _as_dict(field.get("properties")).items()}
    if kind == "array":
        return [_sample(_as_dict(field.get("items")))]
    samples: Dict[Any, Any] = {"integer": 1, "number": 1, "boolean": True}
    return samples.get(kind, "sample")


def _dicts(value: Any) -> List[Dict[str, Any]]:
    return [_as_dict(_plain(item)) for item in value or []]


def _plain(value: Any) -> Any:
    return value.model_dump() if isinstance(value, BaseModel) else value


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _name(agent: Mapping[str, Any]) -> str:
    return str(agent.get("name") or "").strip()


def _concerning(problems: List[SpecProblem], agent: str) -> List[SpecProblem]:
    return [problem.model_copy(update={"agent": agent or None}) for problem in problems]


def _tag_matches(tag: Any, agent: Mapping[str, Any]) -> bool:
    """Whether a route's agent tag names this agent, compared as routing compares them."""
    if not isinstance(tag, dict) or not (tag.get("id") or tag.get("name")):
        return False
    return all(str(tag[key]).strip() == str(agent.get(key) or "").strip() for key in ("id", "name") if tag.get(key))


def _is_platform_class(class_name: Any) -> bool:
    return isinstance(class_name, str) and class_name.rpartition(".")[2] in PLATFORM_AGENTS


def _importable(class_name: Any) -> Optional[Type]:
    try:
        return get_class_from_name(class_name)
    except Exception:
        return None


def _is_handler(agent_class: Type, method: str) -> bool:
    annotations = getattr(getattr(agent_class, method, None), "__annotations__", None) or {}
    return bool(annotations.get(AgentAnnotations.ISHANDLER))
