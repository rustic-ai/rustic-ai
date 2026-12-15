"""
Conversation history from the message chain, rendered from the agent's point of view.

`enrich_with_history` puts the messages that led to the current one in its
context: for each hop, the message the agent there received. This store turns
them into chat turns by who sent them. A message this agent sent is its own
turn (assistant); anything else, from the user, another agent or a tool, is
input to it (a user turn named after its sender). A typed message of one of
this agent's tools becomes the tool call it was made from, and the message
that answered it becomes the call's result.
"""

import json
import re
from typing import Any, Literal, Optional

from rustic_ai.core import Message
from rustic_ai.core.guild.agent import Agent, ProcessContext
from rustic_ai.core.guild.agent_ext.depends.llm.llm import LLM
from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    ArrayOfContentParts,
    AssistantMessage,
    ChatCompletionMessageToolCall,
    ChatCompletionRequest,
    ChatCompletionResponse,
    FunctionCall,
    LLMMessage,
    SystemMessage,
    TextContentPart,
    ToolMessage,
    ToolType,
    UserMessage,
)
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.llm_agent.memories.memories_store import MemoriesStore

# The gateway's envelope around a message the user sent. The user proxy
# forwards what it holds, so the envelope itself is never a turn.
USER_MESSAGE_WRAPPER = get_qualified_class_name(Message)

_REQUEST_FORMAT = get_qualified_class_name(ChatCompletionRequest)
_RESPONSE_FORMAT = get_qualified_class_name(ChatCompletionResponse)

# OpenAI refuses a `name` with whitespace or any of <|\/>, or longer than 64.
_NAME_UNSAFE = re.compile(r"[\s<|\\/>]+")


def safe_name(name: Optional[str]) -> Optional[str]:
    """A participant name every provider accepts, or None."""
    if not name:
        return None
    cleaned = _NAME_UNSAFE.sub("_", name.strip()).strip("_")[:64]
    return cleaned or None


def call_id_for(message_id: int) -> str:
    """The tool-call id for a typed tool message; a route that rebuilds the call uses the same."""
    return f"call_{message_id}"


class _Pending:
    """A tool call made from this agent's tool message, waiting for its result."""

    def __init__(self, call_id: str, message_id: int):
        self.call_id = call_id
        self.message_id = message_id


