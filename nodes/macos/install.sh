#!/bin/bash
# Install the Plex database node for this macOS user, start it at every login of this user, and start it now.
#
# Copies the built PlexDbNode folder, uninstall.sh, _common.sh and README.md to
# ~/Library/Application Support/MediaPreviewGenerator/PlexDbNode, clears the download quarantine on it, writes a launchd
# agent (~/Library/LaunchAgents/dev.mediapreviewgenerator.plexdbnode.plist: no admin, and the node runs as the same
# user as Plex, which is what lets it open Plex's database), starts it, and prints the address and key to paste into the
# app (Settings > Nodes > Add node). Run it again to update the node: its key stays.
#
# With NODE_KEY set, the node uses that key, and the installer keeps it in the node's node.json: launchd starts the node
# without this shell's environment.
#
# The download's menu bar icon goes to ~/Applications/Media Preview Node.app; --no-icon leaves it out.
# The node uses port 9494, or the next free one, and an update keeps its port; --port sets another.
#
# Usage: ./install.sh [--port NUMBER] [--plex-config-dir "<folder>"] [--allow-firewall] [--no-icon]
#                     [--source <PlexDbNode folder>]
set -euo pipefail
# Not part of --help: it needs _common.sh next to it (the download has both).

readonly label="dev.mediapreviewgenerator.plexdbnode"
readonly support="$HOME/Library/Application Support/MediaPreviewGenerator"
readonly install_dir="$support/PlexDbNode"
readonly node_dir="$support/node"
readonly agent="$HOME/Library/LaunchAgents/$label.plist"
readonly worker_agent="$HOME/Library/LaunchAgents/dev.mediapreviewgenerator.workernode.plist"
here="$(cd "$(dirname "$0")" && pwd)"
readonly here
[[ -f "$here/_common.sh" ]] || { echo "Couldn't find _common.sh next to $0. Unpack the whole download." >&2; exit 1; }
# shellcheck source=nodes/macos/_common.sh
source "$here/_common.sh"

port=""
plex_config_dir=""
allow_firewall=false
with_icon=true
source=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --port) port="${2:?--port needs a number}"; shift 2 ;;
        --plex-config-dir) plex_config_dir="${2:?--plex-config-dir needs a folder}"; shift 2 ;;
        --allow-firewall) allow_firewall=true; shift ;;
        --no-icon) with_icon=false; shift ;;
        --source) source="${2:?--source needs a folder}"; shift 2 ;;
        -h|--help) sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) fail "Unknown option $1. Run $0 --help for the options." ;;
    esac
done

require_mac "This installs the macOS node. For Linux, use the Docker image (nodes/plex-db)." node \
    "Run this as the macOS user Plex runs as, without sudo: the node must run as that user."
if [[ -n "$port" ]]; then
    require_port "$port"
    port="$((10#$port))"
fi

if [[ -z "$source" ]]; then
    for candidate in "$here/PlexDbNode" "$here" "$here/../../dist/PlexDbNode"; do
        if [[ -x "$candidate/PlexDbNode" && -d "$candidate/_internal" ]]; then
            source="$candidate"
            break
        fi
    done
    [[ -n "$source" ]] || fail "Couldn't find the PlexDbNode folder. Run this script from the unpacked download, or pass --source."
fi
source="$(cd "$source" && pwd)"
[[ -x "$source/PlexDbNode" ]] || fail "$source has no PlexDbNode program."
if [[ -n "$plex_config_dir" ]]; then
    [[ -d "$plex_config_dir" ]] || fail "$plex_config_dir doesn't exist. Name Plex's \"Plex Media Server\" folder."
    # Absolute: launchd starts the node in its own folder, where a relative path names something else.
    plex_config_dir="$(cd "$plex_config_dir" && pwd)"
fi

# The node's current port, when it is installed: arguments are <program> --port <port> ...
old_port=""
[[ ! -f "$agent" ]] || old_port="$(plutil -extract ProgramArguments.2 raw -o - "$agent" 2>/dev/null || true)"
if [[ -z "$port" ]]; then
    port="$(default_port "$old_port" "$(plist_value EnvironmentVariables.NODE_PORT "$worker_agent")")"
elif [[ "$old_port" != "$port" ]] && port_busy "$port"; then
    fail_port_busy "$port"
fi
# For a failure after the stop below: the node would otherwise stay down until the next login.
start_the_old_node_again() {
    [[ ! -f "$agent" ]] || launchctl bootstrap "gui/$(id -u)" "$agent" 2>/dev/null || true
}

# launchd would start the old program again while it is replaced, so it goes first.
bootout_agent "$label" || fail "launchd didn't stop the node ($label). Run this again in a minute."
# bootout stops the job's whole process group, so an orphaned PlexDbNode child dies with it; a node started by hand
# isn't launchd's and is caught here.
if port_busy "$port"; then
    start_the_old_node_again
    fail_port_busy "$port"
fi

if [[ "$source" != "$install_dir" ]]; then
    rm -rf "$install_dir"
    mkdir -p "$install_dir"
    cp -R "$source/." "$install_dir/"
fi
for extra in uninstall.sh _common.sh README.md; do
    if [[ -f "$here/$extra" && "$here" != "$install_dir" ]]; then
        cp "$here/$extra" "$install_dir/"
    fi
done
# A browser download is quarantined, and macOS refuses to start a quarantined program that isn't notarized.
xattr -dr com.apple.quarantine "$install_dir" 2>/dev/null || true
exe="$install_dir/PlexDbNode"

if [[ -n "${NODE_KEY:-}" ]]; then
    if ! "$exe" --config-dir "$node_dir" --store-key; then
        start_the_old_node_again
        fail "Couldn't keep NODE_KEY as the node's key (see above)."
    fi
fi

arguments=("$exe" --port "$port" --config-dir "$node_dir")
if [[ -n "$plex_config_dir" ]]; then
    arguments+=(--plex-config-dir "$plex_config_dir")
fi
write_agent "$agent" "$label" "$install_dir" Interactive "$icon_association" "${arguments[@]}"
load_agent "$agent"

if [[ "$allow_firewall" == true ]]; then
    allow_through_firewall "$exe" || true
fi

health="http://127.0.0.1:$port/v1/health"
wait_healthy "$health" 60 || fail "The node didn't answer on $health; see $node_dir/logs/node.log."
key="$("$exe" --config-dir "$node_dir" --print-key)" || fail "Couldn't read the node's key from $node_dir/node.json."
# Only the download has it; a build from source doesn't.
if [[ "$with_icon" == true && -f "$here/$icon_zip_name" ]]; then
    if install_icon "$here/$icon_zip_name"; then
        echo "Added Media Preview Node to the menu bar."
    else
        echo "Couldn't add the menu bar icon. The node runs without it. Run install.sh again to add it." >&2
    fi
fi

print_connection "Plex database node" "$port" "$key"
if [[ "$port" != 9494 ]]; then
    echo "If the app shows port 9494 for this node, change it to $port."
fi
firewall_hint "$allow_firewall"
