#!/bin/bash
set -euo pipefail
# Remove the worker node for this macOS user. It sources _common.sh, which must sit next to it.

usage() {
    cat <<'EOF2'
Remove the worker node for this macOS user: stop it, remove its login item and its firewall entry if
install-worker.sh --allow-firewall added one, and delete its folder
(~/Library/Application Support/MediaPreviewGenerator/WorkerNode: environment, FFmpeg, key and logs). The menu bar icon
goes too, unless the Plex database node is installed. Your media isn't touched.

Usage: ./uninstall-worker.sh
EOF2
}

here="$(cd "$(dirname "$0")" && pwd)"
readonly here
[[ -f "$here/_common.sh" ]] || {
    echo "Couldn't find _common.sh next to $0. Download it from the same folder as this script." >&2
    exit 1
}
# shellcheck source=nodes/macos/_common.sh
source "$here/_common.sh"

readonly label="dev.mediapreviewgenerator.workernode"
readonly support="$HOME/Library/Application Support/MediaPreviewGenerator"
readonly install_dir="$support/WorkerNode"
readonly agent="$HOME/Library/LaunchAgents/$label.plist"
readonly database_agent="$HOME/Library/LaunchAgents/dev.mediapreviewgenerator.plexdbnode.plist"

while [[ $# -gt 0 ]]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        *) fail "Unknown option $1. Run $0 --help for the options." ;;
    esac
done

require_mac "This removes the macOS worker node." "worker node" \
    "Run this as the macOS user who runs the node, without sudo."
[[ -n "$HOME" && "$HOME" != "/" ]] || fail "HOME isn't set to your home folder."

[[ ! -d "$install_dir" ]] || one_at_a_time "$install_dir/install.lock"

# install-worker.sh --allow-firewall adds the environment's python by its real file; the login item names that python.
old_python="$(plutil -extract ProgramArguments.2 raw -o - "$agent" 2>/dev/null || true)"
[[ -n "$old_python" ]] || old_python="$install_dir/env/bin/python"
program="$(real_python "$old_python" || true)"

# The node stops with its login item; wait until it is gone before deleting what it runs from.
bootout_agent "$label" || fail "launchd didn't stop the node ($label). Run this again in a minute."
rm -f "$agent"

if firewall_lists "$program"; then
    echo "Removing the node's firewall entry for $program (asks for your password once)."
    firewall_remove "$program" || echo "Warning: couldn't remove the firewall entry for $program." >&2
fi
rm -rf "$install_dir"
echo "Removed the worker node and its login item."
remove_icon_unless "$database_agent"
rmdir "$support" 2>/dev/null || true
echo "Delete the node under Settings → Nodes in the app."
