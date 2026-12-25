# RedisKVStoreResolver

The `RedisKVStoreResolver` provides a persistent, shared key-value store backed by Redis. It offers a scalable solution for storing data that needs to be accessible across multiple agents, processes, or servers.

## Overview

- **Type**: `DependencyResolver[RedisKVStore]`
- **Provided Dependency**: `RedisKVStore`
- **Package**: `rustic_ai.redis.agent_ext.kvstore`

## Features

- **Persistence**: Data survives application restarts
- **Distributed Access**: Multiple processes can share the same data
- **Namespacing**: Each agent has its own keys, or a guild's agents share them (see [Sharing Data](#sharing-data))
- **Serialization**: Automatic JSON serialization/deserialization

## Configuration

| Parameter | Type | Description | Default |
|-----------|------|-------------|---------|
| `host` | `str` | Redis server hostname | Required |
| `port` | `int` | Redis server port | Required |

The resolver connects without a password, to database `0`.

## Usage

### Guild Configuration

```python
from rustic_ai.core.guild.builders import GuildBuilder
from rustic_ai.core.guild.dsl import DependencySpec

guild_builder = (
    GuildBuilder("redis_guild", "Redis Guild", "Guild with Redis-backed key-value store")
    .add_dependency_resolver(
        "kvstore",
        DependencySpec(
            class_name="rustic_ai.redis.agent_ext.kvstore.RedisKVStoreResolver",
            properties={
                "host": "redis.example.com",
                "port": 6379
            }
        )
    )
)
```

### Agent Usage

```python
from rustic_ai.core.guild import Agent, agent
from rustic_ai.redis.agent_ext.kvstore import RedisKVStore

class PersistentDataAgent(Agent):
    @agent.processor(clz=DataRequest, depends_on=["kvstore"])
    def handle_data(self, ctx: agent.ProcessContext, kvstore: RedisKVStore):
        # Basic operations
        kvstore.set("user:profile", {"name": "Alice", "email": "alice@example.com"})
        profile = kvstore.get("user:profile")
        
        # Delete a key. Nothing happens if it doesn't exist.
        kvstore.delete("old_data")
        
        # Use a stored result, or compute and store it. get() returns None if the key doesn't exist.
        results = kvstore.get("cache:results")
        if results is None:
            results = self._compute_results()
            kvstore.set("cache:results", results)
            
        ctx.send_dict({"profile": profile, "results": results})
        
    def _compute_results(self):
        # Implementation of an expensive computation
        return {"total": 42}
```

## API Reference

The `RedisKVStore` class provides these primary methods:

| Method | Description |
|--------|-------------|
| `get(key: str) -> Any` | Get a value by its key, or `None` if the key doesn't exist |
| `set(key: str, value: Any) -> None` | Set a value for a key. The value must be JSON-serializable |
| `delete(key: str) -> None` | Delete a key |

Keys don't expire: delete what you no longer need.

## Sharing Data

By default, an agent sees only its own keys. To share keys between all agents of a guild, depend on `"kvstore:guild"`; for all guilds of an organization, on `"kvstore:org"`. The parameter is still called `kvstore`:

```python
@agent.processor(clz=DataRequest, depends_on=["kvstore:guild"])
def handle_shared_data(self, ctx: agent.ProcessContext, kvstore: RedisKVStore):
    ctx.send_dict({"profile": kvstore.get("user:profile")})
```

## Example: Implementing a Rate Limiter

```python
@agent.processor(clz=ApiRequest, depends_on=["kvstore"])
def process_api_request(self, ctx: agent.ProcessContext, kvstore: RedisKVStore):
    user_id = ctx.payload.user_id
    rate_limit_key = f"rate_limit:{user_id}"
    hour = datetime.now().strftime("%Y-%m-%d:%H")
    
    # Get this hour's count, or start at 0 in a new hour
    usage = kvstore.get(rate_limit_key)
    if usage is None or usage["hour"] != hour:
        usage = {"hour": hour, "count": 0}
    
    # Check if user exceeded rate limit (100 requests per hour)
    if usage["count"] >= 100:
        ctx.send_dict({
            "status": "error",
            "message": "Rate limit exceeded. Try again later."
        })
        return
    
    # Increment count
    usage["count"] += 1
    kvstore.set(rate_limit_key, usage)
    
    # Process the actual API request
    result = self._call_api(ctx.payload.request_data)
    
    ctx.send_dict({
        "status": "success",
        "result": result,
        "remaining_requests": 100 - usage["count"]
    })
```

## Performance Considerations

- **Key Design**: Use meaningful key names with hierarchical structure (e.g., `"user:123:profile"`)
- **Data Size**: Keep values reasonably sized; consider external storage for large objects
- **Cleanup**: Delete temporary data, since keys don't expire
- **Connection Pooling**: The resolver automatically uses connection pooling for efficiency

## Comparison with InMemoryKVStore

| Feature | RedisKVStore | InMemoryKVStore |
|---------|-------------|------------------|
| Persistence | Yes | No |
| Multi-process | Yes | No |
| Distributed | Yes | No |
| Performance | Fast | Extremely Fast |
| Setup Complexity | Requires Redis server | No external dependencies |

## Related Resolvers

- [InMemoryKVStoreResolver](../core/in_memory_kvstore.md) - Non-persistent in-memory alternative 