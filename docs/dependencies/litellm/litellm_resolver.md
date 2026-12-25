# LiteLLMResolver

The `LiteLLMResolver` provides a unified interface for interacting with large language models (LLMs) from various providers like OpenAI, Anthropic, Google, and others. It leverages the [LiteLLM](https://github.com/BerriAI/litellm) library to standardize API calls across different LLM providers.

## Overview

- **Type**: `DependencyResolver[LLM]`
- **Provided Dependency**: `LLM`
- **Package**: `rustic_ai.litellm.agent_ext.llm`

## Features

- **Provider Agnostic**: Consistent interface across different LLM providers
- **Model Switching**: Easily switch between models without changing code
- **Usage Tracking**: Each response has its token usage
- **Async API**: Support for both synchronous and asynchronous calls

## Configuration

The resolver takes:

| Parameter | Type | Description | Default |
|-----------|------|-------------|---------|
| `model` | `str` | Model identifier (e.g., `"gpt-4"`, `"claude-3-opus"`) | Required |
| `conf` | `dict` | More settings (`LiteLLMConf`), the main ones below | `{}` |

`conf` holds:

| Field | Type | Description | Default |
|-------|------|-------------|---------|
| `base_url` | `str` | Custom base URL for API requests | Provider's default URL |
| `api_version` | `str` | API version | `None` |
| `custom_llm_provider` | `str` | Provider to use, such as `"bedrock"` | `None` (from the model's name) |
| `timeout` | `float` | Request timeout in seconds | `None` (LiteLLM's default) |
| `messages` | `list` | Messages to send before each prompt, such as a system message | `None` |
| `vertex_project`, `vertex_location` | `str` | Google Cloud project and region, for Vertex AI | `None` (use `VERTEXAI_PROJECT`, `VERTEXAI_LOCATION`) |

Other fields are ignored. Settings such as `temperature` and `max_tokens` belong to each `ChatCompletionRequest`.

## Usage

### Guild Configuration

```python
from rustic_ai.core.guild.builders import GuildBuilder
from rustic_ai.core.guild.dsl import DependencySpec

guild_builder = (
    GuildBuilder("llm_guild", "LLM Guild", "Guild with LLM capabilities")
    .add_dependency_resolver(
        "llm",
        DependencySpec(
            class_name="rustic_ai.litellm.agent_ext.llm.LiteLLMResolver",
            properties={
                "model": "gpt-4",
                "conf": {"timeout": 60}
            }
        )
    )
)
```

### Agent Usage

```python
from rustic_ai.core.guild import Agent, agent
from rustic_ai.litellm.agent_ext.llm import LLM
from rustic_ai.core.guild.agent_ext.depends.llm.models import ChatCompletionRequest, SystemMessage, UserMessage

class LLMAgent(Agent):
    @agent.processor(clz=QueryRequest, depends_on=["llm"])
    def process_query(self, ctx: agent.ProcessContext, llm: LLM):
        query = ctx.payload.query
        
        # Create chat completion request
        request = ChatCompletionRequest(
            messages=[
                SystemMessage(content="You are a helpful assistant."),
                UserMessage(content=query)
            ],
            temperature=0.5,
            max_tokens=1000
        )
        
        # Call the LLM
        response = llm.completion(request)
        
        # Send response back
        ctx.send_dict({
            "response": response.choices[0].message.content,
            "model": response.model,
            "usage": {
                "prompt_tokens": response.usage.prompt_tokens,
                "completion_tokens": response.usage.completion_tokens,
                "total_tokens": response.usage.total_tokens
            }
        })
```

## Asynchronous Usage

```python
@agent.processor(clz=QueryRequest, depends_on=["llm"])
async def process_query_async(self, ctx: agent.ProcessContext, llm: LLM):
    query = ctx.payload.query
    
    # Create chat completion request
    request = ChatCompletionRequest(
        messages=[
            SystemMessage(content="You are a helpful assistant."),
            UserMessage(content=query)
        ]
    )
    
    # Call the LLM asynchronously
    response = await llm.async_completion(request)
    
    # Send response back
    ctx.send_dict({
        "response": response.choices[0].message.content,
        "model": response.model
    })
```

## Supported LLM Providers

The LiteLLMResolver supports a wide range of LLM providers through the LiteLLM library:

- **OpenAI**: GPT-3.5, GPT-4, etc.
- **Anthropic**: Claude, Claude Instant, etc.
- **Google**: Gemini, PaLM, etc.
- **Azure OpenAI**: Hosted OpenAI models
- **HuggingFace**: Open source models
- **Cohere**: Command models
- **Many others**: See [LiteLLM documentation](https://github.com/BerriAI/litellm#supported-models) for the full list

## Model Specification

Models are specified using the format defined by LiteLLM. Some examples:

| Provider | Model Specification |
|----------|---------------------|
| OpenAI | `"gpt-4"`, `"gpt-3.5-turbo"` |
| Anthropic | `"anthropic/claude-3-opus"`, `"anthropic/claude-instant-1"` |
| Google | `"google/gemini-pro"` |
| Azure OpenAI | `"azure/gpt-4"` |
| HuggingFace | `"huggingface/meta-llama/Llama-2-7b"` |

## API Keys

API keys come from environment variables, such as `OPENAI_API_KEY` and `ANTHROPIC_API_KEY`. The resolver has no property for them.

## Cost Management

You can access usage information from the response:

```python
response = llm.completion(request)
prompt_tokens = response.usage.prompt_tokens
completion_tokens = response.usage.completion_tokens
total_tokens = response.usage.total_tokens

# Estimate cost (provider and model dependent)
estimated_cost = total_tokens * 0.00002  # Example rate for GPT-3.5-turbo
```

## Error Handling

A call that fails raises one of [LiteLLM's exceptions](https://docs.litellm.ai/docs/exception_mapping), which are the same for all providers:

```python
import time

import litellm

try:
    response = llm.completion(request)
except litellm.RateLimitError:
    # Wait, and retry
    time.sleep(5)
    response = llm.completion(request)
except litellm.ContextWindowExceededError:
    # Keep only the system message and the last question
    shorter = request.model_copy(update={"messages": [request.messages[0], request.messages[-1]]})
    response = llm.completion(shorter)
```

An agent that doesn't catch the exception sends an `ErrorMessage` instead of an answer.

## Example: Multimodal Input

For models that support images (like GPT-4 Vision):

```python
from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    ArrayOfContentParts,
    ChatCompletionRequest,
    ImageContentPart,
    ImageUrl,
    TextContentPart,
    UserMessage,
)

request = ChatCompletionRequest(
    messages=[
        UserMessage(
            content=ArrayOfContentParts([
                TextContentPart(text="What's in this image?"),
                ImageContentPart(image_url=ImageUrl(url="https://example.com/image.jpg")),
            ])
        )
    ]
)

response = llm.completion(request)
```

## Related Resolvers

Other LLM-related resolvers that might be useful in conjunction with LiteLLMResolver:

- OpenAI Embeddings (from LangChain package)
- Vector stores (for retrieval-augmented generation)
- KV stores (for caching responses) 