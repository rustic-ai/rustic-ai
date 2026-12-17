"""The scope agent: decides how an app handles each request, with the maker's rules first and its router after."""

import logging
import mimetypes
import re
import threading
from typing import Any, Optional, Tuple
from urllib.parse import unquote, urlparse

from rustic_ai.core.agents.utils.user_proxy_agent import UserProxyAgent
from rustic_ai.core.guild.agent import (
    Agent,
    ProcessContext,
    SelfReadyNotification,
    processor,
)
from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import (
    DependencyResolver,
)
from rustic_ai.core.guild.agent_ext.depends.llm.models import ChatCompletionRequest
from rustic_ai.core.guild.execution.utils import load_dependency_resolver
from rustic_ai.core.messaging.core.message import (
    Message,
    Presentation,
    ProcessStatus,
)
from rustic_ai.core.state.models import StateUpdateFormat
from rustic_ai.core.state.updater.json_merge_patch_updater import (
    JsonMergePatchUpdater,
)
from rustic_ai.core.utils import JsonDict

from .models import (
    AttachmentSummary,
    Route,
    RouteDecision,
    RouteInput,
    RouteOption,
    Router,
    RouterResult,
    RouteRule,
    ScopeAgentProps,
    Turn,
)

logger = logging.getLogger(__name__)

ROUTER_KEY = "router"
"""The dependency key the scope agent resolves its router under."""

HISTORY_KEY = "history"
"""Where the scope agent keeps each user's recent turns in its state."""

SESSION_KEY = "scope"
"""Where the decision is recorded in the turn's session state."""

TURN_CHARACTERS = 2000
"""Each recorded request and answer is cut to this many characters."""

_USER_PROXY_PREFIX = UserProxyAgent.get_user_agent_id("")
_PROXY_FORWARD = "forward_message_to_user"
_LINK = re.compile(r"(https?://[^\s<>\"]+|www\.[^\s<>\"]+)", re.IGNORECASE)


def find_asker(message: Message) -> Tuple[Optional[str], Optional[str]]:
    """
    Who asked, and the id of their request: the user and `origin` of the last user-proxy entry in the message's
    history, skipping the proxy's own forward to the user. It must be the last entry, because clients send their
    own history. (None, None) when no user request led to the message, such as one from another guild's gateway.
    """
    for entry in reversed(message.message_history or []):
        agent_id = entry.agent.id or ""
        if agent_id.startswith(_USER_PROXY_PREFIX) and entry.processor != _PROXY_FORWARD:
            return agent_id[len(_USER_PROXY_PREFIX) :], str(entry.origin)
    return None, None


def _content_parts(content: Any) -> list[JsonDict]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return [part for part in content if isinstance(part, dict)]
    return []


def _last_user_content(payload: JsonDict) -> list[JsonDict]:
    messages = payload.get("messages") or []
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            return _content_parts(message.get("content"))
    return []


def request_text(payload: JsonDict) -> str:
    """The text of the request's last user message."""
    return "\n".join(
        part["text"] for part in _last_user_content(payload) if part.get("type") == "text" and part.get("text")
    )


def request_attachments(payload: JsonDict) -> list[AttachmentSummary]:
    """The files and images of the request's last user message, by name and type."""
    attachments: list[AttachmentSummary] = []
    for part in _last_user_content(payload):
        kind = part.get("type")
        if kind not in ("image_url", "file_url"):
            continue
        file = part.get(kind) or {}
        url = str(file.get("url") or "")
        if url.startswith("data:"):
            name = file.get("name") or ("image" if kind == "image_url" else "file")
            media_type = url[5:].split(";", 1)[0].split(",", 1)[0] or None
        else:
            name = file.get("name") or unquote(urlparse(url).path.rsplit("/", 1)[-1]) or url
            media_type = None
        media_type = file.get("mime_type") or media_type or mimetypes.guess_type(name)[0]
        attachments.append(
            AttachmentSummary(name=name, type=media_type or ("image" if kind == "image_url" else "file"))
        )
    return attachments


def answer_text(payload: JsonDict) -> Optional[str]:
    """The text of a message to the user: a chat completion's content, or a text or content field."""
    choices = payload.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            return message["content"]
    for key in ("text", "content"):
        if isinstance(payload.get(key), str):
            return payload[key]
    return None


def rule_matches(rule: RouteRule, text: str, attachments: list[AttachmentSummary]) -> bool:
    if rule.regex is not None:
        return re.search(rule.regex, text, re.IGNORECASE) is not None
    if rule.keywords is not None:
        return any(
            re.search(rf"(?<!\w){re.escape(keyword.strip())}(?!\w)", text, re.IGNORECASE)
            for keyword in rule.keywords
            if keyword.strip()
        )
    if rule.has_attachment is not None:
        return bool(attachments) == rule.has_attachment
    if rule.has_link is not None:
        return bool(_LINK.search(text)) == rule.has_link
    return False


