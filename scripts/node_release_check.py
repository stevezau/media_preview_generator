"""Does the Plex database node need its own release? (Run by the release skill before every app release.)

The node (Docker image, Windows zip, macOS tar.gz) is built only from a ``marker-agent-vX.Y.Z`` tag, never by an app
release. This lists what changed in the node's code since the last such tag: the app modules the node loads (found by
importing its entry points, so the list can't drift) plus its own folders under ``nodes/``.

Usage:
    python scripts/node_release_check.py [--ref dev]         # report; exit 1 when the node needs a release
    python scripts/node_release_check.py --bump               # also write the next patch version everywhere it lives

Exit codes: 0 nothing to release, 1 the node changed (or was bumped and not tagged yet), 2 could not check.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess  # nosec B404 - runs git and this repo's own Python
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TAG_PREFIX = "marker-agent-v"
VERSION_FILE = "media_preview_generator/nodes/server/plex_db.py"
VERSION_RE = re.compile(r'^AGENT_VERSION = "(\d+)\.(\d+)\.(\d+)"$', re.M)
# The other places the version is written; tests/nodes/test_plex_db_role.py keeps them equal to AGENT_VERSION.
IMAGE_TAG_FILES = ("nodes/plex-db/README.md", "nodes/plex-db/docker-compose.yml")
IMAGE_TAG_RE = re.compile(r"(ghcr\.io/stevezau/plex-marker-agent:)(\d+\.\d+\.\d+)")
# The node's own build inputs: Dockerfile and locked requirements, the Windows and macOS packaging, the shared entry point.
NODE_FOLDERS = ("nodes/plex-db/", "nodes/standalone/", "nodes/windows/", "nodes/macos/")
# What the node image runs (Dockerfile CMD), the role it carries, and the standalone builds' platform modules.
ENTRY_MODULES = (
    "media_preview_generator.nodes.server.wsgi",
    "media_preview_generator.nodes.server.app",
    "media_preview_generator.nodes.server.plex_db",
    "media_preview_generator.nodes.server.macplatform",
    "media_preview_generator.nodes.server.winplatform",
    "media_preview_generator.loudness.undo",
    "media_preview_generator.loudness.plex_db",
    "media_preview_generator.markers.publishers.plex_chapters",
    "media_preview_generator.markers.publishers.plex_db",
)


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()  # nosec


def last_node_tag() -> str:
    """The newest ``marker-agent-vX.Y.Z`` tag, or "" when there is none."""
    tags = _git("tag", "--list", f"{TAG_PREFIX}*", "--sort=-v:refname").splitlines()
    return next((t for t in tags if re.fullmatch(rf"{TAG_PREFIX}\d+\.\d+\.\d+", t)), "")


def node_module_files() -> list[str]:
    """Repo-relative paths of every app module the node loads, from importing its entry points."""
    probe = (
        "import importlib, json, sys\n"
        f"for name in {list(ENTRY_MODULES)!r}: importlib.import_module(name)\n"
        "print(json.dumps(sorted(m.__file__ for n, m in list(sys.modules.items())"
        " if n.startswith('media_preview_generator') and getattr(m, '__file__', None))))\n"
    )
    env = {**os.environ, "NODE_IMAGE_ROLES": "plex_db", "PYTHONPATH": ROOT}
    done = subprocess.run(  # nosec B603 - this interpreter, a fixed probe
        [sys.executable, "-c", probe], cwd=ROOT, env=env, check=True, capture_output=True, text=True
    )
    return [os.path.relpath(path, ROOT) for path in json.loads(str(done.stdout).splitlines()[-1])]


def agent_version(ref: str) -> str:
    """``AGENT_VERSION`` as committed at ``ref``."""
    match = VERSION_RE.search(_git("show", f"{ref}:{VERSION_FILE}"))
    if not match:
        raise SystemExit(f"Couldn't find AGENT_VERSION in {VERSION_FILE} at {ref}")
    return ".".join(match.groups())


def bump(current: str) -> str:
    """Write the next patch version into ``AGENT_VERSION`` and the image tags; return it."""
    major, minor, patch = (int(p) for p in current.split("."))
    new = f"{major}.{minor}.{patch + 1}"
    path = os.path.join(ROOT, VERSION_FILE)
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(VERSION_RE.sub(f'AGENT_VERSION = "{new}"', text, count=1))
    for rel in IMAGE_TAG_FILES:
        path = os.path.join(ROOT, rel)
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(IMAGE_TAG_RE.sub(lambda m: m.group(1) + new, text))
    return new


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ref", default="HEAD", help="the commit about to be released (default HEAD)")
    parser.add_argument("--bump", action="store_true", help="write the next patch version when a release is needed")
    args = parser.parse_args(argv)

    tag = last_node_tag()
    if not tag:
        print(f"No {TAG_PREFIX}* tag found; can't tell what changed.")
        return 2
    released = tag.removeprefix(TAG_PREFIX)
    current = agent_version(args.ref)
    if current != released:
        print(f"AGENT_VERSION is {current} but the last node release is {released}: tag {TAG_PREFIX}{current}.")
        return 1

    paths = sorted(set(node_module_files())) + list(NODE_FOLDERS)
    changed = _git("diff", "--name-only", f"{tag}..{args.ref}", "--", *paths).splitlines()
    if not changed:
        print(f"Node unchanged since {tag}: no node release needed.")
        return 0
    print(f"Node code changed since {tag} ({len(changed)} files):")
    for path in changed:
        print(f"  {path}")
    if args.bump:
        new = bump(current)
        print(
            f"Bumped to {new} in {VERSION_FILE} and {', '.join(IMAGE_TAG_FILES)}: commit, then tag {TAG_PREFIX}{new}."
        )
    else:
        print("Run again with --bump to write the next version.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
