# MCP Integration

The MCP (Model Context Protocol) module enables Rustic AI agents to connect to MCP servers and use their tools. MCP is an open protocol that standardizes how AI applications connect to external data sources and tools.

## Overview

The MCP module provides:

- **MCPAgent**: An agent that connects to a single MCP server and exposes its tools
- **MCPClient**: A client for managing connections to MCP servers
- **Support for STDIO and HTTP transports**: Connect to local or remote MCP servers

## Installation

```bash
poetry add rusticai-mcp
```

## What is MCP?

The [Model Context Protocol](https://modelcontextprotocol.io/) is an open standard that enables AI applications to securely connect to external data sources and tools. MCP servers expose capabilities like:

- **Tools**: Functions the AI can call (e.g., file operations, web browsing, database queries)
- **Resources**: Data the AI can read (e.g., files, documents, API responses)
- **Prompts**: Pre-defined prompt templates

Rustic AI's MCP integration allows agents to call tools exposed by any MCP-compatible server.

## MCPAgent

`MCPAgent` connects to a single MCP server and handles tool call requests.

### Configuration

| Parameter | Type | Description |
|-----------|------|-------------|
| `server` | `MCPServerConfig` | MCP server configuration |

### MCPServerConfig

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `type` | `MCPClientType` | `STDIO` | Connection type: `STDIO` or `HTTP` (Streamable HTTP) |
| `command` | `str` | `None` | Command to execute (STDIO only) |
| `args` | `List[str]` | `[]` | Command arguments (STDIO only) |
| `env` | `Dict[str, str]` | `{}` | Environment variables (STDIO only) |
| `url` | `str` | `None` | Server URL (HTTP only) |
| `headers` | `Dict[str, str]` | `{}` | Additional HTTP headers, other than the authorization one (HTTP only) |
| `auth_header` | `str` | `Authorization` | Header that carries the `MCP_TOKEN` environment variable (HTTP only) |

### Basic Example

```python
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder
from rustic_ai.mcp.agent import MCPAgent
from rustic_ai.mcp.models import MCPAgentConfig, MCPServerConfig, MCPClientType

# Configure the MCP server connection
config = MCPAgentConfig(
    server=MCPServerConfig(
        type=MCPClientType.STDIO,
        command="npx",
        args=["-y", "@modelcontextprotocol/server-filesystem", "/path/to/allowed/directory"]
    )
)

# Create the agent spec
mcp_agent_spec = (
    AgentBuilder(MCPAgent)
    .set_id("FilesystemMCP")
    .set_name("Filesystem MCP Agent")
    .set_description("Provides filesystem access via MCP")
    .set_properties(config)
    .add_additional_topic("mcp_requests")
    .build_spec()
)

# Add to guild
guild = (
    GuildBuilder("mcp_guild", "MCP Demo", "Guild with MCP integration")
    .add_agent_spec(mcp_agent_spec)
    .launch("myorg")
)
```

### YAML Configuration

```yaml
agents:
  - id: FilesystemMCP
    name: Filesystem MCP Agent
    description: Provides filesystem access via MCP
    class_name: rustic_ai.mcp.agent.MCPAgent
    additional_topics:
      - mcp_requests
    properties:
      server:
        type: stdio
        command: npx
        args:
          - "-y"
          - "@modelcontextprotocol/server-filesystem"
          - "/path/to/allowed/directory"
```

## Connection Types

### STDIO (Local Processes)

STDIO connections spawn a local process and communicate via standard input/output. This is the most common connection type for local MCP servers.

```python
MCPServerConfig(
    type=MCPClientType.STDIO,
    command="npx",
    args=["-y", "@playwright/mcp@latest"],
    env={"DISPLAY": ":0"}  # Optional environment variables
)
```

### HTTP (Remote Servers)

HTTP connections communicate with remote MCP servers over the Streamable HTTP transport. If the server requires a token, set the `MCP_TOKEN` environment variable where the agent runs: it is sent as `Authorization: Bearer <MCP_TOKEN>`.

```python
MCPServerConfig(
    type=MCPClientType.HTTP,
    url="https://mcp.example.com/mcp",
    headers={"X-Workspace": "docs"}  # Optional additional headers
)
```

## Message Types

### CallToolRequest

Request to call a tool on an MCP server.

| Field | Type | Description |
|-------|------|-------------|
| `tool_name` | `str` | Name of the tool to call |
| `arguments` | `Dict` | Arguments to pass to the tool |

```python
from rustic_ai.mcp.models import CallToolRequest

request = CallToolRequest(
    tool_name="browser_navigate",
    arguments={"url": "https://example.com"}
)
```

### CallToolResponse

Response from a tool call.

| Field | Type | Description |
|-------|------|-------------|
| `results` | `List[ToolResult]` | List of results from the tool |
| `is_error` | `bool` | Whether an error occurred |
| `error` | `Optional[str]` | Error message if `is_error` is True |

### ToolResult

Individual result from a tool call.

| Field | Type | Description |
|-------|------|-------------|
| `type` | `Literal["text", "image", "resource"]` | Type of result |
| `content` | `Union[str, Dict]` | Result content |

## Complete Example: Playwright MCP

This example uses the Playwright MCP server for web automation. `run_guild` (from `rusticai-testing`) runs the guild and stops it at the end.

```python
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder
from rustic_ai.mcp.agent import MCPAgent
from rustic_ai.mcp.models import (
    CallToolRequest,
    CallToolResponse,
    MCPAgentConfig,
    MCPClientType,
    MCPServerConfig,
)
from rustic_ai.testing.guild import run_guild

# Configure Playwright MCP server
playwright_config = MCPAgentConfig(
    server=MCPServerConfig(
        type=MCPClientType.STDIO,
        command="npx",
        args=["-y", "@playwright/mcp@latest"]
    )
)

# Create agent spec
playwright_spec = (
    AgentBuilder(MCPAgent)
    .set_id("PlaywrightAgent")
    .set_name("Playwright MCP Agent")
    .set_description("Web automation via Playwright MCP")
    .set_properties(playwright_config)
    .add_additional_topic("mcp_requests")
    .build_spec()
)

builder = (
    GuildBuilder("playwright_guild", "Playwright Demo", "Web automation demo")
    .add_agent_spec(playwright_spec)
)

with run_guild(builder, listen_to=["mcp_requests"]) as guild:
    # Send a navigation request. The agent connects to the server on the first one.
    guild.publish(
        "mcp_requests",
        CallToolRequest(tool_name="browser_navigate", arguments={"url": "https://example.com"}),
    )

    # Wait for the response
    [message] = guild.wait_for(CallToolResponse, topic="mcp_requests", timeout=60)
    response = CallToolResponse.model_validate(message.payload)
    for result in response.results:
        print(f"Result ({result.type}): {str(result.content)[:200]}...")
```

## Popular MCP Servers

Here are some commonly used MCP servers:

| Server | Package | Purpose |
|--------|---------|---------|
| Filesystem | `@modelcontextprotocol/server-filesystem` | File operations |
| Playwright | `@playwright/mcp` | Web browsing and automation |
| GitHub | `@modelcontextprotocol/server-github` | GitHub API access |
| Postgres | `@modelcontextprotocol/server-postgres` | PostgreSQL database |
| Brave Search | `@modelcontextprotocol/server-brave-search` | Web search |
| Memory | `@modelcontextprotocol/server-memory` | Persistent memory |

Example configurations:

```python
# Filesystem server
MCPServerConfig(
    type=MCPClientType.STDIO,
    command="npx",
    args=["-y", "@modelcontextprotocol/server-filesystem", "/allowed/path"]
)

# GitHub server
MCPServerConfig(
    type=MCPClientType.STDIO,
    command="npx",
    args=["-y", "@modelcontextprotocol/server-github"],
    env={"GITHUB_PERSONAL_ACCESS_TOKEN": "ghp_xxxx"}
)

# Brave Search server
MCPServerConfig(
    type=MCPClientType.STDIO,
    command="npx",
    args=["-y", "@modelcontextprotocol/server-brave-search"],
    env={"BRAVE_API_KEY": "your-api-key"}
)
```

## Using with ReActAgent

MCPAgent can be combined with ReActAgent to create AI agents that can use MCP tools. The typical pattern is:

1. MCPAgent connects to MCP servers and handles `CallToolRequest` messages
2. ReActAgent uses skills/tools that send `CallToolRequest` to the MCP topic
3. Responses flow back to ReActAgent for reasoning

```mermaid
flowchart LR
    User --> ReAct[ReActAgent]
    ReAct -->|CallToolRequest| MCP[MCPAgent]
    MCP -->|CallToolResponse| ReAct
    MCP <-->|STDIO/HTTP| Server[MCP Server]
```

## Error Handling

MCPAgent handles errors gracefully:

- **Unknown Tool**: If `tool_name` is not offered by the server, returns `ToolNotAllowed` error with the list of available tools
- **Tool Discovery Failure**: If the agent cannot list tools from the server, returns `ToolDiscoveryFailed` error (retried on next request)
- **Tool Errors**: If tool execution fails, returns `ErrorProcessingMCPRequest` with details

All errors are sent via `ctx.send_error()` as `ErrorMessage` payloads.

## API Reference

### Classes

| Class | Description |
|-------|-------------|
| `MCPAgent` | Agent that connects to an MCP server |
| `MCPClient` | Client for MCP server communication |
| `MCPAgentConfig` | Configuration for MCPAgent |
| `MCPServerConfig` | MCP server connection settings |
| `CallToolRequest` | Request to call a tool |
| `CallToolResponse` | Response from a tool call |
| `ToolResult` | Individual tool result |
| `MCPClientType` | Enum: `STDIO`, `HTTP` |

### Imports

```python
from rustic_ai.mcp.agent import MCPAgent
from rustic_ai.mcp.client import MCPClient
from rustic_ai.mcp.models import (
    MCPAgentConfig,
    MCPServerConfig,
    MCPClientType,
    CallToolRequest,
    CallToolResponse,
    ToolResult,
)
```

## Related Documentation

- [ReAct Agent](../react_agent.md) - Combine with MCP for tool-using AI agents
- [Skills](../../skills/index.md) - Alternative tool system
- [Dependency Injection](../../howto/dependency_injection.md) - Configure agent dependencies
