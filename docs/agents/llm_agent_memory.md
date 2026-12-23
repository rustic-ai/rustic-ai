# LLM Agent Memory Stores

Memory stores provide extended memory capabilities for LLM agents, allowing them to recall past conversations, access shared state, or perform semantic search over conversation history.

## Overview

Memory stores are specialized plugins that implement the `MemoriesStore` interface, which extends `LLMCallWrapper`. They operate in the preprocessing phase to inject relevant memories into the LLM context, and in the postprocessing phase to store new messages for future recall.

All memory stores implement two core methods:

- **`remember()`**: Store a message for future retrieval
- **`recall()`**: Retrieve relevant messages based on the current context

## Memory Store Comparison

| Store Type | Persistence | Scope | Best For |
|------------|-------------|-------|----------|
| [QueueBasedMemoriesStore](#queuebasedmemoriesstore) | In-memory only | Agent instance | Simple sliding window memory |
| [HistoryBasedMemoriesStore](#historybasedmemoriesstore) | Via message history | Thread/conversation | Extracting context from message flow |
| [StateBackedMemoriesStore](#statebackedmemoriesstore) | Agent state | Agent | Persistent per-agent memory |
| [GuildStateBackedMemoriesStore](#guildstatebackedmemoriesstore) | Guild state | Guild | Shared memory across agents |
| [UnikoMemoriesStore](#unikomemoriesstore) | Native Uniko | Per user | Semantic recall and atomic visible turns |

## QueueBasedMemoriesStore

The simplest memory store using a fixed-size FIFO queue. Messages are stored in memory and automatically evicted when the queue reaches capacity.

### Configuration

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `memory_size` | `int` | `36` | Maximum number of messages to retain |

### When to Use

- Quick prototyping without persistence requirements
- Short conversations where recent context is sufficient
- Scenarios where memory loss on restart is acceptable

### Python Example

```python
from rustic_ai.llm_agent.memories import QueueBasedMemoriesStore

memory_store = QueueBasedMemoriesStore(memory_size=50)
```

### YAML Configuration

```yaml
llm_request_wrappers:
  - kind: rustic_ai.llm_agent.memories.queue_memories_store.QueueBasedMemoriesStore
    memory_size: 50
```

## HistoryBasedMemoriesStore

Builds the conversation from the message chain rather than keeping its own storage. A message sent with `enrich_with_history: n` carries, in its context, the last `n` messages that led to it: for each hop, the message the agent there received. The store turns them into chat turns **by who sent each one**:

- **Sent by this agent:** its own turn (assistant). A request a route built from its reply counts, so two agents that talk to each other each see their own turns as their own.
- **Sent by anyone else** (the user, another agent, a tool): a user turn named after the sender.
- **A typed message of one of this agent's tools** (from `ToolsManagerPlugin`): the tool call it was made from, with id `call_<message id>`. The message that answered it (its last hop received the tool message) becomes the call's result. A route may rebuild the call and result itself, with the same id; the store then keeps them as sent.

### Configuration

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `text_only` | `bool` | `True` | Keep only the text of recalled user turns, and drop those with none |
| `since_user_message` | `bool` | `False` | Recall from the user's latest message on. Studio continues the chain from the last message in the chat, so without it a new topic still sees the previous conversation |
| `merge_consecutive` | `bool` | `False` | Join consecutive user turns into one, each part headed by its speaker. For chat templates that require alternating roles (Gemma's) |

### When to Use

- A chat whose agent should remember earlier messages (set `conversation_history_size` on the guild, and `enrich_with_history` on any route that doesn't come from the user proxy's own rule)
- Agents that talk to each other through routes
- A tool loop whose results come back to the agent through a route

### Python Example

```python
from rustic_ai.llm_agent.memories import HistoryBasedMemoriesStore

memory_store = HistoryBasedMemoriesStore(text_only=True)
```

### YAML Configuration

```yaml
llm_request_wrappers:
  - kind: rustic_ai.llm_agent.memories.history_memories_store.HistoryBasedMemoriesStore
    text_only: true
    since_user_message: true
    merge_consecutive: true
```

### How It Works

`remember()` is a no-op: the chain is the memory. Before each model call the store:

1. Reads `enriched_history` and puts it in chain order (the current message's hops; ids don't give the order)
2. Skips the gateway's envelope around a user's message, and any message a later one forwards (`forward_header`), which it attributes to the original sender
3. Renders each message by sender, as above; system messages inside recalled requests are dropped
4. Keeps the request valid for every provider: assistant turns hold text only (no images or reasoning); each tool call is followed by its result, and a call with none is dropped; names are reduced to characters providers accept, at most 64
5. Puts the recalled turns after the system prompt, then the request being answered

The store no longer drops repeated messages. `LLMAgent` still drops exact repeats before the call unless `keep_repeated_messages` is set: set it, so a user's second "yes" reaches the model.

## StateBackedMemoriesStore

Keeps the agent's last `memory_size` messages in its agent state, so they survive a restart. Each turn
is written as a JSON merge patch that adds the new messages and removes the ones trimmed.

### Configuration

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `memory_size` | `int` | `12` | Maximum number of messages to retain |

### Requirements

The agent's state must be kept by a state manager, as a guild's manager does. Every agent class mixes
in `StateRefresherMixin`. `LLMAgent` asks for its state as soon as it starts when this store is
configured, so the first request after a restart sees the earlier memories.

### When to Use

- Long-running conversations that need persistence
- Agents that may be restarted but need to retain context
- Per-agent memory isolation

### What It Stores

- User, assistant and tool messages. System messages aren't stored: the agent adds its system prompt
  to every request.
- One memory for the agent, shared by everyone who talks to it.

After every update, the state manager sends the agent its whole state. Keep `memory_size` small when
answers are long.

### Python Example

```python
from rustic_ai.llm_agent.memories import StateBackedMemoriesStore

memory_store = StateBackedMemoriesStore(memory_size=24)
```

### YAML Configuration

```yaml
llm_request_wrappers:
  - kind: rustic_ai.llm_agent.memories.state_memories_store.StateBackedMemoriesStore
    memory_size: 24
```

### State Structure

Memories are stored under the `memories` key in agent state, keyed by zero-padded timestamps that
sort in the order the messages were remembered:

```json
{
  "memories": {
    "01796870574272192000": {"role": "user", "content": "Hello"},
    "01796870574272193000": {"role": "assistant", "content": "Hi there!"}
  }
}
```

## GuildStateBackedMemoriesStore

Retrieves memories from the guild-level state, enabling shared memory across multiple agents within the same guild.

### Configuration

This store has no additional configuration parameters.

### Requirements

- The agent must use the `StateRefresherMixin`
- Guild state must be configured with a `memories` key

### When to Use

- Shared context across multiple agents in a guild
- Collaborative multi-agent scenarios
- When agents need access to a common conversation history

### Python Example

```python
from rustic_ai.llm_agent.memories.guild_state_memories_store import GuildStateBackedMemoriesStore

memory_store = GuildStateBackedMemoriesStore()
```

### YAML Configuration

```yaml
llm_request_wrappers:
  - kind: rustic_ai.llm_agent.memories.guild_state_memories_store.GuildStateBackedMemoriesStore
```

### How It Works

The `remember()` method is a no-op—guild state should be updated through other mechanisms (e.g., a dedicated state management agent). During `recall()`, it reads from `agent.get_guild_state()["memories"]`.

## UnikoMemoriesStore

The optional `rusticai-uniko-agent` package provides
`rustic_ai.uniko_agent.memories.UnikoMemoriesStore`. It recalls bounded, untrusted
conversation context and records the current user text and final assistant answer
as an atomic pair. Trusted User Proxy forwarding identity isolates users within a
guild. Configure the `uniko` resolver and its persistent filesystem.

```yaml
llm_request_wrappers:
  - kind: rustic_ai.uniko_agent.memories.UnikoMemoriesStore
    recall_item_limit: 10
    recall_max_characters: 6000
    recall_token_budget: 2000
```

For tool continuations, select `defer_recording: true` and use
`rustic_ai.uniko_agent.conversation.ConversationMemoryAgent`. Its typed
`CommitConversationRequest` processor records only an accepted final turn;
intermediate tool calls are recall-only. The [Semantic Memory Assistant](../showcase/semantic_memory_assistant.md)
shows the complete guild, deadlines and acknowledgment handling.

The legacy knowledge-backed memory wrapper and its eager export are retired.
KnowledgeAgent, the core knowledge-base internals and the LanceDB package are also retired.
Existing deployments require the [legacy migration steps](core/knowledge_agent.md) before upgrading; stored databases are not migrated or deleted by this source change.
Keep `rusticai-llm-agent` independent of Uniko; configure the wrapper dynamically
from the Uniko package.

## Combining Multiple Memory Stores

Wrappers preprocess in list order and postprocess in reverse order. Combine stores
only when their ownership and stored conversation semantics agree. For example,
queue memory stores live tool turns while Uniko stores only final visible turns;
a queue is not a substitute for private persistent user memory.

## Creating Custom Memory Stores

To create a custom memory store, extend the `MemoriesStore` base class:

```python
from typing import List, Literal
from rustic_ai.core.guild.agent import Agent, ProcessContext
from rustic_ai.core.guild.agent_ext.depends.llm.models import LLMMessage
from rustic_ai.llm_agent.memories.memories_store import MemoriesStore


class CustomMemoriesStore(MemoriesStore):
    memory_type: Literal["custom"] = "custom"

    # Add custom configuration fields
    custom_param: str = "default_value"

    def remember(self, agent: Agent, ctx: ProcessContext, message: LLMMessage) -> None:
        """Store a message for future retrieval."""
        # Implement storage logic
        pass

    def recall(self, agent: Agent, ctx: ProcessContext, context: List[LLMMessage]) -> List[LLMMessage]:
        """Retrieve relevant messages based on context."""
        # Implement retrieval logic
        return []
```

The base `MemoriesStore` class automatically handles:

- Preprocessing: Calls `recall()` and prepends memories to the request messages
- Postprocessing: Calls `remember()` with the assistant's response

## Related Documentation

- [LLM Agent & Plugins](llm_agent.md) - Overview of the LLM Agent
- [LLM Agent Plugins](llm_agent_plugins.md) - Plugin system architecture
- [Dependency Injection](../howto/dependency_injection.md) - Configuring dependencies


## Uniko cognitive memory

[UnikoMemoriesStore](uniko/index.md#conversational-llm-wrapper) adds user-isolated cognitive memory around LLM calls through `llm_request_wrappers`, with attributed bounded recall and atomic user/assistant recording. Use a separate [MemoryAgent](uniko/index.md) when memory should be an independently addressed guild capability. [UnikoResolver](../dependencies/uniko/index.md) documents private storage and lifecycle ownership.
