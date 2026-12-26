"""No test module imports from another test module: shared helpers and fixtures live in helper modules and conftests."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.tooling

TESTS = Path(__file__).parent


def _imported_test_modules(tree: ast.AST) -> list[tuple[int, str]]:
    """``(line, name)`` of every import that names a ``test_*`` module, relative imports included."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            # ``from package import test_x`` names a module too.
            names = [module, *(f"{module}.{alias.name}" for alias in node.names if alias.name.startswith("test_"))]
        else:
            continue
        found += [(node.lineno, name) for name in names if name.rpartition(".")[2].startswith("test_")]
    return found


@pytest.mark.parametrize(
    "source",
    [
        "from tests.markers.test_store import x",
        "from .test_store import x",
        "from tests.markers import test_store",
        "from . import test_store",
        "import tests.markers.test_store",
        "def f():\n    from tests.config.test_config import x",
    ],
)
def test_every_import_form_is_seen(source):
    assert _imported_test_modules(ast.parse(source))


def test_no_test_module_imports_from_another():
    offenders = [
        f"{path.relative_to(TESTS)}:{line} imports {name}"
        for path in sorted(TESTS.rglob("*.py"))
        for line, name in _imported_test_modules(ast.parse(path.read_text(encoding="utf-8")))
    ]
    assert offenders == []
