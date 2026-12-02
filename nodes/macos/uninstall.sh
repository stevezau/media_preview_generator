#!/bin/bash
# Remove the Plex database node for this macOS user: stop it, remove its launchd agent and its program folder, and its
# firewall entry if install.sh --allow-firewall added one. The node's data folder stays.
#
# --remove-data also deletes the key and log, but keeps the loudness undo record, the only way to put Plex's audio tracks
# back. --remove-undo-record deletes the loudness undo record too.
#
# Usage: ./uninstall.sh [--remove-data] [--remove-undo-record]
set -euo pipefail

readonly label="dev.mediapreviewgenerator.plexdbnode"
readonly support="$HOME/Library/Application Support/MediaPreviewGenerator"
readonly install_dir="$support/PlexDbNode"
readonly node_dir="$support/node"
readonly agent="$HOME/Library/LaunchAgents/$label.plist"
readonly firewall="/usr/libexec/ApplicationFirewall/socketfilterfw"
readonly exe="$install_dir/PlexDbNode"

remove_data=false
remove_undo_record=false
while [[ $# -gt 0 ]]; do
    case "$1" in
        --remove-data) remove_data=true; shift ;;
        --remove-undo-record) remove_undo_record=true; shift ;;
        -h|--help) sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "Unknown option $1. Run $0 --help for the options." >&2; exit 1 ;;
    esac
done

launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
for _ in $(seq 1 20); do
    pgrep -f "^$exe( |$)" >/dev/null || break
    sleep 0.5
done
pkill -9 -f "^$exe( |$)" 2>/dev/null || true
rm -f "$agent"

if "$firewall" --listapps 2>/dev/null | grep -qF "$exe"; then
    echo "Removing the node's firewall entry (asks for your password once)."
    sudo "$firewall" --remove "$exe" >/dev/null || echo "Warning: couldn't remove the firewall entry for $exe." >&2
fi
rm -rf "$install_dir"
echo "Removed the Plex database node and its login entry."

if [[ "$remove_data" == true ]]; then
    rm -rf "$node_dir/logs"
    rm -f "$node_dir/node.json"
    echo "Deleted the node's key and log. The loudness undo record stays in $node_dir."
fi
if [[ "$remove_undo_record" == true ]]; then
    rm -f "$node_dir/loudness-writes.jsonl"
    echo "Deleted the loudness undo record."
fi
rmdir "$node_dir" "$support" 2>/dev/null || true
