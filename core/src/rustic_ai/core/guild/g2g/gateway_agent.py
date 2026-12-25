"""
GatewayAgent for bidirectional cross-guild communication.

The GatewayAgent acts as a server that handles cross-guild messaging:
- Inbound: Receives requests from external guilds and forwards internally
- Outbound: Forwards responses back to the origin guild's inbox
- Returned: Handles responses from external guilds, routing back through the chain

The origin_guild_stack tracks the chain of guilds for multi-hop routing.
Each guild pushes a GuildStackEntry when forwarding out, and pops when routing back.
The GuildStackEntry contains guild_id and optional saga_id for session state preservation.

Tracked requests (an envoy's request_formats, marked reply_expected on their stack entry) are decided
here, once each. The first of these decides:

- the answer (a returned format that isn't a progress format). A target that answers in several messages
  marks all but the last ``running`` (``process_status``): those are passed on and the request stays open;
- the runtime's RemoteRequestFailed for a target that is down, accepted whatever returned_formats lists;
- the request's reply_deadline_seconds passing, counted from when it was forwarded and started again by
  each progress reply and each ``running`` part of an answer.

The decision is recorded in memory before the next message is taken, and in guild state
(``g2g_decided.<saga_id>``, removed after a day), so whatever arrives later for the request is dropped
with a log line. A failure is sent into this guild as a RemoteRequestFailed, as if it had come back from
the target. The gateway takes returned messages for tracked requests only once guild state has loaded,
and on loading it rebuilds its pending requests and decisions from it and fails the overdue ones.
Untracked formats are handled as they always were.

A decided request is finished, so its target's agents are too: the gateway reports as idle those whose
latest AgentActivity for the request said otherwise. Their own last report comes after the answer, or never
if the target died. It keeps those reports in memory only.
"""

from dataclasses import dataclass
import threading
import time
from typing import Dict, List, Optional

from pydantic import BaseModel, Field

from rustic_ai.core.guild import agent
from rustic_ai.core.guild.agent_ext.mixins.health import (
    AgentActivity,
    AgentActivityKind,
)
from rustic_ai.core.guild.dsl import GuildTopics
from rustic_ai.core.guild.g2g.boundary_agent import BoundaryAgent, BoundaryAgentProps
from rustic_ai.core.guild.g2g.boundary_context import (
    DECIDED_STATE_PREFIX,
    PENDING_STATE_PREFIX,
    BoundaryContext,
    get_decided_state_key,
    get_pending_state_key,
    get_saga_state_key,
)
from rustic_ai.core.guild.g2g.models import (
    REMOTE_REQUEST_FAILED_FORMAT,
    RemoteRequestFailed,
)
from rustic_ai.core.messaging import ForwardHeader, GuildStackEntry, Message
from rustic_ai.core.messaging.core.message import ProcessStatus
from rustic_ai.core.state.models import (
    StateFetchResponse,
    StateOwner,
    StateUpdateFormat,
    StateUpdateResponse,
)
from rustic_ai.core.utils import JsonDict
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.gemstone_id import GemstoneID

ACTIVITY_FORMAT = get_qualified_class_name(AgentActivity)

# How long the record of a decided request is kept.
DECIDED_RETENTION_SECONDS = 24 * 60 * 60

# How long a returned message for a tracked request is held while guild state doesn't show the request
# yet (its answer can arrive before this gateway sees the envoy's state update). After that it is dropped.
UNKNOWN_SAGA_GRACE_SECONDS = 10.0

# How often guild state is asked for again while it hasn't loaded.
STATE_LOAD_RETRY_SECONDS = 5.0

# The method name a gateway sends returned messages from, failures included, for routing rules.
RETURNED_METHOD = "handle_returned_response"


class GatewayTick(BaseModel):
    """Time to check the gateway's deadlines and records. Self inbox only."""

    posted_at: float = Field(default_factory=time.time)


@dataclass
class _HeldMessage:
    """A returned message for a tracked request that guild state doesn't show yet."""

    message: Message
    held_at: float


