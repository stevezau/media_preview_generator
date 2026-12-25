#!/bin/bash
# Fully reset the integration test stack — STOPS containers AND wipes volumes.
#
# Use when you want a clean slate — e.g. testing the bootstrap flow itself,
# or recovering from a corrupt volume. The next ./up.sh sets everything up again.

set -euo pipefail
readonly HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
echo "==> docker compose down -v (this erases every server's library and login)"
docker compose -f "${HERE}/docker-compose.test.yml" down -v
rm -f "${HERE}/servers.env"
# Jellyfin's config is a bind mount (not a named volume), so down -v leaves it.
# Remove via a container (linuxserver chowns some files to PUID, some stay root).
if [[ -d "${HERE}/jellyfin-config" ]]; then
    echo "==> removing ./jellyfin-config bind mount"
    docker run --rm -v "${HERE}:/w" alpine rm -rf "/w/jellyfin-config" || rm -rf "${HERE}/jellyfin-config"
fi
echo "==> done. ./up.sh sets the stack up again"
