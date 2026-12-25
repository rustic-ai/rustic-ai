# State Management

State is the backbone that allows agents and guilds to remember the past, reason about the present, and influence the future. Rustic AI offers a unified **State Management** layer that is both *simple for trivial use-cases* and *powerful enough for distributed deployments*.

## Why a Dedicated State Layer?
1. **Consistency** – Shared state establishes a single source of truth across agents.
2. **Resilience** – Persisting critical data protects conversations and workflows from process crashes.
3. **Observability** – A well-structured state store enables auditing, monitoring and replay-debugging.

## Scopes and Lifetimes
| Scope | Owner | Typical Use-Case |
|-------|-------|------------------|
| **Agent State** | One agent | Conversation context, local counters |
| **Guild State** | The guild, shared by its agents | Shared progress, a collaborative draft |

Both are JSON objects. How long they last depends on the guild's state manager.

## How State Moves
A guild started with `GuildBuilder.bootstrap` has a manager. One started with `launch` doesn't, and its agents' updates have no effect.

The guild manager holds the state, in the guild's `StateManager`. An agent asks it for a change with a message on the state topic. The manager applies the change and announces the new state, and each agent keeps a copy to read. So a change isn't visible to the agent that asked for it until the announcement arrives.

## Built-In Back-Ends
| Class | Description | When to Use |
|--------|-------------|------------|
| `rustic_ai.core.state.manager.in_memory_state_manager.InMemoryStateManager` | Kept in memory, lost when the guild stops. The default | Tests, prototypes |
| `rustic_ai.core.state.manager.diskcache_state_manager.DiskCacheStateManager` | Kept in a folder on disk (`cache_dir`) | One machine |
| `rustic_ai.redis.state.manager.RedisStateManager` | Kept in Redis | Distributed guilds |
| `rustic_ai.nats.state.manager.NATSStateManager` | Kept in NATS | Distributed guilds that already use NATS |

You can add your own by extending `rustic_ai.core.state.manager.state_manager.StateManager`.

## Working with Agent State
Every agent has these methods:

```python
from rustic_ai.core.state.models import StateUpdateFormat

@processor(MyRequest)
def handle(self, ctx):
    visits = self.get_agent_state().get("visits", 0)
    self.update_state(ctx, StateUpdateFormat.JSON_MERGE_PATCH, {"visits": visits + 1})
```

`get_guild_state()` and `update_guild_state()` do the same for the guild's state. Override `on_state_updated()` to act when a new state arrives.

## Concurrent Changes
The manager applies changes one at a time, in the order they arrive. Two agents that read the same value and each write a new one still overwrite each other. Give each its own key, and change only that key with a merge patch.

## Best Practices
1. Store *only what you need* – large payloads belong in object storage.
2. Use **typed Pydantic models** for complex values to ensure schema evolution.
3. Version state explicitly when doing breaking changes.
4. Tightly scope writes to prevent accidental cross-agent leakage.

## Example: Choosing the State Manager
Set it in the guild's properties:

```python
from rustic_ai.core.guild.builders import GuildBuilder

builder = (
    GuildBuilder(guild_name="My Guild", guild_description="Keeps its state in Redis")
    .set_property("state_manager", "rustic_ai.redis.state.manager.RedisStateManager")
    .set_property("state_manager_config", {"host": "localhost", "port": 6379})
)
```

## Further Reading
- [Execution](execution.md) – how state persists across agent restarts
- [Agents](agents.md) – accessing state inside message handlers
- [Architecture](architecture.md) – where state fits in the big picture 