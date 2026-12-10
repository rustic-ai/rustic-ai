import json_merge_patch

from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    ArrayOfContentParts,
    AssistantMessage,
    ChatCompletionRequest,
    SystemMessage,
    TextContentPart,
    UserMessage,
)
from rustic_ai.core.guild.agent_ext.mixins.state_refresher import StateRefresherMixin
from rustic_ai.core.state.models import StateUpdateFormat
from rustic_ai.llm_agent.memories.history_memories_store import (
    HistoryBasedMemoriesStore,
)
from rustic_ai.llm_agent.memories.queue_memories_store import (
    QueueBasedMemoriesStore,
)
from rustic_ai.llm_agent.memories.state_memories_store import (
    StateBackedMemoriesStore,
)


class DummyCtx:
    def __init__(self, context_dict=None, message=None):
        self._context = context_dict or {}
        self.message = message

    def get_context(self):
        return self._context


class DummyAgent(StateRefresherMixin):
    def __init__(self, state=None):
        self._state = state or {}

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


class StateAgent(StateRefresherMixin):
    """Applies each update as the state manager does; with confirm=False, holds them back."""

    id, guild_id = "agent", "guild"

    def __init__(self, state=None, confirm=True):
        self._state = state or {}
        self._agent_state_version = 0 if state is not None else -1
        self.confirm = confirm
        self.held = []
        self.state_requests = 0

    def update_state(self, ctx, update_format, update, update_path=None):
        assert update_format == StateUpdateFormat.JSON_MERGE_PATCH and update_path is None
        self.held.append(update)
        if self.confirm:
            self.release()

    def release(self):
        for update in self.held:
            self._state = json_merge_patch.merge(self._state, update)
        self.held.clear()
        self._agent_state_version = max(self._agent_state_version, 0) + 1

    def request_state(self, ctx):
        self.state_requests += 1

    def get_agent_state(self):
        return self._state


def contents(messages):
    return [m.content for m in messages]


def test_state_backed_store_writes_to_a_fresh_state_and_recalls_typed_messages():
    agent = StateAgent({})
    store = StateBackedMemoriesStore(memory_size=12)
    store.remember_many(agent, DummyCtx(), [SystemMessage(content="prompt"), UserMessage(content="hi")])
    store.remember(agent, DummyCtx(), AssistantMessage(content="hello"))

    # The system prompt isn't stored; keys sort in the order remembered.
    stored = agent.get_agent_state()["memories"]
    assert [m["content"] for _, m in sorted(stored.items())] == ["hi", "hello"]

    recalled = store.recall(agent, DummyCtx(), [])
    assert [type(m) for m in recalled] == [UserMessage, AssistantMessage]
    assert contents(recalled) == ["hi", "hello"]


def test_state_backed_store_trims_to_memory_size():
    agent = StateAgent({})
    store = StateBackedMemoriesStore(memory_size=2)
    for text in ("one", "two", "three"):
        store.remember(agent, DummyCtx(), UserMessage(content=text))

    assert [m["content"] for _, m in sorted(agent.get_agent_state()["memories"].items())] == ["two", "three"]
    assert contents(store.recall(agent, DummyCtx(), [])) == ["two", "three"]


def test_state_backed_store_recalls_writes_the_state_does_not_show_yet():
    agent = StateAgent({}, confirm=False)
    store = StateBackedMemoriesStore(memory_size=2)
    for text in ("one", "two", "three"):
        store.remember(agent, DummyCtx(), UserMessage(content=text))

    assert contents(store.recall(agent, DummyCtx(), [])) == ["two", "three"]

    agent.release()
    assert [m["content"] for _, m in sorted(agent.get_agent_state()["memories"].items())] == ["two", "three"]
    assert contents(store.recall(agent, DummyCtx(), [])) == ["two", "three"]
    assert store._pending == {}


def test_state_backed_store_keeps_memories_another_instance_wrote():
    # As after a restart: the state already holds earlier memories.
    earlier = StateAgent({})
    first = StateBackedMemoriesStore(memory_size=3)
    first.remember(earlier, DummyCtx(), UserMessage(content="before"))

    agent = StateAgent(earlier.get_agent_state())
    second = StateBackedMemoriesStore(memory_size=3)
    second.remember(agent, DummyCtx(), UserMessage(content="after"))

    assert contents(second.recall(agent, DummyCtx(), [])) == ["before", "after"]
    assert agent.state_requests == 0


def test_state_backed_store_asks_for_a_state_it_has_not_loaded():
    agent = StateAgent()
    store = StateBackedMemoriesStore()
    assert store.recall(agent, DummyCtx(), []) == []
    store.recall(agent, DummyCtx(), [])
    assert agent.state_requests == 1


def test_state_backed_store_ignores_agents_without_state():
    store = StateBackedMemoriesStore()
    store.remember(object(), DummyCtx(), UserMessage(content="hi"))
    assert store.recall(object(), DummyCtx(), []) == []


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
