# Managing State in Agents

This guide explains how to manage state in Rustic AI agents, allowing them to maintain data between message processing and share state across the guild.

## Prerequisites

Before you begin, make sure you have:
- Installed Rustic AI and its dependencies
- Basic understanding of agents (see [Creating Your First Agent](creating_your_first_agent.md))
- Familiarity with Rustic AI [core concepts](../core/index.md)

## Understanding State in Rustic AI

Rustic AI provides a robust state management system that allows agents to:
- Maintain their own state across message processing
- Access the shared guild state
- Keep state in memory, on disk, in Redis or in NATS
- Apply changes one at a time, in the order they arrive

## Types of State

There are two primary types of state in a Rustic AI guild:

1. **Agent State**: Private to each agent instance
2. **Guild State**: Shared across all agents in the guild

## Accessing State

By default, every agent has access to:

- `self._state`: A dictionary containing the agent's current state
- `self._guild_state`: A dictionary containing the guild's shared state

However, you should not modify these dictionaries directly. Instead, use the state management APIs described below.

## Basic State Management Using `StateRefresherMixin`

The `StateRefresherMixin` is automatically included in all agents via the `AgentMetaclass`. It provides methods for state management:

Current full snapshots track separate agent and guild versions. Older update responses cannot roll back a newer cached view. Full latest fetches, including an empty state path, refresh that view; historical or path-scoped fetches remain available to callbacks without replacing the current full cache.

A state acknowledgment confirms the owner’s update. It does not guarantee every other agent has processed the broadcast yet. When a follow-up must read newly committed data, send a typed query to the owning capability. Keep concurrent request identity and intermediate evidence in per-message context rather than guild-global scratch fields.

```python
from rustic_ai.core.state.models import StateUpdateFormat

class MyStatefulAgent(Agent[BaseAgentProps]):
    def __init__(self):
        self.counter = 0  # Local instance variable (not persisted)

    @agent.processor(clz=IncrementRequest)
    def increment_counter(self, ctx: agent.ProcessContext[IncrementRequest]):
        # Read from state
        current_count = self._state.get("count", 0)

        # Update local variable
        self.counter += 1

        # Calculate new state
        new_count = current_count + ctx.payload.amount

        # Update state using StateRefresherMixin methods
        self.update_state(
            ctx=ctx,
            update_format=StateUpdateFormat.JSON_MERGE_PATCH,
            update={"count": new_count, "last_updated": time.time()}
        )

        # Similarly, you can update guild state
        self.update_guild_state(
            ctx=ctx,
            update_format=StateUpdateFormat.JSON_MERGE_PATCH,
            update={"last_action": f"Increment by {ctx.payload.amount}"}
        )

        # Respond with the new state
        ctx.send(CountResponse(count=new_count))
```

## State Update Formats

Rustic AI supports several formats for updating state:

