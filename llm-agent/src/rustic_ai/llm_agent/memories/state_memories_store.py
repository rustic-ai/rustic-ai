import time
from typing import ClassVar, Dict, List, Literal, Optional

from pydantic import PrivateAttr, TypeAdapter

from rustic_ai.core.guild.agent import Agent, ProcessContext
from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    DiscriminatedLLMMessage,
    LLMMessage,
    SystemMessage,
)
from rustic_ai.core.guild.agent_ext.mixins.state_refresher import StateRefresherMixin
from rustic_ai.core.state.models import StateUpdateFormat
from rustic_ai.core.utils.json_utils import JsonDict
from rustic_ai.llm_agent.memories.memories_store import MemoriesStore

_MESSAGE = TypeAdapter(DiscriminatedLLMMessage)


class StateBackedMemoriesStore(MemoriesStore):
    """
    Keeps the agent's last `memory_size` messages in its agent state, so they survive a restart.

    Messages are stored as `{"memories": {key: message}}`, where keys are zero-padded nanosecond
    timestamps that sort in the order the messages were remembered. Each write is a JSON merge
    patch that adds the new keys and nulls the ones trimmed: it needs no `memories` key to exist,
    and it never overwrites memories this agent hasn't loaded yet (after a restart, say).

    The agent's copy of its state is updated only when the state manager answers, so writes the
    state doesn't show yet are kept here and applied on recall. System messages aren't stored:
    the agent adds its system prompt to every request.
    """

    memory_type: Literal["state_backed"] = "state_backed"
    memory_size: int = 12

    # Tells the agent to load its state as soon as it starts (LLMAgent.load_state_when_ready).
    loads_agent_state: ClassVar[bool] = True

    # Writes the agent's state may not show yet: a message, or None for a key being removed.
    _pending: Dict[str, Optional[JsonDict]] = PrivateAttr(default_factory=dict)
    _last_key: int = PrivateAttr(default=0)
    _state_requested: bool = PrivateAttr(default=False)

    def _next_key(self) -> str:
        # Strictly increasing within this process; a restart starts later in time.
        self._last_key = max(time.time_ns(), self._last_key + 1)
        return f"{self._last_key:020d}"

    def _memories(self, agent: Agent) -> Dict[str, JsonDict]:
        """The stored memories with this store's unconfirmed writes applied, oldest first."""
        stored = agent.get_agent_state().get("memories")
        memories: Dict[str, JsonDict] = dict(stored) if isinstance(stored, dict) else {}

        for key, value in list(self._pending.items()):
            if value is None:
                if key not in memories:
                    del self._pending[key]  # the state shows the removal
                memories.pop(key, None)
            else:
                if key in memories:
                    del self._pending[key]  # the state shows the write
                memories[key] = value

        return dict(sorted(memories.items()))

    def remember(self, agent: Agent, ctx: ProcessContext, message: LLMMessage) -> None:
        self.remember_many(agent, ctx, [message])

    def remember_many(self, agent: Agent, ctx: ProcessContext, messages: List[LLMMessage]) -> None:
        if not isinstance(agent, StateRefresherMixin):
            return

        added = {
            self._next_key(): message.model_dump(mode="json")
            for message in messages
            if not isinstance(message, SystemMessage)
        }
        if not added:
            return

        memories = self._memories(agent)
        memories.update(added)
        trimmed = list(memories)[: max(len(memories) - self.memory_size, 0)]

        update: Dict[str, Optional[JsonDict]] = {key: None for key in trimmed if key not in added}
        update.update({key: value for key, value in added.items() if key not in trimmed})
        if not update:
            return

        self._pending.update(update)
        agent.update_state(
            ctx,
            update_format=StateUpdateFormat.JSON_MERGE_PATCH,
            update={"memories": update},
        )

    def recall(self, agent: Agent, ctx: ProcessContext, context: List[LLMMessage]) -> List[LLMMessage]:
        if not isinstance(agent, StateRefresherMixin):
            return []

        if agent._agent_state_version < 0 and not self._state_requested:
            # The agent hasn't loaded its state: ask for it, for the next request.
            self._state_requested = True
            agent.request_state(ctx)

        memories = list(self._memories(agent).values())[-self.memory_size :]
        return [_MESSAGE.validate_python(memory) for memory in memories]
