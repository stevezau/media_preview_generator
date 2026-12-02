#!/bin/bash
# Helpers for macos-node.yml's real-Plex job: start Plex Media Server for macOS from PMS_APP, stop it, and give a fresh
# Plex its marker tag, which Plex itself makes the first time its intro or credits detection runs (Plex Pass, which an
# unclaimed Plex on a CI runner hasn't got). Sourced, not run.

readonly DB_RELATIVE="Plug-in Support/Databases/com.plexapp.plugins.library.db"

wait_for_plex() {
    for _ in $(seq 1 90); do
        curl -fs --max-time 2 http://127.0.0.1:32400/identity >/dev/null && return 0
        sleep 2
    done
    echo "::error::Plex didn't answer on port 32400"
    return 1
}

start_plex() {
    # The program itself, in the background: `open` would also start Plex's browser window.
    "$PMS_APP/Contents/MacOS/Plex Media Server" >/dev/null 2>&1 &
    wait_for_plex
}

stop_plex() {
    pkill -x "Plex Media Server" 2>/dev/null || true
    for _ in $(seq 1 60); do
        pgrep -x "Plex Media Server" >/dev/null || return 0
        sleep 1
    done
    pkill -9 -x "Plex Media Server" 2>/dev/null || true
}

# Start Plex once so it makes its database in $1, add the marker tag with Plex's own SQLite while it is stopped, then
# start it again.
first_start() {
    local data="$1"
    start_plex
    for _ in $(seq 1 60); do
        [[ -f "$data/$DB_RELATIVE" ]] && break
        sleep 2
    done
    [[ -f "$data/$DB_RELATIVE" ]] || { echo "::error::Plex made no database in $data"; return 1; }
    stop_plex
    "$PMS_APP/Contents/MacOS/Plex SQLite" "$data/$DB_RELATIVE" \
        "INSERT INTO tags (tag, tag_type, created_at, updated_at) VALUES ('', 12, strftime('%s','now'), strftime('%s','now'));"
    start_plex
}
