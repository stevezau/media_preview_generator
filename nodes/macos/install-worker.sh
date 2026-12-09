#!/bin/bash
# Install a worker node on this Mac, start it at every login of this user, and start it now.
#
# Docker on a Mac can't reach the GPU, so this runs the node natively: FFmpeg gets VideoToolbox decoding, and MoltenVK
# gives libplacebo a hardware Vulkan device (correct Dolby Vision Profile 5 colours). It downloads micromamba into
# ~/Library/Application Support/MediaPreviewGenerator/WorkerNode, builds an environment there with Python, FFmpeg and
# MoltenVK from conda-forge, installs the app's release for --version and its text and voice models into it, writes a launchd agent
# (~/Library/LaunchAgents/dev.mediapreviewgenerator.workernode.plist, no admin needed), starts it, and prints the address
# and key to paste into the app (Settings > Nodes > Add node). Run it again with another --version to update the node:
# its key stays. The node must run the same version as the app.
#
# It mounts nothing. Mount your media on this Mac yourself, then map it on the node's Media tab in the app.
#
# Usage: ./install-worker.sh --version X.Y.Z [--port 9494]
set -euo pipefail

readonly label="dev.mediapreviewgenerator.workernode"
readonly install_dir="$HOME/Library/Application Support/MediaPreviewGenerator/WorkerNode"
readonly mamba_dir="$install_dir/micromamba"
readonly env_dir="$install_dir/env"
readonly config_dir="$install_dir/config"
readonly temp_dir="$install_dir/tmp"
readonly models_dir="$install_dir/models"
readonly log_dir="$install_dir/logs"
readonly agent="$HOME/Library/LaunchAgents/$label.plist"
readonly micromamba_url="https://micro.mamba.pm/api/micromamba/osx-arm64/latest"
readonly release_url="https://github.com/stevezau/media_preview_generator/archive/refs/tags"

version=""
port=9494

fail() {
    echo "$*" >&2
    exit 1
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --version) version="${2:?--version needs X.Y.Z}"; shift 2 ;;
        --port) port="${2:?--port needs a number}"; shift 2 ;;
        -h|--help) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) fail "Unknown option $1. Run $0 --help for the options." ;;
    esac
done

[[ "$(uname -s)" == "Darwin" ]] || fail "This installs the macOS worker node. For Linux, use the Docker image with MODE=node."
[[ "$(uname -m)" == "arm64" ]] || fail "The macOS worker node runs on Apple silicon Macs only (this Mac is $(uname -m))."
[[ "$(id -u)" != "0" ]] || fail "Run this as the macOS user who will run the node, without sudo."
[[ -n "$HOME" && "$HOME" != "/" ]] || fail "HOME isn't set to your home folder."
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "--version must be the app's version, like X.Y.Z."
([[ "$port" =~ ^[0-9]+$ ]] && (( port >= 1 && port <= 65535 ))) || fail "--port must be a number from 1 to 65535."

# Stop the running node first: launchd would start it again while its environment is replaced.
launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
for _ in $(seq 1 20); do
    pgrep -f "$env_dir/bin/python -m media_preview_generator" >/dev/null || break
    sleep 0.5
done
pkill -f "$env_dir/bin/python -m media_preview_generator" 2>/dev/null || true
health="http://127.0.0.1:$port/v1/health"
if curl -fsS --max-time 2 "$health" >/dev/null 2>&1; then
    fail "Something already answers on port $port. Pass --port with another number."
fi

mkdir -p "$mamba_dir" "$config_dir" "$temp_dir" "$log_dir"
export MAMBA_ROOT_PREFIX="$mamba_dir"
micromamba="$mamba_dir/bin/micromamba"
if [[ ! -x "$micromamba" ]]; then
    echo "Downloading micromamba."
    curl -fsSL --proto '=https' --proto-redir '=https' "$micromamba_url" | tar -xj -C "$mamba_dir" bin/micromamba \
        || fail "Couldn't download micromamba from $micromamba_url."
fi

src_dir="$(mktemp -d)"
trap 'rm -rf "$src_dir"' EXIT

echo "Setting up Python and FFmpeg (the first run takes a few minutes)."
"$micromamba" create --no-rc --override-channels -y -q -p "$env_dir" -c conda-forge python=3.12 pip ffmpeg moltenvk

echo "Installing Media Preview Generator $version."
curl -fsSL --proto '=https' --proto-redir '=https' "$release_url/$version.tar.gz" | tar -xz -C "$src_dir" --strip-components=1 \
    || fail "Couldn't download version $version. Check that it is the app's version."
