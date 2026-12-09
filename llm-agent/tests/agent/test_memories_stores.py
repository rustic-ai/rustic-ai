from collections import deque

from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    ArrayOfContentParts,
    AssistantMessage,
    ChatCompletionRequest,
    TextContentPart,
    UserMessage,
)
from rustic_ai.core.guild.agent_ext.mixins.state_refresher import StateRefresherMixin
from rustic_ai.llm_agent.memories.history_memories_store import (
    HistoryBasedMemoriesStore,
)
from rustic_ai.llm_agent.memories.queue_memories_store import (
    QueueBasedMemoriesStore,
)
from rustic_ai.llm_agent.memories.state_memories_store import (
    StateBackedMemoriesStore,
)


class FakeLLMMessage:
    """Minimal stand-in for LLMMessage that supports model_dump and content field."""

    def __init__(self, role: str, content):
        self.role = role
        self.content = content

    def model_dump(self):
        return {"role": self.role, "content": self.content}


class DummyCtx:
    def __init__(self, context_dict=None, message=None):
        self._context = context_dict or {}
        self.message = message

    def get_context(self):
        return self._context


class DummyAgent(StateRefresherMixin):
    """An Agent that supports the minimal API used by StateBackedMemoriesStore."""

    def __init__(self, state=None):
        self._state = state or {}

    def update_state(self, ctx, update_format, update, update_path="/"):
        # jsonpatch.JsonPatch.apply returns a new dict when in_place=False
        new_state = update.apply(self._state, in_place=False)
        self._state.clear()
        self._state.update(new_state)

    def get_agent_state(self):
        return self._state


# ------------------------------
# QueueBasedMemoriesStore tests
# ------------------------------


def test_queue_based_memories_store_fifo_and_maxlen():
    store = QueueBasedMemoriesStore(memory_size=2)

    # Append more than maxlen to ensure older items are dropped
    store.remember(agent=None, ctx=None, message="m1")
    store.remember(agent=None, ctx=None, message="m2")
    store.remember(agent=None, ctx=None, message="m3")

    recalled = store.recall(agent=None, ctx=None, context=[])
    assert recalled == ["m2", "m3"]


def test_queue_based_memories_store_recall_returns_copy():
    store = QueueBasedMemoriesStore(memory_size=3)
    store.remember(None, None, "a")
    store.remember(None, None, "b")

    recalled1 = store.recall(None, None, [])
    # Mutating the returned list should not affect internal queue
    recalled1.append("c")

    recalled2 = store.recall(None, None, [])
    assert recalled2 == ["a", "b"]


# --------------------------------
# StateBackedMemoriesStore tests
# --------------------------------


def test_state_backed_memories_store_updates_agent_state():
    agent = DummyAgent({"memories": []})
    store = StateBackedMemoriesStore(memory_size=2)

    # Initialize the underlying deque (the implementation doesn't do this itself)
    store._memory = deque(maxlen=store.memory_size)

    m1 = FakeLLMMessage("user", "hi")
    m2 = FakeLLMMessage("assistant", "hello")

    store.remember(agent, DummyCtx(), m1)
    store.remember(agent, DummyCtx(), m2)

    assert agent.get_agent_state()["memories"] == [m1.model_dump(), m2.model_dump()]

    # Ensure maxlen behavior is respected via the internal deque
    m3 = FakeLLMMessage("user", "again")
    store.remember(agent, DummyCtx(), m3)
    assert agent.get_agent_state()["memories"] == [m2.model_dump(), m3.model_dump()]


def test_state_backed_memories_store_recall_reads_from_state():
    existing = [
        FakeLLMMessage("user", "x").model_dump(),
        FakeLLMMessage("assistant", "y").model_dump(),
    ]
    agent = DummyAgent({"memories": existing.copy()})

    store = StateBackedMemoriesStore(memory_size=5)
    # internal _memory is irrelevant here; recall should overwrite from agent state
    store._memory = deque(maxlen=store.memory_size)

    recalled = store.recall(agent, DummyCtx(), context=[])
    assert recalled == existing


# HistoryBasedMemoriesStore: see test_history_memories_store.py.


def test_guild_state_memories_rehydrate_typed_messages_without_mutating_state():
    from rustic_ai.llm_agent.memories.guild_state_memories_store import (
        GuildStateBackedMemoriesStore,
    )

    class GuildAgent(DummyAgent):
        def get_guild_state(self):
            return self._state

    stored = [{"role": "assistant", "content": "Harbor budget is 42000"}]
    agent = GuildAgent({"memories": stored})
    recalled = GuildStateBackedMemoriesStore().recall(agent, DummyCtx(), [])
    assert isinstance(recalled[0], AssistantMessage)
    prompt = ChatCompletionRequest(messages=recalled)
    assert prompt.model_dump()["messages"][0]["content"] == "Harbor budget is 42000"
    recalled[0].content = "changed"
    assert stored[0]["content"] == "Harbor budget is 42000"


def test_history_text_filter_drops_every_file_part_and_keeps_each_message_once():
    from rustic_ai.core.guild.agent_ext.depends.llm.models import (
        FileContentPart,
        FileUrl,
    )

    files = [FileContentPart(file_url=FileUrl(url=f"file:///f{i}.txt", name=f"f{i}.txt")) for i in range(3)]
    original = UserMessage(content=ArrayOfContentParts(root=[TextContentPart(text="Read these"), *files]))
    only_files = UserMessage(content=ArrayOfContentParts(root=list(files)))

    filtered = HistoryBasedMemoriesStore(text_only=True)._filter_text_messages([original, only_files])

    assert len(filtered) == 1
    assert filtered[0].content.root == [TextContentPart(text="Read these")]
    # The input message is left as it was.
    assert len(original.content.root) == 4
