# Creating a Guild with Multiple Agents

This guide will walk you through creating a guild with multiple agents that interact with each other using Rustic AI. In Rustic AI, a Guild serves as a container and coordination mechanism for a collection of agents.

## Prerequisites

Before you begin, make sure you have:
- Installed Rustic AI and its dependencies
- Basic understanding of agents (see [Creating Your First Agent](creating_your_first_agent.md))
- Familiarity with Rustic AI [core concepts](../core/index.md)

## Understanding Guilds

A Guild in Rustic AI:
- Serves as a container for multiple agents
- Manages communication between agents
- Handles message routing
- Provides shared resources and dependencies
- Manages the lifecycle of agents

## Step 1: Design Your Agent System

Before coding, it's helpful to plan your multi-agent system:

1. **Identify the agents** needed and their responsibilities
2. **Define message models** for communication between agents
3. **Plan message flows** and routing between agents

For this example, we'll create a simple system with:
- A `GreeterAgent` that responds to greeting requests
- A `ProcessorAgent` that processes data

We'll talk to them as a user of the guild, with `run_guild` from the `rusticai-testing` package.

## Step 2: Define Message Models

Let's define our message models:

```python
from pydantic import BaseModel
from typing import Dict, Any, List

class GreetRequest(BaseModel):
    """A request for a greeting."""
    name: str

class GreetResponse(BaseModel):
    """A response with a greeting."""
    greeting: str

class ProcessRequest(BaseModel):
    """A request to process some data."""
    data: Dict[str, Any]
    operation: str

class ProcessResponse(BaseModel):
    """A response with processed data."""
    result: Dict[str, Any]
    processing_time: float
```

## Step 3: Implement Your Agents

Now, let's implement our agents:

### Greeter Agent

```python
from rustic_ai.core.guild import Agent, agent
from rustic_ai.core.guild.dsl import AgentSpec, BaseAgentProps
import time

class GreeterAgent(Agent[BaseAgentProps]):
    """An agent that responds to greeting requests."""

    def __init__(self):
        print(f"GreeterAgent initialized with ID: {self.id}")

    @agent.processor(clz=GreetRequest)
    def greet(self, ctx: agent.ProcessContext[GreetRequest]):
        """Process a greeting request and respond with a greeting."""
        name = ctx.payload.name
        print(f"[{self.name}] Received greeting request for: {name}")

        # Create and send a response
        response = GreetResponse(greeting=f"Hello, {name}!")
        ctx.send(response)
        print(f"[{self.name}] Sent response: {response.greeting}")
```

### Processor Agent

```python
class ProcessorAgent(Agent[BaseAgentProps]):
    """An agent that processes data requests."""

    def __init__(self):
        print(f"ProcessorAgent initialized with ID: {self.id}")

    @agent.processor(clz=ProcessRequest)
    def process_data(self, ctx: agent.ProcessContext[ProcessRequest]):
        """Process a data processing request."""
        data = ctx.payload.data
        operation = ctx.payload.operation

        print(f"[{self.name}] Processing {operation} on data: {data}")

        # Simulate processing
        start_time = time.time()
        result = self._perform_operation(data, operation)
        processing_time = time.time() - start_time

        # Send the response
        ctx.send(ProcessResponse(
            result=result,
            processing_time=processing_time
        ))
        print(f"[{self.name}] Sent processing result. Time: {processing_time:.4f}s")

    def _perform_operation(self, data: Dict[str, Any], operation: str) -> Dict[str, Any]:
        """Perform an operation on the data."""
        if operation == "count":
            return {"count": len(data)}
        elif operation == "sum":
            return {"sum": sum(data.values() if isinstance(data.values(), list) else data.values())}
        elif operation == "uppercase":
            return {k: v.upper() if isinstance(v, str) else v for k, v in data.items()}
        else:
            return {"error": f"Unknown operation: {operation}"}
```

## Step 4: Create and Configure a Guild

Now, let's create a guild and add our agents to it:

```python
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder

# Create agent specs
greeter_agent_spec = AgentBuilder(GreeterAgent) \
    .set_name("Greeter") \
    .set_description("An agent that responds to greeting requests") \
    .build_spec()

processor_agent_spec = AgentBuilder(ProcessorAgent) \
    .set_name("Processor") \
    .set_description("An agent that processes data requests") \
    .build_spec()

# Create a guild with the agents
guild_builder = GuildBuilder("demo_guild", "Demo Guild", "A demonstration guild with multiple agents") \
    .add_agent_spec(greeter_agent_spec) \
    .add_agent_spec(processor_agent_spec)
```

To try it, use `run_guild`. It starts the guild with a user in its chat, and stops it at the end:

