#!/bin/bash
# Drives the menu bar icon on a real Mac, beside a real node that an installer has just set up with it. It leaves the
# node and the icon installed and running. It needs Accessibility and Screen Recording for osascript and screencapture,
# which GitHub's Mac runners have.
#
# Usage: nodes/macos/icon/ci_proof.sh worker <folder for screenshots> <stand-in app's output> <icon zip>
#        nodes/macos/icon/ci_proof.sh plex-db <folder for screenshots>
#
# worker: a worker node connected to tests/nodes/stand_in_app.py (macos-worker-node.yml).
# plex-db: a Plex database node (macos-node.yml).
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=nodes/macos/_common.sh
source "$here/../_common.sh"

mode="$1"
shots="$2"
mkdir -p "$shots"
case "$mode" in
    worker)
        readonly node_label="dev.mediapreviewgenerator.workernode"
        app_log="$3"
        zip="$4"
        ready='Connected, waiting for work'
        ;;
    plex-db)
        readonly node_label="dev.mediapreviewgenerator.plexdbnode"
        ready="Ready\. The app (asked .*|hasn't asked yet)"
        ;;
    *) fail "The first argument is worker or plex-db." ;;
esac

ok() { echo "ok   $*"; }
bad() {
    echo "::error::$*"
    screencapture -x "$shots/$mode-failure.png" || true
    menu_items || true
    exit 1
}
loaded() { launchctl print "gui/$(id -u)/$1" >/dev/null 2>&1; }
# wait_for <what> <command...>: up to 90 s, for a node that is still starting.
wait_for() {
    local _what="$1" _end=$((SECONDS + 90))
    shift
    while ((SECONDS < _end)); do
        "$@" && return 0
        sleep 1
    done
    bad "waited 90 s for $_what"
}
gone() { ! loaded "$1"; }
job_pid() { launchctl print "gui/$(id -u)/$1" 2>/dev/null | awk '$1 == "pid" {print $3}'; }
icon_running() { [[ -n "$(job_pid "$icon_label")" ]]; }
one_icon() { [[ "$(pgrep -x MediaPreviewNode | wc -l | tr -d ' ')" == 1 ]]; }

# An app with no menus of its own has its menu bar item in its only menu bar.
tell_icon() {
    osascript -e "tell application \"System Events\" to tell process \"MediaPreviewNode\" to $1"
}
# Opens the menu, prints its items one per line, and closes it.
menu_items() {
    osascript <<'APPLESCRIPT'
tell application "System Events" to tell process "MediaPreviewNode"
    click menu bar item 1 of last menu bar
    delay 1
    set found to name of every menu item of menu 1 of menu bar item 1 of last menu bar
    key code 53
end tell
set AppleScript's text item delimiters to linefeed
return found as text
APPLESCRIPT
}
menu_has() { menu_items | grep -Ex "$1" >/dev/null; }
choose() {
    osascript <<APPLESCRIPT
tell application "System Events" to tell process "MediaPreviewNode"
    click menu bar item 1 of last menu bar
    delay 1
    click menu item "$1" of menu 1 of menu bar item 1 of last menu bar
end tell
APPLESCRIPT
}
picture() {
    sleep 2
    tell_icon "click menu bar item 1 of last menu bar" >/dev/null
    sleep 1
    screencapture -x "$shots/$mode-$1.png"
    tell_icon "key code 53" >/dev/null
}

wait_for "the icon to run" icon_running
[[ "$(ps -o ppid= -p "$(job_pid "$icon_label")" | tr -d ' ')" == 1 ]] || bad "the icon isn't launchd's child"
codesign --verify --strict "$icon_app" || bad "the installed app's signature is broken"
ok "the installer's icon runs from launchd"
wait_for "the menu bar item" tell_icon "get menu bar item 1 of last menu bar"
wait_for "the status line" menu_has "$ready"
menu_items | tee "$shots/$mode-menu.txt"
rows=("Show log" "Restart" "Quit")
[[ "$mode" != worker ]] || rows+=("Pause" "Open the app")
for row in "${rows[@]}"; do
    grep -Fx "$row" "$shots/$mode-menu.txt" >/dev/null || bad "the menu has no '$row'"