# The release archive has no .git, so setuptools-scm is told the version.
SETUPTOOLS_SCM_PRETEND_VERSION="$version" "$env_dir/bin/python" -m pip install -q --no-input "$src_dir" \
    || fail "Couldn't install version $version."

# The Intro & Credits and voice activity models, which the Docker image carries in /app/models.
echo "Downloading the Intro & Credits and voice activity models."
for fetch in fetch_textdet_model fetch_voice_model; do
    [[ -f "$src_dir/scripts/$fetch.py" ]] || continue # An older release without this script doesn't use the model.
    "$env_dir/bin/python" -I "$src_dir/scripts/$fetch.py" --out "$models_dir" >/dev/null \
        || fail "Couldn't download the models with $fetch.py."
done
[[ ! -f "$models_dir/silero_vad.onnx" ]] || mv -f "$models_dir/silero_vad.onnx" "$models_dir/silero_vad_v4.onnx"

# Creating node.json now, marked as shown, keeps the node from printing the key into its log at first start.
key="$("$env_dir/bin/python" -c 'import sys
from media_preview_generator.nodes.server.identity import stored_key
print(stored_key(sys.argv[1]))' "$config_dir")" || fail "Couldn't read the node's key from $config_dir/node.json."

# A value as plist XML text. sed, not ${var//&/...}: bash 5.2 reads & in a replacement as the match.
xml() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}
env_entry() {
    echo "        <key>$1</key><string>$(xml "$2")</string>"
}
# caffeinate keeps the Mac from idle sleep while the node runs.
arguments=(/usr/bin/caffeinate -i "$env_dir/bin/python" -m media_preview_generator.nodes.server.wsgi)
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
    echo '    <key>EnvironmentVariables</key>'
    echo '    <dict>'
    # FFmpeg is found on PATH, so the environment's bin comes first.
    env_entry PATH "$env_dir/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    env_entry CONFIG_DIR "$config_dir"
    env_entry NODE_TEMP_DIR "$temp_dir"
    env_entry NODE_PORT "$port"
    env_entry MEDIA_PREVIEW_TEXTDET_MODEL "$models_dir/ch_PP-OCRv4_det_infer.onnx"
    env_entry MEDIA_PREVIEW_TEXTREC_MODEL "$models_dir/latin_PP-OCRv5_rec_mobile.onnx"
    env_entry MEDIA_PREVIEW_TEXTREC_SCRIPT_DIR "$models_dir"
    env_entry MEDIA_PREVIEW_VOICE_MODEL "$models_dir/silero_vad_v4.onnx"
    echo '    </dict>'
    echo "    <key>WorkingDirectory</key><string>$(xml "$install_dir")</string>"
    echo "    <key>StandardOutPath</key><string>$(xml "$log_dir/node.out.log")</string>"
    echo "    <key>StandardErrorPath</key><string>$(xml "$log_dir/node.err.log")</string>"
    echo '    <key>RunAtLoad</key><true/>'
    # Started again whenever it stops on its own (a crash, a kill, a refusal to start), at most every 30 s.
    echo '    <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>'
    echo '    <key>ThrottleInterval</key><integer>30</integer>'
    # Standard + Nice lets the Mac's own apps win without Background, which pinned an M2 Max to its efficiency cores and throttled I/O.
    echo '    <key>ProcessType</key><string>Standard</string>'
    echo '    <key>Nice</key><integer>10</integer>'
    echo '</dict>'
    echo '</plist>'
} >"$agent"
plutil -lint "$agent" >/dev/null || fail "The launchd agent $agent didn't come out valid."
launchctl bootstrap "gui/$(id -u)" "$agent" \
    || fail "launchd didn't take the agent $agent. Sign in to this Mac's desktop as $(id -un) and run this again."

up=false
for _ in $(seq 1 120); do
    if curl -fsS --max-time 2 "$health" >/dev/null 2>&1; then
        up=true
        break
    fi
    sleep 0.5
done
[[ "$up" == true ]] || fail "The node didn't answer on $health; see the logs in $log_dir."

interface="$(route -n get default 2>/dev/null | awk '/interface:/ {print $2}')"
address="$( [[ -n "$interface" ]] && ipconfig getifaddr "$interface" 2>/dev/null || true)"
[[ -n "$address" ]] || address="$(scutil --get LocalHostName 2>/dev/null).local"

echo
echo "The worker node is running and starts at every login of $(id -un)."
echo "  Address: http://$address:$port"
echo "  Key:     $key"
echo "Paste both into the app: Settings > Nodes > Add node."
echo
echo "Mount your media on this Mac (Finder or SMB), then map each library's folder to it on the node's Media tab."
