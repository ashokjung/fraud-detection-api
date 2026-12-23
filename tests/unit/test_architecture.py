"""Keeps the layers apart: inner layers must not import outer ones."""

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2] / "app"
FRAMEWORKS = {"fastapi", "starlette", "sqlalchemy", "celery", "kombu", "redis", "sklearn", "httpx"}


def imported(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


@pytest.mark.parametrize(
    ("layer", "forbidden"),
    [
        ("domain", ("app.application", "app.infrastructure", "app.api", "app.workers", "app.config")),
        ("application", ("app.infrastructure", "app.api", "app.workers", "app.config")),
        ("infrastructure", ("app.api", "app.workers")),
    ],
)
def test_layers(layer, forbidden):
    for path in (ROOT / layer).rglob("*.py"):
        for name in imported(path):
            assert not name.startswith(forbidden), f"{path.name} imports {name}"
            if layer != "infrastructure":
                assert name.split(".")[0] not in FRAMEWORKS, f"{path.name} imports {name}"
