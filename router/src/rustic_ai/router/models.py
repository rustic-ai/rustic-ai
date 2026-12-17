"""The scope agent's configuration, the router dependency's type, and the decision it sends."""

from abc import ABC, abstractmethod
import re
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from rustic_ai.core.guild.dsl import BaseAgentProps


class RouteRule(BaseModel):
    """
    A rule that decides a route without asking the router. A rule sets exactly one of its tests:

    - `regex`: a regular expression searched in the request's text, ignoring case;
    - `keywords`: words or phrases, any of which in the text (as whole words, ignoring case) matches;
    - `has_attachment`: true matches a request with a file or image, false one without;
    - `has_link`: true matches a request whose text has a web link, false one without.
    """

    model_config = ConfigDict(extra="forbid")

    regex: Optional[str] = None
    keywords: Optional[list[str]] = None
    has_attachment: Optional[bool] = None
    has_link: Optional[bool] = None

    @model_validator(mode="after")
    def _one_test(self) -> "RouteRule":
        tests = [
            name for name in ("regex", "keywords", "has_attachment", "has_link") if getattr(self, name) is not None
        ]
        if len(tests) != 1:
            raise ValueError(
                "a rule sets exactly one of regex, keywords, has_attachment or has_link"
                + f" (it sets {tests or 'none'})"
            )
        if self.regex is not None:
            try:
                re.compile(self.regex)
            except re.error as e:
                raise ValueError(f"the rule's regex {self.regex!r} doesn't compile: {e}") from e
        if self.keywords is not None and not [k for k in self.keywords if k.strip()]:
            raise ValueError("a keywords rule names at least one keyword")
        return self


class Route(BaseModel):
    """
    One way the app handles a request. A route either replies to the user (`reply`) or forwards the request
    (`topic`), never both.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    description: str = ""
    examples: list[str] = Field(default_factory=list)
    rules: list[RouteRule] = Field(default_factory=list)
    reply: Optional[str] = Field(default=None, min_length=1)
    topic: Optional[str] = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _reply_or_topic(self) -> "Route":
        if (self.reply is None) == (self.topic is None):
            raise ValueError(f"route {self.name!r} sets exactly one of reply or topic")
        return self


class ScopeAgentProps(BaseAgentProps):
    """The app's scope, as its maker describes it."""

    routes: list[Route] = Field(min_length=1)
    default_route: str
    min_confidence: float = Field(default=0.7, ge=0.0, le=1.0)
    """Below this confidence, the router's choice is replaced by the default route."""
    history_turns: int = Field(default=3, ge=0)
    """How many of each user's recent turns the router is given."""
    timeout_seconds: float = Field(default=20.0, gt=0)
    """How long the router may take before the default route is taken."""

    @field_validator("routes")
    @classmethod
    def _unique_names(cls, routes: list[Route]) -> list[Route]:
        names = [route.name for route in routes]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"route names must be unique: {', '.join(duplicates)}")
        return routes

    @model_validator(mode="after")
    def _default_is_a_route(self) -> "ScopeAgentProps":
        if self.default_route not in {route.name for route in self.routes}:
            raise ValueError(f"default_route {self.default_route!r} names no route")
        return self

    def route(self, name: str) -> Optional[Route]:
        return next((route for route in self.routes if route.name == name), None)


class RouteOption(BaseModel):
    """A route as the router sees it."""

    name: str
    description: str
    examples: list[str] = Field(default_factory=list)


class Turn(BaseModel):
    """One of the user's recent turns: what they asked, and the answer, once there is one."""

    request: str
    answer: Optional[str] = None


class AttachmentSummary(BaseModel):
    """A file or image sent with the request: its name and its type (a media type when known)."""

    name: str
    type: str


class RouteInput(BaseModel):
    """What a router decides on."""

    text: str
    history: list[Turn] = Field(default_factory=list)
    attachments: list[AttachmentSummary] = Field(default_factory=list)
    routes: list[RouteOption]


class RouterResult(BaseModel):
    """A router's choice."""

    route: str
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str = ""
    """Logged by the scope agent, never sent."""


class Router(ABC):
    """
    Decides which route a request takes. A router is generic: what is specific to the app comes in the
    `RouteInput`. The scope agent resolves it as its `router` dependency.
    """

    @abstractmethod
    def route(self, request: RouteInput) -> RouterResult:
        """Choose a route for the request. Raising is allowed: the scope agent then takes its default route."""


class RouteDecision(BaseModel):
    """The scope agent's decision, with the request it decides on. The app's decision route acts on it."""

    route: str
    """The route taken."""
    router_route: Optional[str] = None
    """What the router chose, when the default overruled it."""
    confidence: float
    """1.0 for a rule."""
    source: Literal["rule", "router", "default"]
    reply: Optional[str] = None
    """The route's reply, when it has one."""
    topic: Optional[str] = None
    """The route's topic, when it has no reply."""
    asker: Optional[str] = None
    """Who asked: the user of the last user-proxy entry in the request's history."""
    request_id: Optional[str] = None
    """The user's message id, which Studio also keys the turn by."""
    request: dict[str, Any]
    """The original payload."""
    request_format: str
