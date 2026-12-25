# Guild Specifications

This guide explains how to create and work with Guild Specifications (GuildSpec) in Rustic AI.

## What is a GuildSpec?

A `GuildSpec` is a declarative blueprint that defines the structure and behavior of a Guild. It specifies which agents are part of the guild, how they communicate, how they're executed, and what dependencies they have access to.

## Creating a GuildSpec

There are two main ways to create a `GuildSpec`:

### 1. Using the GuildBuilder API

The `GuildBuilder` provides a fluent interface for constructing guild specifications programmatically:

```python
from rustic_ai.core.guild.builders import GuildBuilder, AgentBuilder
from rustic_ai.core.agents.utils.user_proxy_agent import UserProxyAgent
from rustic_ai.litellm.agent import LiteLLMAgent

# Create a guild builder
guild_builder = GuildBuilder(guild_name="MyGuild") \
    .set_description("An example guild") \
    .set_execution_engine("rustic_ai.core.guild.execution.sync.sync_exec_engine.SyncExecutionEngine") \
    .set_messaging(
        backend_module="rustic_ai.core.messaging.backend",
        backend_class="InMemoryMessagingBackend",
        backend_config={}
    )

# Add agent specifications
user_agent_spec = AgentBuilder(UserProxyAgent) \
    .set_id("user_agent") \
    .set_name("User Interface") \
    .set_description("Handles user interactions") \
    .set_properties({"user_id": "user_1"}) \
    .build_spec()

llm_agent_spec = AgentBuilder(LiteLLMAgent) \
    .set_id("llm_agent") \
    .set_name("Language Model") \
    .set_description("Processes language tasks") \
    .set_properties({
        "model": "gpt-3.5-turbo"
    }) \
    .build_spec()

# Add the agents to the guild
guild_builder.add_agent_spec(user_agent_spec)
guild_builder.add_agent_spec(llm_agent_spec)

# Build the GuildSpec
guild_spec = guild_builder.build_spec()
```

### 2. Using YAML or JSON Configuration

You can also define your guild specification in a YAML or JSON file:

```yaml
id: "my_guild_01"
name: "MyGuild"
description: "An example guild"
properties:
  execution_engine: "rustic_ai.core.guild.execution.sync.sync_exec_engine.SyncExecutionEngine"
  messaging:
    backend_module: "rustic_ai.core.messaging.backend"
    backend_class: "InMemoryMessagingBackend"
    backend_config: {}
agents:
  - id: "user_agent"
    name: "User Interface"
    description: "Handles user interactions"
    class_name: "rustic_ai.core.agents.utils.user_proxy_agent.UserProxyAgent"
    properties:
      user_id: "user_1"
  - id: "llm_agent"
    name: "Language Model"
    description: "Processes language tasks"
    class_name: "rustic_ai.litellm.agent.LiteLLMAgent"
    properties:
      model: "gpt-3.5-turbo"
```

Then load it in your code:

```python
from rustic_ai.core.guild.dsl import GuildSpec
import yaml

# Load from YAML file
with open("my_guild.yaml", "r") as f:
    guild_data = yaml.safe_load(f)

# Parse into a GuildSpec
guild_spec = GuildSpec.model_validate(guild_data)
```

## Modular Guild Specifications (recommended)

Guild specs can be split across multiple YAML files and stitched together with the `!include` and `!code` tags. This keeps large guilds organized and lets you reuse common pieces (agents, routes, prompts) across specs.

### When to use modular specs
- You have several agents with shared defaults
- Routes or dependencies are reused across guilds
- LLM prompts or tool configs live in separate files (markdown, json, etc.)

### Minimal modular layout
```
guilds/
    research/
        guild.yaml          # root spec
        agents/
            llm.yaml
            orchestrator.yaml
        routes.yaml
        prompts/
            llm_system_prompt.md
```

### Root guild.yaml example
```yaml
id: research_guild
name: Research Guild
description: Modular guild with reusable pieces
agents:
    - !include agents/llm.yaml
    - !include agents/orchestrator.yaml
routes: !include routes.yaml
```

