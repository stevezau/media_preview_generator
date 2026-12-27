#!/bin/bash
# Wrapper script to run media-preview-generator web server.
# Executed by s6-overlay after user/group setup.
set -euo pipefail

cd /app

# The mask for every file the app or node writes, previews included (the Unraid template's UMASK field). The base image
# applies it only to its own services. A value the shell refuses is ignored rather than stopping the container.
if [[ -n "${UMASK:-}" ]]; then
    umask "$UMASK" || echo "UMASK '$UMASK' isn't a valid mask, so it was ignored."
fi

# Function to run command with proper user
run_as_user() {
    if [ "$(id -u)" = "0" ]; then
        exec gosu abc "$@"
    else
        exec "$@"
    fi
}

# MODE=node: run as a remote node (lends this machine's GPU/CPU, or opens Plex's database here) instead of the app.
# One process (its task table lives in its memory), served by waitress: it reads each request whole before a thread
# takes it, so a few half-sent requests from anyone on the network can't freeze the node (nodes/server/wsgi.py).
# Same rule as utils.is_node_mode() and the HEALTHCHECK: case and surrounding spaces don't matter (MODE=Node is a node).
mode="${MODE:-}"
if [[ "${mode,,}" =~ ^[[:space:]]*node[[:space:]]*$ ]]; then
    echo "Starting node..."  # its own log names the port (it may come from FILE__NODE_PORT)
    run_as_user python3 -m media_preview_generator.nodes.server.wsgi
fi

# Start gunicorn web server
RELOAD_FLAG=""
if [ "${DEV_RELOAD:-false}" = "true" ]; then
    RELOAD_FLAG="--reload"
    echo "Starting gunicorn web server on port ${WEB_PORT:-8080} (live reload enabled)..."
else
    echo "Starting gunicorn web server on port ${WEB_PORT:-8080}..."
fi
# A browser tab's websocket holds the worker for all of --graceful-timeout on a stop, so it ends inside the 3 s s6
# gives the container's processes after a stop's SIGTERM (S6_KILL_GRACETIME). The app's own stop steps run from the
# SIGTERM meanwhile (shutdown.on_shutdown).
# Every open page holds one thread for its live updates, and a page just left holds its thread for up to 10 more
# seconds. A worker node that calls this app holds up to three. When they hold them all, every click waits, so --threads
# is well above the pages open and the nodes connected at once. A thread is only started when it is needed.
run_as_user gunicorn \
    --bind "0.0.0.0:${WEB_PORT:-8080}" \
    --worker-class gthread \
    --threads 64 \
    --workers 1 \
    --timeout 300 \
    --graceful-timeout 2 \
    --keep-alive 65 \
    --no-control-socket \
    --error-logfile - \
    --log-level info \
    $RELOAD_FLAG \
    "media_preview_generator.web.wsgi:app"
