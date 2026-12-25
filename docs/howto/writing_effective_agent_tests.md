# Writing Effective Tests for Rustic AI Agents

This guide provides practical advice and patterns for writing effective tests for Rustic AI agents. It builds on the concepts in the [Testing Agents](testing_agents.md) guide, with a focus on real-world testing examples from the Rustic AI codebase.

## Key Testing Patterns in Rustic AI

When examining tests across the Rustic AI ecosystem (including specialized agents like PlaywrightAgent, SERPAgent, and LiteLLMAgent), several effective patterns emerge:

1. **Isolation testing** with `wrap_agent_for_testing`
2. **Integration testing** with `run_guild`
3. **Targeted dependency mocking** for external service dependencies
4. **Waiting for messages** instead of sleeping
5. **Environment setup and cleanup** using pytest fixtures
6. **Conditional tests** that skip when external service credentials aren't available

## Testing External Service Agents

Many Rustic AI agents integrate with external services like APIs, databases, or other tools. Here's a pattern for testing such agents:

```python
import pytest
import os
from unittest.mock import patch

from rustic_ai.core.guild.builders import AgentBuilder
from rustic_ai.core.messaging.core.message import AgentTag, Message
from rustic_ai.core.utils.priority import Priority
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.gemstone_id import GemstoneGenerator
from rustic_ai.testing.helpers import wrap_agent_for_testing
from your_module.agent import YourServiceAgent, ServiceRequest, ServiceResponse

@pytest.fixture
def generator():
    # Generates message IDs
    return GemstoneGenerator(machine_id=1)

class TestYourServiceAgent:
    # Test with real API if credentials are available
    @pytest.mark.skipif(
        os.getenv("YOUR_API_KEY") is None, 
        reason="YOUR_API_KEY environment variable not set"
    )
    def test_with_real_api(self, generator):
        # Create and wrap the agent
        agent, results = wrap_agent_for_testing(
            AgentBuilder(YourServiceAgent)
            .set_name("TestServiceAgent")
            .set_id("test_agent")
            .set_description("Test Service Agent")
            .build_spec(),
        )
        
        # Create a test request message
        request = Message(
            topics="default_topic",
            sender=AgentTag(id="testerId", name="tester"),
            format=get_qualified_class_name(ServiceRequest),
            payload={"param1": "value1", "param2": "value2"},
            id_obj=generator.get_id(Priority.NORMAL),
        )
        
        # Send the message
        agent._on_message(request)
        
        # Assert on the results
        assert len(results) == 1
        assert results[0].in_response_to == request.id
        
        # Validate the response
        response = ServiceResponse.model_validate(results[0].payload)
        assert response.success == True
        assert response.data is not None
    
    # Test with mocked API
    def test_with_mocked_api(self, generator):
        # Mock the external service
        with patch("your_module.service.Client.call_api") as mock_api:
            # Configure the mock
            mock_api.return_value = {"result": "mocked_data"}
            
            # Create and wrap the agent
            agent, results = wrap_agent_for_testing(
                AgentBuilder(YourServiceAgent)
                .set_name("TestServiceAgent")
                .set_id("test_agent")
                .set_description("Test Service Agent")
                .build_spec(),
            )
            
            # Create a test request message
            request = Message(
                topics="default_topic",
                sender=AgentTag(id="testerId", name="tester"),
                format=get_qualified_class_name(ServiceRequest),
                payload={"param1": "value1", "param2": "value2"},
                id_obj=generator.get_id(Priority.NORMAL),
            )
            
            # Send the message
            agent._on_message(request)
            
            # Assert the mock was called correctly
            mock_api.assert_called_once_with("value1", "value2")
            
            # Assert on the results
            assert len(results) == 1
            response = ServiceResponse.model_validate(results[0].payload)
            assert response.data["result"] == "mocked_data"
```

## Testing Asynchronous Agents

Agents with asynchronous handlers (like web scraping or API calls) are tested like any other. `_on_message` returns when the handler is done, so there is no need to wait, or for an asynchronous test:

```python
from rustic_ai.core.guild.builders import AgentBuilder
from rustic_ai.testing.helpers import wrap_agent_for_testing
from your_module.agent import AsyncAgent

class TestAsyncAgent:
    def test_async_operation(self, generator):
        # Create and wrap the agent
        agent, results = wrap_agent_for_testing(
            AgentBuilder(AsyncAgent)
            .set_name("TestAsyncAgent")
            .set_id("test_agent")
            .set_description("Test Async Agent")
            .build_spec(),
        )
        
        # Create and send a test message
        message = create_message(generator)
        agent._on_message(message)
        
        # Now perform assertions
        assert len(results) > 0
        # ... more specific assertions ...
```

