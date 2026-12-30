#!/bin/bash
# Helpers shared by install.sh, install-worker.sh, uninstall.sh and uninstall-worker.sh: the startup checks, the launchd
# agent, the firewall and the address the installers print. Sourced, never run; it must sit next to the script that sources it.

readonly firewall="/usr/libexec/ApplicationFirewall/socketfilterfw"
# The menu bar icon (nodes/macos/icon), one for both nodes.
readonly icon_label="dev.mediapreviewgenerator.nodeicon"
readonly icon_name="Media Preview Node.app"
readonly icon_zip_name="media-preview-node-icon-macos.zip"
readonly icon_app="${HOME:-}/Applications/$icon_name"
readonly icon_agent="${HOME:-}/Library/LaunchAgents/$icon_label.plist"
# The login items of the two nodes; one Mac can have both.
readonly worker_agent="${HOME:-}/Library/LaunchAgents/dev.mediapreviewgenerator.workernode.plist"
readonly database_agent="${HOME:-}/Library/LaunchAgents/dev.mediapreviewgenerator.plexdbnode.plist"
# For the nodes' login items: System Settings then lists them under the app's name.
readonly icon_association="    <key>AssociatedBundleIdentifiers</key><string>$icon_label</string>"

# MPG_FAILURE_FILE: a node updating itself reads why its installer stopped from there.
fail() {
    echo "$*" >&2
    [[ -z "${MPG_FAILURE_FILE:-}" ]] || { echo "$*" >"$MPG_FAILURE_FILE"; } 2>/dev/null || true
    exit 1
}

# one_at_a_time <file>: stops here while another install or removal of the worker node runs. Two at once, such as the
# node updating itself and one started by hand, would each put back what the other just replaced.
# The holder has <file>; one that finds its holder gone takes <file>.1, then <file>.2 and so on. None is removed or
# written again, so of those started at once only one gets each: ln fails when the name is taken, and the file it makes
# already holds the pid.
one_at_a_time() {
    local _c_lock="$1" _c_mine="$1.new$$" _c_next=0 _c_pid
    echo "$$" >"$_c_mine" 2>/dev/null || fail "Couldn't write $_c_mine. Check that you own that folder."
    until ln "$_c_mine" "$_c_lock" 2>/dev/null; do
        [[ -e "$_c_lock" ]] || fail "Couldn't write $_c_lock. Check that you own that folder."
        _c_pid="$(cat "$_c_lock" 2>/dev/null || true)"
        # -ww: without it ps may cut a long path short. $$: a pid is used again, and may now be this run's.
        if [[ "$_c_pid" != "$$" ]] \
            && [[ "$(ps -ww -o command= -p "${_c_pid:-0}" 2>/dev/null || true)" == *install-worker.sh* ]]; then
            rm -f "$_c_mine"
            fail "Another install or removal of this node is running. Wait for it to finish, then run this again."
        fi
        _c_next=$((_c_next + 1))
        _c_lock="$1.$_c_next"
    done
    rm -f "$_c_mine"
}

# require_mac <not-a-Mac message> <what this installs> <run-as message>
require_mac() {
    [[ "$(uname -s)" == "Darwin" ]] || fail "$1"
    [[ "$(uname -m)" == "arm64" ]] || fail "The macOS $2 runs on Apple silicon Macs only (this Mac is $(uname -m))."
    [[ "$(id -u)" != "0" ]] || fail "$3"
}

