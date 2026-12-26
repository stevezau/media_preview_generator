#!/bin/bash
# Remove the Plex database node for this macOS user: stop it, remove its launchd agent and its program folder, and its
# firewall entry if install.sh --allow-firewall added one. The menu bar icon goes too, unless the worker node is
# installed. The node's data folder stays.
#
# --remove-data also deletes the key and log, but keeps the loudness undo record, the only way to put Plex's audio tracks
# back. --remove-undo-record deletes the loudness undo record too.
#
# Usage: ./uninstall.sh [--remove-data] [--remove-undo-record]
set -euo pipefail
# Not part of --help: it needs _common.sh next to it (install.sh copies both).

here="$(cd "$(dirname "$0")" && pwd)"
readonly here
[[ -f "$here/_common.sh" ]] || { echo "Couldn't find _common.sh next to $0. Unpack the whole download." >&2; exit 1; }
# shellcheck source=nodes/macos/_common.sh
source "$here/_common.sh"

readonly label="dev.mediapreviewgenerator.plexdbnode"
readonly support="$HOME/Library/Application Support/MediaPreviewGenerator"
readonly install_dir="$support/PlexDbNode"
readonly node_dir="$support/node"
readonly agent="$HOME/Library/LaunchAgents/$label.plist"
readonly exe="$install_dir/PlexDbNode"
readonly worker_agent="$HOME/Library/LaunchAgents/dev.mediapreviewgenerator.workernode.plist"

remove_data=false
remove_undo_record=false
while [[ $# -gt 0 ]]; do
    case "$1" in
        --remove-data) remove_data=true; shift ;;
        --remove-undo-record) remove_undo_record=true; shift ;;
        -h|--help) sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) fail "Unknown option $1. Run $0 --help for the options." ;;
    esac
done

require_mac "This removes the macOS node." "Plex database node" \
    "Run this as the macOS user who runs the node, without sudo."
[[ -n "$HOME" && "$HOME" != "/" ]] || fail "HOME isn't set to your home folder."

# bootout stops the job's whole process group and waits until launchd has dropped it, so no node is left running from
# the folder deleted below. A node started by hand isn't launchd's; stop it yourself first.
bootout_agent "$label" || fail "launchd didn't stop the node ($label). Run this again in a minute."
rm -f "$agent"

if firewall_lists "$exe"; then
    echo "Removing the node's firewall entry (asks for your password once)."
    firewall_remove "$exe" || echo "Warning: couldn't remove the firewall entry for $exe." >&2
fi
rm -rf "$install_dir"
echo "Removed the Plex database node and its login entry."
remove_icon_unless "$worker_agent"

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
