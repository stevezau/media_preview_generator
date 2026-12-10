#!/bin/bash
set -euo pipefail
umask 077
# Install a worker node for this macOS user, start it now and at every login, and print the address and key to paste
# into the app. usage() is the --help text. It sources _common.sh, which must sit next to it.
#
# Docker on a Mac can't reach the GPU, so the node runs natively: FFmpeg decodes with VideoToolbox, and MoltenVK gives
# libplacebo a hardware Vulkan device. A pinned micromamba builds a private conda-forge environment with pinned
# Python, FFmpeg and MoltenVK; the app's release (fetched by its tag's commit) and its models go into it, and a
# launchd agent (no admin needed) runs it. It mounts nothing: the user mounts the media and maps it in the app.
#
# macOS asks to let a program reach network volumes per binary, and every new environment has new binaries. So an
# update keeps $install_dir/env while its recorded conda pins (env/.mpg-pins) match this script's, and only replaces
# the app in it. Everything is downloaded and built while the old node runs: the release and its dependencies become
# wheels (and, when the environment is rebuilt, a throwaway one proves the solve and fills micromamba's cache). Then
# the node stops for the install and starts again.
#
# Rollback after the stop: a kept environment gets its site-packages back from a clone taken just before pip ran (an
# APFS clone costs no space). Console scripts pip writes into env/bin stay; nothing the node runs uses them. A rebuilt
# environment gets env.previous moved back. The old agent is put back and started either way.

usage() {
    cat <<'EOF'
Install a worker node for this macOS user into ~/Library/Application Support/MediaPreviewGenerator/WorkerNode, start
it now and at every login of this user, and print the address and key to paste into the app
(Settings → Nodes → Add node). Run it again with another --version to update the node: its key stays.

--allow-firewall lets other machines reach the node when the macOS firewall is on (asks for your password once).

Usage: ./install-worker.sh --version X.Y.Z [--port 9494] [--allow-firewall]
EOF
}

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
readonly previous_env="$install_dir/env.previous"
readonly pins_file="$env_dir/.mpg-pins"
readonly config_dir="$install_dir/config"
readonly temp_dir="$install_dir/tmp"
readonly models_dir="$install_dir/models"
readonly log_dir="$install_dir/logs"
readonly agent="$HOME/Library/LaunchAgents/$label.plist"
readonly repo="stevezau/media_preview_generator"
readonly archive_url="https://github.com/$repo/archive"
# micromamba's own release binary, checked against the sha256 its release publishes.
readonly micromamba_version="2.10.0-0"
readonly micromamba_url="https://github.com/mamba-org/micromamba-releases/releases/download/$micromamba_version/micromamba-osx-arm64"
readonly micromamba_sha256="c547639f5caf742236641c362746abb4a3505774753ecd08fe341643670c4c01"
# Exact conda-forge osx-arm64 builds (name=version=build), so one --version always gets the same tools. This FFmpeg
# build has VideoToolbox, Vulkan and the libplacebo filter; libplacebo and the Vulkan loader are pinned with it.
packages=(
    # uninstall-worker.sh names env/bin/python3.12 for its firewall entry: change it with the minor.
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
        -h|--help) usage; exit 0 ;;
        *) fail "Unknown option $1. Run $0 --help for the options." ;;
    esac
done

require_mac "This installs the macOS worker node. For Linux, use the Docker image with MODE=node." "worker node" \
    "Run this as the macOS user who will run the node, without sudo."
[[ -n "$HOME" && "$HOME" != "/" ]] || fail "HOME isn't set to your home folder."
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "--version must be the app's version, like X.Y.Z."
require_port "$port"

# download <seconds> <curl arguments...>
download() {
    local _seconds="$1"
    shift
    curl -fsSL --proto '=https' --proto-redir '=https' --connect-timeout 15 --max-time "$_seconds" "$@"
}

# Download a big file to <out>, retrying when the connection drops or stalls (under 1 kB/s for a minute), so a
# reset mid-stream doesn't end the install. <not found> is the message for an HTTP 404.
download_file() {
    local _url="$1" _out="$2" _what="$3" _not_found="$4" _status
    if _status="$(download 300 --retry 5 --retry-delay 3 --retry-all-errors --speed-limit 1000 --speed-time 60 \
        -o "$_out" -w '%{http_code}' "$_url")"; then
        return 0
    fi
    _status="${_status: -3}"
    [[ "$_status" == 404 ]] && fail "$_not_found"
    if [[ "$_status" =~ ^[45] ]]; then
        fail "Couldn't download $_what: the server answered HTTP $_status. Run the installer again later."
    fi
    fail "Couldn't download $_what: the network connection failed or stalled, even after 5 retries. Check the" \
        "Mac's internet connection and run the installer again."
}

