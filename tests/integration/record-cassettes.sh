#!/bin/bash
# Re-record vendor-API contract cassettes against the test stack.
#
# Reads credentials from ./servers.env (produced by ./up.sh) and runs
# the cassette test modules with --record-mode=once. Existing cassettes
# are preserved unless explicitly deleted; pass --clean to drop the ones
# this script records and record them again.
#
# Why use the test stack instead of the user's live servers:
# - No risk of leaking real library data into a committed cassette.
# - Deterministic synthetic media → deterministic responses → smaller diffs.
# - Re-runnable end-to-end with no manual prep.
#
# Usage:
#   ./tests/integration/up.sh                       # stand the stack up
#   ./tests/integration/record-cassettes.sh         # record only missing
#   ./tests/integration/record-cassettes.sh --clean # drop + re-record

set -euo pipefail

readonly HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly REPO="$(cd "${HERE}/../.." && pwd)"
readonly SERVERS_ENV="${HERE}/servers.env"
readonly CASSETTE_DIR="${REPO}/tests/cassettes"
# The other *_vcr modules, and these classes of the Jellyfin one, are recorded against servers of your own
# (tests/cassettes/README.md): this stack can't answer them, so their cassettes are neither dropped nor recorded.
readonly MODULES=(test_servers_plex_vcr test_servers_emby_vcr test_servers_jellyfin_vcr)
readonly OWN_SERVER_CLASSES=(TestJellyfinItemMissingContract TestJellyfinTrickplayRegistrationContract)

if [[ ! -f "${SERVERS_ENV}" ]]; then
    echo "ERROR: ${SERVERS_ENV} not found — run ./up.sh first" >&2
    exit 1
fi

# shellcheck disable=SC1090
set -a; source "${SERVERS_ENV}"; set +a

# Before --clean drops anything: a server that wasn't set up can't record its cassettes again.
for name in PLEX_URL PLEX_ACCESS_TOKEN EMBY_URL EMBY_ACCESS_TOKEN EMBY_USER_ID JELLYFIN_URL JELLYFIN_ACCESS_TOKEN; do
    if [[ -z "${!name:-}" ]]; then
        echo "ERROR: ${name} is missing from ${SERVERS_ENV} — run ./up.sh again" >&2
        exit 1
    fi
done

# The names the cassette tests read. Plex has its own: tests/conftest.py clears PLEX_URL and PLEX_TOKEN, so a
# developer's .env can never point the suite at a real server.
export VCR_PLEX_URL="${PLEX_URL}"
export VCR_PLEX_TOKEN="${PLEX_ACCESS_TOKEN}"
export EMBY_TOKEN="${EMBY_ACCESS_TOKEN}"
export JELLYFIN_TOKEN="${JELLYFIN_ACCESS_TOKEN}"

if [[ "${1:-}" == "--clean" ]]; then
    recorded_here=(-name '*.yaml')
    for class in "${OWN_SERVER_CLASSES[@]}"; do
        recorded_here+=(! -name "${class}.*")
    done
    for module in "${MODULES[@]}"; do
        [[ -d "${CASSETTE_DIR}/${module}" ]] || continue
        echo "==> dropping the cassettes of ${module}"
        find "${CASSETTE_DIR}/${module}" -type f "${recorded_here[@]}" -print -delete
    done
fi

PYTHON="${PYTHON:-$(command -v python3 || command -v python)}"
cd "${REPO}"

selection=()
for module in "${MODULES[@]}"; do
    selection+=("tests/${module}.py")
done
for class in "${OWN_SERVER_CLASSES[@]}"; do
    selection+=(--deselect "tests/test_servers_jellyfin_vcr.py::${class}")
done

echo
echo "==> recording cassettes (PLEX=${PLEX_URL}  EMBY=${EMBY_URL}  JELLYFIN=${JELLYFIN_URL})"
"${PYTHON}" -m pytest "${selection[@]}" --record-mode=once --no-cov -v

echo
echo "==> checking that no credential or server address reached a cassette"
"${PYTHON}" -m pytest -m tooling --no-cov tests/test_cassettes_are_clean.py

echo
echo "==> done. inspect the changes under ${CASSETTE_DIR} before committing"
