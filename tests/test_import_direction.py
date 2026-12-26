"""Which packages may import which. Logic lives outside ``web/routes`` (a route module is only reached over HTTP), and
shared layers don't import the features built on them."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.tooling

PKG = "media_preview_generator"
ROOT = Path(__file__).resolve().parents[1] / PKG
ROUTES = f"{PKG}.web.routes"


def _name(path: Path) -> str:
    parts = [PKG, *path.relative_to(ROOT).with_suffix("").parts]
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


MODULES = {_name(path): path for path in sorted(ROOT.rglob("*.py"))}


def _imports(module: str) -> set[str]:
    """Every module of this package that ``module`` imports, at the top or inside a function."""
    path = MODULES[module]
    package = module.split(".") if path.name == "__init__.py" else module.split(".")[:-1]
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                base = ".".join(package[: len(package) - node.level + 1] + ([base] if base else []))
            for alias in node.names:
                full = f"{base}.{alias.name}"
                found.add(full if full in MODULES else base)
    return found & set(MODULES)


# Modules named with a leading underscore hold what route modules share; the package itself only registers them.
ROUTE_MODULES = {name for name in MODULES if name.startswith(f"{ROUTES}.") and not name.split(".")[-1].startswith("_")}


def test_nothing_outside_web_imports_routes():
    found = [
        f"{module} imports {target}"
        for module in MODULES
        if not module.startswith(f"{PKG}.web.") and module != f"{PKG}.web"
        for target in sorted(_imports(module))
        if target == ROUTES or target.startswith(f"{ROUTES}.")
    ]

    assert found == []


def test_route_modules_do_not_import_each_other():
    found = [
        f"{module} imports {target}"
        for module in MODULES
        if module.startswith(f"{ROUTES}.")
        for target in sorted(_imports(module) & ROUTE_MODULES)
        if target != module
    ]

    assert found == []


def _imports_across(layer: str, above: tuple[str, ...]) -> list[str]:
    """Each import from a module of ``layer`` into one of the packages ``above`` it."""
    forbidden = tuple(f"{PKG}.{name}" for name in above)
    return [
        f"{module} imports {target}"
        for module in MODULES
        if module.startswith(f"{PKG}.{layer}.")
        for target in sorted(_imports(module))
        if target in forbidden or target.startswith(tuple(f"{name}." for name in forbidden))
    ]


def test_plex_db_does_not_import_the_features_that_use_it():
    assert _imports_across("plex_db", ("markers", "loudness", "voice")) == []
