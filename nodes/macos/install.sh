#!/bin/bash
# Install the Plex database node for this macOS user, start it at every login of this user, and start it now.
#
# Copies the built PlexDbNode folder, uninstall.sh and README.md to
# ~/Library/Application Support/MediaPreviewGenerator/PlexDbNode, clears the download quarantine on it, writes a launchd
# agent (~/Library/LaunchAgents/dev.mediapreviewgenerator.plexdbnode.plist: no admin, and the node runs as the same
# user as Plex, which is what lets it open Plex's database), starts it, and prints the address and key to paste into the
# app (Settings > Nodes > Add node). Run it again to update the node: its key stays.
#
# With NODE_KEY set, the node uses that key, and the installer keeps it in the node's node.json: launchd starts the node
# without this shell's environment.
#
# Usage: ./install.sh [--port 9494] [--plex-config-dir "<folder>"] [--allow-firewall] [--source <PlexDbNode folder>]
set -euo pipefail

readonly label="dev.mediapreviewgenerator.plexdbnode"
readonly support="$HOME/Library/Application Support/MediaPreviewGenerator"
readonly install_dir="$support/PlexDbNode"
readonly node_dir="$support/node"
readonly agent="$HOME/Library/LaunchAgents/$label.plist"
readonly firewall="/usr/libexec/ApplicationFirewall/socketfilterfw"
here="$(cd "$(dirname "$0")" && pwd)"
readonly here

port=9494
plex_config_dir=""
allow_firewall=false
source=""

fail() {
    echo "$*" >&2
    exit 1
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --port) port="${2:?--port needs a number}"; shift 2 ;;
        --plex-config-dir) plex_config_dir="${2:?--plex-config-dir needs a folder}"; shift 2 ;;
        --allow-firewall) allow_firewall=true; shift ;;
        --source) source="${2:?--source needs a folder}"; shift 2 ;;
        -h|--help) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) fail "Unknown option $1. Run $0 --help for the options." ;;
    esac
done

[[ "$(uname -s)" == "Darwin" ]] || fail "This installs the macOS node. For Linux, use the Docker image (nodes/plex-db)."
[[ "$(uname -m)" == "arm64" ]] || fail "The macOS node runs on Apple silicon Macs only (this Mac is $(uname -m))."
[[ "$(id -u)" != "0" ]] || fail "Run this as the macOS user Plex runs as, without sudo: the node must run as that user."
[[ "$port" =~ ^[0-9]+$ ]] && (( port >= 1 && port <= 65535 )) || fail "--port must be a number from 1 to 65535."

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

# Stop the running copy first: launchd would start the old program again while its folder is replaced.
launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
for _ in $(seq 1 20); do
    pgrep -f "^$install_dir/PlexDbNode( |$)" >/dev/null || break
    sleep 0.5
done
pkill -f "^$install_dir/PlexDbNode( |$)" 2>/dev/null || true

if [[ "$source" != "$install_dir" ]]; then
    rm -rf "$install_dir"
    mkdir -p "$install_dir"
    cp -R "$source/." "$install_dir/"
fi
for extra in uninstall.sh README.md; do
    if [[ -f "$here/$extra" && "$here" != "$install_dir" ]]; then
        cp "$here/$extra" "$install_dir/"
    fi
done
# A browser download is quarantined, and macOS refuses to start a quarantined program that isn't notarized.
xattr -dr com.apple.quarantine "$install_dir" 2>/dev/null || true
exe="$install_dir/PlexDbNode"

if [[ -n "${NODE_KEY:-}" ]]; then
    "$exe" --config-dir "$node_dir" --store-key || fail "Couldn't keep NODE_KEY as the node's key (see above)."
fi

# A value as plist XML text. sed, not ${var//&/...}: bash 5.2 reads & in a replacement as the match.
xml() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}
arguments=("$exe" --port "$port" --config-dir "$node_dir")
if [[ -n "$plex_config_dir" ]]; then
    arguments+=(--plex-config-dir "$plex_config_dir")
fi
mkdir -p "$(dirname "$agent")"
{
    echo '<?xml version="1.0" encoding="UTF-8"?>'
    echo '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
    echo '<plist version="1.0">'
    echo '<dict>'
    echo "    <key>Label</key><string>$label</string>"
    echo '    <key>ProgramArguments</key>'
    echo '    <array>'
    for argument in "${arguments[@]}"; do
        echo "        <string>$(xml "$argument")</string>"
    done
    echo '    </array>'
    echo "    <key>WorkingDirectory</key><string>$(xml "$install_dir")</string>"
    echo '    <key>RunAtLoad</key><true/>'
    # Started again whenever it stops on its own (a crash, a kill, a refusal to start), at most every 30 s.
    echo '    <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>'
    echo '    <key>ThrottleInterval</key><integer>30</integer>'
    echo '    <key>ProcessType</key><string>Interactive</string>'
    echo '</dict>'
    echo '</plist>'
} >"$agent"
plutil -lint "$agent" >/dev/null || fail "The launchd agent $agent didn't come out valid."
launchctl bootstrap "gui/$(id -u)" "$agent" \
    || fail "launchd didn't take the agent $agent. Sign in to this Mac's desktop as $(id -un) and run this again."

if [[ "$allow_firewall" == true ]]; then
    echo "Allowing the node through the macOS firewall (asks for your password once)."
    sudo "$firewall" --add "$exe" >/dev/null && sudo "$firewall" --unblockapp "$exe" >/dev/null \
        || echo "Warning: couldn't add the firewall entry. Other machines may not reach the node." >&2
fi

health="http://127.0.0.1:$port/v1/health"
up=false
for _ in $(seq 1 60); do
    if curl -fsS --max-time 2 "$health" >/dev/null 2>&1; then
        up=true
        break
    fi
    sleep 0.5
done
[[ "$up" == true ]] || fail "The node didn't answer on $health; see $node_dir/logs/node.log."

interface="$(route -n get default 2>/dev/null | awk '/interface:/ {print $2}')"
address="$( [[ -n "$interface" ]] && ipconfig getifaddr "$interface" 2>/dev/null || true)"
[[ -n "$address" ]] || address="$(scutil --get LocalHostName 2>/dev/null).local"
key="$("$exe" --config-dir "$node_dir" --print-key)" || fail "Couldn't read the node's key from $node_dir/node.json."

echo
echo "The Plex database node is running and starts at every login of $(id -un)."
echo "  Address: http://$address:$port"
echo "  Key:     $key"
echo "Paste both into the app: Settings > Nodes > Add node."
if [[ "$allow_firewall" != true ]] && "$firewall" --getglobalstate 2>/dev/null | grep -q "enabled"; then
    echo
    echo "The macOS firewall is on. If the app runs on another machine and can't reach the node, run this again with"
    echo "--allow-firewall."
fi
