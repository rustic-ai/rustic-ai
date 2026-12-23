# GuildManagerAgent

The `GuildManagerAgent` is a system agent responsible for managing guild-level operations, agent lifecycle management, and guild state coordination.

## Purpose

This agent acts as a central coordinator for a Rustic AI guild, providing administrative functionality for managing agents, monitoring guild health, and handling system-level operations.

## When to Use

A guild started with `GuildBuilder.bootstrap` gets a `GuildManagerAgent` automatically; don't add one yourself. A guild started with `GuildBuilder.launch` has none. The manager:

- Launches the guild's agents, and adds and removes agents on request
- Adds and removes routing rules on request
- Holds the state of the guild and its agents
- Tracks and reports the agents' health and activity
- Answers questions about the guild's agents

## Configuration

`bootstrap` sets the manager's properties, from its own arguments:

```python
class GuildManagerAgentProps(BaseAgentProps):
    database_url: str  # The metastore the guild is stored in
    organization_id: str  # The organization the guild runs for
```

There is no way to replace the manager or to give it other properties.

## Message Types

Send requests to the `system_topic` (`GuildTopics.SYSTEM_TOPIC`). The manager doesn't listen to the default topic. The models are in `rustic_ai.core.agents.system.models`.

| Request | Fields | Response |
|---------|--------|----------|
| `AgentLaunchRequest` | `agent_spec`, `dependency_selections` | `AgentLaunchResponse` |
| `RemoveAgentRequest` | `agent_id` | `AgentRemovalResponse` |
| `AgentListRequest` | `guild_id` | `AgentListResponse` |
| `RunningAgentListRequest` | `guild_id` | `AgentListResponse` |
| `AgentGetRequest` | `guild_id`, `agent_id` | `AgentInfoResponse` |
| `UserAgentCreationRequest` | `user_id`, `user_name` | `UserAgentCreationResponse` |
| `UserAgentGetRequest` | `user_id` | `AgentInfoResponse` |
| `AddRoutingRuleRequest` | `routing_rule` | `RoutingRuleUpdateResponse` |
| `RemoveRoutingRuleRequest` | `rule_hashid` | `RoutingRuleUpdateResponse` |
| `StopGuildRequest` | `guild_id`, `user_id` | `StopGuildResponse` |

A request for an unknown guild, agent or user gets a `BadInputResponse`. A second proxy for a user whose proxy is running gets a `ConflictResponse`. Removing an unknown agent or rule, or a user proxy that can't start, gets an `ErrorMessage`.

The manager also handles state requests on the `state_topic` (see [State Management](../../core/state_management.md)) and health checks on the `heartbeat` topic.

## Behavior

### Agent Management

1. The manager receives a request to launch or remove an agent
2. It launches or stops the agent, and updates the guild in the metastore
3. It sends the response. For a launch, that means the launch was requested, not that the agent is ready
4. It announces the changed guild to all agents with a `GuildUpdatedAnnouncement`

### User Agent Creation

1. The manager receives a request to create a user's proxy agent
2. It launches a `UserProxyAgent` for the user, or relaunches one that isn't running
3. It returns the proxy's ID and the topic to send the user's messages to

### Health Monitoring

1. Every 60 seconds the manager asks all agents for a heartbeat
2. It records each agent's health in the guild's state, and publishes a report on the `guild_status_topic` when it changes
3. It doesn't restart failed agents by itself. A `RetryAgentLaunchRequest` (in `rustic_ai.core.agents.system.launch`) relaunches them

## Sample Usage

This test asks the manager which agents the guild has. `run_guild` starts the guild with a manager:

```python
from rustic_ai.core.agents.system.models import AgentListRequest, AgentListResponse
from rustic_ai.core.agents.testutils import EchoAgent
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder
from rustic_ai.core.guild.dsl import GuildTopics
from rustic_ai.testing.guild import run_guild

echo = AgentBuilder(EchoAgent).set_id("echo").set_name("Echo").set_description("Repeats messages").build_spec()
builder = GuildBuilder("my_guild", "My Guild", "A guild with a manager").add_agent_spec(echo)

with run_guild(builder, listen_to=[GuildTopics.SYSTEM_TOPIC]) as guild:
    guild.publish(GuildTopics.SYSTEM_TOPIC, AgentListRequest(guild_id=guild.id))
    [answer] = guild.wait_for(AgentListResponse, topic=GuildTopics.SYSTEM_TOPIC)

agents = AgentListResponse.model_validate(answer.payload).agents
assert "echo" in [agent.id for agent in agents]
```

## Security Considerations

The `GuildManagerAgent` has privileged access to guild operations. In production environments:

1. Ensure that access to the guild manager is properly authenticated
2. Restrict which agents can send to the `system_topic`
3. Monitor guild manager activity for security events

## Notes and Limitations

- A bootstrapped guild can't launch its agents or keep state without its manager, so don't remove it
- Direct agent manipulation outside the guild manager may cause inconsistencies
- Agents and routes added through the manager are stored in the metastore, so they are there when the guild is bootstrapped from it again
