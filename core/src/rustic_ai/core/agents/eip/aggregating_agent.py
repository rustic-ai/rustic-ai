from abc import abstractmethod
from contextlib import contextmanager
from enum import Enum
import logging
import time
from typing import Any, ClassVar, Dict, Iterator, Literal, Optional, Union

from jsonata import Jsonata
from jsonpointer import escape
from pydantic import BaseModel, Field

from rustic_ai.core.guild import agent
from rustic_ai.core.guild.agent import (
    CONDITION_FAILED,
    Agent,
    ProcessContext,
    ProcessorHelper,
)
from rustic_ai.core.guild.dsl import BaseAgentProps, GuildTopics
from rustic_ai.core.messaging.core.message import (
    AgentTag,
    ExpressionError,
    ExpressionType,
    GuildStackEntry,
    MessageConstants,
    ProcessEntry,
)
from rustic_ai.core.state import StateUpdateFormat
from rustic_ai.core.state.models import (
    StateFetchResponse,
    StateOwner,
    StateUpdateResponse,
)
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.due_timer import DueTimer
from rustic_ai.core.utils.json_utils import JsonDict, JsonUtils

# How long a barrier with a deadline remembers that it answered a request, to drop the results that come later.
FINISHED_RETENTION_SECONDS = 24 * 60 * 60

# How many of those it remembers. Every update of the barrier's state carries them all.
FINISHED_LIMIT = 1000

# How long until a barrier with a deadline tries again what failed: loading its saved state, or sending a result.
RETRY_SECONDS = 5.0

# How long a request that was open before a restart waits at least, for the results that queued up meanwhile.
RESTART_GRACE_SECONDS = 5.0


class CorrelationLocation(str, Enum):
    SESSION = "session"
    PAYLOAD = "payload"


class PayloadWithFormat(BaseModel):
    """Model for the payload with type information."""

    type: str
    """The type of the payload."""

    data: JsonDict
    """The actual payload data."""

    sender: Optional[AgentTag] = None
    """The agent that sent the collected message."""


# Collector Classes
class BaseCollector(BaseModel):
    """Base class for different message collection strategies."""

    collector_type: str  # Discriminator field

    @abstractmethod
    def get_state_operations(
        self, correlation_id: str, payload_with_format: PayloadWithFormat, message_id: int
    ) -> list[JsonDict]:
        """
        Generate JSON Patch operations to collect a new message into the state.

        Args:
            correlation_id: The correlation identifier
            payload_with_format: New message to collect
            message_id: The new message's id

        Returns:
            List of JSON Patch operations to update the state
        """
        pass

    @abstractmethod
    def get_messages(self, state: JsonDict) -> list[JsonDict]:
        """Extract messages from state for aggregation evaluation."""
        pass


def _stored_messages(state: JsonDict) -> list[JsonDict]:
    if isinstance(state, dict):
        return list(state.values())  # type: ignore
    return state if isinstance(state, list) else []


class ListCollector(BaseCollector):
    """Collects every message, in the order they arrive.

    Each is stored under its message's id, not appended to a list: a correlation's state starts as an object, and JSON
    Patch appends only to a list that is already there. A message delivered twice is still kept once.
    """

    collector_type: Literal["list"] = "list"  # Discriminator value

    def get_state_operations(
        self, correlation_id: str, payload_with_format: PayloadWithFormat, message_id: int
    ) -> list[JsonDict]:
        return [{"op": "add", "path": f"/{message_id}", "value": payload_with_format.model_dump()}]

    def get_messages(self, state: JsonDict) -> list[JsonDict]:
        return _stored_messages(state)


class DictCollector(BaseCollector):
    """Collects messages in a dictionary using a field as key (prevents duplicates)."""

    collector_type: Literal["dict"] = "dict"  # Discriminator value
    key_field: str = "id"  # Field to use as dictionary key

    def get_state_operations(
        self, correlation_id: str, payload_with_format: PayloadWithFormat, message_id: int
    ) -> list[JsonDict]:
        try:
            key = JsonUtils.read_from_path(payload_with_format.data, self.key_field)
        except Exception as e:
            logging.warning(f"Failed to extract key from field '{self.key_field}': {e}. Using message hash.")
            key = str(hash(str(payload_with_format.data)))

        key = str(key)

        # JSON Patch add automatically handles initialization and key assignment
        return [{"op": "add", "path": f"/{escape(key)}", "value": payload_with_format.model_dump()}]

    def get_messages(self, state: JsonDict) -> list[JsonDict]:
        # For DictCollector, state is directly the dictionary of messages
        return _stored_messages(state) if isinstance(state, dict) else []


