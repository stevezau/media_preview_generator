#!/bin/bash
# Helpers shared by install.sh and install-worker.sh: the startup checks, the launchd agent, the firewall and the
# address the installers print. Sourced, never run; it must sit next to the script that sources it.

readonly firewall="/usr/libexec/ApplicationFirewall/socketfilterfw"

fail() {
    echo "$*" >&2
    exit 1
}

# require_mac <not-a-Mac message> <what this installs> <run-as message>
require_mac() {
    [[ "$(uname -s)" == "Darwin" ]] || fail "$1"
    [[ "$(uname -m)" == "arm64" ]] || fail "The macOS $2 runs on Apple silicon Macs only (this Mac is $(uname -m))."
    [[ "$(id -u)" != "0" ]] || fail "$3"
}

require_port() {
    ([[ "$1" =~ ^[0-9]+$ ]] && (( $1 >= 1 && $1 <= 65535 ))) || fail "--port must be a number from 1 to 65535."
}

# stop_agent <label> <pgrep pattern>: launchd would start the old program again while it is replaced, so it goes first.
stop_agent() {
    launchctl bootout "gui/$(id -u)/$1" 2>/dev/null || true
    for _ in $(seq 1 20); do
        pgrep -f "$2" >/dev/null || break
        sleep 0.5
    done
    pkill -f "$2" 2>/dev/null || true
}

# A value as plist XML text. sed, not ${var//&/...}: bash 5.2 reads & in a replacement as the match.
xml() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

plist_env_entry() {
    echo "        <key>$1</key><string>$(xml "$2")</string>"
}

# write_agent <plist> <label> <working folder> <process type> <extra keys (XML, may be empty)> <program> [arguments...]
write_agent() {
    local agent="$1" label="$2" workdir="$3" process_type="$4" extra="$5" argument
    shift 5
    mkdir -p "$(dirname "$agent")"
    {
        echo '<?xml version="1.0" encoding="UTF-8"?>'
        echo '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
        echo '<plist version="1.0">'
        echo '<dict>'
        echo "    <key>Label</key><string>$label</string>"
        echo '    <key>ProgramArguments</key>'
        echo '    <array>'
        for argument in "$@"; do
            echo "        <string>$(xml "$argument")</string>"
        done
        echo '    </array>'
        echo "    <key>WorkingDirectory</key><string>$(xml "$workdir")</string>"
        echo '    <key>RunAtLoad</key><true/>'
        # Started again whenever it stops on its own (a crash, a kill, a refusal to start), at most every 30 s.
        echo '    <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>'
        echo '    <key>ThrottleInterval</key><integer>30</integer>'
        echo "    <key>ProcessType</key><string>$process_type</string>"
        [[ -z "$extra" ]] || printf '%s\n' "$extra"
        echo '</dict>'
        echo '</plist>'
    } >"$agent"
}

load_agent() {
    plutil -lint "$1" >/dev/null || fail "The launchd agent $1 didn't come out valid."
    launchctl bootstrap "gui/$(id -u)" "$1" \
        || fail "launchd didn't take the agent $1. Sign in to this Mac's desktop as $(id -un) and run this again."
}

# wait_healthy <url> <tries, 0.5 s apart>
wait_healthy() {
    for _ in $(seq 1 "$2"); do
        curl -fsS --max-time 2 "$1" >/dev/null 2>&1 && return 0
        sleep 0.5
    done
    return 1
}

lan_address() {
    local interface address
    interface="$(route -n get default 2>/dev/null | awk '/interface:/ {print $2}')"
    address="$( [[ -n "$interface" ]] && ipconfig getifaddr "$interface" 2>/dev/null || true)"
    [[ -n "$address" ]] || address="$(scutil --get LocalHostName 2>/dev/null).local"
    echo "$address"
}

allow_through_firewall() {
    echo "Allowing the node through the macOS firewall (asks for your password once)."
    sudo "$firewall" --add "$1" >/dev/null && sudo "$firewall" --unblockapp "$1" >/dev/null \
        || echo "Warning: couldn't add the firewall entry. Other machines may not reach the node." >&2
}

# firewall_hint <whether --allow-firewall was given>
firewall_hint() {
    if [[ "$1" != true ]] && "$firewall" --getglobalstate 2>/dev/null | grep -q "enabled"; then
        echo
        echo "The macOS firewall is on. If the app runs on another machine and can't reach the node, run this again with"
        echo "--allow-firewall."
    fi
}
