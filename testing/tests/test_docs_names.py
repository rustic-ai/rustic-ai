"""Every `rustic_ai` name the documentation mentions must exist.

An example's own names, which don't, go under another package, such as `your_package`.
"""

from functools import lru_cache
import importlib
import re

from docs_pages import each_document, needs_every_package
import pytest

DOTTED = re.compile(r"(?<![\w./-])rustic_ai(?:\.\w+)+(?![\w/(]*\.(?:py|md)\b)")
IMPORT = re.compile(r"(?:^[ \t]*(?:>>> )?|`)from[ \t]+(rustic_ai[\w.]*)[ \t]+import[ \t]+(\([^)]*\)|[^\n`]+)", re.M)


pytestmark = needs_every_package


def names_in(text: str) -> set[str]:
    """The dotted names a document mentions, those it imports included."""
    names = {match.group().rstrip(".") for match in DOTTED.finditer(text)}
    for module, imported in IMPORT.findall(text):
        for part in re.sub(r"#[^\n]*", "", imported).strip("() \t\n").replace("\n", ",").split(","):
            name = part.split(" as ")[0].strip()
            if name.isidentifier():
                names.add(f"{module}.{name}")
    return names


@lru_cache(maxsize=None)
def problem_with(name: str) -> str | None:
    parts = name.split(".")
    for size in range(len(parts), 0, -1):
        module_name = ".".join(parts[:size])
        try:
            found = importlib.import_module(module_name)
        except ModuleNotFoundError as e:
            if e.name and not module_name.startswith(e.name):
                return f"{name}: importing {module_name} needs {e.name}"
            continue
        where = module_name
        for part in parts[size:]:
            if not hasattr(found, part):
                fields = getattr(found, "model_fields", {}) | getattr(found, "__annotations__", {})
                return None if part in fields else f"{name}: {where} has no {part}"
            found, where = getattr(found, part), f"{where}.{part}"
        return None
    return f"{name}: no such module"


@each_document
def test_every_name_in_the_docs_exists(path):
    problems = [problem for name in sorted(names_in(path.read_text())) if (problem := problem_with(name))]
    assert not problems, "\n".join(problems)


@each_document
def test_no_example_agent_takes_its_spec(path):
    """Agents once did. The framework now sets them up itself, and such an agent can't start."""
    assert "super().__init__(agent_spec" not in path.read_text()


@pytest.mark.parametrize(
    "text, wrong",
    [
        ("from rustic_ai.core.guild import Agent, agent", []),
        (
            "from rustic_ai.core.guild import (\n    Agent,  # the base\n    Nobody as N,\n)",
            ["rustic_ai.core.guild.Nobody"],
        ),
        ('class_name: "rustic_ai.nowhere.Agent"', ["rustic_ai.nowhere.Agent"]),
        ("See `rustic_ai.core.ui_protocol.types.TextFormat.text`.", []),
        ("Use `from rustic_ai.core.guild import Nobody` here", ["rustic_ai.core.guild.Nobody"]),
        (">>> from rustic_ai.core.guild import Nobody", ["rustic_ai.core.guild.Nobody"]),
        ("rustic_ai/core/guild and your_package.agents.Mine", []),
    ],
)
def test_the_check_finds_a_wrong_name(text, wrong):
    assert [name for name in sorted(names_in(text)) if problem_with(name)] == wrong
