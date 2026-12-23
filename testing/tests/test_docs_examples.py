"""The Python examples in the documentation call only what exists, with the arguments it takes.

mypy reads each page's examples as one module. An example may leave out an import: one is added for a class of ours it
names, if only one has that name. It may leave other names undefined, and nothing is known about what depends on them.
"""

import ast
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
import re
import textwrap

from docs_pages import ROOT, documents, each_document, name_of, needs_every_package
from mypy import api
import pytest

from rustic_ai.core.guild import Agent

pytestmark = needs_every_package

BLOCK = re.compile(r"^[ \t]*```(?:python|py)\b[^\n]*\n(.*?)^[ \t]*```", re.S | re.M)
CONFIG = """[mypy]
plugins = pydantic.mypy
python_version = 3.13
ignore_missing_imports = True
check_untyped_defs = True
explicit_package_bases = True
namespace_packages = True
follow_imports = silent
allow_redefinition = True
"""
CHECKED = r"\[(?:attr-defined|call-arg)\]$"


class AnyAgent(Agent):
    pass


@lru_cache(maxsize=None)
def our_classes() -> dict[str, list[str]]:
    """The modules that define each class of the repository's packages."""
    classes = defaultdict(list)
    for source in ROOT.glob("*/src"):
        for path in source.glob("rustic_ai/**/*.py"):
            for node in ast.parse(path.read_text()).body:
                if isinstance(node, ast.ClassDef):
                    classes[node.name].append(".".join(path.relative_to(source).with_suffix("").parts))
    return classes


def missing_imports(code: str) -> str:
    used: set[str] = set()
    defined: set[str] = set()
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, ast.Name):
            (used if isinstance(node.ctx, ast.Load) else defined).add(node.id)
        elif isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            defined.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            defined.update(alias.asname or alias.name for alias in node.names)
    ours = {name: our_classes().get(name, []) for name in sorted(used - defined)}
    return "; ".join(f"from {modules[0]} import {name}" for name, modules in ours.items() if len(modules) == 1)


def module_for(text: str) -> tuple[str, list[str]]:
    """A page's examples as one module, each on the lines it has in the page, and those that aren't Python."""
    lines = [""] * (text.count("\n") + 2)
    problems = []
    for match in BLOCK.finditer(text):
        code = textwrap.dedent(match.group(1))
        start = text[: match.start(1)].count("\n")
        try:
            ast.parse(code)
        except SyntaxError as e:
            problems.append(f"{start + (e.lineno or 1)}: {e.msg}")
            continue
        code_lines = code.split("\n")[:-1]
        lines[start : start + len(code_lines)] = code_lines
    # No example starts on the page's first line: at best its ``` is there.
    lines[0] = missing_imports("\n".join(lines))
    return "\n".join(lines), problems


def check(pages: dict[str, str], folder: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """What is wrong with each page's examples, with the line it's on."""
    problems: dict[str, list[str]] = {}
    modules = {}
    for number, (name, text) in enumerate(pages.items()):
        code, problems[name] = module_for(text)
        modules[f"page_{number}.py"] = name
        (folder / f"page_{number}.py").write_text(code)
    (folder / "mypy.ini").write_text(CONFIG)
    monkeypatch.setenv("MYPYPATH", ":".join(str(path) for path in sorted(ROOT.glob("*/src"))))
    monkeypatch.chdir(folder)
    report, failure, _ = api.run(
        ["--config-file", "mypy.ini", "--no-error-summary", "--show-error-codes", "--cache-dir", "cache", *modules]
    )
    assert not failure, failure
    for line in report.splitlines():
        found = re.match(r"(page_\d+\.py):(\d+): error: (.*)", line)
        if not found or not re.search(CHECKED, line):
            continue
        module, number_of_line, message = found.groups()
        attribute = re.search(r'has no attribute "(\w+)"', message)
        if attribute and hasattr(AnyAgent, attribute.group(1)):
            continue  # Every agent class gets it from a mixin, which mypy doesn't see.
        problems[modules[module]].append(f"{number_of_line}: {message}")
    return {name: sorted(found, key=lambda p: int(p.split(":")[0])) for name, found in problems.items()}


@pytest.fixture(scope="module")
def found(tmp_path_factory):
    with pytest.MonkeyPatch.context() as monkeypatch:
        pages = {name_of(path): path.read_text() for path in documents()}
        yield check(pages, tmp_path_factory.mktemp("docs"), monkeypatch)


@each_document
def test_the_examples_call_what_exists(path, found):
    assert not found[name_of(path)], "\n" + "\n".join(f"{name_of(path)}:{p}" for p in found[name_of(path)])


def test_the_check_finds_what_is_wrong(tmp_path, monkeypatch):
    page = """
```python
from rustic_ai.core.guild import Agent
from rustic_ai.core.guild.builders import GuildBuilder

class Mine(Agent):
    def act(self, ctx):
        self.update_state(ctx, update={})

guild = GuildBuilder("a", "b", "c").build()
```

```python
if:
```

```python
StateUpdateFormat.MERGE_DICT
```
"""
    [problems] = check({"page": page}, tmp_path, monkeypatch).values()
    assert [problem.split(":")[0] for problem in problems] == ["10", "14", "18"]
