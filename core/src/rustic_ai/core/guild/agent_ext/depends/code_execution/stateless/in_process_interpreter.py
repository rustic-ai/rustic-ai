from contextlib import redirect_stderr, redirect_stdout
from io import StringIO

from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import (
    DependencyResolver,
)

from .code_runner import CodeRunner
from .models import CodeBlock, CodeResult


class InProcessCodeInterpreter(CodeRunner):
    def run(self, block: CodeBlock) -> CodeResult:
        cap_stdout = StringIO()
        cap_stderr = StringIO()

        try:
            with redirect_stdout(cap_stdout), redirect_stderr(cap_stderr):
                exec(block.code, block.globals, block.locals)
        finally:
            # exec adds it
            block.globals.pop("__builtins__", None)

        output = cap_stdout.getvalue()
        error = cap_stderr.getvalue()
        exit_code = 0 if not error else 1

        return CodeResult(code=block, output=output, error=error, exit_code=exit_code)


class InProcessCodeInterpreterResolver(DependencyResolver[CodeRunner]):
    memoize_resolution: bool = False

    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> CodeRunner:
        return InProcessCodeInterpreter()
