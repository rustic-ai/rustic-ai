import sys

import pytest

from rustic_ai.core.guild.agent_ext.depends.code_execution.stateful import (
    CodeSnippet,
    PythonExecExecutor,
    ValidationError,
)


@pytest.fixture
def executor():
    return PythonExecExecutor()


@pytest.fixture
def executor_with_imports():
    return PythonExecExecutor(whitelisted_imports={"math", "json"}, default_imports={"m": "math", "json_lib": "json"})


def test_basic_execution(executor):
    """Test basic code execution"""
    snippet = CodeSnippet(language="python", code='x = 1 + 2\nprint(f"Result: {x}")')
    result = executor.run(snippet)

    assert result.exit_code == 0
    assert result.stdout == "Result: 3\n"
    assert result.stderr == ""
    assert result.exception is None


def test_state_persistence(executor):
    """Test that state persists between executions"""
    # First execution sets a variable
    snippet1 = CodeSnippet(language="python", code="x = 42")
    result1 = executor.run(snippet1)
    assert result1.exit_code == 0

    # Second execution uses the variable
    snippet2 = CodeSnippet(language="python", code="print(x)")
    result2 = executor.run(snippet2)
    assert result2.exit_code == 0
    assert result2.stdout == "42\n"


def test_error_handling(executor):
    """Test handling of runtime errors"""
    snippet = CodeSnippet(language="python", code="1/0")  # Division by zero error
    result = executor.run(snippet)

    assert result.exit_code == -1
    assert result.exception is not None
    assert result.exception.type == "ZeroDivisionError"
    assert "division by zero" in result.exception.message


def test_syntax_error_handling(executor):
    """Test handling of syntax errors"""
    snippet = CodeSnippet(language="python", code="if True print('invalid')")  # Missing colon
    result = executor.run(snippet)

    assert result.exit_code == -1
    assert result.exception is not None
    assert result.exception.type == "SyntaxError"


def test_blocked_direct_import(executor):
    """Test that direct imports are blocked by default"""
    snippet = CodeSnippet(language="python", code="import sys")
    result = executor.run(snippet)

    assert result.exit_code == -1
    assert result.exception is not None
    assert result.exception.type == "ImportError"
    assert "__import__ not found" in result.exception.message


def test_output_capture(executor):
    """Test capture of stdout and stderr"""
    snippet = CodeSnippet(
        language="python",
        code="""
print('to stdout')
raise Exception('to stderr')
""",
    )
    result = executor.run(snippet)

    assert "to stdout" in result.stdout
    assert result.exit_code == -1
    assert result.exception is not None
    assert result.exception.type == "Exception"
    assert "to stderr" in result.exception.message


def test_invalid_language(executor):
    """Test validation of programming language"""
    snippet = CodeSnippet(language="javascript", code="console.log('Hello')")

    with pytest.raises(ValidationError) as exc_info:
        executor.run(snippet)
    assert "Unsupported language: javascript" in str(exc_info.value)


def test_shutdown_clears_state(executor):
    """Test that shutdown clears the executor state"""
    # Set a variable
    snippet1 = CodeSnippet(language="python", code="x = 42")
    executor.run(snippet1)

    # Shutdown should clear state
    executor.shutdown()

    # Try to access variable after shutdown
    snippet2 = CodeSnippet(language="python", code="print(x)")
    result = executor.run(snippet2)
    assert result.exit_code == -1
    assert result.exception is not None
    assert result.exception.type == "NameError"
    assert "name 'x' is not defined" in result.exception.message


def test_whitelisted_imports(executor_with_imports):
    """Test that whitelisted imports are allowed"""
    snippet = CodeSnippet(language="python", code="from math import sqrt\nprint(sqrt(16))")
    result = executor_with_imports.run(snippet)

    assert result.exit_code == 0
    assert result.stdout.strip() == "4.0"
    assert result.stderr == ""
    assert result.exception is None


def test_blocked_non_whitelisted_import(executor_with_imports):
    """Test that non-whitelisted imports are blocked"""
    snippet = CodeSnippet(language="python", code="import sys")
    result = executor_with_imports.run(snippet)

    assert result.exit_code == -1
    assert result.exception is not None
    assert result.exception.type == "ImportError"
    assert "Import of 'sys' is not allowed" in result.exception.message