done
grep -E ', version [0-9]' "$shots/$mode-menu.txt" >/dev/null || bad "the menu doesn't name the node and its version"
if [[ "$mode" == plex-db ]] && grep -Ex "Pause|Resume|Open the app" "$shots/$mode-menu.txt" >/dev/null; then
    bad "a Plex database node's menu offers what it can't do"
fi
ok "the menu says what the real node says"
picture menu

if [[ "$mode" == worker ]]; then
    choose "Pause"
    wait_for "the pause to reach the app" grep -Fx "enabled false" "$app_log"
    wait_for "the menu to say paused" menu_has "Paused\. Takes no new files"
    wait_for "Resume in the menu" menu_has "Resume"
    picture paused
    choose "Resume"
    wait_for "the resume to reach the app" grep -Fx "enabled true" "$app_log"
    wait_for "the menu to say connected" menu_has "$ready"
    ok "Pause and Resume go through the node to the app and back"
fi

before="$(job_pid "$node_label")"
choose "Restart"
new_node() {
    local _now
    _now="$(job_pid "$node_label")"
    [[ -n "$_now" && "$_now" != "$before" ]]
}
wait_for "a new node process" new_node
wait_for "the restarted node" menu_has "$ready"
ok "Restart starts the node again"

choose "Quit"
wait_for "the node to stop" gone "$node_label"
wait_for "the icon to stop" gone "$icon_label"
ok "Quit stops the node and the icon"

# As from Finder: LaunchServices starts it, not this shell.
open "$icon_app"
wait_for "the node to start" loaded "$node_label"
wait_for "the icon to come back under launchd" icon_running
wait_for "one icon" one_icon
wait_for "the status line" menu_has "$ready"
ok "opening the app starts the node and the icon"

# Stopped by hand, another program takes the port: it is sent no key.
if [[ "$mode" == worker ]]; then
    port="$(plutil -extract EnvironmentVariables.NODE_PORT raw -o - "$HOME/Library/LaunchAgents/$node_label.plist")"
else
    port="$(plutil -extract ProgramArguments.2 raw -o - "$HOME/Library/LaunchAgents/$node_label.plist")"
fi
bootout_agent "$node_label"
heard="$shots/$mode-port-heard.txt"
python3 -u "$here/ci_listener.py" "$port" >"$heard" &
listener=$!
trap 'kill "$listener" 2>/dev/null || true' EXIT
# It records what it is sent: asked here once, so that silence below means something.
wait_for "the listener" curl -fsS --max-time 2 -H "Authorization: Bearer probe" "http://127.0.0.1:$port/probe"
grep -F "Authorization: Bearer probe" "$heard" >/dev/null || bad "the listener records no headers"
wait_for "the menu to say stopped" menu_has "Stopped"
picture stopped
# The open menu asks every 2 s and the closed one every 5 s.
sleep 12
menu_has "Stopped" || bad "the menu took another program for the node"
[[ "$(grep -c "Authorization" "$heard")" == 1 ]] || { cat "$heard"; bad "another program on the port was sent a key"; }
kill "$listener"
wait "$listener" 2>/dev/null || true
trap - EXIT
ok "another program on the node's port is sent no key"

# The app opened while it runs: the node starts again.
open "$icon_app"
wait_for "the node to start" loaded "$node_label"
wait_for "the status line" menu_has "$ready"
ok "opening the running app starts a stopped node"

if [[ "$mode" == worker ]]; then
    # An update over a running icon, and a download that is no icon: the node and the old icon stay.
    install_icon "$zip" || bad "installing over the icon failed"
    wait_for "the updated icon to run" icon_running
    if install_icon "$0" 2>/dev/null; then bad "a broken download was installed"; fi
    icon_running || bad "a broken download stopped the icon"
    loaded "$node_label" || bad "installing the icon stopped the node"
    ok "updating keeps the icon, a broken download leaves it"
fi