## Testing with External Dependencies

Agents often depend on external services. You can inject mock or real dependencies during testing:

```python
from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import DependencySpec
from rustic_ai.testing.helpers import wrap_agent_for_testing

def test_agent_with_dependencies(generator):
    # Define test dependencies
    filesystem = DependencySpec(
        class_name="rustic_ai.core.guild.agent_ext.depends.filesystem.FileSystemResolver",
        properties={
            "path_base": "/tmp/test", 
            "protocol": "file",
            "storage_options": {"auto_mkdir": True},
        },
    )
    
    # Create and wrap the agent with dependencies
    agent, results = wrap_agent_for_testing(
        AgentBuilder(YourAgent)
        .set_id("test_agent")
        .set_name("TestAgent")
        .set_description("Test Agent")
        .build_spec(),
        {"filesystem": filesystem},  # Inject dependencies here
    )
    
    # Create and send a test message
    # ... code to create and send message ...
    
    # You can even access and test the injected dependency.
    # Leave out agent.id if the agent depends on "filesystem:guild".
    fs = filesystem.to_resolver().get_or_resolve(agent.get_organization(), agent.guild_id, agent.id)
    assert fs.exists(some_path)
```

## Testing Agent Error Handling

Good agent tests not only verify correct behavior but also proper error handling. When a handler raises an exception, the agent sends an `ErrorMessage` with the exception's text in `error_message`:

```python
def test_error_handling():
    # Create and wrap the agent
    agent, results = wrap_agent_for_testing(
        AgentBuilder(YourAgent)
        .set_name("TestAgent")
        .set_id("test_agent")
        .set_description("Test Agent")
        .build_spec(),
    )
    
    # 1. Test with invalid input
    invalid_message = create_message_with_invalid_payload()
    agent._on_message(invalid_message)
    
    # Verify agent produces appropriate error response
    assert len(results) == 1
    assert results[0].is_error_message
    assert "Invalid input" in results[0].payload["error_message"]
    
    # 2. Test when a dependency fails
    with patch("some_dependency.method") as mock_dep:
        mock_dep.side_effect = Exception("Dependency failed")
        
        results.clear()  # Clear previous results
        valid_message = create_valid_message()
        agent._on_message(valid_message)
        
        # Verify agent handles dependency failure gracefully
        assert len(results) == 1
        assert results[0].is_error_message
        assert "Dependency failed" in results[0].payload["error_message"]
```

## Integration Testing with `run_guild`