```python
from rustic_ai.testing.guild import run_guild

# The agents answer on the default topic, so listen to it
with run_guild(guild_builder, listen_to=["default_topic"]) as guild:
    print("\nTesting the Greeter Agent...")
    guild.send(GreetRequest(name="World"))
    [greeting] = guild.wait_for(GreetResponse, topic="default_topic")
    print(f"{greeting.sender.name}: {greeting.payload['greeting']}")

    print("\nTesting the Processor Agent...")
    guild.send(ProcessRequest(data={"a": 1, "b": 2, "c": 3}, operation="sum"))
    [processed] = guild.wait_for(ProcessResponse, topic="default_topic")
    print(f"{processed.sender.name}: {processed.payload['result']}")
```

## Step 5: Adding Custom Routing

So far the user doesn't see the answers: they stay on the default topic. A route tells the guild where an agent's messages go. Send the greeter's answers to the topic that all users of the guild get:

```python
from rustic_ai.core.agents.utils.user_proxy_agent import UserProxyAgent
from rustic_ai.core.guild.builders import RouteBuilder

# Define a route for the greeter's answers
route = RouteBuilder(greeter_agent_spec) \
    .on_message_format(GreetResponse) \
    .set_destination_topics(UserProxyAgent.BROADCAST_TOPIC) \
    .set_route_times(-1) \
    .build()

# Add the route to the guild
guild_builder.add_route(route)

with run_guild(guild_builder) as guild:
    guild.send(GreetRequest(name="World"))
    [greeting] = guild.wait_for(GreetResponse)  # Now it's in the chat
```

`set_route_times(-1)` applies the route every time. By default, a route applies once per request.

## Step 6: Using Guild Specifications

For more complex guilds, it's often easier to define them in a JSON specification file:

```json
{
  "id": "demo_guild",
  "name": "Demo Guild",
  "description": "A demonstration guild with multiple agents",
  "agents": [
    {
      "id": "greeter_agent",
      "name": "Greeter Agent",
      "description": "An agent that handles greeting requests",
      "class_name": "path.to.GreeterAgent",
      "additional_topics": [],
      "properties": {},
      "listen_to_default_topic": true
    },
    {
      "id": "processor_agent",
      "name": "Processor Agent",
      "description": "An agent that processes data",
      "class_name": "path.to.ProcessorAgent",
      "additional_topics": [],
      "properties": {},
      "listen_to_default_topic": true
    }
  ],
  "routes": {
    "steps": [
      {
        "agent": {"name": "Greeter Agent"},
        "destination": {"topics": "user_message_broadcast"},
        "route_times": -1
      },
      {
        "agent": {"name": "Processor Agent"},
        "destination": {"topics": "user_message_broadcast"},
        "route_times": -1
      }
    ]
  }
}
```

You can load this specification using:

```python
from rustic_ai.core.guild.builders import GuildBuilder

# Load the guild specification from a file, and launch the guild
guild = GuildBuilder.from_json_file("demo_guild_spec.json").launch(organization_id="myawesomeorgid")
```

## Advanced Guild Features

### Shared Dependencies

You can define dependencies at the guild level that are shared by all agents:

```python
from rustic_ai.core.guild.dsl import DependencySpec

# Create a guild with shared dependencies
guild = GuildBuilder("demo_guild", "Demo Guild", "A demonstration guild")

# Add a shared dependency
guild.add_dependency_resolver(
    "database",
    DependencySpec(
        class_name="path.to.DatabaseResolver",
        properties={"connection_string": "sqlite:///guild.db"}
    )
)

# Launch the guild
guild = guild.launch(organization_id="myawesomeorgid")
```

### Custom Topics

You can create custom topics for message routing. Here, the user's greeting requests go to a topic that only the greeter listens to:

```python
# Create an agent that listens to a custom topic, and not to the default one
greeter_agent_spec = AgentBuilder(GreeterAgent) \
    .set_name("Greeter") \
    .set_description("An agent that responds to greeting requests") \
    .add_additional_topic("greeting_topic") \
    .listen_to_default_topic(False) \
    .build_spec()

guild_builder = GuildBuilder("demo_guild", "Demo Guild", "A demonstration guild") \
    .add_agent_spec(greeter_agent_spec)

# Route the user's greeting requests to the custom topic
guild_builder.add_route(
    RouteBuilder(UserProxyAgent)
    .on_message_format(GreetRequest)
    .set_destination_topics("greeting_topic")
    .set_route_times(-1)
    .build()
)
```

## Next Steps

Now that you've created a guild with multiple agents, you might want to:

- Learn about [state management](state_management.md) for sharing state between agents
- Explore [dependency injection](dependency_injection.md) for more complex agent configurations
- Understand how to [debug and test](testing_agents.md) multi-agent systems