def _age(request_id: str) -> int:
    """Request ids are message ids, which sort by time."""
    return int(request_id) if request_id.isdigit() else 0


class ScopeAgent(Agent[ScopeAgentProps]):
    """
    Decides how the app handles each request. It tries the routes' rules in order; when none matches, it asks its
    router (the `router` dependency). When the router is unsure, fails, times out or isn't bound, the request takes
    the default route. It sends a `RouteDecision` carrying the request, for the app's decision route to act on.

    It keeps each user's recent turns, the request and its answer, in its state, for the router. Answers are read
    from `user_message_broadcast`, which the agent listens to.
    """

    def __init__(self) -> None:
        if ROUTER_KEY not in self._dependency_resolvers:
            specs = self.guild_spec.dependency_map | self.agent_spec.dependency_map
            if ROUTER_KEY in specs:
                # Resolved in the processor, not through depends_on: a dependency that fails to resolve there would
                # stop the processor, and the request would go unanswered. One that can't even be built (its
                # package missing, a wrong class name) leaves the agent with no router, not unable to start.
                try:
                    resolver = load_dependency_resolver(specs, ROUTER_KEY)
                except Exception:
                    logger.exception("Scope agent %s couldn't build its router; it takes its default route", self.id)
                else:
                    self._dependency_resolvers[ROUTER_KEY] = resolver
                    # Read with getattr: mypy can't see the type Agent.__init__ gives it.
                    owned: tuple[DependencyResolver, ...] = getattr(self, "_owned_dependency_resolvers")
                    self._owned_dependency_resolvers = owned + (resolver,)
        # Turns this agent recorded whose update may not be in its state yet: user -> request id -> turn, or None
        # for a turn it removed.
        self._pending: dict[str, dict[str, Optional[JsonDict]]] = {}
        # The router call still running, if one outlived its timeout.
        self._router_call: Optional[threading.Thread] = None

    @processor(
        SelfReadyNotification,
        predicate=lambda self, msg: msg.sender == self.get_agent_tag(),
        handle_essential=True,
    )
    def load_state_when_ready(self, ctx: ProcessContext[SelfReadyNotification]):
        """Load the users' recent turns. Requests aren't held meanwhile: one that comes first has no history."""
        self.request_state(ctx)  # type: ignore[attr-defined]

    @processor(
        ChatCompletionRequest,
        predicate=lambda self, msg: msg.topic_published_to != UserProxyAgent.BROADCAST_TOPIC,
    )
    def decide(self, ctx: ProcessContext[ChatCompletionRequest]):
        props = self.config
        payload: JsonDict = ctx.message.payload
        text = request_text(payload)
        attachments = request_attachments(payload)
        asker, request_id = find_asker(ctx.message)

        route, decision = self._by_rule(props, text, attachments)
        if route is None:
            history = self._recent_turns(asker, request_id) if props.history_turns else []
            route, decision = self._by_router(props, text, attachments, history)

        ctx.update_context({SESSION_KEY: decision})

        if asker and request_id and props.history_turns:
            self._record_turn(ctx, asker, request_id, request=text, answer=route.reply)

        ctx.send(
            RouteDecision(
                **decision,
                reply=route.reply,
                topic=route.topic,
                asker=asker,
                request_id=request_id,
                request=payload,
                request_format=ctx.message.format,
            )
        )

    @processor(
        JsonDict,
        predicate=lambda self, msg: msg.topic_published_to == UserProxyAgent.BROADCAST_TOPIC,
    )
    def record_answer(self, ctx: ProcessContext[JsonDict]):
        """Record a turn's answer: the first message to the user of that request that isn't a step or an error."""
        message = ctx.message
        if not self.config.history_turns:
            return
        sender = message.sender.id or ""
        if sender == self.id or sender.startswith(_USER_PROXY_PREFIX):
            return
        if message.presentation == Presentation.STEP:
            return
        if message.is_error_message or message.process_status == ProcessStatus.ERROR:
            return
        asker, request_id = find_asker(message)
        if not asker or not request_id:
            return
        turn = self._turns(asker).get(request_id)
        if turn is None or turn.get("answer"):
            return
        text = answer_text(message.payload)
        if not text:
            return
        self._record_turn(ctx, asker, request_id, request=turn.get("request") or "", answer=text)

    @staticmethod
    def _decided(
        route: Route, source: str, confidence: float, router_route: Optional[str] = None
    ) -> Tuple[Route, JsonDict]:
        return route, {"route": route.name, "router_route": router_route, "confidence": confidence, "source": source}

    def _by_rule(
        self, props: ScopeAgentProps, text: str, attachments: list[AttachmentSummary]
    ) -> Tuple[Optional[Route], JsonDict]:
        for route in props.routes:
            if any(rule_matches(rule, text, attachments) for rule in route.rules):
                return self._decided(route, "rule", 1.0)
        return None, {}

    def _by_router(
        self,
        props: ScopeAgentProps,
        text: str,
        attachments: list[AttachmentSummary],
        history: list[Turn],
    ) -> Tuple[Route, JsonDict]:
        default = props.route(props.default_route)
        assert default is not None  # the properties guarantee it
        route_input = RouteInput(
            text=text,
            history=history,
            attachments=attachments,
            routes=[RouteOption(name=r.name, description=r.description, examples=r.examples) for r in props.routes],
        )
        result = self._ask_router(route_input, props.timeout_seconds)
        if result is None:
            return self._decided(default, "default", 0.0)

        chosen = props.route(result.route)
        if chosen is not None and result.confidence >= props.min_confidence:
            return self._decided(chosen, "router", result.confidence)

        logger.info(
            "Scope agent %s takes its default route %r: the router chose %r with confidence %.2f",
            self.id,
            default.name,
            result.route,
            result.confidence,
        )
        return self._decided(default, "default", result.confidence, router_route=result.route or None)

    def _ask_router(self, route_input: RouteInput, timeout: float) -> Optional[RouterResult]:
        resolver = self._dependency_resolvers.get(ROUTER_KEY)
        if resolver is None:
            logger.warning(
                "Scope agent %s has no router bound under %r; it takes its default route", self.id, ROUTER_KEY
            )
            return None
        if self._router_call is not None and self._router_call.is_alive():
            # Calls aren't stacked on a router that is still busy with one that timed out.
            logger.warning("Scope agent %s: its router is still busy; it takes its default route", self.id)
            return None

        # The router is resolved and called in a daemon thread, so the timeout covers both, and a router that never
        # returns doesn't keep the process from exiting.
        outcome: dict[str, Any] = {}

        def call() -> None:
            try:
                router = resolver.get_or_resolve(self.get_organization(), self.guild_id, self.id)
                if not isinstance(router, Router):
                    raise TypeError(f"the dependency under {ROUTER_KEY!r} is a {type(router).__name__}, not a Router")
                outcome["result"] = router.route(route_input)
            except Exception as e:  # reported below, in the agent's thread
                outcome["error"] = e

        worker = threading.Thread(target=call, name=f"scope-router-{self.id}", daemon=True)
        self._router_call = worker
        worker.start()
        worker.join(timeout)
        if worker.is_alive():
            logger.warning("Scope agent %s: the router took over %ss; it takes its default route", self.id, timeout)
            return None
        try:
            if "error" in outcome:
                raise outcome["error"]
            raw = outcome.get("result")
            result = raw if isinstance(raw, RouterResult) else RouterResult.model_validate(raw)
        except Exception:
            logger.exception("Scope agent %s: the router failed; it takes its default route", self.id)
            return None

        logger.info(
            "Scope agent %s: the router chose %r with confidence %.2f: %s",
            self.id,
            result.route,
            result.confidence,
            result.reason,
        )
        return result

    def _turns(self, asker: str) -> dict[str, JsonDict]:
        """
        The user's recorded turns by request id: the agent's state, with the updates it hasn't seen back yet applied
        as the state manager will apply them. An update the state already shows is forgotten.
        """
        stored = ((self._state or {}).get(HISTORY_KEY) or {}).get(asker) or {}
        pending = self._pending.get(asker, {})
        for rid in [rid for rid, turn in pending.items() if stored.get(rid) == turn]:
            del pending[rid]
        turns = JsonMergePatchUpdater.apply_update(dict(stored), pending)
        return {rid: turn for rid, turn in turns.items() if isinstance(turn, dict)}

    def _recent_turns(self, asker: Optional[str], request_id: Optional[str]) -> list[Turn]:
        if not asker:
            return []
        turns = self._turns(asker)
        kept = sorted(
            (rid for rid, turn in turns.items() if rid != request_id and isinstance(turn.get("request"), str)),
            key=_age,
        )
        return [
            Turn(request=turns[rid]["request"], answer=turns[rid].get("answer") or None)
            for rid in kept[-self.config.history_turns :]
        ]

    def _record_turn(
        self, ctx: ProcessContext, asker: str, request_id: str, request: str, answer: Optional[str]
    ) -> None:
        """
        Record a turn with a merge patch keyed by request id, so two requests close together both keep theirs. The
        oldest turns past `history_turns` are removed by setting them to null.
        """
        turn = {"request": request[:TURN_CHARACTERS], "answer": answer[:TURN_CHARACTERS] if answer else None}
        turns = self._turns(asker)
        turns[request_id] = turn
        by_age = sorted(turns, key=_age)
        dropped = by_age[: max(len(by_age) - self.config.history_turns, 0)]

        patch: dict[str, Optional[JsonDict]] = {rid: None for rid in dropped}
        if request_id not in dropped:
            patch[request_id] = turn
        self._pending.setdefault(asker, {}).update(patch)

        self.update_state(  # type: ignore[attr-defined]
            ctx,
            update_format=StateUpdateFormat.JSON_MERGE_PATCH,
            update={HISTORY_KEY: {asker: patch}},
        )
