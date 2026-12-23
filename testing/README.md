# Rustic AI Testing

Rustic AI Testing is a collection of test utilities that can be leveraged to verify integration with Rustic AI Framework. 
**This should only be used for testing purposes and should not be used in production.**

## Installing

```shell
pip install rusticai-testing
```

## Using

- `rustic_ai.testing.helpers.wrap_agent_for_testing` runs one agent alone and records what it sends.
- `rustic_ai.testing.guild.run_guild` runs a whole guild and talks to it as its user:

```python
from rustic_ai.testing.guild import run_guild

with run_guild(guild_builder) as guild:
    guild.send("Hello")
    [answer] = guild.wait_for(ChatCompletionResponse)
```

## Building from Source

```shell
poetry install --with dev
poetry build
```
