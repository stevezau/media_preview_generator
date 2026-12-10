#!/bin/bash
# Install a worker node for this macOS user into ~/Library/Application Support/MediaPreviewGenerator/WorkerNode, start
# it now and at every login of this user, and print the address and key to paste into the app
# (Settings → Nodes → Add node). Run it again with another --version to update the node: its key stays.
#
# --allow-firewall lets other machines reach the node when the macOS firewall is on (asks for your password once).
#
# Usage: ./install-worker.sh --version X.Y.Z [--port 9494] [--allow-firewall]
set -euo pipefail
# Not part of --help: it sources _common.sh, which must sit next to it.
#
# Docker on a Mac can't reach the GPU, so the node runs natively: FFmpeg decodes with VideoToolbox, and MoltenVK gives
# libplacebo a hardware Vulkan device (correct Dolby Vision Profile 5 colours). A pinned micromamba builds a private
# conda-forge environment with pinned Python, FFmpeg and MoltenVK; the app's release and its models go into it, and a
# launchd agent (no admin needed) runs it. It mounts nothing: the user mounts the media and maps it in the app.

here="$(cd "$(dirname "$0")" && pwd)"
readonly here
[[ -f "$here/_common.sh" ]] || {
    echo "Couldn't find _common.sh next to $0. Download it from the same folder as this script." >&2
    exit 1
}
# shellcheck source=nodes/macos/_common.sh
source "$here/_common.sh"

readonly label="dev.mediapreviewgenerator.workernode"
readonly install_dir="$HOME/Library/Application Support/MediaPreviewGenerator/WorkerNode"
readonly mamba_dir="$install_dir/micromamba"
readonly env_dir="$install_dir/env"
readonly config_dir="$install_dir/config"
readonly temp_dir="$install_dir/tmp"
readonly models_dir="$install_dir/models"
readonly log_dir="$install_dir/logs"
readonly agent="$HOME/Library/LaunchAgents/$label.plist"
readonly repo="stevezau/media_preview_generator"
readonly release_url="https://github.com/$repo/archive/refs/tags"
# micromamba's own release binary, checked against the sha256 its release publishes.
readonly micromamba_version="2.10.0-0"
readonly micromamba_url="https://github.com/mamba-org/micromamba-releases/releases/download/$micromamba_version/micromamba-osx-arm64"
readonly micromamba_sha256="c547639f5caf742236641c362746abb4a3505774753ecd08fe341643670c4c01"
# Exact conda-forge osx-arm64 builds (name=version=build), so one --version always gets the same tools. This FFmpeg
# build has VideoToolbox, Vulkan and the libplacebo filter; libplacebo and the Vulkan loader are pinned with it.
packages=(
    python=3.12.16=hd05a0c4_0_cpython
    pip=26.3=pyh8b19718_0
    ffmpeg=9.1.0=gpl_hc5df374_101
    libplacebo=7.387.0=hdbc5398_1
    libvulkan-loader=1.4.363.0=hfbe1efa_0
    moltenvk=1.4.2=h372eee9_0
)

version=""
port=9494
allow_firewall=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --version) version="${2:?--version needs X.Y.Z}"; shift 2 ;;
        --port) port="${2:?--port needs a number}"; shift 2 ;;
        --allow-firewall) allow_firewall=true; shift ;;
        -h|--help) sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) fail "Unknown option $1. Run $0 --help for the options." ;;
    esac
done

require_mac "This installs the macOS worker node. For Linux, use the Docker image with MODE=node." "worker node" \
    "Run this as the macOS user who will run the node, without sudo."
[[ -n "$HOME" && "$HOME" != "/" ]] || fail "HOME isn't set to your home folder."
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "--version must be the app's version, like X.Y.Z."
require_port "$port"

download() {
    curl -fsSL --proto '=https' --proto-redir '=https' "$@"
}

# "<type> <sha>" of the object a GitHub git ref or tag answer points at.
json_object() {
    "$env_dir/bin/python" -I -c 'import json, sys; o = json.load(sys.stdin)["object"]; print(o["type"], o["sha"])' \
        2>/dev/null
}

