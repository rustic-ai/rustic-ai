# UserProxyAgent

The `UserProxyAgent` stands for one user in a guild. It passes on what the user sends, and gives the user's client what the guild sends back.

## When to Use

You rarely add one yourself. A guild started with `GuildBuilder.bootstrap` has a manager, which creates a user's proxy when it gets a `UserAgentCreationRequest` on the guild's `system_topic`. The API server and Studio send it when a user opens a chat.

In a test, `rustic_ai.testing.guild.run_guild` adds a user for you.

## Configuration

`UserProxyAgentProps` has two settings:

| Property | Type | Description |
|----------|------|-------------|
| `user_id` | `str` | The user this agent stands for. Required |
| `conversation_history_size` | `int` | How many earlier messages to add to each of the user's messages. `0`, the default, adds none |

## Topics

Each user has their own topics. The class has a method for each name, such as `UserProxyAgent.get_user_inbox_topic(user_id)`.

| Topic | What it carries |
|-------|-----------------|
| `user:<user id>` | What the user sends. Each message is wrapped in a `Message` |
| `user_outbox:<user id>` | What agents send to this user alone |
| `user_message_broadcast` | What agents send to every user of the guild |
| `user_notifications:<user id>` | What the user's client shows, the user's own messages included |
| `user_system:<user id>` | The client's requests, such as `ParticipantListRequest` and `StopGuildRequest` |
| `user_system_notification:<user id>` | The answers to them, and news such as `ParticipantList` and `AgentsHealthReport` |

## Behavior

For a message from the user, the agent:

1. Takes the message out of its wrapper
2. Finds the agents it mentions, such as `@Greeter`, by id or name
3. Shows the message in the user's own chat
4. Sends it to the topics it names, or the default topic, tagged with the agents it mentions
5. Sends it along the guild's routes, and to `user_message_broadcast` if it names no recipients

A message reaches the user when an agent sends it to `user_outbox:<user id>` or `user_message_broadcast`, or tags the user. The agent passes it to `user_notifications:<user id>` in its own format. An error stays marked as an error.

## Sample Usage

To send an agent's answers to the chat, route them to `user_message_broadcast`:

```python
from rustic_ai.core.agents.testutils import EchoAgent
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder
from rustic_ai.core.messaging.core.message import RoutingRule
from rustic_ai.core.ui_protocol.types import TextFormat
from rustic_ai.testing.guild import run_guild

echo = AgentBuilder(EchoAgent).set_id("echo").set_name("Echo").set_description("Repeats what it hears").build_spec()

builder = (
    GuildBuilder("echo_guild", "Echo Guild", "Repeats what the user says")
    .add_agent_spec(echo)
    .add_route(RoutingRule.model_validate({
        "agent": {"name": "Echo"},
        "destination": {"topics": "user_message_broadcast"},
        "route_times": -1
    }))
)

# run_guild adds the user, with a UserProxyAgent
with run_guild(builder) as guild:
    guild.send(TextFormat(text="Hello"))
    [answer] = guild.wait_for(TextFormat)
    print(answer.payload["text"])
```

## Notes and Limitations

- Each user needs their own `UserProxyAgent`. Its id is `upa-<user id>`
- The agent doesn't check who the user is. Whatever connects the user to the guild must do that