# "<type> <sha>" of the object a GitHub git ref or tag answer (on stdin) points at.
json_object() {
    "$py" -I -c 'import json, sys; o = json.load(sys.stdin)["object"]; print(o["type"], o["sha"])' \
        2>/dev/null
}

# The commit the version's tag points at, as the Docker image carries it in GIT_SHA: the app compares it to its own to
# tell when a node needs an update. An annotated tag points at a tag object, which points at the commit.
# A GITHUB_TOKEN, when set, only lifts the API's rate limit; a token GitHub refuses is dropped.
tag_commit() {
    local _api="https://api.github.com/repos/$repo/git" _object
    local _auth=()
    [[ -z "${GITHUB_TOKEN:-}" ]] || _auth=(-H "Authorization: Bearer $GITHUB_TOKEN")
    _object="$(download 30 ${_auth[@]+"${_auth[@]}"} "$_api/ref/tags/$version" 2>/dev/null | json_object)" || {
        _auth=()
        _object="$(download 30 "$_api/ref/tags/$version" 2>/dev/null | json_object)" || return 1
    }
    while [[ "$_object" == "tag "* ]]; do
        _object="$(download 30 ${_auth[@]+"${_auth[@]}"} "$_api/tags/${_object#tag }" 2>/dev/null | json_object)" \
            || return 1
    done
    [[ "$_object" =~ ^commit\ ([0-9a-f]{40})$ ]] || return 1
    echo "${BASH_REMATCH[1]}"
}

# Where an older release, whose fetch script can't name them, looks for its models: the app's own variables, each
# pointing at the file that release's fetch script wrote (MODEL_FILE, or the app's default name) in this node's
# models folder.
legacy_model_env() {
    "$py" -I -c '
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

# The real file of an environment's python, which the firewall lists.
real_python() {
    [[ -x "$1" ]] && "$1" -I -c 'import os, sys; print(os.path.realpath(sys.executable))' 2>/dev/null
}

firewall_lists() {
    [[ -n "$1" ]] && "$firewall" --listapps 2>/dev/null | grep -F "$1" >/dev/null
}

# A firewall entry removed without a prompt when possible; a leftover entry only names a program that is gone.
firewall_remove() {
    sudo "$firewall" --remove "$1" >/dev/null 2>&1 || true
}

mkdir -p "$install_dir"
chmod 700 "$install_dir"
mkdir -p "$mamba_dir/bin" "$config_dir" "$temp_dir" "$models_dir" "$log_dir"

# The running node, if any: its python (ProgramArguments: caffeinate -i <python> ...) and port.
old_python=""
old_port=""
if [[ -f "$agent" ]]; then
    old_python="$(plutil -extract ProgramArguments.2 raw -o - "$agent" 2>/dev/null || true)"
    old_port="$(plutil -extract EnvironmentVariables.NODE_PORT raw -o - "$agent" 2>/dev/null || true)"
fi
old_real_python="$(real_python "$old_python" || true)"
health="http://127.0.0.1:$port/v1/health"
# Checked again once the old node is stopped; this only saves a long build when another program has the port.
if [[ "$old_port" != "$port" ]] && curl -fsS --connect-timeout 2 --max-time 2 "$health" >/dev/null 2>&1; then
    fail "Something already answers on port $port. Pass --port with another number."
fi

if [[ -z "$old_python" ]] && launchctl print "gui/$(id -u)/$label" >/dev/null 2>&1; then
    fail "launchd runs the node ($label), but its agent $agent can't be read. Run uninstall-worker.sh, then this again."
fi
# A run that stopped halfway left the last working environment aside, and env may be half-built: put it back first.
rm -rf "$install_dir/env.trash"
if [[ -e "$previous_env" ]]; then
    rm -rf "$env_dir"
    mv "$previous_env" "$env_dir"
fi
# A clone still being copied is incomplete, so it never counts.
rm -rf "$env_dir"/lib/python3.*/site-packages.copying
for clone in "$env_dir"/lib/python3.*/site-packages.previous; do
    [[ -d "$clone" ]] || continue
    rm -rf "${clone%.previous}"
    mv "$clone" "${clone%.previous}"
done
rm -rf "$install_dir/wheels"

# The environment stays when it was built from these pins and its Python, pip and FFmpeg run.
pins="$(printf '%s\n' "${packages[@]}")"
keep_env=false
if [[ -f "$pins_file" && "$(cat "$pins_file")" == "$pins" ]] && "$env_dir/bin/python" -I -c '' 2>/dev/null \
    && "$env_dir/bin/python" -I -m pip --version >/dev/null 2>&1 \
    && "$env_dir/bin/ffmpeg" -hide_banner -version >/dev/null 2>&1; then
    keep_env=true
fi

# install_wheels <wheel folder>: the app and its dependencies, exactly as that folder has them, into env.
install_wheels() {
    local _app=("$1"/media_preview_generator-*.whl)
    [[ -f "${_app[0]}" ]] || return 1
    "$env_dir/bin/python" -I -m pip install --isolated -q --no-input --no-index --find-links "$1" "$1"/*.whl \
        && "$env_dir/bin/python" -I -m pip install --isolated -q --no-input --no-index --force-reinstall --no-deps \
            "${_app[0]}"
}

src_dir=""
site_packages=""
app_replaced=false
stopped=false
env_moved=false
env_created=false
done_ok=false
firewall_added=false
new_real_python=""
# On any failure: when the old node was already stopped, put its environment and agent back.
finish() {
    local _code=$?
    set +e
    if [[ "$done_ok" != true ]]; then
        if [[ "$stopped" == true ]]; then
            bootout_agent "$label" || true
            if [[ "$app_replaced" == true ]]; then
                echo "Putting the previous release back into $env_dir." >&2
                { rm -rf "$site_packages" && mv "$site_packages.previous" "$site_packages"; } \
                    || echo "Warning: couldn't put the previous release back. Run this again with its --version." >&2
            fi
            [[ "$env_created" != true ]] || rm -rf "$env_dir"
            [[ "$env_moved" != true ]] || mv "$previous_env" "$env_dir" \
                || echo "Warning: couldn't move $previous_env back to $env_dir." >&2
            if [[ -n "$src_dir" && -f "$src_dir/previous.plist" ]]; then
                cp -f "$src_dir/previous.plist" "$agent" || true
                echo "Starting the previous node again." >&2
                launchctl bootstrap "gui/$(id -u)" "$agent" 2>/dev/null \
                    || echo "Warning: launchd didn't start the previous node. Run: launchctl bootstrap gui/$(id -u) \"$agent\"" >&2
            else
                rm -f "$agent"
            fi
        fi
        [[ "$firewall_added" != true ]] || firewall_remove "$new_real_python"
    fi
    [[ -z "$src_dir" ]] || rm -rf "$src_dir"
    exit "$_code"
}
trap finish EXIT
src_dir="$(mktemp -d)"
build_env="$src_dir/env"
wheels="$src_dir/wheels"
if [[ "$keep_env" == true ]]; then
    # Only builds wheels, fetches models and reads the key: the running node's environment isn't changed.
    py="$env_dir/bin/python"
else
    py="$build_env/bin/python"
fi

export MAMBA_ROOT_PREFIX="$mamba_dir"
micromamba="$mamba_dir/bin/micromamba"
if [[ ! -x "$micromamba" ]] || [[ "$(shasum -a 256 "$micromamba" | cut -d' ' -f1)" != "$micromamba_sha256" ]]; then
    echo "Downloading micromamba $micromamba_version."
    download_file "$micromamba_url" "$src_dir/micromamba" "micromamba" "Couldn't find micromamba at $micromamba_url."
    actual="$(shasum -a 256 "$src_dir/micromamba" | cut -d' ' -f1)"
    [[ "$actual" == "$micromamba_sha256" ]] \
        || fail "The micromamba download doesn't match its checksum (got $actual, expected $micromamba_sha256)."
    chmod 700 "$src_dir/micromamba"
    mv -f "$src_dir/micromamba" "$micromamba"
fi

# An environment from an earlier build of this installer has no pins file: it is adopted when micromamba lists every
# pinned package at exactly its version and build, and its Python, pip and FFmpeg run.
if [[ "$keep_env" != true && ! -f "$pins_file" ]] && "$env_dir/bin/python" -I -c '' 2>/dev/null \
    && "$env_dir/bin/python" -I -m pip --version >/dev/null 2>&1 \
    && "$env_dir/bin/ffmpeg" -hide_banner -version >/dev/null 2>&1 \
    && "$micromamba" list -p "$env_dir" --json 2>/dev/null | "$env_dir/bin/python" -I -c '
import json, sys
listed = json.load(sys.stdin)
listed = listed["packages"] if isinstance(listed, dict) else listed
have = {"=".join((p["name"], p["version"], p["build_string"])) for p in listed}
sys.exit(0 if set(sys.argv[1:]) <= have else 1)
' "${packages[@]}" 2>/dev/null; then
    printf '%s\n' "$pins" >"$pins_file"
    keep_env=true
    py="$env_dir/bin/python"
fi
if [[ "$keep_env" == true ]]; then
    echo "Keeping Python and FFmpeg: they are already this installer's build."
else
    echo "Setting up Python and FFmpeg (the first run takes a few minutes)."
    "$micromamba" create --no-rc --override-channels -y -q -p "$build_env" -c conda-forge "${packages[@]}" \
        || fail "Couldn't set up Python and FFmpeg with micromamba (see above)."
fi

echo "Downloading Media Preview Generator $version."
# By the commit the tag points at, so a tag moved later can't change what this installs.
if git_sha="$(tag_commit)"; then
    source_url="$archive_url/$git_sha.tar.gz"
else
    git_sha=""
    source_url="$archive_url/refs/tags/$version.tar.gz"
    echo "Warning: couldn't look up version $version's commit on GitHub, so this installs it by its tag, and the app" \
        "can't tell when this node needs an update." >&2
fi
mkdir -p "$src_dir/source"
download_file "$source_url" "$src_dir/source.tar.gz" "version $version" \
    "Couldn't find version $version. Check that it is the app's version."
tar -xzf "$src_dir/source.tar.gz" -C "$src_dir/source" --strip-components=1 \
    || fail "Couldn't unpack version $version's download. Run the installer again."
rm -f "$src_dir/source.tar.gz"
# The release archive has no .git, so setuptools-scm is told the version. The app has no lock file for its Python
# dependencies (the Docker image installs them unpinned too), so pip resolves them as the image does, here into wheels
# that the real environment installs from without the network.
SETUPTOOLS_SCM_PRETEND_VERSION="$version" "$py" -I -m pip wheel --isolated -q --no-input --wheel-dir "$wheels" \
    "$src_dir/source" || fail "Couldn't build version $version."
app_wheel=("$wheels"/media_preview_generator-*.whl)
[[ -f "${app_wheel[0]}" ]] || fail "Couldn't build version $version: pip made no wheel of the app."
# The wheels must install without the network: a trial install proves it (a dry run in a kept environment).
trial=(-I -m pip install --isolated -q --no-input --no-index --find-links "$wheels" "${app_wheel[0]}")
[[ "$keep_env" != true ]] || trial+=(--dry-run)
"$py" "${trial[@]}" || fail "Couldn't install version $version."

# The Intro & Credits and voice activity models, which the Docker image carries in /app/models. Each fetch script
# names the variables that point the app at the models it writes (--print-env).
echo "Checking the Intro & Credits and voice activity models."
model_env=()
for fetch in fetch_textdet_model:media_preview_generator.markers.credits.textdet_helper \
    fetch_voice_model:media_preview_generator.voice.detector; do
    name="${fetch%%:*}.py"
    script="$src_dir/source/scripts/$name"
    if [[ ! -f "$script" ]]; then
        echo "Skipped $name: version $version doesn't have it."
        continue
    fi
    # The scripts keep a model already there with the pinned size and sha256, and download the rest.
    "$py" -I "$script" --out "$models_dir" >/dev/null || fail "Couldn't download the models with $name."
    lines="$("$py" -I "$script" --out "$models_dir" --print-env 2>/dev/null)" \
        || lines="$(legacy_model_env "${fetch#*:}" "$script")" \
        || fail "Couldn't work out where version $version looks for the models of $name."
    while IFS= read -r line; do
        [[ -z "$line" ]] || model_env+=("$line")
    done <<<"$lines"
done

# Creating node.json now, marked as shown, keeps the node from printing the key into its log at first start.
key="$("$py" -I -c 'import sys
from media_preview_generator.nodes.server.identity import stored_key
print(stored_key(sys.argv[1]))' "$config_dir")" || fail "Couldn't read the node's key from $config_dir/node.json."
chmod 600 "$config_dir/node.json"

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
write_agent "$src_dir/$label.plist" "$label" "$install_dir" Standard "$extra" \
    /usr/bin/caffeinate -i "$env_dir/bin/python" -m media_preview_generator.nodes.server.wsgi
plutil -lint "$src_dir/$label.plist" >/dev/null || fail "The new launchd agent didn't come out valid."
# The trial environment has done its job; its disk space is better free before env is built again.
rm -rf "$build_env"

# Everything is downloaded and built: only now is the running node stopped.
[[ ! -f "$agent" ]] || cp -f "$agent" "$src_dir/previous.plist"
stopped=true
bootout_agent "$label" || fail "launchd didn't stop the running node ($label). Run this again in a minute."
if curl -fsS --connect-timeout 2 --max-time 2 "$health" >/dev/null 2>&1; then
    fail "Something else answers on port $port. Pass --port with another number."
fi
env_was_there=false
[[ ! -e "$env_dir" ]] || env_was_there=true
echo "Installing Media Preview Generator $version."
if [[ "$keep_env" == true ]]; then
    site_packages="$("$env_dir/bin/python" -I -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
    # Copied under another name first, so a .previous clone is always complete when rollback uses it.
    rm -rf "$site_packages.previous" "$site_packages.copying"
    if ! cp -Rc "$site_packages" "$site_packages.copying" 2>/dev/null; then
        rm -rf "$site_packages.copying"
        cp -R "$site_packages" "$site_packages.copying" \
            || fail "Couldn't copy $site_packages before replacing the app in it."
    fi
    mv "$site_packages.copying" "$site_packages.previous"
    app_replaced=true
else
    if [[ "$env_was_there" == true ]]; then
        mv "$env_dir" "$previous_env"
        env_moved=true
    fi
    env_created=true
    "$micromamba" create --no-rc --override-channels --offline -y -q -p "$env_dir" -c conda-forge "${packages[@]}" \
        || fail "Couldn't set up the environment from micromamba's cache (see above)."
    printf '%s\n' "$pins" >"$pins_file"
fi
install_wheels "$wheels" || fail "Couldn't install version $version."
mkdir -p "$(dirname "$agent")"
mv -f "$src_dir/$label.plist" "$agent"
load_agent "$agent"

new_real_python="$(real_python "$env_dir/bin/python")"
if [[ "$allow_firewall" == true ]] || firewall_lists "$old_real_python"; then
    if ! firewall_lists "$new_real_python"; then
        # The firewall allows a program by its real file, which stays the same across updates.
        allow_through_firewall "$new_real_python"
        firewall_added=true
    fi
fi

wait_healthy "$health" 120 || fail "The node didn't answer on $health; see the logs in $log_dir."
done_ok=true

# The new node answers. The previous environment goes, and so do the env-a, env-b and env.* folders and the firewall
# entry of earlier builds of this installer. micromamba's download cache goes too.
if [[ -n "$old_real_python" && "$old_real_python" != "$new_real_python" ]] && firewall_lists "$old_real_python"; then
    firewall_remove "$old_real_python"
fi
# Renamed first, so a crash while deleting can't leave a partial env.previous for the next run to put back.
[[ ! -e "$previous_env" ]] || mv "$previous_env" "$install_dir/env.trash"
for previous in "$install_dir"/env.* "$install_dir/env-a" "$install_dir/env-b"; do
    [[ ! -e "$previous" ]] || rm -rf "$previous"
done
"$micromamba" clean -a -y -q >/dev/null 2>&1 || true
[[ -z "$site_packages" ]] || rm -rf "$site_packages.previous"
address="$(lan_address)"

echo
echo "The worker node is running and starts at every login of $(id -un)."
echo "  Address: http://$address:$port"
echo "  Key:     $key"
echo "Paste both into the app: Settings → Nodes → Add node."
if [[ -n "$old_port" && "$old_port" != "$port" ]]; then
    echo
    echo "The node moved from port $old_port to $port. In the app, change its address under Settings → Nodes."
fi
if [[ "$keep_env" != true && "$env_was_there" == true ]]; then
    echo
    echo "The Python and FFmpeg build changed, so macOS asks again at the Mac's screen to let python reach network"
    echo "volumes. Click Allow: until then, jobs on network media wait."
fi
echo
echo "Mount your media on this Mac (Finder or SMB), then map each library's folder to it on the node's Media tab."
firewall_hint "$allow_firewall"