class HistoryBasedMemoriesStore(MemoriesStore):
    memory_type: Literal["history_based"] = "history_based"
    text_only: bool = True
    """Keep only the text of recalled user turns, and drop those with none."""
    since_user_message: bool = False
    """Recall from the user's latest message on, leaving out earlier conversations in the chain."""
    merge_consecutive: bool = False
    """Join consecutive user turns into one, for chat templates that require alternating roles."""

    def remember(self, agent: Agent, ctx: ProcessContext, message: LLMMessage) -> None:
        # The chain is the memory; nothing is stored.
        pass

    # ------------------------------------------------------------------
    # Entry points
    # ------------------------------------------------------------------

    def recall(self, agent: Agent, ctx: ProcessContext, context: list[LLMMessage]) -> list[LLMMessage]:
        turns, _ = self._recalled_turns(agent, ctx, context)
        return self._valid(turns)

    def preprocess(
        self,
        agent: Agent,
        ctx: ProcessContext,
        request: ChatCompletionRequest,
        llm: LLM,
    ) -> ChatCompletionRequest:
        messages = list(request.messages or [])
        lead = 0
        while lead < len(messages) and isinstance(messages[lead], SystemMessage):
            lead += 1
        system, current = messages[:lead], messages[lead:]

        turns, pending = self._recalled_turns(agent, ctx, current)
        current = self._current_turns(ctx, current, pending)

        combined = self._valid(turns + current)
        if self.merge_consecutive:
            combined = self._merged(combined)
        return request.model_copy(update={"messages": system + combined})

    # ------------------------------------------------------------------
    # Reading the chain
    # ------------------------------------------------------------------

    def _history(self, ctx: Any) -> list[Message]:
        entries = ctx.get_context().get("enriched_history", []) or []
        history = []
        for entry in entries:
            try:
                history.append(Message.from_json(entry))
            except Exception:
                continue
        # Chain order: where each message stands among the hops of the message
        # being answered. Ids don't give it: two messages sent in the same
        # millisecond by different agents sort by machine id, not by time.
        hops = getattr(getattr(ctx, "message", None), "message_history", None) or []
        position = {entry.origin: i for i, entry in enumerate(hops)}
        ranked = sorted(enumerate(history), key=lambda pair: (position.get(pair[1].id, len(hops)), pair[0]))
        history = [message for _, message in ranked]

        if self.since_user_message:
            starts = [i for i, message in enumerate(history) if message.format == USER_MESSAGE_WRAPPER]
            if starts:
                history = history[starts[-1] :]
        return history

    @staticmethod
    def _own_id(agent: Optional[Agent]) -> Optional[str]:
        return getattr(agent, "id", None) if agent is not None else None

    @staticmethod
    def _tool_names(agent: Optional[Agent]) -> dict[str, str]:
        """Message format → tool name for this agent's tools; a format two tools share is left out."""
        config = getattr(agent, "config", None) if agent is not None else None
        if config is None:
            return {}
        wrappers = getattr(config, "llm_request_wrappers", None) or []
        toolsets = [getattr(wrapper, "toolset", None) for wrapper in wrappers]
        toolsets.append(getattr(config, "toolset", None))
        names: dict[str, set[str]] = {}
        for toolset in toolsets:
            get_specs = getattr(toolset, "get_toolspecs", None)
            if not callable(get_specs):
                continue
            for spec in get_specs():
                names.setdefault(get_qualified_class_name(spec.parameter_class), set()).add(spec.name)
        return {fmt: next(iter(found)) for fmt, found in names.items() if len(found) == 1}

    @staticmethod
    def _request(message: Message) -> Optional[ChatCompletionRequest]:
        try:
            return ChatCompletionRequest.model_validate(message.payload)
        except Exception:
            return None

    @staticmethod
    def _response_message(message: Message) -> Optional[AssistantMessage]:
        try:
            response = ChatCompletionResponse.model_validate(message.payload)
        except Exception:
            return None
        return response.choices[0].message if response.choices else None

    @classmethod
    def _explicit_call_ids(cls, history: list[Message], current: list[LLMMessage]) -> set[str]:
        """Ids of tool calls a route already rebuilt in a request, recalled or current."""
        ids: set[str] = set()

        def collect(messages):
            for message in messages:
                for call in getattr(message, "tool_calls", None) or []:
                    ids.add(call.id)
                if isinstance(message, ToolMessage):
                    ids.add(message.tool_call_id)

        for message in history:
            if message.format == _REQUEST_FORMAT:
                request = cls._request(message)
                if request is not None:
                    collect(request.messages)
        collect(current)
        return ids

    @staticmethod
    def _answers(message: Any, pending: Optional[_Pending]) -> bool:
        """Whether this message replies to the pending tool call: its last hop received the tool message."""
        history = getattr(message, "message_history", None)
        if pending is None or not history:
            return False
        return history[-1].origin == pending.message_id

    def _recalled_turns(
        self, agent: Optional[Agent], ctx: ProcessContext, current: list[LLMMessage]
    ) -> tuple[list[LLMMessage], Optional[_Pending]]:
        own_id = self._own_id(agent)
        tool_names = self._tool_names(agent)
        history = self._history(ctx)
        explicit = self._explicit_call_ids(history, current)

        # A copy made on someone's behalf stands for the original, and is theirs.
        forwarded = {message.forward_header.origin_message_id for message in history if message.forward_header}
        current_forward = getattr(getattr(ctx, "message", None), "forward_header", None)
        if current_forward:
            forwarded.add(current_forward.origin_message_id)

        turns: list[LLMMessage] = []
        pending: Optional[_Pending] = None
        for message in history:
            if message.format == USER_MESSAGE_WRAPPER or message.id in forwarded:
                continue
            author = _author(message)
            author_id = getattr(author, "id", None)
            author_name = getattr(author, "name", None) or author_id
            own = own_id is not None and author_id == own_id

            if own and message.format in tool_names:
                call_id = call_id_for(message.id)
                if call_id in explicit:
                    continue
                call = ChatCompletionMessageToolCall(
                    id=call_id,
                    type=ToolType.function,
                    function=FunctionCall(name=tool_names[message.format], arguments=json.dumps(message.payload)),
                )
                turns.append(AssistantMessage(content=None, tool_calls=[call]))
                pending = _Pending(call_id, message.id)
                continue

            if not own and pending is not None and self._answers(message, pending):
                turns.extend(self._as_tool_result(message, pending))
                pending = None
                continue

            turns.extend(self._as_turns(message, own, own_id, author_name))
        return turns, pending

    def _as_turns(
        self, message: Message, own: bool, own_id: Optional[str], author_name: Optional[str]
    ) -> list[LLMMessage]:
        if message.format == _REQUEST_FORMAT:
            request = self._request(message)
            if request is None:
                return []
            turns: list[LLMMessage] = []
            for item in request.messages:
                if isinstance(item, SystemMessage):
                    continue
                if isinstance(item, UserMessage):
                    if own:
                        turns.append(AssistantMessage(content=_text(item.content)))
                    else:
                        turns.append(self._user_turn(item, author_name))
                else:
                    turns.append(item)
            return turns

        if message.format == _RESPONSE_FORMAT:
            reply = self._response_message(message)
            if reply is None:
                return []
            if own:
                return [AssistantMessage(content=reply.content or None, tool_calls=reply.tool_calls)]
            if own_id is None:
                # No agent to compare with: replies stay assistant turns, named after who said them.
                return [AssistantMessage(content=reply.content or None, name=safe_name(reply.name or author_name))]
            if not reply.content:
                return []
            return [UserMessage(content=reply.content, name=safe_name(reply.name or author_name))]

        text = _payload_text(message.payload)
        if text is None:
            return []
        if own:
            return [AssistantMessage(content=text)]
        return [UserMessage(content=text, name=safe_name(author_name))]

    def _as_tool_result(self, message: Message, pending: _Pending) -> list[LLMMessage]:
        """The reply to a tool call: its text, or its payload as JSON. A request's later messages follow it."""
        sender = message.sender
        sender_name = (sender.name or sender.id) if sender is not None else None
        rest: list[LLMMessage] = []
        if message.format == _REQUEST_FORMAT:
            request = self._request(message)
            items = [m for m in (request.messages if request else []) if not isinstance(m, SystemMessage)]
            first = next((i for i, m in enumerate(items) if isinstance(m, UserMessage)), None)
            if first is None:
                return items
            content = _text(items[first].content)
            rest = items[first + 1 :]
        elif message.format == _RESPONSE_FORMAT:
            reply = self._response_message(message)
            content = (reply.content if reply else None) or json.dumps(message.payload)
        else:
            content = _payload_text(message.payload) or json.dumps(message.payload)
        result: list[LLMMessage] = [ToolMessage(content=content, tool_call_id=pending.call_id)]
        return result + [self._user_turn(m, sender_name) if isinstance(m, UserMessage) else m for m in rest]

    def _current_turns(
        self, ctx: ProcessContext, current: list[LLMMessage], pending: Optional[_Pending]
    ) -> list[LLMMessage]:
        """
        The request being answered: named after its sender, or the result of the pending call. A request forwarded
        on someone's behalf, such as one a scope agent's route passes on, is theirs.
        """
        message = getattr(ctx, "message", None)
        sender = _author(message)
        sender_name = (sender.name or sender.id) if sender is not None else None

        if pending is not None and self._answers(message, pending):
            first = next((i for i, m in enumerate(current) if isinstance(m, UserMessage)), None)
            if first is not None:
                result = ToolMessage(content=_text(current[first].content), tool_call_id=pending.call_id)
                current = current[:first] + [result] + current[first + 1 :]

        return [self._user_turn(m, sender_name) if isinstance(m, UserMessage) else m for m in current]

    @staticmethod
    def _user_turn(message: UserMessage, sender_name: Optional[str]) -> UserMessage:
        """A user turn keeps the name it has, or takes its sender's; either way one providers accept."""
        name = safe_name(message.name or sender_name)
        return message if name == message.name else message.model_copy(update={"name": name})

    # ------------------------------------------------------------------
    # Keeping the request valid
    # ------------------------------------------------------------------

    def _valid(self, messages: list[LLMMessage]) -> list[LLMMessage]:
        """
        Turns every provider accepts: assistant turns hold text only; each
        tool call is answered by a tool message right after it, and each tool
        message answers one; empty turns are dropped.
        """
        out: list[LLMMessage] = []
        i = 0
        while i < len(messages):
            message = messages[i]
            if isinstance(message, AssistantMessage):
                results: list[ToolMessage] = []
                j = i + 1
                while j < len(messages) and isinstance(messages[j], ToolMessage):
                    results.append(messages[j])  # type: ignore[arg-type]
                    j += 1
                answered = {result.tool_call_id for result in results}
                calls = [call for call in message.tool_calls or [] if call.id in answered]
                kept = {call.id for call in calls}
                content = _text(message.content) or None
                if content or calls:
                    out.append(AssistantMessage(content=content, tool_calls=calls or None, name=message.name))
                    out.extend(result for result in results if result.tool_call_id in kept)
                i = j
                continue
            if isinstance(message, ToolMessage):
                i += 1  # it answers no call right before it
                continue
            if isinstance(message, UserMessage) and self.text_only:
                text_message = _text_only(message)
                if text_message is not None:
                    out.append(text_message)
                i += 1
                continue
            out.append(message)
            i += 1
        return out

    @staticmethod
    def _merged(messages: list[LLMMessage]) -> list[LLMMessage]:
        """Consecutive user turns as one, each part headed by its speaker when speakers differ."""
        out: list[LLMMessage] = []
        run: list[UserMessage] = []

        def flush():
            if len(run) == 1:
                out.append(run[0])
            elif run:
                same = len({m.name for m in run}) == 1
                parts = [_text(m.content) if same or not m.name else f"{m.name}: {_text(m.content)}" for m in run]
                out.append(UserMessage(content="\n\n".join(parts), name=run[0].name if same else None))
            run.clear()

        for message in messages:
            if isinstance(message, UserMessage):
                run.append(message)
            else:
                flush()
                out.append(message)
        flush()
        return out

    def _filter_text_messages(self, messages):
        """Keep each message's text parts; drop messages with no text."""
        kept = []
        for message in messages:
            if isinstance(message.content, str):
                kept.append(message)
            elif isinstance(message.content, ArrayOfContentParts):
                text_parts = [part for part in message.content.root if isinstance(part, TextContentPart)]
                if text_parts:
                    kept.append(message.model_copy(update={"content": ArrayOfContentParts(root=text_parts)}))
        return kept


def _author(message: Any) -> Any:
    """Who a message speaks for: the one a forward was made on behalf of, else its sender."""
    forward_header = getattr(message, "forward_header", None)
    return forward_header.on_behalf_of if forward_header else getattr(message, "sender", None)


def _text(content: Any) -> str:
    """The text of a message's content: a string, or its text parts joined."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, ArrayOfContentParts):
        return "\n".join(part.text for part in content.root if isinstance(part, TextContentPart))
    return str(content)


def _text_only(message: UserMessage) -> Optional[UserMessage]:
    if isinstance(message.content, str):
        return message if message.content else None
    if isinstance(message.content, ArrayOfContentParts):
        parts = [part for part in message.content.root if isinstance(part, TextContentPart)]
        if not parts:
            return None
        if len(parts) == len(message.content.root):
            return message
        return message.model_copy(update={"content": ArrayOfContentParts(root=parts)})
    return message


def _payload_text(payload: Any) -> Optional[str]:
    """The text a message carries in a `text` field, such as TextFormat's."""
    if isinstance(payload, dict):
        text = payload.get("text")
        if isinstance(text, str) and text:
            return text
    return None
