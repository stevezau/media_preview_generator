#!/bin/bash
# Build the macOS Plex database node (dist/PlexDbNode) with PyInstaller, on an Apple silicon Mac.
#
# Makes a private virtual environment under build/macos-node, installs requirements-macos.lock.txt and the app's own package
# without its dependencies (the node needs only the Plex database role's few libraries), then runs plex-db-node.spec.
# Run it from anywhere. Needs Python 3.12 (python3.12 on PATH, or PYTHON=...), and a git clone with its tags so the
# app's version can be worked out (or SETUPTOOLS_SCM_PRETEND_VERSION).
#
# Usage: nodes/macos/build.sh [--clean]
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/../.." && pwd)"
venv="$root/build/macos-node/venv"
work="$root/build/macos-node/pyinstaller"
dist="$root/dist"
python="${PYTHON:-python3.12}"

if [[ "$(uname -s)" != "Darwin" || "$(uname -m)" != "arm64" ]]; then
    echo "Build the macOS node on an Apple silicon Mac (this is $(uname -s) $(uname -m))." >&2
    exit 1
fi
if [[ "${1:-}" == "--clean" ]]; then
    rm -rf "$venv" "$work" "$dist/PlexDbNode"
fi
if [[ ! -x "$venv/bin/python" ]]; then
    "$python" -m venv "$venv"
fi
pip=("$venv/bin/python" -m pip install --disable-pip-version-check -q)
# Hashes, and wheels only, so no unpinned package runs in a release build. build-requirements.txt is what builds the
# app's own package below.
locked=("${pip[@]}" --require-hashes --only-binary=:all:)
"${locked[@]}" -r "$here/requirements-macos.lock.txt"
"${locked[@]}" -r "$root/docker/build-requirements.txt"
# Not editable: PyInstaller bundles an installed package, with the version file setuptools-scm writes into it.
"${pip[@]}" --no-build-isolation --no-deps "$root"
"$venv/bin/python" -m PyInstaller --noconfirm --clean --distpath "$dist" --workpath "$work" "$here/plex-db-node.spec"

size="$(du -sh "$dist/PlexDbNode" | cut -f1)"
echo "Built $dist/PlexDbNode ($size): PlexDbNode"