class GatewayAgentProps(BoundaryAgentProps):
    """
    Properties for GatewayAgent.

    GatewayAgent acts as a server accepting requests from external guilds
    and sending responses back to the origin guild.

    Attributes:
        input_formats: Message formats to accept as incoming requests. Empty = deny all. Use ["*"] to accept all.
        output_formats: Message formats to forward back as responses. Empty = deny all. Use ["*"] to forward all.
        returned_formats: Message formats to accept as returned responses (results from
            external guilds). Empty = deny all. Use ["*"] to accept all.
        progress_formats: Returned formats that report progress on a request rather than answer
            it, such as an external guild's agent activity. Their saga's session state is
            restored and left in place, for the answer that follows. Each must also be in
            returned_formats.
    """

    input_formats: List[str] = Field(
        default_factory=list,
        description="Message formats to accept as incoming requests. Empty = deny all. Use ['*'] to accept all.",
    )

    output_formats: List[str] = Field(
        default_factory=list,
        description="Message formats to forward back as responses. Empty = deny all. Use ['*'] to forward all.",
    )

    returned_formats: List[str] = Field(
        default_factory=list,
        description="Message formats to accept as returned responses. Empty = deny all. Use ['*'] to accept all.",
    )

    progress_formats: List[str] = Field(
        default_factory=list,
        description="Returned formats whose saga is restored and kept, for the answer that follows.",
    )


