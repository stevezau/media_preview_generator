"""Does the Plex database node or a server plugin need its own release?

The release skill runs both checks before every app release.

The node (Docker image, Windows zip, macOS tar.gz) is built only from a ``marker-agent-vX.Y.Z`` tag, never by an app
release. This lists what changed in the node's code since the last such tag: the app modules the node loads (found by
importing its entry points, so the list can't drift) plus its own folders under ``nodes/``.

The Emby and Jellyfin plugins are released the same way, by their own tags; ``--plugins`` lists what changed in each
plugin's folder since its last one.

Usage:
    python scripts/node_release_check.py [--ref dev]         # report; exit 1 when the node needs a release
    python scripts/node_release_check.py --bump               # also write the next patch version everywhere it lives
    python scripts/node_release_check.py --plugins [--ref dev]  # the two server plugins; exit 1 when one changed

Exit codes: 0 nothing to release, 1 the node (or a plugin) changed, or the node was bumped and not tagged yet, 2 could
not check.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess  # nosec B404 - runs git and this repo's own Python
import sys
from collections.abc import Callable
from functools import partial

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TAG_PREFIX = "marker-agent-v"
VERSION_FILE = "media_preview_generator/nodes/server/plex_db.py"
# Each plugin's tag prefix (the version after it has four parts) and the folder its DLL is built from.
PLUGINS = (
    ("Emby plugin", "emby-plugin-v", "plugins/emby/"),
    ("Jellyfin plugin", "plugin-v", "plugins/jellyfin/"),
)
VERSION_RE = re.compile(r'^AGENT_VERSION = "(\d+)\.(\d+)\.(\d+)"$', re.M)
# The other places the version is written; tests/nodes/test_plex_db_role.py keeps them equal to AGENT_VERSION.
IMAGE_TAG_FILES = (
    "nodes/plex-db/README.md",
    "nodes/plex-db/docker-compose.yml",
    "media_preview_generator/web/static/js/plex_db_node.js",
)
IMAGE_TAG_RE = re.compile(r"(ghcr\.io/stevezau/plex-marker-agent:)(\d+\.\d+\.\d+)")
# The node's own build inputs: Dockerfile and locked requirements, the Windows and macOS packaging, the shared entry
# point.
NODE_FOLDERS = ("nodes/plex-db/", "nodes/standalone/", "nodes/windows/", "nodes/macos/")
# What the node image runs (Dockerfile CMD), the role it carries, and the standalone builds' platform modules.
ENTRY_MODULES = (
    "media_preview_generator.nodes.server.wsgi",
    "media_preview_generator.nodes.server.app",
    "media_preview_generator.nodes.server.plex_db",
    "media_preview_generator.plex_db.macplatform",
    "media_preview_generator.plex_db.winplatform",
    "media_preview_generator.loudness.undo",
    "media_preview_generator.loudness.plex_db",
    "media_preview_generator.markers.publishers.plex_chapters",
    "media_preview_generator.plex_db.database",
)


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()  # nosec


def last_tag(prefix: str, parts: int) -> str:
    """The newest tag that is ``prefix`` and a version of ``parts`` numbers, or "" when there is none."""
    version = r"\.".join([r"\d+"] * parts)
    tags = _git("tag", "--list", f"{prefix}*", "--sort=-v:refname").splitlines()
    return next((t for t in tags if re.fullmatch(re.escape(prefix) + version, t)), "")


def last_node_tag() -> str:
    """The newest ``marker-agent-vX.Y.Z`` tag, or "" when there is none."""
    return last_tag(TAG_PREFIX, 3)


def changed_since(tag: str, ref: str, ships: Callable[[str], bool]) -> list[str]:
    """The files that ship (``ships`` says so for a path) and differ between ``tag`` and ``ref``.

    A file that only moved is unchanged, unless it moved out of what ships. The diff covers the whole repository: git
    pairs a file with its old path only when it sees both.
    """
    changed = []
    for line in _git("diff", "--name-status", "-M", f"{tag}..{ref}").splitlines():
        status, *names = line.split("\t")
        old, new = names[0], names[-1]
        if ships(new):
            if status != "R100":
                changed.append(new)
        elif ships(old):
            changed.append(old)
    return changed


def _in_the_dll(folder: str, path: str) -> bool:
    """Whether a plugin's DLL is built from ``path``: its tests and READMEs aren't in it."""
    return path.startswith(folder) and not path.startswith(f"{folder}tests/") and not path.endswith(".md")


def check_plugins(ref: str) -> int:
    """Report which plugins changed since their last release tag; return the exit code."""
    code = 0
    for name, prefix, folder in PLUGINS:
        tag = last_tag(prefix, 4)
        if not tag:
            print(f"No {prefix}* tag found; can't tell what changed in the {name}.")
            code = 2
            continue
        changed = changed_since(tag, ref, partial(_in_the_dll, folder))
        if not changed:
            print(f"{name} unchanged since {tag}: no release needed.")
            continue
        print(f"{name} changed since {tag} ({len(changed)} files): tag the next {prefix} version.")
        for path in changed:
            print(f"  {path}")
        code = code or 1
    return code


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
    parser.add_argument("--plugins", action="store_true", help="check the Emby and Jellyfin plugins instead")
    args = parser.parse_args(argv)
    if args.plugins:
        if args.bump:
            parser.error("--bump is for the node: a plugin's version is the tag you push")
        return check_plugins(args.ref)

    tag = last_node_tag()
    if not tag:
        print(f"No {TAG_PREFIX}* tag found; can't tell what changed.")
        return 2
    released = tag.removeprefix(TAG_PREFIX)
    current = agent_version(args.ref)
    if current != released:
        print(f"AGENT_VERSION is {current} but the last node release is {released}: tag {TAG_PREFIX}{current}.")
        return 1

    modules = set(node_module_files())
    changed = changed_since(tag, args.ref, lambda path: path in modules or path.startswith(NODE_FOLDERS))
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
