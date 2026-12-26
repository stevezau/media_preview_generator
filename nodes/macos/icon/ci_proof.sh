#!/bin/bash
# The menu bar icon on a real Mac: installed by the installers' own helpers beside a stand-in worker node, then driven
# through its menu. macos-worker-node.yml runs this. It needs Accessibility and Screen Recording for osascript and
# screencapture, which GitHub's Mac runners have.
#
# Usage: nodes/macos/icon/ci_proof.sh <icon zip> <folder for screenshots>
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/../../.." && pwd)"
# shellcheck source=nodes/macos/_common.sh
source "$here/../_common.sh"

zip="$1"
shots="$2"
mkdir -p "$shots"
readonly node_label="dev.mediapreviewgenerator.workernode"
readonly node_agent="$HOME/Library/LaunchAgents/$node_label.plist"
readonly support="$HOME/Library/Application Support/MediaPreviewGenerator/WorkerNode"
readonly node_log="$support/logs/node.out.log"
readonly port=9498

ok() { echo "ok   $*"; }
bad() {
    echo "::error::$*"
    screencapture -x "$shots/failure.png" || true
    exit 1
}
loaded() { launchctl print "gui/$(id -u)/$1" >/dev/null 2>&1; }
# wait_for <what> <command...>: up to 30 s.
wait_for() {
    local _what="$1"
    shift
    for _ in $(seq 1 60); do
        "$@" && return 0
        sleep 0.5
    done
    bad "waited 30 s for $_what"
}
gone() { ! loaded "$1"; }
job_pid() { launchctl print "gui/$(id -u)/$1" 2>/dev/null | awk '$1 == "pid" {print $3}'; }
icon_running() { [[ -n "$(job_pid "$icon_label")" ]]; }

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
menu_has() { menu_items | grep -Fx "$1" >/dev/null; }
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
    sleep 1
    tell_icon "click menu bar item 1 of last menu bar" >/dev/null
    sleep 1
    screencapture -x "$shots/$1.png"
    tell_icon "key code 53" >/dev/null
}

mkdir -p "$support/config" "$support/logs"
printf '{"id":"ci","key":"ci-icon-key-0123456789"}\n' >"$support/config/node.json"
cp "$root/tests/nodes/stand_in_node.py" "$support/stand_in_node.py"
extra="    <key>EnvironmentVariables</key>
    <dict>
$(plist_env_entry CONFIG_DIR "$support/config")
$(plist_env_entry NODE_PORT "$port")
    </dict>
    <key>StandardOutPath</key><string>$(xml "$node_log")</string>
    <key>StandardErrorPath</key><string>$(xml "$support/logs/node.err.log")</string>
$icon_association"
write_agent "$node_agent" "$node_label" "$support" Standard "$extra" /usr/bin/python3 "$support/stand_in_node.py"
load_agent "$node_agent"
wait_healthy "http://127.0.0.1:$port/v1/health" 60 || bad "the stand-in node didn't start"

install_icon "$zip" || bad "install_icon failed"
[[ -x "$icon_app/Contents/MacOS/MediaPreviewNode" ]] || bad "no app in ~/Applications"
codesign --verify --strict "$icon_app" || bad "the installed app's signature is broken"
wait_for "the icon to run" icon_running
[[ "$(ps -o ppid= -p "$(job_pid "$icon_label")" | tr -d ' ')" == 1 ]] || bad "the icon isn't launchd's child"
ok "the icon runs from launchd"

tell_icon "get {count of menu bars, description of menu bar items of last menu bar}" || true
wait_for "the menu bar item" tell_icon "get menu bar item 1 of last menu bar"
ok "the menu bar item exists"
wait_for "the status line" menu_has "Connected, waiting for work"
menu_items | tee "$shots/menu.txt"
for row in "ci-mac · 0.0.0" "Pause" "Open the app" "Show log" "Restart" "Quit"; do
    grep -Fx "$row" "$shots/menu.txt" >/dev/null || bad "the menu has no '$row'"
done
ok "the menu says what the node says"
picture menu

choose "Pause"
wait_for "the pause to reach the node" grep -Fx "paused true" "$node_log"
wait_for "the menu to say paused" menu_has "Paused. Takes no new files"
picture paused
choose "Resume"
wait_for "the resume to reach the node" grep -Fx "paused false" "$node_log"
wait_for "the menu to say connected" menu_has "Connected, waiting for work"
ok "Pause and Resume reach the node and come back"

before="$(job_pid "$node_label")"
choose "Restart"
new_node() {
    local _now
    _now="$(job_pid "$node_label")"
    [[ -n "$_now" && "$_now" != "$before" ]]
}
wait_for "a new node process" new_node
ok "Restart starts the node again"

choose "Quit"
wait_for "the node to stop" gone "$node_label"
wait_for "the icon to stop" gone "$icon_label"
ok "Quit stops the node and the icon"

# As from Finder: LaunchServices starts it, not this shell.
open "$icon_app"
wait_for "the node to start" loaded "$node_label"
wait_for "the icon to come back under launchd" icon_running
one_icon() { [[ "$(pgrep -x MediaPreviewNode | wc -l | tr -d ' ')" == 1 ]]; }
wait_for "one icon" one_icon
wait_for "the status line" menu_has "Connected, waiting for work"
ok "opening the app starts the node and the icon"

# Stopped by hand, then the app opened while it runs: the node starts again.
bootout_agent "$node_label"
wait_for "the menu to say stopped" menu_has "Stopped"
picture stopped
open "$icon_app"
wait_for "the node to start" loaded "$node_label"
ok "opening the running app starts a stopped node"

# An update over a running icon, and a download that is no icon: the node and the old icon stay.
install_icon "$zip" || bad "installing over the icon failed"
wait_for "the updated icon to run" icon_running
if install_icon "$0" 2>/dev/null; then bad "a broken download was installed"; fi
icon_running || bad "a broken download stopped the icon"
loaded "$node_label" || bad "installing the icon stopped the node"
ok "updating keeps the icon, a broken download leaves it"

remove_icon_unless "$node_agent"
[[ -e "$icon_app" ]] || bad "the icon went while a node is installed"
bootout_agent "$node_label"
rm -f "$node_agent"
remove_icon_unless "$node_agent"
[[ ! -e "$icon_app" && ! -e "$icon_agent" ]] || bad "uninstall left the app or its login item"
if loaded "$icon_label" || pgrep -x MediaPreviewNode >/dev/null; then bad "uninstall left the icon running"; fi
rm -rf "$support"
ok "uninstall leaves nothing"
