# PythonExecExecutorResolver

The `PythonExecExecutorResolver` lets agents execute Python code dynamically. It has safeguards like import whitelisting, but it runs the code with `exec()` in the agent's own process: it is not safe for untrusted code.

## Overview

- **Type**: `DependencyResolver[CodeExecutor]`
- **Provided Dependency**: `PythonExecExecutor`
- **Package**: `rustic_ai.core.guild.agent_ext.depends.code_execution.stateful.python_exec_executor`

## Security Features

- **Import Whitelisting**: Only pre-approved modules can be imported
- **Agent Isolation**: Each agent gets its own execution environment
- **Default Imports**: Common, safe packages can be pre-imported
- **Limited Built-ins**: Only some built-in functions are available; `open`, for example, is not

## Configuration

| Parameter | Type | Description | Default |
|-----------|------|-------------|---------|
| `whitelisted_imports` | `Set[str]` | Packages and modules that code can import. `xml` allows all of `xml`; `xml.dom` allows only `from xml.dom import ...` and `from xml import dom` | `None` (all imports blocked) |
| `default_imports` | `Dict[str, str]` | Maps the names that code can use to what they stand for: a module, such as `xml.dom`, or a name in one, such as `datetime.date`. One that cannot be found is logged as a warning and left out | `None` (no default imports) |

## Usage

### Guild Configuration

```python
from rustic_ai.core.guild.builders import GuildBuilder
from rustic_ai.core.guild.dsl import DependencySpec

guild_builder = (
    GuildBuilder("code_guild", "Code Execution Guild", "Guild with Python execution capabilities")
    .add_dependency_resolver(
        "code_executor",
        DependencySpec(
            class_name="rustic_ai.core.guild.agent_ext.depends.code_execution.stateful.python_exec_executor.PythonExecExecutorResolver",
            properties={
                "whitelisted_imports": ["numpy", "pandas"],
                "default_imports": {
                    "np": "numpy",
                    "pd": "pandas"
                }
            }
        )
    )
)
```

### Agent Usage

```python
from rustic_ai.core.guild import Agent, agent
from rustic_ai.core.guild.agent_ext.depends.code_execution.stateful.models import CodeSnippet
from rustic_ai.core.guild.agent_ext.depends.code_execution.stateful.python_exec_executor import PythonExecExecutor

class CodeExecutionAgent(Agent):
    @agent.processor(clz=CodeRequest, depends_on=["code_executor"])
    def execute_code(self, ctx: agent.ProcessContext, code_executor: PythonExecExecutor):
        # Pass the input data in the code. repr() writes it as Python.
        code = f"input_data = {ctx.payload.input_data!r}\n{ctx.payload.code}"
        
        result = code_executor.run(CodeSnippet(language="python", code=code))
        
        # What the code prints is its output
        if result.exception is None:
            ctx.send_dict({"status": "success", "output": result.stdout})
        else:
            ctx.send_dict({"status": "error", "error": result.exception.message})
```

## Execution Results

The `run()` method returns an `ExecutionResult` object. Its main fields are:

| Field | Type | Description |
|-------|------|-------------|
| `exit_code` | `int` | `0` if the code ran, `-1` if it raised an exception |
| `exception` | `Optional[ExecutionException]` | The exception's `type`, `message` and `traceback`, if there was one |
| `stdout` | `str` | Captured standard output |
| `stderr` | `str` | Captured standard error |

`run()` raises a `ValidationError` for a language other than `python`.

## State Management

The `PythonExecExecutor` preserves state between executions for the same agent. This means:

1. Variables defined in one execution are available in the next
2. Functions and classes persist across executions
3. Each agent gets its own isolated execution environment

## Security Considerations

To prevent security issues:

- Carefully select which imports to whitelist
- Never whitelist system modules that can execute shell commands (`os`, `subprocess`, etc.)
- Use input validation before passing user-generated code to the executor
- Monitor resource usage to prevent runaway computations
- `run()` ignores `timeout_seconds`. `await run_async(...)` stops waiting after it, but the code runs on

## Example: Data Analysis Agent

```python
import json

@agent.processor(clz=AnalysisRequest, depends_on=["code_executor"])
def run_analysis(self, ctx: agent.ProcessContext, code_executor: PythonExecExecutor):
    # pd is one of the default imports. The code puts the input data in a table, and prints the result.
    code = f"df = pd.DataFrame({ctx.payload.data!r})\nprint(df.corr().to_json())"
    
    result = code_executor.run(CodeSnippet(language="python", code=code))
    
    if result.exception is None:
        ctx.send_dict({"correlation": json.loads(result.stdout)})
    else:
        ctx.send_dict({"error": result.exception.message})
```

## Related Resolvers

- [InProcessCodeInterpreterResolver](in_process_interpreter.md) - For simpler code execution needs 