1. **`JSON_MERGE_PATCH`** ([RFC 7386](https://datatracker.ietf.org/doc/html/rfc7386)): Merges the update with the state. A key set to `None` is removed. This is the default
2. **`JSON_PATCH`** ([RFC 6902](https://datatracker.ietf.org/doc/html/rfc6902)): Applies a list of operations. The paths they change must already exist

Example of `JSON_PATCH`:

```python
# Update a nested value
self.update_state(
    ctx=ctx,
    update_format=StateUpdateFormat.JSON_PATCH,
    update={"operations": [{"op": "replace", "path": "/users/0/visits", "value": 5}]}
)
```

## Requesting State Explicitly

You can request the latest state explicitly:

```python
@agent.processor(clz=StateRequest)
def handle_state_request(self, ctx: agent.ProcessContext[StateRequest]):
    # Request my own state
    self.request_state(ctx)

    # Request guild state
    self.request_guild_state(ctx)

    # The StateRefresherMixin will automatically update self._state and self._guild_state
    # when the responses arrive
```

## State Lifecycle and Persistence

States in Rustic AI are managed by a `StateManager` which handles:

1. **Persistence**: Storing state in a chosen backend
2. **Versioning**: Numbering each change. Only the latest state is kept
3. **Concurrency**: Applying changes to the same state one at a time
4. **Distribution**: Telling the guild's agents about each change

The guild manager runs it, so a guild has state when it is started with `GuildBuilder.bootstrap`. A guild started with `launch` has no manager: its agents' updates have no effect.

The state lifecycle flows as follows:

1. Agent requests state using `request_state()`
2. State manager responds with current state
3. Agent's `self._state` is updated via `StateRefresherMixin`
4. Agent performs operations using state data
5. Agent requests state update using `update_state()`
6. State manager applies the update and returns the new state
7. Agent's `self._state` is updated again

## Example: Implementing a Counter Agent

Here's a complete example of a counter agent that maintains its count in state:

```python
from pydantic import BaseModel
from rustic_ai.core.guild import Agent, agent
from rustic_ai.core.guild.dsl import AgentSpec, BaseAgentProps
from rustic_ai.core.state.models import StateUpdateFormat

class CounterRequest(BaseModel):
    """Request to manipulate the counter."""
    action: str  # "increment", "decrement", "reset", "get"
    amount: int = 1

class CounterResponse(BaseModel):
    """Response with the current counter value."""
    count: int
    operation: str

class CounterAgent(Agent[BaseAgentProps]):
    """An agent that maintains a counter in its state."""

    def __init__(self):
        print(f"CounterAgent initialized with ID: {self.id}")

    @agent.processor(clz=CounterRequest)
    def process_counter_request(self, ctx: agent.ProcessContext[CounterRequest]):
        """Process a counter request."""
        # Get current count from state or default to 0
        current_count = self._state.get("count", 0)
        action = ctx.payload.action
        amount = ctx.payload.amount

        # Determine the new count based on the action
        if action == "increment":
            new_count = current_count + amount
            operation = f"Incremented by {amount}"
        elif action == "decrement":
            new_count = current_count - amount
            operation = f"Decremented by {amount}"
        elif action == "reset":
            new_count = 0
            operation = "Reset to 0"
        elif action == "get":
            new_count = current_count
            operation = "Retrieved current value"
        else:
            ctx.send(CounterResponse(count=current_count, operation="Unknown operation"))
            return

        # Update the state
        self.update_state(
            ctx=ctx,
            update_format=StateUpdateFormat.JSON_MERGE_PATCH,
            update={"count": new_count}
        )

        # Also update guild state to track the last operation
        self.update_guild_state(
            ctx=ctx,
            update_format=StateUpdateFormat.JSON_MERGE_PATCH,
            update={"last_counter_operation": operation}
        )

        # Send the response
        ctx.send(CounterResponse(count=new_count, operation=operation))
```

## Using This Agent in a Guild

`run_guild`, from `rusticai-testing`, starts the guild with its manager and talks to it as a user:

```python
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder
from rustic_ai.core.messaging.core.message import RoutingRule
from rustic_ai.testing.guild import run_guild

counter_agent_spec = AgentBuilder(CounterAgent) \
    .set_name("Counter") \
    .set_description("A stateful counter agent") \
    .build_spec()

# Send the agent's answers to the chat
to_chat = RoutingRule.model_validate({
    "agent": {"name": "Counter"},
    "destination": {"topics": "user_message_broadcast"},
    "route_times": -1
})

builder = GuildBuilder("counter_guild", "Counter Guild", "A guild with a stateful counter agent") \
    .add_agent_spec(counter_agent_spec) \
    .add_route(to_chat)

operations = [
    CounterRequest(action="increment", amount=5),
    CounterRequest(action="increment", amount=3),
    CounterRequest(action="decrement", amount=2),
    CounterRequest(action="get")
]

with run_guild(builder) as guild:
    for number, op in enumerate(operations, start=1):
        guild.send(op)
        answer = guild.wait_for(CounterResponse, count=number)[-1]
        print(f"Count: {answer.payload['count']}, Operation: {answer.payload['operation']}")
```

## Best Practices for State Management

1. **Use Helper Methods**: Always use `update_state()` and `update_guild_state()` instead of directly modifying `self._state` or `self._guild_state`.

2. **Keep State Clean**: Store only serializable data in state. Complex objects, file handles, or connection objects should not be stored in state.

3. **Minimize State Size**: Keep state reasonably sized. Large states can impact performance, especially with distributed backends.

4. **Handle State Carefully**: Consider potential race conditions when updating state based on its current value.

5. **Structure Your State**: Use a consistent schema for your state to make it easier to reason about.

6. **Version Your State**: Consider including a version field in your state to handle schema migrations.

## Advanced State Management

### Custom State Backends

Rustic AI has these state managers:
- In memory (default)
- Disk
- Redis
- NATS

Choose one in the guild's properties:

```python
from rustic_ai.core.guild.builders import GuildBuilder
from rustic_ai.core.guild.metastore.database import Metastore

Metastore.initialize_engine("sqlite:///my_guilds.db")

guild = GuildBuilder("my_guild", "My Guild", "A guild that keeps its state on disk") \
    .set_property("state_manager", "rustic_ai.core.state.manager.diskcache_state_manager.DiskCacheStateManager") \
    .set_property("state_manager_config", {"cache_dir": "my_guild_state"}) \
    .bootstrap("sqlite:///my_guilds.db", organization_id="myawesomeorgid")
```

## Next Steps

Now that you understand state management, you might want to:
- Learn about [dependency injection](dependency_injection.md) for more complex agent configurations
- Explore [creating custom guild specifications](guild_specifications.md)
- Understand [testing and debugging](testing_agents.md) stateful agents

For a complete example, see the **Stateful Counter Agent** - `examples/basic_agents/stateful_counter_agent.py` in the examples directory. 