class TypeCollector(BaseCollector):
    """Collects every message, and gives them grouped by type/format, in the order the types first arrived."""

    collector_type: Literal["type"] = "type"  # Discriminator value

    def get_state_operations(
        self, correlation_id: str, payload_with_format: PayloadWithFormat, message_id: int
    ) -> list[JsonDict]:
        # Stored as ListCollector does, and grouped when read.
        return [{"op": "add", "path": f"/{message_id}", "value": payload_with_format.model_dump()}]

    def get_messages(self, state: JsonDict) -> list[JsonDict]:
        messages = _stored_messages(state)
        types = list(dict.fromkeys(message.get("type") for message in messages))
        return sorted(messages, key=lambda message: types.index(message.get("type")))


# Aggregator Classes


class BaseAggregator(BaseModel):
    """Aggregator base that evaluates the currently gathered messages and aggregates them."""

    aggregation_check: str

    @abstractmethod
    def evaluate(self, correlation_id: str, messages: list[JsonDict]) -> bool:
        """Evaluate if aggregation is complete for the given messages."""
        pass


class CountingAggregator(BaseAggregator):
    """Aggregator that determines completion based on message count."""

    aggregation_check: Literal["count"] = "count"

    count: int

    def evaluate(self, correlation_id: str, messages: list[JsonDict]) -> bool:
        return len(messages) >= self.count


class JsonataAggregator(BaseAggregator):
    """Aggregator that determines completion based on JSONata expression.

    The expression has access to:
    - messages: List of collected messages
    - correlation_id: The correlation identifier
    - count: Number of messages collected
    - message_types: List of message types/formats

    Example expressions:
    - "count >= 3" - Wait for at least 3 messages
    - "$all(messages, $exists($.status) and $.status = 'complete')" - All messages have status 'complete'
    - "messages[type='error'] | $count($) = 0" - No error messages present
    - "$count(message_types[$distinct($)]) = 3" - Messages from exactly 3 different types
    """

    expression_fields: ClassVar[Dict[str, str]] = {"expression": ExpressionType.JSONATA}

    aggregation_check: Literal["jsonata"] = "jsonata"

    expression: str

    def evaluate(self, correlation_id: str, messages: list[JsonDict]) -> bool:
        """Evaluate the messages against the JSONata expression.

        Raises:
            ExpressionError: If the expression failed.
        """
        try:
            jsonata = Jsonata(self.expression)
            context = {
                "messages": messages,
                "correlation_id": correlation_id,
                "count": len(messages),
                "message_types": [msg.get("type") for msg in messages if "type" in msg],
            }
            result = jsonata.evaluate(context)
            if result is None:
                return False
            if isinstance(result, bool):
                return result
            if isinstance(result, (int, float)):
                return bool(result)
            if isinstance(result, str):
                return bool(result.strip())

            return False
        except Exception as e:
            raise ExpressionError(str(e)) from e


class FormatWithCount(BaseModel):
    format: str
    count: int = Field(default=1)


class FormatCountAggregator(BaseAggregator):
    """Aggregator that determines completion based on message format count."""

    aggregation_check: Literal["format_count"] = "format_count"

    formats: list[FormatWithCount]

    def evaluate(self, correlation_id: str, messages: list[JsonDict]) -> bool:
        """Evaluate the messages against the format count."""
        format_counts = {fmt.format: fmt.count for fmt in self.formats}
        actual_counts: Dict[str, int] = {}

        for message in messages:
            # Collected messages keep their format as "type".
            fmt = message.get("type")
            if isinstance(fmt, str) and fmt in format_counts:
                actual_counts[fmt] = actual_counts.get(fmt, 0) + 1

        return all(actual_counts.get(fmt, 0) >= count for fmt, count in format_counts.items())


class AggregatorConf(BaseAgentProps):
    """Configuration for the Aggregating Agent."""

    correlation_location: Optional[CorrelationLocation] = Field(default=CorrelationLocation.PAYLOAD)
    """The location of the correlation ID in the message."""

    correlation_id_path: Optional[str] = Field(default=None)
    """Path to the correlation ID in the message payload.
    If it is none, the thread_id from the message will be used."""

    collector: Union[ListCollector, DictCollector, TypeCollector] = Field(
        default_factory=lambda: ListCollector(), discriminator="collector_type"
    )
    """The collector strategy for gathering messages."""

    aggregator: Union[CountingAggregator, JsonataAggregator, FormatCountAggregator] = Field(
        default_factory=lambda: CountingAggregator(count=3), discriminator="aggregation_check"
    )
    """The aggregator to use for message aggregation."""

    deadline_seconds: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    """How long to wait for the rest of a request's results, from the first one. When it passes, the results so far are
    sent with ``complete`` false, and later ones are dropped. Without it, a request waits for as long as it takes."""