# The commit the version's tag points at, as the Docker image carries it in GIT_SHA: the app compares it to its own to
# tell when a node needs an update. An annotated tag points at a tag object, which points at the commit.
# A GITHUB_TOKEN, when set, only lifts the API's rate limit; a token GitHub refuses is dropped.
tag_commit() {
    local api="https://api.github.com/repos/$repo/git" object
    local auth=()
    [[ -z "${GITHUB_TOKEN:-}" ]] || auth=(-H "Authorization: Bearer $GITHUB_TOKEN")
    object="$(download ${auth[@]+"${auth[@]}"} "$api/ref/tags/$version" 2>/dev/null | json_object)" || {
        auth=()
        object="$(download "$api/ref/tags/$version" 2>/dev/null | json_object)" || return 1
    }
    while [[ "$object" == "tag "* ]]; do
        object="$(download ${auth[@]+"${auth[@]}"} "$api/tags/${object#tag }" 2>/dev/null | json_object)" || return 1
    done
    [[ "$object" =~ ^commit\ ([0-9a-f]{40})$ ]] || return 1
    echo "${BASH_REMATCH[1]}"
}

# Where an older release, whose fetch script can't name them, looks for its models: the app's own variables, each
# pointing at the file that release's fetch script wrote (MODEL_FILE, or the app's default name) in this node's
# models folder.
legacy_model_env() {
    "$env_dir/bin/python" -I -c '
import importlib, os, runpy, sys
models, module, script = sys.argv[1], sys.argv[2], sys.argv[3]
m = importlib.import_module(module)
written = runpy.run_path(script).get("MODEL_FILE")
pairs = {
    "textdet_helper": [("MODEL_ENV", "DEFAULT_MODEL_PATH"), ("REC_MODEL_ENV", "DEFAULT_REC_MODEL_PATH"),
                       ("SCRIPT_DIR_ENV", "DEFAULT_SCRIPT_DIR")],
    "detector": [("MODEL_ENV", "DEFAULT_MODEL_PATH")],
}[module.rsplit(".", 1)[1]]
for env, default in pairs:
    relative = os.path.relpath(getattr(m, default), "/app/models")
    if module.endswith(".detector") and written:
        relative = written
    print(getattr(m, env) + "=" + os.path.normpath(os.path.join(models, relative)))
' "$models_dir" "$1" "$2"
}

src_dir="$(mktemp -d)"
stopped=false
loaded=false
# A failure after the running node was stopped starts the agent that is in place again (the previous one, unless the
# new one was already written), so a failed update doesn't leave the node down.
finish() {
    local _code=$?
    rm -rf "$src_dir"
    if [[ "$_code" != 0 && "$stopped" == true && "$loaded" != true && -f "$agent" ]]; then
        echo "Starting the node from $agent again." >&2
        launchctl bootstrap "gui/$(id -u)" "$agent" 2>/dev/null || true
    fi
    exit "$_code"
}
trap finish EXIT

stop_agent "$label" "$env_dir/bin/python -m media_preview_generator"
stopped=true
health="http://127.0.0.1:$port/v1/health"
if curl -fsS --max-time 2 "$health" >/dev/null 2>&1; then
    fail "Something already answers on port $port. Pass --port with another number."
fi

mkdir -p "$mamba_dir/bin" "$config_dir" "$temp_dir" "$models_dir" "$log_dir"

export MAMBA_ROOT_PREFIX="$mamba_dir"
micromamba="$mamba_dir/bin/micromamba"
if [[ ! -x "$micromamba" ]] || [[ "$(shasum -a 256 "$micromamba" | cut -d' ' -f1)" != "$micromamba_sha256" ]]; then
    echo "Downloading micromamba $micromamba_version."
    download -o "$src_dir/micromamba" "$micromamba_url" || fail "Couldn't download micromamba from $micromamba_url."
    actual="$(shasum -a 256 "$src_dir/micromamba" | cut -d' ' -f1)"
    [[ "$actual" == "$micromamba_sha256" ]] \
        || fail "The micromamba download doesn't match its checksum (got $actual, expected $micromamba_sha256)."
    chmod +x "$src_dir/micromamba"
    mv -f "$src_dir/micromamba" "$micromamba"
fi

echo "Setting up Python and FFmpeg (the first run takes a few minutes)."
"$micromamba" create --no-rc --override-channels -y -q -p "$env_dir" -c conda-forge "${packages[@]}"

echo "Installing Media Preview Generator $version."
download "$release_url/$version.tar.gz" | tar -xz -C "$src_dir" --strip-components=1 \
    || fail "Couldn't download version $version. Check that it is the app's version."
# The release archive has no .git, so setuptools-scm is told the version.
SETUPTOOLS_SCM_PRETEND_VERSION="$version" "$env_dir/bin/python" -I -m pip install --isolated -q --no-input "$src_dir" \
    || fail "Couldn't install version $version."

# The Intro & Credits and voice activity models, which the Docker image carries in /app/models. Each fetch script
# names the variables that point the app at the models it wrote (--print-env).
echo "Downloading the Intro & Credits and voice activity models."
model_env=()
for fetch in fetch_textdet_model:media_preview_generator.markers.credits.textdet_helper \
    fetch_voice_model:media_preview_generator.voice.detector; do
    script="$src_dir/scripts/${fetch%%:*}.py"
    if [[ ! -f "$script" ]]; then
        echo "Skipped ${fetch%%:*}.py: version $version doesn't have it."
        continue
    fi
    "$env_dir/bin/python" -I "$script" --out "$models_dir" >/dev/null \
        || fail "Couldn't download the models with ${fetch%%:*}.py."
    lines="$("$env_dir/bin/python" -I "$script" --out "$models_dir" --print-env 2>/dev/null)" \
        || lines="$(legacy_model_env "${fetch#*:}" "$script")" \
        || fail "Couldn't work out where version $version looks for the models of ${fetch%%:*}.py."
    while IFS= read -r line; do
        [[ -z "$line" ]] || model_env+=("$line")
    done <<<"$lines"
done

# Creating node.json now, marked as shown, keeps the node from printing the key into its log at first start.
key="$("$env_dir/bin/python" -I -c 'import sys
from media_preview_generator.nodes.server.identity import stored_key
print(stored_key(sys.argv[1]))' "$config_dir")" || fail "Couldn't read the node's key from $config_dir/node.json."

git_sha="$(tag_commit)" || {
    git_sha=""
    echo "Warning: couldn't look up version $version's commit on GitHub, so the app can't tell when this node" \
        "needs an update." >&2
}

# FFmpeg is found on PATH, so the environment's bin comes first.
extra="    <key>EnvironmentVariables</key>
    <dict>
$(plist_env_entry PATH "$env_dir/bin:/usr/bin:/bin:/usr/sbin:/sbin")
$(plist_env_entry PYTHONNOUSERSITE 1)
$(plist_env_entry CONFIG_DIR "$config_dir")
$(plist_env_entry NODE_TEMP_DIR "$temp_dir")
$(plist_env_entry NODE_PORT "$port")"
[[ -z "$git_sha" ]] || extra+="
$(plist_env_entry GIT_SHA "$git_sha")"
for line in ${model_env[@]+"${model_env[@]}"}; do
    extra+="
$(plist_env_entry "${line%%=*}" "${line#*=}")"
done
# Standard + Nice lets the Mac's own apps win without Background, which pinned an M2 Max to its efficiency cores and throttled I/O.
extra+="
    </dict>
    <key>StandardOutPath</key><string>$(xml "$log_dir/node.out.log")</string>
    <key>StandardErrorPath</key><string>$(xml "$log_dir/node.err.log")</string>
    <key>Nice</key><integer>10</integer>"
# caffeinate keeps the Mac from idle sleep while the node runs.
# Written and checked beside the download first, so a failure here leaves the previous agent in place.
write_agent "$src_dir/$label.plist" "$label" "$install_dir" Standard "$extra" \
    /usr/bin/caffeinate -i "$env_dir/bin/python" -m media_preview_generator.nodes.server.wsgi
plutil -lint "$src_dir/$label.plist" >/dev/null || fail "The new launchd agent didn't come out valid."
mkdir -p "$(dirname "$agent")"
mv -f "$src_dir/$label.plist" "$agent"
load_agent "$agent"
loaded=true

if [[ "$allow_firewall" == true ]]; then
    # The firewall allows a program by its real file, and the environment's python is a link to it.
    allow_through_firewall "$("$env_dir/bin/python" -I -c 'import os, sys; print(os.path.realpath(sys.executable))')"
fi

wait_healthy "$health" 120 || fail "The node didn't answer on $health; see the logs in $log_dir."
address="$(lan_address)"

echo
echo "The worker node is running and starts at every login of $(id -un)."
echo "  Address: http://$address:$port"
echo "  Key:     $key"
echo "Paste both into the app: Settings → Nodes → Add node."
echo
echo "Mount your media on this Mac (Finder or SMB), then map each library's folder to it on the node's Media tab."
firewall_hint "$allow_firewall"
