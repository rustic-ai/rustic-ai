"""The documentation's pages, for the tests that check them."""

import importlib.util
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

# The docs name every package. The repository's own environment, which CI uses, has them all.
PACKAGES = ("huggingface", "langchain", "litellm", "llm_agent", "ray", "redis", "vertexai")
needs_every_package = pytest.mark.skipif(
    not os.environ.get("CI") and any(importlib.util.find_spec(f"rustic_ai.{package}") is None for package in PACKAGES),
    reason="needs every rustic_ai package installed",
)


def documents() -> list[Path]:
    skipped = {"node_modules", "design"}
    found = [*ROOT.glob("*.md"), *ROOT.glob("*/README.md"), *(ROOT / "docs").rglob("*.md")]
    folders = {path: path.relative_to(ROOT).parts[:-1] for path in found}
    return sorted(
        path for path, parts in folders.items() if not any(part in skipped or part.startswith(".") for part in parts)
    )


def name_of(path: Path) -> str:
    return str(path.relative_to(ROOT))


each_document = pytest.mark.parametrize("path", documents(), ids=name_of)