`run_guild` runs a whole guild, and lets the test talk to it as its user does. See [Testing Agents](testing_agents.md#integration-testing-with-multiple-agents) for all it can do:

```python
from rustic_ai.core.guild.builders import AgentBuilder, GuildBuilder
from rustic_ai.testing.guild import run_guild

def test_agent_interaction():
    # Create a guild with your test agents
    agent1_spec = AgentBuilder(Agent1Class).set_name("Agent1").set_description("First agent").build_spec()
    agent2_spec = AgentBuilder(Agent2Class).set_name("Agent2").set_description("Second agent").build_spec()
    guild_builder = (
        GuildBuilder("test_guild", "Test Guild", "Guild for testing")
        .add_agent_spec(agent1_spec)
        .add_agent_spec(agent2_spec)
    )
    
    # The agents talk on the default topic, so listen to it. The guild is stopped at the end.
    with run_guild(guild_builder, listen_to=["default_topic"]) as guild:
        # Send an initial message to trigger interaction
        guild.send(StartMessage(data="test"))
        
        # Wait for the last message
        [result] = guild.wait_for(FinalResult, topic="default_topic")
        assert result.sender.name == "Agent2"
        
        # Verify that the first agent answered too, and that no agent failed
        assert len(guild.messages(IntermediateResult, topic="default_topic")) == 1
        assert guild.errors() == []
```

## Testing LLM-based Agents

For agents that use language models (like LLMAgent), you can use the mock_response pattern:

```python
from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    ChatCompletionRequest, UserMessage
)
from rustic_ai.core.guild.builders import AgentBuilder
from rustic_ai.core.guild.dsl import DependencySpec
from rustic_ai.core.messaging.core.message import AgentTag, Message
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.priority import Priority
from rustic_ai.llm_agent.llm_agent import LLMAgent
from rustic_ai.testing.helpers import wrap_agent_for_testing

def test_llm_agent(generator, tmp_path):
    # Create and wrap the LLM agent, with the dependencies it needs
    agent, results = wrap_agent_for_testing(
        AgentBuilder(LLMAgent)
        .set_name("Test LLM Agent")
        .set_id("llm_agent")
        .set_description("Test LLM Agent")
        .build_spec(),
        {
            "llm": DependencySpec(
                class_name="rustic_ai.litellm.agent_ext.llm.LiteLLMResolver",
                properties={"model": "gpt-4o"},
            ),
            "filesystem": DependencySpec(
                class_name="rustic_ai.core.guild.agent_ext.depends.filesystem.FileSystemResolver",
                properties={"path_base": str(tmp_path), "protocol": "file", "storage_options": {}},
            ),
        },
    )
    
    # Create a request with a mock response to avoid real API calls
    chat_completion_request = ChatCompletionRequest(
        messages=[UserMessage(content="What is the capital of France?")],
        mock_response="The capital of France is Paris.",  # Mock response
    )
    
    # Send the request
    agent._on_message(
        Message(
            topics="default_topic",
            sender=AgentTag(id="testerId", name="tester"),
            format=get_qualified_class_name(ChatCompletionRequest),
            payload=chat_completion_request.model_dump(),
            id_obj=generator.get_id(Priority.NORMAL),
        )
    )
    
    # Check the results
    assert len(results) == 1
    assert "Paris" in results[0].payload["choices"][0]["message"]["content"]
```

## Common Testing Pitfalls and Solutions

### 1. Race Conditions

**Problem**: Tests of a guild sometimes pass, sometimes fail due to timing issues.

**Solution**: Wait for what you expect, instead of sleeping. If it doesn't come in time, the test fails with what the guild sent:

```python
with run_guild(guild_builder) as guild:
    guild.send(StartMessage(data="test"))
    
    # Wait for a message
    [result] = guild.wait_for(FinalResult, timeout=30)
    
    # Wait for anything else
    guild.wait_until(lambda: output_file.exists())
```

### 2. Resource Cleanup in Tests

**Problem**: Tests leave behind resources that affect other tests.

**Solution**: Use pytest fixtures with cleanup:

```python
@pytest.fixture
def resource_fixture():
    # Setup
    resource = create_resource()
    
    yield resource  # Provide the resource to the test
    
    # Cleanup (always runs, even if test fails)
    resource.cleanup()
```

### 3. External Service Dependency

**Problem**: Tests fail when run without access to external services.

**Solution**: Use `pytest.mark.skipif` to conditionally skip tests:

```python
@pytest.mark.skipif(
    os.getenv("REQUIRED_API_KEY") is None,
    reason="API key not available"
)
def test_with_external_service():
    # Test that requires external service
    ...
```

## Best Practices Summary

1. **Parametrize Common Tests**: Use `@pytest.mark.parametrize` to run the same test with different inputs.

2. **Keep Dependencies Consistent**: Use the same dependency structure in tests as in production code.

3. **Test Failure Modes**: Don't just test the happy path; test how your agent handles errors.

4. **Mock External Services**: Use `unittest.mock.patch` to replace external API calls.

5. **Combine Unit and Integration Tests**: Test components in isolation first, then together.

6. **Use Descriptive Test Names**: Make your test names describe the behavior being tested.

7. **Isolate Test State**: Ensure tests don't interfere with each other's state.

## Real-World Examples from Rustic AI

To see these patterns in action, examine the test suites for these agents:

1. **PlaywrightAgent**: Tests asynchronous web scraping with injected filesystem dependency
2. **SERPAgent**: Tests API calls with both real and mocked services
3. **LiteLLMAgent**: Tests LLM integration with mock responses

These examples demonstrate how to effectively test agents with different requirements and complexity levels.

## Conclusion

Effective testing is crucial for building reliable agent-based systems. By following these patterns and guidelines, you can create tests that validate your agents' behavior, handle edge cases, and catch regressions early. Remember that good tests not only verify that the right thing happens when the right input is provided, but also that the right thing happens when something goes wrong. 