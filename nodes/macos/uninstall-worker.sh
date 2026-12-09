#!/bin/bash
# Remove the worker node for this macOS user: stop it, remove its launchd agent, and delete its folder
# (~/Library/Application Support/MediaPreviewGenerator/WorkerNode: environment, key and logs). Your media isn't touched.
#
# Usage: ./uninstall-worker.sh
set -euo pipefail

fail() {
    echo "$*" >&2
    exit 1
}

readonly label="dev.mediapreviewgenerator.workernode"
readonly support="$HOME/Library/Application Support/MediaPreviewGenerator"
readonly install_dir="$support/WorkerNode"
readonly agent="$HOME/Library/LaunchAgents/$label.plist"

while [[ $# -gt 0 ]]; do
    case "$1" in
        -h|--help) sed -n '2,5p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) fail "Unknown option $1. Run $0 --help for the options." ;;
    esac
done

[[ "$(id -u)" != "0" ]] || fail "Run this as the macOS user who runs the node, without sudo."
[[ -n "$HOME" && "$HOME" != "/" ]] || fail "HOME isn't set to your home folder."

launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
pkill -f "$install_dir/env/bin/python -m media_preview_generator" 2>/dev/null || true
rm -f "$agent"
rm -rf "$install_dir"
echo "Removed the worker node and its login entry."
rmdir "$support" 2>/dev/null || true
echo "Delete the node under Settings > Nodes in the app."