def test_default_imports_available(executor_with_imports):
    """Test that default imports are available"""
    snippet = CodeSnippet(language="python", code="print(m.pi)\nprint(json_lib.dumps([1,2,3]))")
    result = executor_with_imports.run(snippet)

    assert result.exit_code == 0
    assert "3.14159" in result.stdout  # math.pi
    assert "[1, 2, 3]" in result.stdout  # json.dumps result
    assert result.stderr == ""
    assert result.exception is None


def run(executor, code: str) -> str:
    """What the code prints, or why it failed."""
    result = executor.run(CodeSnippet(language="python", code=code))
    return result.stdout.strip() if result.exception is None else result.exception.message


@pytest.fixture
def package(tmp_path, monkeypatch):
    """A package whose submodules nothing has imported yet."""
    root = tmp_path / "exec_pkg"
    (root / "sub").mkdir(parents=True)
    (root / "__init__.py").write_text("")
    (root / "sub" / "__init__.py").write_text("NAME = 'sub'\n")
    (root / "sub" / "deep.py").write_text("NAME = 'deep'\n")
    (root / "other.py").write_text("NAME = 'other'\n")
    monkeypatch.syspath_prepend(tmp_path)
    yield
    for name in [name for name in sys.modules if name.partition(".")[0] == "exec_pkg"]:
        del sys.modules[name]


def test_a_default_import_can_be_a_submodule_or_a_name_in_a_module(package):
    executor = PythonExecExecutor(
        default_imports={"deep": "exec_pkg.sub.deep", "day": "datetime.date", "gone": "exec_pkg.missing"}
    )

    assert run(executor, "print(deep.NAME, day(2026, 1, 2))") == "deep 2026-01-02"
    assert run(executor, "gone") == "name 'gone' is not defined"


@pytest.mark.parametrize(
    "code",
    [
        "from exec_pkg.sub import NAME\nprint(NAME)",
        "from exec_pkg import sub\nprint(sub.NAME)",
        "from exec_pkg.sub.deep import NAME\nprint('sub' if NAME == 'deep' else NAME)",
    ],
)
def test_a_whitelisted_submodule_can_be_imported(package, code):
    assert run(PythonExecExecutor(whitelisted_imports={"exec_pkg.sub"}), code) == "sub"


@pytest.mark.parametrize(
    "code",
    [
        "import exec_pkg",
        "import exec_pkg.other",
        "from exec_pkg import other",
        "from exec_pkg import sub, other",
        "from exec_pkg import *",
        "import exec_pkg.subway",
        "from exec_pkg import subway",
        "from exec_pkg.subway import NAME",
    ],
)
def test_a_whitelisted_submodule_allows_nothing_beside_it(package, code):
    assert "is not allowed" in run(PythonExecExecutor(whitelisted_imports={"exec_pkg.sub"}), code)


def test_importing_a_whitelisted_submodule_by_its_full_name_says_what_to_write(package):
    # It would hand over the whole package.
    message = run(PythonExecExecutor(whitelisted_imports={"exec_pkg.sub"}), "import exec_pkg.sub")

    assert "from exec_pkg.sub import" in message


@pytest.mark.parametrize(
    "code",
    [
        "__import__('os', None, None, iter(()))",
        "__import__('os', fromlist=(name for name in ()))",
        "__package__ = 'xml'\nfrom .dom import minidom",
        "class Name(str):\n    def partition(self, _):\n        return ('dom', '', '')\n__import__(Name('os'))",
    ],
)
def test_calling_the_import_function_does_not_get_past_the_whitelist(code):
    message = run(PythonExecExecutor(whitelisted_imports={"dom"}), code)

    assert "not allowed" in message or message == "Import names must be strings"


def test_importing_a_whitelisted_submodule_does_not_give_its_package(package):
    executor = PythonExecExecutor(whitelisted_imports={"exec_pkg.sub"})

    assert run(executor, "found = __import__('exec_pkg', fromlist=('sub',))\nprint(found.sub.NAME)") == "sub"
    assert "has no attribute '__path__'" in run(executor, "found.__path__")


def test_functions_see_imports_and_earlier_variables(executor_with_imports):
    assert (
        run(executor_with_imports, "import math\nbase = 2\ndef area(r):\n    return base * math.floor(m.pi * r)") == ""
    )
    assert run(executor_with_imports, "print(area(1))") == "6"
    assert run(executor_with_imports, "base = 3\nprint(area(1), [base * n for n in (1, 2)])") == "9 [3, 6]"


def test_functions_have_only_the_allowed_builtins(executor):
    run(executor, "def read():\n    return open('x')")

    assert run(executor, "read()") == "name 'open' is not defined"