class AggregatedMessages(BaseModel):
    """Model for the aggregated messages."""

    correlation_id: str
    messages: list[PayloadWithFormat]

    complete: bool = True
    """False when the barrier's deadline passed before its condition was met."""


class BarrierTick(BaseModel):
    """Time to check a barrier's deadlines. Self inbox only."""

    posted_at: float = Field(default_factory=time.time)


class AggregatingAgent(Agent[AggregatorConf]):
    """An agent that aggregates messages based on a correlation ID."""

    TURNS_KEY = "aggregation_turns"

    SENDS_AS = "update_local_state_on_update"
    """The method that sends results, for a route's ``method_name``: a state update's, whatever led to the result."""

    FINISHED_KEY = "aggregation_finished"
    """When each request was answered. Kept only by a barrier with a deadline."""

    def __init__(self):
        self.handled_formats = [MessageConstants.RAW_JSON_FORMAT]

        self.correlation_location = self.config.correlation_location

        # Set the correlation ID path if provided
        self.path: Optional[str] = None
        if self.config.correlation_id_path:
            self.path = self.config.correlation_id_path

        self.collector = self.config.collector
        self.aggregator = self.config.aggregator
        self._route_to_default_topic = True  # Route messages to default topic if no specific routing is defined

        # Track processed correlation IDs to prevent duplicate outputs due to race conditions
        self._processed_correlations: set[str] = set()

        # Correlations whose failing condition was reported: it is evaluated for every result.
        self._failed_correlations: set[str] = set()

        self._timer: Optional[DueTimer] = None  # Created once the agent runs, so that it can be pickled before.
        self._loaded_at: Optional[float] = None
        self._load_threads: set[int] = set()
        self._open_at_load: set[str] = set()

        # Requests that were answered, but whose removal from the saved state couldn't be sent.
        self._not_removed: set[str] = set()
        self._retry_at: Optional[float] = None

        # The sender of state updates, whom a result answers when a tick leads to it.
        self._state_sender: Optional[AgentTag] = None

        # When requests saved before the barrier had a deadline were first seen.
        self._first_seen: Dict[str, float] = {}

    @agent.processor(JsonDict)
    def collect_message(self, ctx: ProcessContext[JsonDict]) -> None:
        """Collects a message using the configured collection strategy."""

        logging.debug("Collecting message ---")

        correlation_id = str(ctx.message.thread[-1])

        if self.path:
            try:
                if self.correlation_location == CorrelationLocation.PAYLOAD:
                    correlation_id = str(JsonUtils.read_from_path(ctx.message.payload, self.path))
                else:
                    correlation_id = str(JsonUtils.read_from_path(ctx.get_context(), self.path))
            except Exception as e:
                logging.warning(f"Failed to extract correlation ID from path '{self.path}': {e}. Using thread ID.")
                correlation_id = str(ctx.message.thread[-1])

        logging.debug(f"Correlation ID: {correlation_id}")

        if self.config.deadline_seconds and self._is_finished(correlation_id, self.get_agent_state() or {}):
            self.logger.info(f"Barrier [{self.name}] dropped a late {ctx.message.format} for {correlation_id}")
            return

        logging.debug(f"Collecting message: {ctx.message.payload}")

        payload_with_format = PayloadWithFormat(
            type=ctx.message.format, data=ctx.message.payload, sender=ctx.message.sender
        )

        # Keep the turn this correlation belongs to, once, beside the collected list rather than in it: the
        # result is sent from a state update, and without this it would carry no trace of the request it answers.
        turns: JsonDict = (self.get_agent_state() or {}).get(self.TURNS_KEY) or {}
        if correlation_id not in turns:
            turn: JsonDict = {
                "session_state": ctx.message.session_state or {},
                "message_history": [entry.model_dump(mode="json") for entry in ctx.message.message_history],
            }
            if self.config.deadline_seconds:
                turn |= {
                    # Under the message's id, so that a result taken before the saved state has loaded adds a time and
                    # doesn't replace the first one.
                    "received": {str(ctx.message.id): time.time()},
                    "thread": list(ctx.message.thread),
                    "origin_guild_stack": [entry.model_dump(mode="json") for entry in ctx.message.origin_guild_stack],
                    "traceparent": ctx.message.traceparent,
                }
            self.update_state(  # type: ignore[no-untyped-call]
                ctx,
                update_format=StateUpdateFormat.JSON_MERGE_PATCH,
                update={correlation_id: turn},
                update_path=self.TURNS_KEY,
            )

        # Use collector to generate state operations
        operations = self.collector.get_state_operations(correlation_id, payload_with_format, ctx.message.id)

        self.update_state(  # type: ignore[no-untyped-call]
            ctx,
            update_format=StateUpdateFormat.JSON_PATCH,
            update={"operations": operations},
            update_path=f'aggregations["{correlation_id}"]',
        )

    def _is_complete(
        self, correlation_id: str, messages: list[JsonDict], state: JsonDict, ctx: ProcessContext[StateUpdateResponse]
    ) -> bool:
        """Whether the condition is met. One that fails isn't, and is reported once per correlation."""
        try:
            return self.aggregator.evaluate(correlation_id, messages)
        except ExpressionError as e:
            if correlation_id in self._failed_correlations:
                return False
            self._failed_correlations.add(correlation_id)

            # Report it as part of the request the results belong to, not of this state update.
            with self._on_behalf_of(self._turn(state, correlation_id), ctx) as context:
                context.report_expression_failure(
                    CONDITION_FAILED, f"The condition of {self.name} failed ({e.kind})", str(e)
                )
            return False

    def _turn(self, state: JsonDict, correlation_id: str) -> JsonDict:
        return (state.get(self.TURNS_KEY) or {}).get(correlation_id) or {}

    @staticmethod
    def _turn_history(turn: JsonDict) -> list[ProcessEntry]:
        return [ProcessEntry.model_validate(entry) for entry in turn.get("message_history", [])]

    @contextmanager
    def _on_behalf_of(self, turn: JsonDict, ctx: ProcessContext) -> Iterator[ProcessContext]:
        """A context of the request's own: its session, history, thread, trace and way back to another guild."""
        update: Dict[str, Any] = {
            "session_state": turn.get("session_state") or {},
            "message_history": self._turn_history(turn),
        }
        if self.config.deadline_seconds:
            # What led here may be a tick or another request's result. To a route, it is always a state update.
            update |= {
                "thread": list(turn.get("thread") or [ctx.message.id]),
                "origin_guild_stack": [GuildStackEntry.model_validate(e) for e in turn.get("origin_guild_stack") or []],
                "traceparent": turn.get("traceparent"),
                "routing_slip": self.guild_spec.routes.model_copy(deep=True),
                "sender": self._state_sender or ctx.message.sender,
                "format": get_qualified_class_name(StateUpdateResponse),
                "topics": GuildTopics.STATE_TOPIC,
                "topic_published_to": GuildTopics.STATE_TOPIC,
            }
        context = self._make_process_context(
            ctx.message.model_copy(update=update),
            self.SENDS_AS,
            JsonDict,  # type: ignore[arg-type]
            ProcessorHelper.get_on_send_fixtures(self.__class__),
            ProcessorHelper.get_on_error_fixtures(self.__class__),
            ProcessorHelper.get_message_mod_fixtures(self.__class__),
        )
        # They trace what is sent.
        ProcessorHelper.execute_before_fixtures(self, context)
        try:
            yield context
        finally:
            ProcessorHelper.execute_after_fixtures(self, context)

    def on_state_updated(self, state: JsonDict, ctx: ProcessContext[StateUpdateResponse]) -> None:
        """
        Handle state updates. Override from StateRefresherMixin.
        This method is called whenever the agent's state is updated.
        """
        payload = ctx.payload
        if isinstance(payload, (StateUpdateResponse, StateFetchResponse)):
            if payload.state_owner != StateOwner.AGENT or payload.agent_id != self.id:
                return
        if isinstance(payload, StateFetchResponse) and (payload.state_path or not payload.is_latest):
            return

        logging.debug(f"Aggregation State updated: {state}")

        if not self.config.deadline_seconds:
            self._answer_requests(state, ctx)
            return

        self._state_sender = ctx.message.sender
        if self._loaded_at is None:
            # After a restart a broker can deliver old state updates again, so only the state asked for now counts.
            if not isinstance(payload, StateFetchResponse) or ctx.message.thread[-1] not in self._load_threads:
                return
            self._loaded_at = time.time()
            self._open_at_load = set(state.get("aggregations") or {})
        self._check_requests(state, ctx)

    def _answer_requests(self, state: JsonDict, ctx: ProcessContext) -> None:
        """Send the result of each request whose condition is met, or whose deadline has passed."""
        aggregations: Dict[str, JsonDict] = state.get("aggregations", {})  # type: ignore
        for correlation_id, correlation_state in aggregations.items():
            if correlation_id in self._not_removed:
                self._remove(correlation_id, state, ctx)
                continue

            # Skip if already processed (prevents duplicate outputs due to race conditions)
            if correlation_id in self._processed_correlations:
                continue

            if self.config.deadline_seconds and self._is_finished(correlation_id, state):
                # Answered before a restart. This late result was saved before the state had loaded.
                self._processed_correlations.add(correlation_id)
                self._remove(correlation_id, state, ctx)
                continue

            # Use collector to extract messages for evaluation (handles both list and dict states)
            messages = self.collector.get_messages(correlation_state)
            if not messages:
                continue

            complete = self._is_complete(correlation_id, messages, state, ctx)
            if not complete:
                due = self._due(correlation_id, state)
                if due is None or time.time() < due:
                    continue

            # Mark as processed before sending to prevent duplicate outputs
            self._processed_correlations.add(correlation_id)
            if not self._send_result(correlation_id, messages, complete, state, ctx):
                self._processed_correlations.discard(correlation_id)
                continue

            # Clean up completed aggregation from state
            # Note: We keep correlation_id in _processed_correlations to prevent duplicate
            # sends during the race window between send and state cleanup completion
            self._remove(correlation_id, state, ctx)

    def _send_result(
        self, correlation_id: str, messages: list[JsonDict], complete: bool, state: JsonDict, ctx: ProcessContext
    ) -> bool:
        """Whether the result was sent. One that wasn't is tried again, if the barrier has a deadline."""
        logging.info(
            f"Aggregation {'complete' if complete else 'past its deadline'} for correlation_id={correlation_id}, "
            f"message_count={len(messages)}"
        )
        aggregated_messages = AggregatedMessages(
            correlation_id=correlation_id,
            messages=[PayloadWithFormat.model_validate(m) for m in messages],
            complete=complete,
        )
        turn = self._turn(state, correlation_id)

        if not self.config.deadline_seconds:
            # Send as part of the turn the collected messages belong to.
            ctx.message.message_history = self._turn_history(turn)
            if turn.get("session_state"):
                ctx.update_context(turn["session_state"])
            self._keep_correlation(correlation_id, ctx)
            ctx.send(payload=aggregated_messages)
            return True

        with self._on_behalf_of(turn, ctx) as context:
            self._keep_correlation(correlation_id, context)
            try:
                context.send(payload=aggregated_messages)
            except Exception:
                self.logger.exception(f"Barrier [{self.name}] could not send the result of {correlation_id}")
                if not context.sent_messages:
                    self._retry_at = time.time() + RETRY_SECONDS
                    return False
        return True

    def _keep_correlation(self, correlation_id: str, ctx: ProcessContext) -> None:
        """Put the correlation id back where the collected messages had it."""
        if self.correlation_location != CorrelationLocation.SESSION:
            return
        if not self.path:
            self.path = "correlation_id"
        context: JsonDict = {}
        JsonUtils.update_at_path(context, self.path, correlation_id)
        ctx.update_context(context)

    def _remove(self, correlation_id: str, state: JsonDict, ctx: ProcessContext) -> None:
        """Remove a request from the saved state, in one update with the record that it was answered."""
        update: JsonDict = {"aggregations": {correlation_id: None}, self.TURNS_KEY: {correlation_id: None}}
        if self.config.deadline_seconds:
            update[self.FINISHED_KEY] = self._finished_update(correlation_id, state)
        try:
            self.update_state(  # type: ignore[no-untyped-call]
                ctx, update_format=StateUpdateFormat.JSON_MERGE_PATCH, update=update
            )
            self._not_removed.discard(correlation_id)
        except Exception:
            if not self.config.deadline_seconds:
                raise
            self.logger.exception(f"Barrier [{self.name}] could not remove {correlation_id} from its state")
            self._not_removed.add(correlation_id)
            self._retry_at = time.time() + RETRY_SECONDS

    # -- the deadline -----------------------------------------------------------------------------

    def _is_finished(self, correlation_id: str, state: JsonDict) -> bool:
        return correlation_id in self._processed_correlations or correlation_id in (state.get(self.FINISHED_KEY) or {})

    def _finished_update(self, correlation_id: str, state: JsonDict) -> JsonDict:
        """Records that a request was answered, and forgets the oldest ones."""
        now = time.time()
        finished: Dict[str, float] = state.get(self.FINISHED_KEY) or {}  # type: ignore
        newest_first = sorted(finished, key=lambda key: finished[key], reverse=True)
        old = [
            key
            for place, key in enumerate(newest_first)
            if key != correlation_id
            and (place >= FINISHED_LIMIT - 1 or now - finished[key] >= FINISHED_RETENTION_SECONDS)
        ]
        self._processed_correlations.difference_update(old)
        self._failed_correlations.difference_update([correlation_id, *old])
        self._first_seen.pop(correlation_id, None)
        self._open_at_load.discard(correlation_id)
        return {key: None for key in old} | {correlation_id: finished.get(correlation_id, now)}

    def _due(self, correlation_id: str, state: JsonDict) -> Optional[float]:
        """When the request's deadline passes."""
        if not self.config.deadline_seconds:
            return None
        received: Dict[str, float] = self._turn(state, correlation_id).get("received") or {}  # type: ignore
        started = min(received.values()) if received else self._first_seen.setdefault(correlation_id, time.time())
        due = started + self.config.deadline_seconds
        if correlation_id in self._open_at_load and self._loaded_at is not None:
            due = max(due, self._loaded_at + RESTART_GRACE_SECONDS)
        return due

    def _check_requests(self, state: JsonDict, ctx: ProcessContext) -> None:
        self._retry_at = None
        try:
            self._answer_requests(state, ctx)
        except Exception:
            # Whatever went wrong, the other requests still have their deadlines.
            self.logger.exception(f"Barrier [{self.name}] could not check its requests")
            self._retry_at = time.time() + RETRY_SECONDS
        waiting = [
            due
            for correlation_id, collected in (state.get("aggregations") or {}).items()  # type: ignore
            if self.collector.get_messages(collected)
            and not self._is_finished(correlation_id, state)
            and (due := self._due(correlation_id, state)) is not None
        ]
        if self._retry_at is not None:
            # A request that is due but couldn't be answered waits for the retry too.
            waiting = [max(due, self._retry_at) for due in waiting] + [self._retry_at]
        self._set_timer(min(waiting, default=None))

    def _set_timer(self, due: Optional[float]) -> None:
        """Keep one timer. It posts a tick to the barrier's own inbox, so that the work is done in its message
        handling."""
        if self._timer is None:
            self._timer = DueTimer(self._post_tick)
        self._timer.set(due)

    def _post_tick(self) -> None:
        try:
            self._send_to_self(BarrierTick())
        except Exception:
            self.logger.exception(f"Barrier [{self.name}] could not post its tick")
            self._set_timer(time.time() + RETRY_SECONDS)

    @agent.processor(
        agent.SelfReadyNotification,
        predicate=lambda self, msg: msg.sender.id == self.id and msg.topic_published_to == self._self_inbox,
        handle_essential=True,
    )
    def load_saved_requests(self, ctx: ProcessContext[agent.SelfReadyNotification]) -> None:
        """Ask for the saved state, to wait again for the requests that were open before a restart."""
        if self.config.deadline_seconds and self._loaded_at is None:
            self._load_state(ctx)

    def _load_state(self, ctx: ProcessContext) -> None:
        self._load_threads.add(ctx.message.thread[-1])
        try:
            self.request_state(ctx)  # type: ignore[no-untyped-call]
        except Exception:
            self.logger.exception(f"Barrier [{self.name}] could not ask for its saved state")
        self._set_timer(time.time() + RETRY_SECONDS)

    @agent.processor(
        BarrierTick,
        predicate=lambda self, msg: msg.sender.id == self.id and msg.topic_published_to == self._self_inbox,
        handle_essential=True,
    )
    def check_deadlines(self, ctx: ProcessContext[BarrierTick]) -> None:
        if self._loaded_at is None:
            self._load_state(ctx)
        else:
            self._check_requests(self.get_agent_state() or {}, ctx)

    def on_shutdown(self) -> None:
        if self._timer is not None:
            self._timer.stop()
        super().on_shutdown()