### Agent with external prompt
```yaml
id: research_llm
name: Research LLM
description: Answers research questions
class_name: rustic_ai.llm_agent.llm_agent.LLMAgent
properties:
    model: gpt-4o
    default_system_prompt: !code ../prompts/llm_system_prompt.md
```

### Route with JSONata transformer
```yaml
steps:
    - agent:
          name: Orchestrator
      transformer:
          style: content_based_router
          handler: !code routes/decision.jsonata
```

### Loading a modular spec
```python
from rustic_ai.core.guild.builders import GuildBuilder

builder = GuildBuilder.from_yaml_file("guilds/research/guild.yaml")
guild = builder.launch(organization_id="myorg")
```

**Tips**
- Paths in `!include` and `!code` are resolved relative to the YAML file that declares them.
- Keep prompts and long strings in `.md`/`.txt` files; keep routes/logic in separate `.yaml` or `.jsonata` files.
- Validate with `poetry run pytest core/tests/guild/test_llm_prompt_loading.py` if you change prompt file extensions.

## Checking a spec for mistakes

Loading a spec is tolerant, so that an older version can read a newer one: a setting it doesn't know is ignored, and an agent whose package isn't installed is accepted. `validate_deployable()` is strict. Call it while you write a guild, and in your tests:

```python
from rustic_ai.core.guild.builders import GuildBuilder

guild_spec = GuildBuilder.from_yaml_file("path/to/guild.yaml").validate_deployable()
```

It raises a `SpecCheckError` that lists every mistake it finds, with its place in the spec:

- a setting nothing reads, such as `route_time` for `route_times`
- a broken JSONata or CEL expression, in a route, a predicate or an agent's properties
- a route for an agent that isn't in the guild
- a `method_name` or predicate for a method the agent doesn't have
- a transformer `style` that contradicts its fields

Settings nothing reads are found only when the builder was made from a file, a string or a dictionary: a `GuildSpec` or `AgentSpec` has already dropped them. Keep notes in YAML comments, not in made-up keys.

An expression can also be well formed and still fail when it runs, for example because it calls a function that doesn't exist. See [Expressions that fail while running](../core/messaging.md#expressions-that-fail-while-running).

The guild manager runs the same check when a guild starts. There it only logs a warning for each mistake, and the guild opens.

If your own agent sends under a name that isn't one of its methods, list that name in the class's `other_send_names`, so that a route may use it. If your agent's properties hold an expression, declare the field in `expression_fields`, for example `expression_fields: ClassVar[Dict[str, str]] = {"condition": "jsonata"}`.

## Key Components of a GuildSpec

A complete `GuildSpec` includes:

- **Basic Information**: `id`, `name`, `description`
- **Properties**: Configures execution engines, messaging systems, etc.
- **Agents**: List of `AgentSpec` objects defining the member agents
- **Dependencies**: Resources available to agents via dependency injection
- **Routes**: Message routing rules for agent communication

## Instantiating a Guild from a GuildSpec

Once you have a `GuildSpec`, you can instantiate and launch a guild:

```python
# For development and testing
guild = guild_builder.launch(organization_id="myawesomeorgid")

# For production (with persistence)
guild = guild_builder.bootstrap(metastore_database_url="sqlite:///guild_store.db", organization_id="myawesomeorgid")
```

## Persisting and Loading GuildSpecs

You can save and load guild specifications:

```python
# Save to JSON
guild_spec_json = guild_spec.model_dump_json(indent=2)
with open("guild_spec.json", "w") as f:
    f.write(guild_spec_json)

# Load from JSON
from rustic_ai.core.guild.dsl import GuildSpec
import json

with open("guild_spec.json", "r") as f:
    loaded_spec_data = json.load(f)

loaded_guild_spec = GuildSpec.model_validate(loaded_spec_data)
```

## Best Practices

1. **Modular Design**: Break complex guilds into logical groups of agents
2. **Clear Naming**: Use descriptive names for guilds and agents
3. **Version Control**: Store guild specifications in version control
4. **Environment Variables**: Use environment variables for sensitive configuration
5. **Documentation**: Include clear descriptions for guilds and agents

For more detailed information about guilds, see the [Guilds](../core/guilds.md) core documentation. 