# require_port <value>: callers then read it as decimal with port="$((10#$port))" (010 is 10, not octal).
require_port() {
    ([[ "$1" =~ ^[0-9]{1,5}$ ]] && (( 10#$1 >= 1 && 10#$1 <= 65535 ))) || fail "--port must be a number from 1 to 65535."
}

# port_busy <port>: something on this Mac already listens there (any program, not only a node).
port_busy() {
    (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null
}

fail_port_busy() {
    fail "Port $1 is in use. Pass --port with another number."
}

# plist_value <key path> <plist or JSON file>: nothing when the file or the key isn't there.
plist_value() {
    local _value
    _value="$(plutil -extract "$1" raw -o - "$2" 2>/dev/null)" || return 0
    printf '%s' "$_value"
}

# The port in each node's login item, or nothing: install-worker.sh writes it there as NODE_PORT, and install.sh as
# <program> --port <port>.
worker_node_port() {
    plist_value EnvironmentVariables.NODE_PORT "$worker_agent"
}
database_node_port() {
    plist_value ProgramArguments.2 "$database_agent"
}

# default_port <installed node's port, or nothing> <the same for this Mac's other node>: the port when --port isn't given.
# An installed node keeps its own. A new one gets the first free port from 9494, so both kinds of node install on one Mac;
# the other node's is never free, as that node may only be stopped. Anything but a number counts as nothing.
default_port() {
    local _c_port
    if [[ "$1" =~ ^[0-9]+$ ]]; then
        echo "$1"
        return 0
    fi
    for (( _c_port = 9494; _c_port < 9514; _c_port++ )); do
        [[ "$_c_port" == "$2" ]] || port_busy "$_c_port" || { echo "$_c_port"; return 0; }
    done
    fail "Ports 9494 to 9513 are all in use. Pass --port with another number."
}

# bootout_agent <label>: stop a launchd agent by its label alone and wait (up to 30 s) until launchd no longer has it.
bootout_agent() {
    launchctl bootout "gui/$(id -u)/$1" 2>/dev/null || true
    for _ in $(seq 1 60); do
        launchctl print "gui/$(id -u)/$1" >/dev/null 2>&1 || return 0
        sleep 0.5
    done
    return 1
}

# settle_update_leftovers <env> <env.previous> <marker>: what an update that stopped halfway left behind. With the marker
# the node was stopped mid-update, so the last working environment (or site-packages) goes back. Without it the update
# finished and these are copies it didn't get to delete.
settle_update_leftovers() {
    local _c_env="$1" _c_previous="$2" _c_marker="$3" _c_clone
    if [[ -f "$_c_marker" ]]; then
        if [[ -e "$_c_previous" ]]; then
            rm -rf "$_c_env"
            mv "$_c_previous" "$_c_env" || return 1
        fi
        for _c_clone in "$_c_env"/lib/python3.*/site-packages.previous; do
            [[ -d "$_c_clone" ]] || continue
            rm -rf "${_c_clone%.previous}"
            mv "$_c_clone" "${_c_clone%.previous}" || return 1
        done
        rm -rf "$_c_env"/lib/python3.*/site-packages.copying
        rm -f "$_c_marker"
    else
        rm -rf "$_c_previous" "$_c_env"/lib/python3.*/site-packages.previous "$_c_env"/lib/python3.*/site-packages.copying
    fi
}

# A value as plist XML text. sed, not ${var//&/...}: bash 5.2 reads & in a replacement as the match.
xml() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

plist_env_entry() {
    echo "        <key>$1</key><string>$(xml "$2")</string>"
}

# Locals here carry a _c_ prefix: a local named like one of the caller's readonly globals (label, agent) aborts the
# script. tests/nodes/test_macos_common.py runs the helpers with every installer global readonly.

# write_agent <plist> <label> <working folder> <process type> <extra keys (XML, may be empty)> <program> [arguments...]
write_agent() {
    local _c_plist="$1" _c_label="$2" _c_workdir="$3" _c_process_type="$4" _c_extra="$5" _c_argument
    shift 5
    mkdir -p "$(dirname "$_c_plist")"
    {
        echo '<?xml version="1.0" encoding="UTF-8"?>'
        echo '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
        echo '<plist version="1.0">'
        echo '<dict>'
        echo "    <key>Label</key><string>$_c_label</string>"
        echo '    <key>ProgramArguments</key>'
        echo '    <array>'
        for _c_argument in "$@"; do
            echo "        <string>$(xml "$_c_argument")</string>"
        done
        echo '    </array>'
        echo "    <key>WorkingDirectory</key><string>$(xml "$_c_workdir")</string>"
        echo '    <key>RunAtLoad</key><true/>'
        # Started again whenever it stops on its own (a crash, a kill, a refusal to start), at most every 30 s.
        echo '    <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>'
        echo '    <key>ThrottleInterval</key><integer>30</integer>'
        echo "    <key>ProcessType</key><string>$_c_process_type</string>"
        [[ -z "$_c_extra" ]] || printf '%s\n' "$_c_extra"
        echo '</dict>'
        echo '</plist>'
    } >"$_c_plist"
}

load_agent() {
    plutil -lint "$1" >/dev/null || fail "The login item $1 didn't come out valid."
    launchctl bootstrap "gui/$(id -u)" "$1" \
        || fail "launchd didn't take the login item $1. Sign in to this Mac's desktop as $(id -un) and run this again."
}

start_icon() {
    plutil -lint "$icon_agent" >/dev/null && launchctl bootstrap "gui/$(id -u)" "$icon_agent"
}

bundle_version() {
    plutil -extract CFBundleVersion raw -o - "$1/Contents/Info.plist" 2>/dev/null || true
}

# newer_than <X.Y.Z> <X.Y.Z>
newer_than() {
    [[ "$1" != "$2" && "$(printf '%s\n%s\n' "$1" "$2" | sort -t. -k1,1n -k2,2n -k3,3n | tail -n 1)" == "$1" ]]
}

# put_icon <zip> <empty folder>: the icon from the zip into ~/Applications, started by launchd. An icon already there
# stays, and runs again, when the new one can't take its place. Every step is checked: callers ignore set -e here.
put_icon() {
    local _c_new="$2/$icon_name" _c_old="$2/previous.app" _c_old_agent="$2/previous.plist" _c_extra
    ditto -x -k "$1" "$2" || return 1
    [[ -x "$_c_new/Contents/MacOS/MediaPreviewNode" ]] || return 1
    codesign --verify --strict "$_c_new" || return 1
    # The other node's installer may have brought a newer icon: it stays, and runs.
    if [[ -f "$icon_agent" ]] && newer_than "$(bundle_version "$icon_app")" "$(bundle_version "$_c_new")"; then
        launchctl print "gui/$(id -u)/$icon_label" >/dev/null 2>&1 || start_icon || return 1
        return 0
    fi
    mkdir -p "$(dirname "$icon_app")" || return 1
    [[ ! -f "$icon_agent" ]] || cp "$icon_agent" "$_c_old_agent" || return 1
    bootout_agent "$icon_label" || return 1
    if [[ -e "$icon_app" ]] && ! mv "$icon_app" "$_c_old"; then
        [[ ! -f "$icon_agent" ]] || start_icon || true
        return 1
    fi
    # launchd runs the bundle's own program: one started through a shell is filed under Terminal in the menu bar.
    _c_extra="    <key>LimitLoadToSessionType</key><string>Aqua</string>
$icon_association"
    # A browser download is quarantined, and the app isn't notarized.
    if mv "$_c_new" "$icon_app" && { xattr -dr com.apple.quarantine "$icon_app" 2>/dev/null || true; } \
        && write_agent "$icon_agent" "$icon_label" "$HOME" Interactive "$_c_extra" \
            "$icon_app/Contents/MacOS/MediaPreviewNode" \
        && start_icon; then
        return 0
    fi
    rm -rf "$icon_app"
    rm -f "$icon_agent"
    [[ ! -e "$_c_old" ]] || mv "$_c_old" "$icon_app"
    if [[ -f "$_c_old_agent" ]] && cp "$_c_old_agent" "$icon_agent"; then
        start_icon || true
    fi
    return 1
}

# install_icon <zip>: returns 1 when the icon couldn't be added. It never ends the installer: the node runs without it.
install_icon() {
    local _c_work _c_status=0
    _c_work="$(mktemp -d)" || return 1
    (put_icon "$1" "$_c_work") || _c_status=$?
    rm -rf "$_c_work"
    return "$_c_status"
}

# remove_icon_unless <the other node's login item>: the icon stays while that node is installed.
remove_icon_unless() {
    [[ ! -f "$1" ]] || return 0
    if ! bootout_agent "$icon_label"; then
        echo "Warning: launchd didn't stop the menu bar icon ($icon_label). It goes at your next login." >&2
    fi
    rm -f "$icon_agent"
    rm -rf "$icon_app"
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
    local _c_interface _c_address
    _c_interface="$(route -n get default 2>/dev/null | awk '/interface:/ {print $2}')"
    _c_address="$( [[ -n "$_c_interface" ]] && ipconfig getifaddr "$_c_interface" 2>/dev/null || true)"
    [[ -n "$_c_address" ]] || _c_address="$(scutil --get LocalHostName 2>/dev/null).local"
    echo "$_c_address"
}

# allow_through_firewall <program>: returns 1 after a warning unless both commands succeed and --listapps then shows the
# program, because socketfilterfw --add can exit 0 without adding anything. Callers must not let that abort the install.
allow_through_firewall() {
    local _c_said _c_reason=""
    echo "Allowing the node through the macOS firewall (asks for your password once)."
    _c_said="$(sudo "$firewall" --add "$1" && sudo "$firewall" --unblockapp "$1")" || _c_reason="socketfilterfw failed"
    if [[ -z "$_c_reason" ]] && ! firewall_lists "$1"; then
        _c_reason="it isn't in the firewall's list afterwards"
    fi
    [[ -n "$_c_reason" ]] || return 0
    echo "Warning: couldn't add $1 to the macOS firewall: $_c_reason." >&2
    echo "Add it by hand in System Settings → Network → Firewall → Options: click + and choose that file." >&2
    echo "Other machines may not reach the node until then." >&2
    [[ -z "$_c_said" ]] || printf 'socketfilterfw said:\n%s\n' "$_c_said" >&2
    return 1
}

# The real file of an environment's python, which the firewall lists.
real_python() {
    [[ -x "$1" ]] && "$1" -I -c 'import os, sys; print(os.path.realpath(sys.executable))' 2>/dev/null
}

firewall_lists() {
    [[ -n "$1" ]] && "$firewall" --listapps 2>/dev/null | grep -F "$1" >/dev/null
}

# firewall_remove <program>: returns sudo's status; the caller decides whether a leftover entry matters.
firewall_remove() {
    sudo "$firewall" --remove "$1" >/dev/null 2>&1
}

# print_connection <what, like "worker node"> <port> <key>
print_connection() {
    echo
    echo "The $1 is running and starts at every login of $(id -un)."
    echo "  Address: http://$(lan_address):$2"
    echo "  Key:     $3"
    echo "Paste both into the app: Settings → Nodes → Add node → Connect by address instead."
}

# firewall_hint <whether --allow-firewall was given>
firewall_hint() {
    if [[ "$1" != true ]] && "$firewall" --getglobalstate 2>/dev/null | grep -q "enabled"; then
        echo
        echo "The macOS firewall is on. If the app runs on another machine and can't reach the node, run this again with"
        echo "--allow-firewall."
    fi
}
