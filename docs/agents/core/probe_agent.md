# ProbeAgent

The `ProbeAgent` is a specialized utility agent used for testing and debugging agent interactions within a Rustic AI guild. It captures messages, allows sending test messages, and provides inspection capabilities.

## Purpose

This agent serves as a powerful testing tool that can:
- Record all messages it receives
- Send messages to other agents
- Inspect message flow within a guild
- Simulate interactions for integration testing
- Aid in debugging complex multi-agent systems

## When to Use

Use the `ProbeAgent` when you need to:

- Write tests for agent interactions
- Debug message flow in a guild
- Monitor communication between agents
- Simulate external inputs to the guild
- Validate agent responses

## Properties

The `ProbeAgent` does not require any special configuration properties.

## Capabilities

The `ProbeAgent` provides several key capabilities:

### 1. Message Capturing

All messages sent to the probe agent are stored and can be retrieved for inspection:

```python
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name

# Get all messages received by the probe
messages = probe_agent.get_messages()

# Get messages of a specific format
chat_format = get_qualified_class_name(SimpleChatMessage)
chat_messages = [message for message in messages if message.format == chat_format]
```

### 2. Message Publishing

The probe can send messages to other agents:

```python
# Publish a message to a topic
probe_agent.publish("default_topic", some_message)

# Publish a dictionary as a message with a specific format
probe_agent.publish_dict(
    "default_topic",
    {"content": "Hello, world!"},
    format=SimpleChatMessage
)
```

### 3. Message Clearing

The message history can be cleared:

```python
# Clear all captured messages
probe_agent.clear_messages()
```

## Sample Usage in Tests

Add the probe to the guild as any other agent, and start the guild with `run_guild`:

```python
from rustic_ai.core.agents.llm.simple_llm_agent import SimpleChatMessage
from rustic_ai.core.agents.testutils import EchoAgent, ProbeAgent
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder
from rustic_ai.testing.guild import run_guild

def test_echo_agent_response():
    echo = AgentBuilder(EchoAgent).set_id("echo").set_name("Echo").set_description("Repeats messages").build_spec()
    probe_spec = AgentBuilder(ProbeAgent).set_id("probe").set_name("Probe").set_description("Records messages").build_spec()
    builder = (
        GuildBuilder("test_guild", "Test Guild", "Guild for testing")
        .add_agent_spec(echo)
        .add_agent_spec(probe_spec)
    )

    with run_guild(builder) as guild:
        probe_agent = guild.agent("probe")
        assert isinstance(probe_agent, ProbeAgent)

        # Send a test message through the probe
        probe_agent.publish("default_topic", SimpleChatMessage(content="Hello, how are you?"))

        # Wait for the answer, and check it
        guild.wait_until(probe_agent.get_messages)
        [response] = probe_agent.get_messages()
        assert response.sender.id == "echo"
        assert response.payload["content"] == "Hello, how are you?"
```

## Probe Agent Variants

### EssentialProbeAgent

The `EssentialProbeAgent` is a variant that automatically subscribes to the essential topics in the guild, making it useful for monitoring system-level messages.

## Testing Without Your Own Probe

`run_guild` has a probe of its own, so most tests don't need to add one. Name the topics to read in `listen_to`:

```python
with run_guild(builder, listen_to=["default_topic"]) as guild:
    guild.publish("default_topic", SimpleChatMessage(content="Hello"))
    messages = guild.wait_for(SimpleChatMessage, topic="default_topic")
```

See [Testing Agents](../../howto/testing_agents.md) for more.

## Best Practices

1. **Use in Test Fixtures**: Create a fixture that sets up a guild with a probe agent and tears it down after tests.

2. **Wait for Asynchronous Processing**: Use `guild.wait_until()` or `guild.wait_for()` rather than `time.sleep()`.

3. **Clear Messages Between Tests**: Use `probe_agent.clear_messages()` between test cases to ensure clean testing state.

4. **Test Message Patterns**: Don't just test for response existence, but verify the correct content and message patterns.

5. **Use for Debugging**: During development, add a probe agent to inspect message flow and diagnose issues.

## Notes and Limitations

- The probe agent stores messages in memory, so be cautious with large message volumes
- Message history isn't persisted beyond the lifetime of the guild
- Not intended for production use, only for testing and debugging 