class GatewayAgent(BoundaryAgent[GatewayAgentProps]):
    """
    Gateway agent for bidirectional cross-guild communication.

    GatewayAgent acts as a server handling request/response flows:
    - Inbound requests: Messages from external guilds are forwarded internally for processing
    - Outbound responses: Response messages are forwarded back to the previous guild in the chain
    - Returned responses: Results coming back are routed through the origin_guild_stack

    The origin_guild_stack tracks the chain of guilds for multi-hop routing using GuildStackEntry:
    - When A -> B -> C: stack becomes [{A, saga_a}, {B, saga_b}] at C
    - When C responds: pop {B, saga_b}, restore B's session_state, route to B's inbox
    - When B responds: pop {A, saga_a}, restore A's session_state, route to A's inbox
    - When reaching origin (empty stack): forward internally (round-trip complete)

    Session state is automatically preserved across guild boundaries via the saga pattern:
    - EnvoyAgent saves session_state to guild_state (via StateRefresherMixin) and records saga_id in stack entry
    - GatewayAgent restores session_state from _guild_state cache when response returns

    Tracked requests are decided here, once each; see the module docstring.

    For client-side outbound-only communication, use EnvoyAgent.
    """

    decided_retention_seconds: float = DECIDED_RETENTION_SECONDS
    unknown_saga_grace_seconds: float = UNKNOWN_SAGA_GRACE_SECONDS
    state_load_retry_seconds: float = STATE_LOAD_RETRY_SECONDS

    def __init__(self):
        # Route inbound messages to default topic since incoming cross-guild
        # messages don't have valid internal routing information
        self._route_to_default_topic = True

    @property
    def subscribe_to_shared_inbox(self) -> bool:
        return True

    def _is_from_shared_inbox(self, message) -> bool:
        """Check if message came from the shared guild inbox."""
        return message.topic_published_to and message.topic_published_to.startswith("guild_inbox:")

    def _has_origin_stack(self, message) -> bool:
        """Check if message has an origin guild stack."""
        return bool(message.origin_guild_stack)

    def _get_stack_top(self, message) -> Optional[GuildStackEntry]:
        """Get the top entry of the origin guild stack (most recent forwarder)."""
        return message.origin_guild_stack[-1] if message.origin_guild_stack else None

    def _get_stack_top_guild_id(self, message) -> Optional[str]:
        """Get the guild_id from the top of the origin guild stack."""
        entry = self._get_stack_top(message)
        return entry.guild_id if entry else None

    def _is_incoming_request(self, msg) -> bool:
        """Check if message is an incoming request from an external guild.

        A request comes from an external guild - the top of stack != this guild.
        """
        if not self._has_origin_stack(msg):
            return False
        return self._get_stack_top_guild_id(msg) != self.guild_id

    def _is_returned_response(self, msg) -> bool:
        """Check if message is a returned response (result from external guild).

        A returned response has this guild at the top of the stack - meaning
        this guild forwarded the request and is now receiving the response.
        """
        if not self._has_origin_stack(msg):
            return False
        return self._get_stack_top_guild_id(msg) == self.guild_id

    def _should_accept_inbound_request(self, msg) -> bool:
        """Check if inbound request from external guild should be accepted."""
        if not self._is_from_shared_inbox(msg):
            return False
        if not self._is_incoming_request(msg):
            return False
        if not self.config.input_formats:
            return False  # Empty = deny all
        if "*" in self.config.input_formats:
            return True  # Wildcard = accept all
        return msg.format in self.config.input_formats

    def _should_accept_returned_response(self, msg) -> bool:
        """Check if returned response should be accepted.

        A RemoteRequestFailed is accepted whatever returned_formats lists; the handler acts on it only
        for a request this gateway has pending.
        """
        if not self._is_from_shared_inbox(msg):
            return False
        if not self._is_returned_response(msg):
            return False
        if msg.format == REMOTE_REQUEST_FAILED_FORMAT:
            return True
        if not self.config.returned_formats:
            return False  # Empty = deny all
        if "*" in self.config.returned_formats:
            return True  # Wildcard = accept all
        return msg.format in self.config.returned_formats

    def _should_forward_outbound(self, msg) -> bool:
        """Check if outbound message should be forwarded back to previous guild.

        Only forwards responses to external requests - i.e., messages where
        there's a guild stack and this guild is NOT at the top (meaning the
        request came from elsewhere and needs a response sent back).
        """
        # Only forward messages from internal topics (not from shared inbox)
        if self._is_from_shared_inbox(msg):
            return False
        # A RemoteRequestFailed answers a request of this guild's; it never goes to another guild
        if msg.format == REMOTE_REQUEST_FAILED_FORMAT:
            return False
        # Don't forward messages sent by this gateway (prevent loops)
        if msg.sender.id == self.id:
            return False
        # Must have origin stack to know where to send the response
        if not self._has_origin_stack(msg):
            return False
        # Only forward if this guild is NOT at the top of stack
        # (i.e., this is a response to an external request)
        if self._get_stack_top_guild_id(msg) == self.guild_id:
            return False
        # Check output format filter
        if not self.config.output_formats:
            return False  # Empty = deny all
        if "*" in self.config.output_formats:
            return True  # Wildcard = forward all
        return msg.format in self.config.output_formats

    @agent.processor(
        JsonDict,
        predicate=lambda self, msg: self._should_accept_inbound_request(msg),
    )
    def handle_inbound_request(self, ctx: BoundaryContext) -> None:
        """Receive request from external guild and forward internally.

        Preserves origin_guild_stack so we know the return path.
        """
        # Forward internally - routing determined by guild configuration
        # Stack is preserved automatically via normal message copying
        ctx.set_routing_slip(self.guild_spec.routes.model_copy(deep=True))
        ctx.send_dict(ctx.payload, ctx.message.format, forwarding=True)

    @agent.processor(
        JsonDict,
        predicate=lambda self, msg: self._should_accept_returned_response(msg),
    )
    def handle_returned_response(self, ctx: BoundaryContext) -> None:
        """Receive returned response and route back through the chain.

        Pops this guild from the stack and forwards internally. This also
        restores session_state if a saga_id was recorded when the request
        was originally sent, enabling continuations to resume with their
        original context.

        If more guilds remain in the stack after popping, handle_outbound will
        pick up the internally-forwarded message and route it to the next guild.
        If stack becomes empty, the round-trip is complete.

        A message for a tracked request is decided first (see the module docstring).
        """
        top = self._get_stack_top(ctx.message)
        if (
            top is not None
            and top.saga_id
            and (top.reply_expected or ctx.message.format == REMOTE_REQUEST_FAILED_FORMAT)
        ):
            self._take_tracked(ctx.message, ctx)
            return
        if ctx.message.format == REMOTE_REQUEST_FAILED_FORMAT:
            self.logger.info(
                f"Gateway [{self.name}] dropped a RemoteRequestFailed ({ctx.message.id}) for a request it didn't track"
            )
            return

        self._forward_returned(ctx, keep_saga=ctx.message.format in self.config.progress_formats)

    def _forward_returned(
        self, ctx: BoundaryContext, decided_update: Optional[JsonDict] = None, keep_saga: bool = False
    ) -> None:
        """Pop this guild from the stack, restore the saga's session state and send the message into the guild.

        decided_update: guild state entries recording a decision, written in the same update as the saga cleanup.
        keep_saga: leave the saga in place, for what follows.
        """
        # Pop this guild from the stack
        new_stack = list(ctx.message.origin_guild_stack)
        popped_entry = new_stack.pop()  # Remove this guild (we're the top)

        # Restore session_state if a saga_id was recorded
        # Read from _guild_state cache (updated via StateRefresherMixin when StateUpdateResponse arrives)
        restored_session_state = None
        if popped_entry.saga_id:
            state_key = get_saga_state_key(popped_entry.saga_id)
            restored_session_state = self._guild_state.get(state_key)
            # Clean up saga state after restoration using StateRefresherMixin, unless more follows.
            cleanup: JsonDict = dict(decided_update or {})
            if restored_session_state is not None and not keep_saga:
                cleanup[state_key] = None
            if cleanup:
                self.update_guild_state(
                    ctx,
                    update_format=StateUpdateFormat.JSON_MERGE_PATCH,
                    update=cleanup,
                )

        # Create forwarded message with updated stack and restored session state
        ctx.set_routing_slip(self.guild_spec.routes.model_copy(deep=True))
        ctx.set_origin_stack(new_stack)
        ctx.update_context(restored_session_state or {})

        ctx.send_dict(ctx.payload, ctx.message.format, forwarding=True)

    @agent.processor(
        JsonDict,
        predicate=lambda self, msg: self._should_forward_outbound(msg),
    )
    def handle_outbound(self, ctx: BoundaryContext) -> None:
        """Forward response back to the previous guild in the chain.

        Unlike forward_out (used by Envoys for outbound requests), this does NOT
        push the current guild onto the stack. The stack already contains the
        return path and we're simply routing the response back.
        """
        # Get the guild to forward to (top of stack)
        # Predicate ensures stack is non-empty, but add guard for type safety
        target_entry = self._get_stack_top(ctx.message)
        if target_entry is None:
            return
        target_guild = target_entry.guild_id

        # Create forwarded message WITHOUT modifying the stack
        # (forward_out would push this guild, but we don't want that for responses)
        forwarded = ctx.message.model_copy(
            deep=True,
            update={
                "forward_header": ForwardHeader(
                    origin_message_id=ctx.message.id,
                    on_behalf_of=ctx.message.sender,
                ),
                # Don't modify origin_guild_stack - keep it as-is
                "session_state": None,  # Never cross guild boundaries
                "routing_slip": None,  # Clear internal routing info
            },
        )

        ctx._boundary_client.publish_to_guild_inbox(target_guild, forwarded)

    # -- tracked requests -------------------------------------------------------------------------

    def _ensure_tracking(self) -> None:
        """Set up request tracking. Lazy, so a subclass with its own __init__ needn't call ours, and the
        agent stays picklable until it runs."""
        if getattr(self, "_tracking_ready", False):
            return
        self._state_loaded = False
        self._state_requested_at = 0.0
        self._pending: Dict[str, JsonDict] = {}
        self._progress_at: Dict[str, float] = {}
        self._decided: Dict[str, JsonDict] = {}
        # By saga id, then agent id: the latest report of each of the target's agents that isn't idle.
        self._active: Dict[str, Dict[str, JsonDict]] = {}
        self._before_load: List[Message] = []
        self._unknown: List[_HeldMessage] = []
        self._timer: Optional[threading.Timer] = None
        self._timer_due: Optional[float] = None
        self._timer_lock = threading.Lock()
        self._stopped = False
        self._tracking_ready = True

    def _context_for(self, message: Message) -> BoundaryContext:
        return self._make_process_context(message, RETURNED_METHOD, JsonDict, [], [], [])  # type: ignore[arg-type]

    def _request_state(self, ctx: agent.ProcessContext) -> None:
        self._state_requested_at = time.time()
        self.request_guild_state(ctx)

    def _deadline_of(self, saga_id: str, entry: JsonDict) -> Optional[float]:
        """When the request fails if no answer comes: from its forward time, or its latest progress reply."""
        seconds = entry.get("reply_deadline_seconds")
        if not seconds:
            return None
        started = max(float(entry.get("forwarded_at") or 0.0), self._progress_at.get(saga_id, 0.0))
        return started + float(seconds)

    def _rebuild_from_state(self) -> None:
        """Pending requests and decisions, from guild state and from what this gateway has decided itself
        (which guild state may not show yet)."""
        state = self._guild_state
        for key, record in state.items():
            if key.startswith(f"{DECIDED_STATE_PREFIX}.") and isinstance(record, dict):
                self._decided.setdefault(key[len(DECIDED_STATE_PREFIX) + 1 :], record)
        pending: Dict[str, JsonDict] = {}
        for key, entry in state.items():
            if key.startswith(f"{PENDING_STATE_PREFIX}.") and isinstance(entry, dict):
                saga_id = key[len(PENDING_STATE_PREFIX) + 1 :]
                if saga_id not in self._decided:
                    pending[saga_id] = entry
        self._pending = pending
        for saga_id in list(self._progress_at):
            if saga_id not in pending:
                del self._progress_at[saga_id]
        for saga_id in list(self._active):
            if saga_id not in pending:
                del self._active[saga_id]

    def on_state_updated(self, new_state: JsonDict, ctx: agent.ProcessContext) -> None:
        payload = ctx.payload
        if isinstance(payload, StateFetchResponse):
            if payload.state_owner != StateOwner.GUILD or not payload.is_latest or payload.state_path:
                return
        elif not isinstance(payload, StateUpdateResponse) or payload.state_owner != StateOwner.GUILD:
            return
        self._ensure_tracking()
        self._rebuild_from_state()
        if not self._state_loaded:
            self._state_loaded = True
            self.logger.info(
                f"Gateway [{self.name}] loaded guild state: {len(self._pending)} pending, "
                f"{len(self._decided)} decided requests"
            )
            self._check_records(ctx)
            held, self._before_load = self._before_load, []
            for message in held:
                self._take_tracked(message, self._context_for(message))
        self._retry_unknown()
        self._arm_timer()

    def _take_tracked(self, message: Message, ctx: BoundaryContext) -> None:
        """Decide a tracked request on a message returned for it, once."""
        self._ensure_tracking()
        if not self._state_loaded:
            # A replayed answer must not run before this gateway knows which requests are decided.
            self._before_load.append(message)
            return

        top = message.origin_guild_stack[-1]
        saga_id = top.saga_id or ""
        if saga_id in self._decided:
            self.logger.info(
                f"Gateway [{self.name}] dropped a {message.format} ({message.id}) for request saga {saga_id}: "
                f"already decided ({self._decided[saga_id].get('outcome')})"
            )
            return

        entry = self._pending.get(saga_id)
        if entry is None:
            if message.format == REMOTE_REQUEST_FAILED_FORMAT and not top.reply_expected:
                self.logger.info(
                    f"Gateway [{self.name}] dropped a RemoteRequestFailed ({message.id}) for unknown saga {saga_id}"
                )
                return
            # Guild state may not show the request yet: hold the message for a while, and ask again.
            if not any(held.message.id == message.id for held in self._unknown):
                self._unknown.append(_HeldMessage(message=message, held_at=time.time()))
                self._request_state(ctx)
                self._arm_timer()
            return

        if message.format == REMOTE_REQUEST_FAILED_FORMAT:
            failure: JsonDict = {
                "target_guild": entry.get("target_guild", ""),
                "request_format": entry.get("request_format", ""),
                "detail": "",
                **(message.payload or {}),
            }
            failure.setdefault("reason", "target_down")
            self._fail(saga_id, entry, failure, message)
        elif message.format in self.config.progress_formats or message.process_status == ProcessStatus.RUNNING:
            self._progress_at[saga_id] = time.time()
            self._note_activity(saga_id, message)
            self._forward_returned(ctx, keep_saga=True)
            self._arm_timer()
        else:
            active = self._active.pop(saga_id, {})
            self._forward_returned(ctx, self._decide(saga_id, "answered"))
            self._report_idle(ctx, active)

    def _note_activity(self, saga_id: str, message: Message) -> None:
        """Keep the latest report of each of the target's agents, until it reports idle."""
        if message.format != ACTIVITY_FORMAT:
            return
        agent_id = (message.payload.get("agent") or {}).get("id")
        if not agent_id:
            return
        active = self._active.setdefault(saga_id, {})
        if message.payload.get("kind") == AgentActivityKind.IDLE.value:
            active.pop(agent_id, None)
        else:
            active[agent_id] = dict(message.payload)

    def _report_idle(self, ctx: BoundaryContext, active: Dict[str, JsonDict]) -> None:
        """Report a decided request's agents idle, in the context its answer or failure was sent in. An agent
        still at work on another request of this guild's is left as it is."""
        for agent_id, report in active.items():
            if any(agent_id in others for others in self._active.values()):
                continue
            ctx.send_dict(
                {**report, "kind": AgentActivityKind.IDLE.value, "reason": None}, ACTIVITY_FORMAT, forwarding=True
            )

    def _decide(self, saga_id: str, outcome: str) -> JsonDict:
        """Record the decision in memory, and return the guild state update that records it."""
        record: JsonDict = {"decided_at": time.time(), "outcome": outcome}
        self._pending.pop(saga_id, None)
        self._progress_at.pop(saga_id, None)
        self._decided[saga_id] = record
        self.logger.info(f"Gateway [{self.name}] decided request saga {saga_id}: {outcome}")
        return {
            get_pending_state_key(saga_id): None,
            get_saga_state_key(saga_id): None,
            get_decided_state_key(saga_id): record,
        }

    def _fail(self, saga_id: str, entry: JsonDict, failure: JsonDict, returned: Optional[Message]) -> None:
        """Send a RemoteRequestFailed into this guild as if it had come back from the target: in reply to the
        request, on its thread, with its session state restored, its saga cleared, and the origin guild stack
        an answer would have had."""
        stack = [GuildStackEntry.model_validate(e) for e in entry.get("origin_guild_stack") or []]
        topic = f"guild_inbox:{self.guild_id}"
        origin = Message(
            id_obj=GemstoneID.from_int(int(entry["request_id"])),
            # Sent on the default topic, as a returned message is.
            topics=GuildTopics.DEFAULT_TOPICS[0],
            sender=returned.sender if returned else self.get_agent_tag(),
            payload=failure,
            format=REMOTE_REQUEST_FAILED_FORMAT,
            thread=list(entry.get("thread") or []),
            message_history=list(returned.message_history) if returned else [],
            traceparent=returned.traceparent if returned else None,
            origin_guild_stack=stack,
        )
        origin.topic_published_to = topic
        ctx = self._context_for(origin)
        session_state = self._guild_state.get(get_saga_state_key(saga_id))
        active = self._active.pop(saga_id, {})

        self.update_guild_state(
            ctx,
            update_format=StateUpdateFormat.JSON_MERGE_PATCH,
            update=self._decide(saga_id, str(failure.get("reason"))),
        )
        self.logger.info(
            f"Gateway [{self.name}] failed request {entry.get('request_id')} ({entry.get('request_format')}) "
            f"to {entry.get('target_guild')}: {failure.get('reason')} {failure.get('detail') or ''}".rstrip()
        )
        ctx.set_routing_slip(self.guild_spec.routes.model_copy(deep=True))
        ctx.set_origin_stack(stack[:-1])
        ctx.update_context(session_state or {})
        ctx.send_dict(failure, REMOTE_REQUEST_FAILED_FORMAT, forwarding=True)
        self._report_idle(ctx, active)

    def _check_records(self, ctx: agent.ProcessContext) -> None:
        """Fail overdue requests and remove decision records older than the retention."""
        now = time.time()
        for saga_id, entry in list(self._pending.items()):
            deadline = self._deadline_of(saga_id, entry)
            if deadline is not None and now >= deadline:
                failure = RemoteRequestFailed(
                    reason="deadline",
                    target_guild=str(entry.get("target_guild", "")),
                    request_format=str(entry.get("request_format", "")),
                    detail=f"no answer within {entry.get('reply_deadline_seconds')} seconds",
                )
                self._fail(saga_id, entry, failure.model_dump(), None)

        expired = [
            saga_id
            for saga_id, record in self._decided.items()
            if now - float(record.get("decided_at") or 0.0) >= self.decided_retention_seconds
        ]
        if expired:
            for saga_id in expired:
                del self._decided[saga_id]
            self.update_guild_state(
                ctx,
                update_format=StateUpdateFormat.JSON_MERGE_PATCH,
                update={get_decided_state_key(saga_id): None for saga_id in expired},
            )

    def _retry_unknown(self) -> None:
        """Take held messages whose request guild state now shows; drop those held too long."""
        now = time.time()
        held, self._unknown = self._unknown, []
        for item in held:
            saga_id = item.message.origin_guild_stack[-1].saga_id or ""
            if saga_id in self._pending or saga_id in self._decided:
                self._take_tracked(item.message, self._context_for(item.message))
            elif now - item.held_at >= self.unknown_saga_grace_seconds:
                self.logger.info(
                    f"Gateway [{self.name}] dropped a {item.message.format} ({item.message.id}) for unknown saga {saga_id}"
                )
            else:
                self._unknown.append(item)

    # -- the timer --------------------------------------------------------------------------------

    def _next_due(self) -> Optional[float]:
        if not self._state_loaded:
            return self._state_requested_at + self.state_load_retry_seconds
        times = [d for saga_id, e in self._pending.items() if (d := self._deadline_of(saga_id, e)) is not None]
        times += [float(r.get("decided_at") or 0.0) + self.decided_retention_seconds for r in self._decided.values()]
        times += [item.held_at + self.unknown_saga_grace_seconds for item in self._unknown]
        return min(times) if times else None

    def _arm_timer(self) -> None:
        """Keep one timer, due at the earliest deadline, record expiry or retry. When it fires it posts a tick
        to the gateway's self inbox, so the work is done on the gateway's own message handling."""
        self._ensure_tracking()
        due = self._next_due()
        with self._timer_lock:
            if self._stopped:
                return
            current = self._timer
            if due is None:
                self._timer = None
                self._timer_due = None
                if current is not None:
                    current.cancel()
                return
            if current is not None and self._timer_due is not None and self._timer_due <= due:
                return

            def fire() -> None:
                with self._timer_lock:
                    if self._stopped or self._timer is not timer:
                        return
                    self._timer = None
                    self._timer_due = None
                try:
                    self._send_to_self(GatewayTick())
                except Exception:
                    self.logger.exception(f"Gateway [{self.name}] could not post its tick")

            timer = threading.Timer(max(0.0, due - time.time()) + 0.01, fire)
            timer.daemon = True
            self._timer = timer
            self._timer_due = due
        if current is not None:
            current.cancel()
        timer.start()

    def on_shutdown(self) -> None:
        self._ensure_tracking()
        with self._timer_lock:
            self._stopped = True
            timer = self._timer
            self._timer = None
        if timer is not None:
            timer.cancel()
        super().on_shutdown()

    @agent.processor(
        agent.SelfReadyNotification,
        predicate=lambda self, msg: msg.sender.id == self.id and msg.topic_published_to == self._self_inbox,
        handle_essential=True,
    )
    def load_guild_state(self, ctx: agent.ProcessContext[agent.SelfReadyNotification]) -> None:
        """Ask for guild state, to rebuild pending requests and decisions before taking returned messages."""
        self._ensure_tracking()
        if not self._state_loaded:
            self._request_state(ctx)
            self._arm_timer()

    @agent.processor(
        GatewayTick,
        predicate=lambda self, msg: msg.topic_published_to == self._self_inbox and msg.sender.id == self.id,
        handle_essential=True,
    )
    def handle_tick(self, ctx: agent.ProcessContext[GatewayTick]) -> None:
        self._ensure_tracking()
        if not self._state_loaded:
            if time.time() >= self._state_requested_at + self.state_load_retry_seconds:
                self._request_state(ctx)
        else:
            self._check_records(ctx)
            self._retry_unknown()
        self._arm_timer()
