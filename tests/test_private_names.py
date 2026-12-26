"""A leading underscore means "this module only": no code takes such a name from another module of the app."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.tooling

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "media_preview_generator"
# Code that runs against the package without being in it: the node bundles and the repo's scripts.
OUTSIDE = ("nodes", "scripts")


def _module_name(path: Path) -> str:
    parts = path.relative_to(PACKAGE.parent).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


MODULES = {_module_name(path): path for path in PACKAGE.rglob("*.py")}


def _is_private(name: str) -> bool:
    return name.startswith("_") and not name.endswith("__")


def _borrowed_private_names(source: str, module: str, *, is_package: bool = False) -> list[str]:
    """``module._name`` for every private name ``source`` takes from another module of the app.

    A private module (``_helpers``) may be imported: the underscore there hides it from other packages' readers, not
    from the modules that are built on it.
    """
    tree = ast.parse(source)
    package = module if is_package else module.rpartition(".")[0]
    imported: dict[str, str] = {}
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parents = package.split(".")[: len(package.split(".")) - node.level + 1]
                base = ".".join([*parents, *([node.module] if node.module else [])])
            if base.partition(".")[0] != PACKAGE.name:
                continue
            for alias in node.names:
                if f"{base}.{alias.name}" in MODULES:
                    imported[alias.asname or alias.name] = f"{base}.{alias.name}"
                elif _is_private(alias.name):
                    found.append(f"{base}.{alias.name}")
        elif isinstance(node, ast.Import):
            imported.update({alias.asname: alias.name for alias in node.names if alias.asname in MODULES.keys()})
            imported.update(
                {alias.asname: alias.name for alias in node.names if alias.asname and alias.name in MODULES}
            )
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Attribute) and _is_private(node.attr)):
            continue
        chain = []
        value = node.value
        while isinstance(value, ast.Attribute):
            chain.append(value.attr)
            value = value.value
        if not isinstance(value, ast.Name) or value.id not in (*imported, PACKAGE.name):
            continue
        target = ".".join([imported.get(value.id, value.id), *reversed(chain)])
        if target in MODULES and target != module:
            found.append(f"{target}.{node.attr}")
    return found


@pytest.mark.parametrize(
    "source",
    [
        "from ..utils import _backup_retention",
        "from media_preview_generator.utils import _backup_retention",
        "def f():\n    from ..upgrade import _x",
        "from .. import utils\nutils._x()",
        "from ..web import jobs as web_jobs\nweb_jobs._x = 1",
        "import media_preview_generator.utils as u\nu._x",
        "import media_preview_generator.utils\nmedia_preview_generator.utils._x",
    ],
)
def test_borrowing_a_private_name_is_found(source: str) -> None:
    assert _borrowed_private_names(source, "media_preview_generator.web.app")


@pytest.mark.parametrize(
    "source",
    [
        "from ..utils import sanitize_path\nfrom . import routes\nself._x\nroutes.__name__",
        "from .routes import _helpers",
        "from os import _exit",
    ],
)
def test_other_names_are_not(source: str) -> None:
    assert not _borrowed_private_names(source, "media_preview_generator.web.app")


def test_no_code_takes_another_modules_private_name() -> None:
    sources = [*MODULES.items()]
    sources += [(path.stem, path) for folder in OUTSIDE for path in (ROOT / folder).rglob("*.py")]
    found = [
        f"{module}: {name}"
        for module, path in sorted(sources)
        for name in _borrowed_private_names(
            path.read_text(encoding="utf-8"), module, is_package=path.name == "__init__.py"
        )
    ]

    assert MODULES
    assert not found, f"give the name a public name where it is defined, or move it to its user: {found}"
