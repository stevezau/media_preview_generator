"""The Plex database node image installs the app with ``--no-deps`` (nodes/plex-db/requirements.txt only).

Anything its modules import from the rest of the app must not pull in the preview pipeline's dependencies, or the
node dies at start (a markers probe importing ``processing`` once took ``config`` and ``dotenv`` with it).
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from importlib.metadata import packages_distributions
from pathlib import Path

from packaging.utils import canonicalize_name

REPO_ROOT = Path(__file__).resolve().parents[2]
NODE_LOCK = REPO_ROOT / "nodes" / "plex-db" / "requirements.lock.txt"
APP_DISTRIBUTION = "media-preview-generator"


def _not_in_node_image() -> frozenset[str]:
    """Every installed top-level module whose distribution the node image's lock file leaves out."""
    locked = {
        canonicalize_name(line.split("==")[0])
        for line in NODE_LOCK.read_text(encoding="utf-8").splitlines()
        if "==" in line and not line.startswith((" ", "#"))
    }
    shipped = locked | {APP_DISTRIBUTION}
    return frozenset(
        module
        for module, distributions in packages_distributions().items()
        if module != "media_preview_generator" and not any(canonicalize_name(name) in shipped for name in distributions)
    )


NODE_MODULES = (
    "media_preview_generator.nodes.server.wsgi",
    "media_preview_generator.nodes.server.app",
    "media_preview_generator.nodes.server.plex_db",
)


def test_the_plex_database_node_imports_without_the_apps_other_dependencies() -> None:
    blocked = _not_in_node_image()
    assert "numpy" in blocked and "flask" not in blocked
    script = textwrap.dedent(
        f"""
        import importlib, importlib.abc, sys

        class Blocked(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path=None, target=None):
                if name.split(".")[0] in {set(blocked)!r}:
                    raise ModuleNotFoundError(f"No module named {{name!r}} (not in the node image)")
                return None

        sys.meta_path.insert(0, Blocked())
        for module in {NODE_MODULES!r}:
            importlib.import_module(module)
        """
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]


def test_neither_the_node_nor_the_icon_imports_the_other():
    script = (
        "import sys\n"
        "import media_preview_generator.nodes.desktop.tray\n"
        "assert not [m for m in sys.modules if m.startswith('media_preview_generator.nodes.server')]\n"
        "for name in [m for m in sys.modules if m.startswith('media_preview_generator')]:\n"
        "    del sys.modules[name]\n"
        "import media_preview_generator.nodes.server.app, media_preview_generator.nodes.server.plex_db\n"
        "assert not [m for m in sys.modules if m.startswith('media_preview_generator.nodes.desktop')]\n"
    )
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
