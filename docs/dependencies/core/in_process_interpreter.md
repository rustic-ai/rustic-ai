# InProcessCodeInterpreterResolver

The `InProcessCodeInterpreterResolver` provides a lightweight Python code execution environment that runs code directly in the current process. It offers a simpler alternative to `PythonExecExecutorResolver` for cases where full isolation isn't required.

## Overview

- **Type**: `DependencyResolver[CodeRunner]`
- **Provided Dependency**: `InProcessCodeInterpreter`
- **Package**: `rustic_ai.core.guild.agent_ext.depends.code_execution.stateless.in_process_interpreter`

## Features

- **Fast Execution**: Runs code directly in the current process without spawning subprocesses
- **Stateless**: Each execution is independent (no variables persisting between runs)
- **Lightweight**: Minimal overhead compared to other execution methods
- **Simple API**: Easy-to-use interface for basic code execution needs

## Limitations

- **Security**: Less isolated than other executors - use only with trusted code
- **Stateless**: Variables don't persist between executions (by design)
- **Resource Management**: Shares resources with the main application
- **No Timeout**: Code runs until it ends

## Configuration

The resolver takes no properties.

## Usage

### Guild Configuration

```python
from rustic_ai.core.guild.builders import GuildBuilder
from rustic_ai.core.guild.dsl import DependencySpec

guild_builder = (
    GuildBuilder("simple_code_guild", "Simple Code Guild", "Guild with basic Python execution")
    .add_dependency_resolver(
        "code_runner",
        DependencySpec(
            class_name="rustic_ai.core.guild.agent_ext.depends.code_execution.stateless.in_process_interpreter.InProcessCodeInterpreterResolver"
        )
    )
)
```

### Agent Usage

```python
from rustic_ai.core.guild import Agent, agent
from rustic_ai.core.guild.agent_ext.depends.code_execution.stateless.in_process_interpreter import InProcessCodeInterpreter
from rustic_ai.core.guild.agent_ext.depends.code_execution.stateless.models import CodeBlock

class SimpleCodeAgent(Agent):
    @agent.processor(clz=SimpleCodeRequest, depends_on=["code_runner"])
    def run_simple_code(self, ctx: agent.ProcessContext, code_runner: InProcessCodeInterpreter):
        # The code's variables end up in locals
        block = CodeBlock(language="python", code=ctx.payload.code)
        
        # Execute the code
        [result] = code_runner.validate_and_run([block])
        
        if result.exit_code == 0:
            ctx.send_dict({
                "status": "success",
                "output": result.output,
                "result_value": result.code.locals.get("result")
            })
        else:
            ctx.send_dict({
                "status": "error",
                "error": str(result.exception or result.error)
            })
```

## Execution Results

`validate_and_run()` takes a list of `CodeBlock`s and returns a `CodeResult` for each, with the following fields:

| Field | Type | Description |
|-------|------|-------------|
| `code` | `CodeBlock` | The block that ran. Its `locals` hold the variables the code set |
| `output` | `str` | Captured standard output |
| `error` | `str` | Captured standard error, or why the block was refused |
| `exit_code` | `int` | `0` if the code ran and wrote nothing to standard error, else `1` |
| `exception` | `Optional[CodeException]` | The exception the code raised, if any |

`run()` executes a single block, and lets the code's exceptions through.

## Example: Simple Calculation

```python
@agent.processor(clz=CalculationRequest, depends_on=["code_runner"])
def perform_calculation(self, ctx: agent.ProcessContext, code_runner: InProcessCodeInterpreter):
    expression = ctx.payload.expression
    
    # The expression runs as code: use it only with trusted input
    code = f"result = {expression}\nprint('Calculated:', result)"
    block = CodeBlock(language="python", code=code)
    
    [result] = code_runner.validate_and_run([block])
    
    if result.exit_code == 0:
        ctx.send_dict({
            "expression": expression,
            "result": result.code.locals["result"],
            "calculation_log": result.output
        })
    else:
        ctx.send_dict({
            "expression": expression,
            "error": str(result.exception or result.error)
        })
```

## Security Considerations

The `InProcessCodeInterpreter` runs code directly in the same process as your application, which means:

1. **Use only with trusted code**: Never run untrusted user input through this interpreter
2. **Resource access**: Code has access to the same resources as your application
3. **Imports**: All available Python modules can be imported
4. **System calls**: System operations can be performed if the relevant modules are imported

`PythonExecExecutorResolver` limits the imports and built-in functions that code can use, but it isn't safe for untrusted code either. Run untrusted code in a sandbox, such as a container.

## Use Cases

- **Simple calculations**: Evaluate mathematical expressions
- **Data transformations**: Apply simple transformations to data
- **Testing**: Quick execution of agent-generated code in development
- **Configuration evaluation**: Dynamic configuration logic

## When to Use

Choose `InProcessCodeInterpreterResolver` when:

- You need simple, fast code execution
- The code is trusted (not from external users)
- You don't need state to persist between executions
- The lower overhead compared to `PythonExecExecutorResolver` is beneficial

## Related Resolvers

- [PythonExecExecutorResolver](python_exec_executor.md) - For stateful Python execution with limited imports and built-in functions 