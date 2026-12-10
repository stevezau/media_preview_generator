#!/bin/bash
set -euo pipefail

usage() {
    cat <<'EOF'
Remove the worker node for this macOS user: stop it, remove its launchd agent and its firewall entry if
install-worker.sh --allow-firewall added one, and delete its folder
(~/Library/Application Support/MediaPreviewGenerator/WorkerNode: environment, key and logs). Your media isn't touched.

Usage: ./uninstall-worker.sh
EOF
}

fail() {
    echo "$*" >&2
    exit 1
}

readonly label="dev.mediapreviewgenerator.workernode"
readonly support="$HOME/Library/Application Support/MediaPreviewGenerator"
readonly install_dir="$support/WorkerNode"
readonly agent="$HOME/Library/LaunchAgents/$label.plist"
readonly firewall="/usr/libexec/ApplicationFirewall/socketfilterfw"

while [[ $# -gt 0 ]]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        *) fail "Unknown option $1. Run $0 --help for the options." ;;
    esac
done

[[ "$(id -u)" != "0" ]] || fail "Run this as the macOS user who runs the node, without sudo."
[[ -n "$HOME" && "$HOME" != "/" ]] || fail "HOME isn't set to your home folder."

# The node's python, from its agent (caffeinate -i <python> ...): install-worker.sh --allow-firewall adds its real file.
python=""
[[ ! -f "$agent" ]] || python="$(plutil -extract ProgramArguments.2 raw -o - "$agent" 2>/dev/null || true)"
program="$([[ -x "$python" ]] && "$python" -I -c 'import os, sys; print(os.path.realpath(sys.executable))' || true)"

# launchd stops the node with its agent; wait until it is gone before deleting what it runs from.
launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
for _ in $(seq 1 60); do
    launchctl print "gui/$(id -u)/$label" >/dev/null 2>&1 || break
    sleep 0.5
done
if launchctl print "gui/$(id -u)/$label" >/dev/null 2>&1; then
    fail "launchd didn't stop the node ($label). Run this again in a minute."
fi
rm -f "$agent"

if [[ -n "$program" ]] && "$firewall" --listapps 2>/dev/null | grep -F "$program" >/dev/null; then
    echo "Removing the node's firewall entry (asks for your password once)."
    sudo "$firewall" --remove "$program" >/dev/null || echo "Warning: couldn't remove the firewall entry for $program." >&2
fi
rm -rf "$install_dir"
echo "Removed the worker node and its login entry."
rmdir "$support" 2>/dev/null || true
echo "Delete the node under Settings → Nodes in the app."
