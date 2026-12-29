#!/bin/bash
set -euo pipefail
umask 077
# Install a worker node for this macOS user and start it now and at every login. With --app the node calls the app, and
# goes on doing so after an update without it; else this prints the address and key to paste into the app. usage() is the --help text. It sources _common.sh
# and micromamba.pins and reads worker-env.lock, which must sit next to it.
#
# Docker on a Mac can't reach the GPU, so the node runs natively and FFmpeg decodes with VideoToolbox. A pinned
# micromamba builds a private conda-forge Python environment from worker-env.lock (every package with its URL and
# sha256; lock-worker-env.sh writes it). FFmpeg is jellyfin-ffmpeg's portable macOS build, pinned below, the FFmpeg line
# the Docker image uses: it has zscale for HDR10 and tonemap_videotoolbox for Dolby Vision Profile 5. The app's release
# (fetched by its tag's commit) and its models go into the environment, and a launchd agent (no admin needed) runs it.
# It mounts nothing: the user mounts the media and maps it in the app.
#
# macOS asks to let a program reach network volumes per binary, and every new environment has new binaries. So an update
# keeps $install_dir/env while the hash of worker-env.lock recorded in it (env/.mpg-lock-sha256) matches the lock next
# to this script, and only replaces the app in it. Everything is downloaded and built while the old node runs: the
# release and its dependencies become wheels (and, when the environment is rebuilt, a throwaway one proves the solve and
# fills micromamba's cache). Then the node stops for the install and starts again.
#
# FFmpeg goes into a folder named for its version under $install_dir/ffmpeg, before the node stops. The login item puts
# that folder first in PATH, so the running node and a rolled-back one keep the FFmpeg their login item names. Other
# versions are deleted once the new node answers.
#
# Rollback after the stop: a kept environment gets its site-packages back from a clone taken just before pip ran (an
# APFS clone costs no space). Console scripts pip writes into env/bin stay; nothing the node runs uses them. A rebuilt
# environment gets env.previous moved back. The old agent is put back and started either way. While the node is stopped,
# $install_dir/update-in-progress exists: a later run restores the rollback copies only when it finds that file, and
# deletes them otherwise.
#
# The menu bar icon is the release's own download, added once the node answers. Nothing about it fails the install.
#
# Test-only switches, set by macos-worker-node.yml and never by users. MPG_WORKER_TEST_FAIL_AFTER_STOP=1 makes the
# install fail once the node is stopped and the new app is installed, to prove the rollback.
# MPG_WORKER_TEST_SOURCE=<git checkout> installs that checkout's HEAD in place of the release's download, and
# MPG_WORKER_TEST_ICON=<zip> that icon.

usage() {
    cat <<'EOF'
Install a worker node for this macOS user into ~/Library/Application Support/MediaPreviewGenerator/WorkerNode and
start it now and at every login of this user. Settings → Nodes → Add node in the app writes the command for you.

To update the node, click Update on its card in the app. The app either updates the node or gives the command to
run here. The node keeps its settings, and its port unless --port names another.

--commit is for an app that runs a dev build: the full commit it was built from. Add node writes it for you.
--app and --code make the node connect to the app. A first install without them prints the node's address and key to
type into the app. --name is the name the app shows. --allow-firewall lets other machines reach the node when the macOS firewall
is on (asks for your password once). The node gets a menu bar icon, ~/Applications/Media Preview Node.app;
--no-icon leaves it out.

Usage: ./install-worker.sh --version X.Y.Z [--commit SHA] [--app URL --code CODE] [--name NAME] [--port 9494]
                           [--allow-firewall] [--no-icon]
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
readonly lock="$here/worker-env.lock"
[[ -f "$lock" ]] || fail "Couldn't find worker-env.lock next to $0. Download it from the same folder as this script."
lock_sha="$(shasum -a 256 "$lock" | cut -d' ' -f1)"
readonly lock_sha

readonly label="dev.mediapreviewgenerator.workernode"
readonly install_dir="$HOME/Library/Application Support/MediaPreviewGenerator/WorkerNode"
readonly mamba_dir="$install_dir/micromamba"
readonly env_dir="$install_dir/env"
readonly previous_env="$install_dir/env.previous"
readonly marker="$install_dir/update-in-progress"
readonly previous_agent="$install_dir/agent.previous"
readonly lock_sha_file="$env_dir/.mpg-lock-sha256"
readonly config_dir="$install_dir/config"
readonly temp_dir="$install_dir/tmp"
readonly models_dir="$install_dir/models"
readonly log_dir="$install_dir/logs"
readonly agent="$HOME/Library/LaunchAgents/$label.plist"
readonly repo="stevezau/media_preview_generator"
readonly archive_url="https://github.com/$repo/archive"
# micromamba's own release binary and the sha256 its release publishes (micromamba_version, micromamba_url and
# micromamba_sha256, plain name=value lines that lock-worker-env.sh reads too).
readonly pins="$here/micromamba.pins"
[[ -f "$pins" ]] || fail "Couldn't find ${pins##*/} next to $0. Download it from the same folder as this script."
# shellcheck source=nodes/macos/micromamba.pins
source "$pins"
readonly micromamba_version micromamba_url micromamba_sha256
# jellyfin-ffmpeg's portable macOS arm64 build and the sha256 of its release download.
readonly ffmpeg_version="8.1.4-1"
readonly ffmpeg_url="https://github.com/jellyfin/jellyfin-ffmpeg/releases/download/v$ffmpeg_version/jellyfin-ffmpeg_${ffmpeg_version}_portable_macarm64-gpl.tar.xz"
readonly ffmpeg_sha256="351dd6c83ddf1645faf00e837160ee8f63f64b34722baf593aa10c84c6471d7f"
readonly ffmpeg_root="$install_dir/ffmpeg"
readonly ffmpeg_dir="$ffmpeg_root/$ffmpeg_version"
# The oldest app this installer can set up: its fetch scripts and node identity match what the installer expects, and
# it has the VideoToolbox Dolby Vision Profile 5 path. This installer replaces the conda FFmpeg, libplacebo and
# MoltenVK that 5.5.0 and older use for Profile 5, so those apps would lose it.
readonly min_version="5.6.0"
readonly prebuilt_macos=15

# version_at_least <X.Y.Z> <minimum X.Y.Z>
version_at_least() {
    local _c_have _c_need _c_i
    IFS=. read -r -a _c_have <<<"$1"
    IFS=. read -r -a _c_need <<<"$2"
    for _c_i in 0 1 2; do
        (( 10#${_c_have[_c_i]} == 10#${_c_need[_c_i]} )) && continue
        (( 10#${_c_have[_c_i]} > 10#${_c_need[_c_i]} ))
        return
    done
}

version=""
commit=""
port=""
allow_firewall=false
with_icon=true
app_url=""
code=""
node_name=""
# How long the node has to connect to the app once it runs.
link_wait_s=60

while [[ $# -gt 0 ]]; do
    case "$1" in
        --version) version="${2:?--version needs X.Y.Z}"; shift 2 ;;
        --commit) commit="${2:?--commit needs the commit of a dev build}"; shift 2 ;;
        --port) port="${2:?--port needs a number}"; shift 2 ;;
        --allow-firewall) allow_firewall=true; shift ;;
        --no-icon) with_icon=false; shift ;;
        --app) app_url="${2:?--app needs the address of the app}"; shift 2 ;;
        --code) code="${2:?--code needs the code from Add node}"; shift 2 ;;
        --name) node_name="${2:?--name needs a name}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) fail "Unknown option ${1%%=*}. Run $0 --help for the options." ;;
    esac
done

require_mac "This installs the macOS worker node. For Linux, use the Docker image with MODE=node." "worker node" \
    "Run this as the macOS user who will run the node, without sudo."
[[ -n "$HOME" && "$HOME" != "/" ]] || fail "HOME isn't set to your home folder."
# check_version: a release by its version alone, a dev build by its version and commit. A dev build counts on from the
# release before it, so the oldest supported version says nothing about one.
check_version() {
    if [[ -n "$commit" ]]; then
        [[ "$commit" =~ ^[0-9a-f]{40}$ ]] || fail "--commit must be a full commit. Copy the whole command from Add node."
        [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+(\.dev[0-9]+)?(\+[A-Za-z0-9.]+)?$ ]] \
            || fail "--version must be the app's version. Copy the whole command from Add node."
        return 0
    fi
    [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "--version must be the app's version, like X.Y.Z. A dev build" \
        "needs --commit too: copy the whole command from Add node."
    version_at_least "$version" "$min_version" \
        || fail "This installer supports app version $min_version and later. For an older app, update the app first."
}
check_version
# opencv-python-headless in uv.lock has no ready-made build for older macOS, so pip compiles it from source.
macos="$(sw_vers -productVersion)"
(( ${macos%%.*} >= prebuilt_macos )) || echo "This Mac has macOS $macos. Before macOS $prebuilt_macos the install has to" \
    "compile OpenCV: it takes much longer and needs Xcode's command line tools (xcode-select --install)."
# A --port that is wrong stops here; keep_port settles the one in use once the installed node's is read.
[[ -z "$port" ]] || require_port "$port"

# plist_value <key path> <plist or JSON file>: nothing when the file or the key isn't there.
plist_value() {
    local _value
    _value="$(plutil -extract "$1" raw -o - "$2" 2>/dev/null)" || return 0
    printf '%s' "$_value"
}

# check_link_options: --app and --code as the node takes them. Neither message repeats the code.
check_link_options() {
    local _url='^[Hh][Tt][Tt][Pp][Ss]?://[^[:space:]/?#@]+(/[^[:space:]?#]*)?$'
    local _code='^[2-9A-HJKMNP-TV-Z]{8}$' _plain
    if [[ -n "$app_url" ]]; then
        while [[ "$app_url" == */ ]]; do app_url="${app_url%/}"; done
        [[ "$app_url" =~ $_url ]] || fail "--app must be the app's http(s) address, like http://192.168.1.10:8080"
    fi
    [[ -n "$code" ]] || return 0
    [[ -n "$app_url" ]] || fail "--code needs --app, the app's address. Copy the whole command from Add node."
    _plain="$(printf '%s' "$code" | tr -d ' -' | tr '[:lower:]' '[:upper:]')"
    [[ "$_plain" =~ $_code ]] || fail "--code isn't a code from the app. It looks like XXXX-XXXX: copy the whole command from Add node."
}
check_link_options
if [[ -n "$app_url" && -z "$code" && -z "$(plist_value app.key "$config_dir/node.json")" ]]; then
    fail "This node hasn't connected to the app before, so --app needs --code. Copy the whole command from Add node."
fi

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

# ffmpeg_ready <folder>: its ffprobe runs, and its ffmpeg runs with VideoToolbox, zscale (HDR10) and tonemap_videotoolbox
# with apply_dovi (Dolby Vision Profile 5, the option the app checks for). Outputs are read whole before grep: grep -q
# quitting early would fail the pipe.
ffmpeg_ready() {
    local _hwaccels _filters _tonemap
    "$1/ffprobe" -hide_banner -version >/dev/null 2>&1 || return 1
    _hwaccels="$("$1/ffmpeg" -hide_banner -hwaccels 2>/dev/null)" || return 1
    _filters="$("$1/ffmpeg" -hide_banner -filters 2>/dev/null | awk '{print $2}')" || return 1
    _tonemap="$("$1/ffmpeg" -hide_banner -h filter=tonemap_videotoolbox 2>/dev/null | awk '{print $1}')" || return 1
    grep -qx videotoolbox <<<"$_hwaccels" && grep -qx zscale <<<"$_filters" \
        && grep -qx tonemap_videotoolbox <<<"$_filters" && grep -qx apply_dovi <<<"$_tonemap"
}

# "<type> <sha>" of the object a GitHub git ref or tag answer (on stdin) points at.
json_object() {
    "$py" -I -c 'import json, sys; o = json.load(sys.stdin)["object"]; print(o["type"], o["sha"])' \
        2>/dev/null
}

# api_get <url> <body file>: the HTTP status of a GitHub API call, its body in the file. A GITHUB_TOKEN only lifts the
# API's rate limit; it goes to curl as a config on stdin, because argv shows in ps, and one GitHub refuses is dropped.
api_get() {
    local _status=""
    if [[ "${GITHUB_TOKEN:-}" =~ ^[A-Za-z0-9_.-]+$ ]]; then
        _status="$(printf 'header = "Authorization: Bearer %s"\n' "$GITHUB_TOKEN" \
            | download 30 --config - -o "$2" -w '%{http_code}' "$1" 2>/dev/null)" || true
        [[ "${_status: -3}" == 401 ]] || { echo "${_status: -3}"; return 0; }
    fi
    _status="$(download 30 -o "$2" -w '%{http_code}' "$1" 2>/dev/null)" || true
    echo "${_status: -3}"
}

# The commit the version's tag points at, as the Docker image carries it in GIT_SHA: the app compares it to its own to
# tell when a node needs an update. An annotated tag points at a tag object, which points at the commit.
# Returns 2 when GitHub has no such tag, 1 when the lookup failed.
tag_commit() {
    local _api="https://api.github.com/repos/$repo/git" _object _file _status
    _file="$(mktemp)"
    _status="$(api_get "$_api/ref/tags/$version" "$_file")"
    if [[ "$_status" == 404 ]]; then
        rm -f "$_file"
        return 2
    fi
    if [[ "$_status" != 200 ]] || ! _object="$(json_object <"$_file")"; then
        rm -f "$_file"
        return 1
    fi
    while [[ "$_object" == "tag "* ]]; do
        _status="$(api_get "$_api/tags/${_object#tag }" "$_file")"
        if [[ "$_status" != 200 ]] || ! _object="$(json_object <"$_file")"; then
            rm -f "$_file"
            return 1
        fi
    done
    rm -f "$_file"
    [[ "$_object" =~ ^commit\ ([0-9a-f]{40})$ ]] || return 1
    echo "${BASH_REMATCH[1]}"
}

# find_source: sets git_sha and source_url. By commit where it can: a tag moved later then can't change what this
# installs.
find_source() {
    local _status=0
    if [[ -n "$commit" ]]; then
        git_sha="$commit"
    else
        git_sha="$(tag_commit)" || _status=$?
    fi
    [[ "$_status" -ne 2 ]] || fail "Couldn't find version $version. Check that it is the app's version."
    if [[ "$_status" -ne 0 ]]; then
        git_sha=""
        source_url="$archive_url/refs/tags/$version.tar.gz"
        echo "Warning: couldn't look up version $version's commit on GitHub, so this installs it by its tag, and the app" \
            "can't tell when this node needs an update." >&2
        return 0
    fi
    source_url="$archive_url/$git_sha.tar.gz"
}

mkdir -p "$install_dir"
chmod 700 "$install_dir"
mkdir -p "$mamba_dir/bin" "$config_dir" "$temp_dir" "$models_dir" "$log_dir" "$ffmpeg_root"

src_dir=""
site_packages=""
app_replaced=false
stopped=false
env_moved=false
env_created=false
done_ok=false
firewall_added=false
rollback_failed=false
new_real_python=""
old_real_python=""
listed_before=false
recovery_stopped=false
# Set before the recovery below, so a failure there starts the restored node again; every variable it reads has a
# value here.
# On any failure: when the old node was already stopped, put its environment and agent back.
finish() {
    local _code=$?
    set +e
    # Once the new node answers, the update is finished: a signal before the cleanup below must not make the next run
    # put the old node back.
    if [[ "$done_ok" == true ]]; then
        rm -f "$marker" "$previous_agent"
    else
        if [[ "$recovery_stopped" == true && "$stopped" != true ]]; then
            echo "Starting the restored node again." >&2
            launchctl bootstrap "gui/$(id -u)" "$agent" 2>/dev/null \
                || echo "Warning: launchd didn't start the restored node. Run: launchctl bootstrap gui/$(id -u) \"$agent\"" >&2
        fi
        if [[ "$stopped" == true ]]; then
            bootout_agent "$label" || true
            if [[ "$app_replaced" == true ]]; then
                echo "Putting the previous release back into $env_dir." >&2
                { rm -rf "$site_packages" && mv "$site_packages.previous" "$site_packages"; } \
                    || { rollback_failed=true; echo "Warning: couldn't put the previous release back. Run this again with its --version." >&2; }
            fi
            [[ "$env_created" != true ]] || rm -rf "$env_dir"
            [[ "$env_moved" != true || ! -e "$previous_env" ]] || mv "$previous_env" "$env_dir" \
                || { rollback_failed=true; echo "Warning: couldn't move $previous_env back to $env_dir." >&2; }
            if [[ -f "$previous_agent" ]]; then
                cp -f "$previous_agent" "$agent" || true
                echo "Starting the previous node again." >&2
                launchctl bootstrap "gui/$(id -u)" "$agent" 2>/dev/null \
                    || echo "Warning: launchd didn't start the previous node. Run: launchctl bootstrap gui/$(id -u) \"$agent\"" >&2
            else
                rm -f "$agent"
            fi
            # A next run restores the copies when this one couldn't.
            [[ "$rollback_failed" == true ]] || rm -f "$marker" "$previous_agent"
        fi
        [[ "$firewall_added" != true ]] || firewall_remove "$new_real_python"
        # A rebuilt environment at the same path shares its firewall entry with the one just put back.
        if [[ "$stopped" == true && "$listed_before" == true ]] && ! firewall_lists "$old_real_python"; then
            allow_through_firewall "$old_real_python" || true
        fi
    fi
    [[ -z "$src_dir" ]] || rm -rf "$src_dir"
    exit "$_code"
}
trap finish EXIT
one_at_a_time "$install_dir/install.lock"

# An update that stopped halfway left the marker: the node may be stopped, and the login item may be the new one.
# Put back the last working environment and its login item. If this run then fails before it stops the node, finish
# starts the restored node again.
if [[ -f "$marker" ]]; then
    # Nothing may run from the folders that are about to be put back.
    bootout_agent "$label" || fail "launchd didn't stop the node ($label). Run this again in a minute."
    if [[ -f "$previous_agent" ]]; then
        cp -f "$previous_agent" "$agent" || fail "Couldn't put back the last login item $agent. See $install_dir."
    else
        rm -f "$agent"
    fi
    settle_update_leftovers "$env_dir" "$previous_env" "$marker" \
        || fail "Couldn't put back the last working node after an update that stopped halfway. See $install_dir."
    # The files and the login item are back now, so a signal from here on starts the restored node.
    [[ ! -f "$agent" ]] || recovery_stopped=true
    rm -f "$previous_agent"
else
    settle_update_leftovers "$env_dir" "$previous_env" "$marker"
fi
rm -rf "$install_dir/wheels"

# The running node, if any: its python (ProgramArguments: caffeinate -i <python> ...) and port.
old_python=""
old_port=""
if [[ -f "$agent" ]]; then
    old_python="$(plutil -extract ProgramArguments.2 raw -o - "$agent" 2>/dev/null || true)"
    old_port="$(plutil -extract EnvironmentVariables.NODE_PORT raw -o - "$agent" 2>/dev/null || true)"
fi

# keep_port: without --port the installed node keeps its port, so the app still finds it.
keep_port() {
    port="${port:-${old_port:-9494}}"
    require_port "$port"
    port="$((10#$port))"
}
keep_port

# keep_link_settings: what this run wasn't given stays as the login item has it.
keep_link_settings() {
    [[ -n "$app_url" ]] || app_url="$(plist_value EnvironmentVariables.APP_URL "$agent")"
    [[ -n "$code" ]] || kept_code="$(plist_value EnvironmentVariables.NODE_CODE "$agent")"
    [[ -n "$node_name" ]] || node_name="$(plist_value EnvironmentVariables.NODE_NAME "$agent")"
}
kept_code=""
keep_link_settings
old_real_python="$(real_python "$old_python" || true)"
listed_before=false
firewall_lists "$old_real_python" && listed_before=true
health="http://127.0.0.1:$port/v1/health"
# Checked again once the old node is stopped; this only saves a long build when another program has the port.
if [[ "$old_port" != "$port" ]] && port_busy "$port"; then
    fail_port_busy "$port"
fi

if [[ -z "$old_python" ]] && launchctl print "gui/$(id -u)/$label" >/dev/null 2>&1; then
    fail "launchd runs the node ($label), but its login item $agent can't be read. Run uninstall-worker.sh, then this again."
fi

# The environment stays when it was built from this lock and its Python and pip run.
keep_env=false
if [[ -f "$lock_sha_file" && "$(cat "$lock_sha_file")" == "$lock_sha" ]] && "$env_dir/bin/python" -I -c '' 2>/dev/null \
    && "$env_dir/bin/python" -I -m pip --version >/dev/null 2>&1; then
    keep_env=true
fi

# install_wheels <wheel folder>: the app and its dependencies, exactly as that folder has them, into env.
install_wheels() {
    local _app=("$1"/media_preview_generator-*.whl)
    [[ -f "${_app[0]}" ]] || return 1
    # Step one installs every wheel, so a new release's new dependencies arrive in a kept environment too.
    "$env_dir/bin/python" -I -m pip install --isolated -q --no-input --no-index --find-links "$1" "$1"/*.whl \
        && "$env_dir/bin/python" -I -m pip install --isolated -q --no-input --no-index --force-reinstall --no-deps \
            "${_app[0]}"
}

# build_wheels <release source> <wheel folder>: the app's wheel and its dependencies', at the versions and hashes in the
# release's uv.lock, so every install of a release gets what its Docker image has. A release from before uv.lock has
# them resolved from its pyproject.toml.
build_wheels() {
    local pin requirements="$src_dir/requirements.txt" no_deps=()
    if [[ -f "$1/uv.lock" ]]; then
        pin="$(sed -nE 's/^ *"(uv==[0-9.]+)".*/\1/p' "$1/pyproject.toml")"
        "$py" -I -m pip install --isolated -q --no-input --target "$src_dir/uv" "$pin" || return 1
        "$src_dir/uv/bin/uv" export --no-config --frozen --no-emit-project -q --project "$1" -o "$requirements" \
            || return 1
        "$py" -I -m pip wheel --isolated -q --no-input --wheel-dir "$2" --require-hashes -r "$requirements" || return 1
        no_deps=(--no-deps)
    fi
    # The release archive has no .git, so setuptools-scm is told the version.
    SETUPTOOLS_SCM_PRETEND_VERSION="$version" "$py" -I -m pip wheel --isolated -q --no-input --wheel-dir "$2" \
        ${no_deps[@]+"${no_deps[@]}"} "$1"
}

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
    echo "Downloading the Python installer."
    download_file "$micromamba_url" "$src_dir/micromamba" "the Python installer" \
        "Couldn't find the Python installer at $micromamba_url. Run this again later."
    actual="$(shasum -a 256 "$src_dir/micromamba" | cut -d' ' -f1)"
    [[ "$actual" == "$micromamba_sha256" ]] \
        || fail "The download of the Python installer didn't match its checksum (got $actual, expected" \
            "$micromamba_sha256). Run this again; if it happens again, report it."
    chmod 700 "$src_dir/micromamba"
    mv -f "$src_dir/micromamba" "$micromamba"
fi

if [[ "$keep_env" == true ]]; then
    echo "Keeping Python: it is already this installer's build."
else
    echo "Setting up Python (the first run takes a few minutes)."
    "$micromamba" create --no-rc --no-env -y -q -p "$build_env" -f "$lock" \
        || fail "Couldn't set up Python (see above). Check the Mac's internet connection and run this again."
fi

if ffmpeg_ready "$ffmpeg_dir"; then
    echo "Keeping FFmpeg $ffmpeg_version: it is already installed."
else
    echo "Downloading FFmpeg $ffmpeg_version (jellyfin-ffmpeg)."
    download_file "$ffmpeg_url" "$src_dir/ffmpeg.tar.xz" "FFmpeg $ffmpeg_version" \
        "Couldn't find FFmpeg $ffmpeg_version at $ffmpeg_url. Run this again later; if it happens again, report it."
    actual="$(shasum -a 256 "$src_dir/ffmpeg.tar.xz" | cut -d' ' -f1)"
    [[ "$actual" == "$ffmpeg_sha256" ]] \
        || fail "The download of FFmpeg $ffmpeg_version didn't match its checksum (got $actual, expected" \
            "$ffmpeg_sha256). Run this again; if it happens again, report it."
    mkdir -p "$src_dir/ffmpeg"
    tar -xJf "$src_dir/ffmpeg.tar.xz" -C "$src_dir/ffmpeg" \
        || fail "Couldn't unpack FFmpeg $ffmpeg_version's download. Run the installer again."
    rm -f "$src_dir/ffmpeg.tar.xz"
    # The binaries sit at the top of the archive or in its one folder.
    unpacked="$src_dir/ffmpeg"
    if [[ ! -f "$unpacked/ffmpeg" ]]; then
        found=("$src_dir"/ffmpeg/*/ffmpeg)
        [[ ${#found[@]} -eq 1 && -f "${found[0]}" ]] \
            || fail "FFmpeg $ffmpeg_version's download has no ffmpeg in it. Report it."
        unpacked="${found[0]%/ffmpeg}"
    fi
    ffmpeg_ready "$unpacked" \
        || fail "FFmpeg $ffmpeg_version doesn't run on this Mac, or lacks VideoToolbox, zscale or" \
            "tonemap_videotoolbox. Report it with your macOS version."
    # Copied in under another name first, so $ffmpeg_dir is never a partial copy. A broken copy already there is moved
    # aside, not deleted: the running node may use it until it stops, and the cleanup after the update deletes it.
    rm -rf "$ffmpeg_dir.new" "$ffmpeg_dir.old"
    cp -Rp "$unpacked" "$ffmpeg_dir.new" || fail "Couldn't put FFmpeg $ffmpeg_version into $ffmpeg_root."
    [[ ! -e "$ffmpeg_dir" ]] || mv "$ffmpeg_dir" "$ffmpeg_dir.old" \
        || fail "Couldn't move the FFmpeg in $ffmpeg_dir aside."
    if ! mv "$ffmpeg_dir.new" "$ffmpeg_dir"; then
        [[ ! -e "$ffmpeg_dir.old" ]] || mv "$ffmpeg_dir.old" "$ffmpeg_dir"
        fail "Couldn't put FFmpeg $ffmpeg_version into $ffmpeg_root."
    fi
fi

echo "Downloading Media Preview Generator $version."
find_source
mkdir -p "$src_dir/source"
if [[ -n "${MPG_WORKER_TEST_SOURCE:-}" ]]; then
    git -C "$MPG_WORKER_TEST_SOURCE" archive HEAD | tar -x -C "$src_dir/source" \
        || fail "Couldn't copy $MPG_WORKER_TEST_SOURCE."
else
    download_file "$source_url" "$src_dir/source.tar.gz" "version $version" \
        "Couldn't find version $version. Check that it is the app's version."
    tar -xzf "$src_dir/source.tar.gz" -C "$src_dir/source" --strip-components=1 \
        || fail "Couldn't unpack version $version's download. Run the installer again."
    rm -f "$src_dir/source.tar.gz"
fi
# Built here into wheels that the real environment installs from without the network.
build_wheels "$src_dir/source" "$wheels" || fail "Couldn't build version $version."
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
for name in fetch_textdet_model.py fetch_voice_model.py; do
    script="$src_dir/source/scripts/$name"
    # The scripts keep a model already there with the pinned size and sha256, and download the rest.
    "$py" -I "$script" --out "$models_dir" >/dev/null || fail "Couldn't download the models with $name."
    lines="$("$py" -I "$script" --out "$models_dir" --print-env)" \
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

# The app finds FFmpeg on PATH, so jellyfin-ffmpeg's folder comes first.
extra="    <key>EnvironmentVariables</key>
    <dict>
$(plist_env_entry PATH "$ffmpeg_dir:$env_dir/bin:/usr/bin:/bin:/usr/sbin:/sbin")
$(plist_env_entry PYTHONNOUSERSITE 1)
$(plist_env_entry CONFIG_DIR "$config_dir")
$(plist_env_entry NODE_TEMP_DIR "$temp_dir")
$(plist_env_entry NODE_PORT "$port")
$(plist_env_entry NODE_INSTALLER macos)"
[[ -z "$app_url" ]] || extra+="
$(plist_env_entry APP_URL "$app_url")"
[[ -z "${code:-$kept_code}" ]] || extra+="
$(plist_env_entry NODE_CODE "${code:-$kept_code}")"
[[ -z "$node_name" ]] || extra+="
$(plist_env_entry NODE_NAME "$node_name")"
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
    <key>Nice</key><integer>10</integer>
$icon_association"
# caffeinate keeps the Mac from idle sleep while the node runs.
write_agent "$src_dir/$label.plist" "$label" "$install_dir" Standard "$extra" \
    /usr/bin/caffeinate -i "$env_dir/bin/python" -m media_preview_generator.nodes.server.wsgi
plutil -lint "$src_dir/$label.plist" >/dev/null || fail "The new login item didn't come out valid."
# The trial environment has done its job; its disk space is better free before env is built again.
rm -rf "$build_env"

# Everything is downloaded and built: only now is the running node stopped.
rm -f "$previous_agent"
[[ ! -f "$agent" ]] || cp -f "$agent" "$previous_agent"
: >"$marker"
stopped=true
bootout_agent "$label" || fail "launchd didn't stop the running node ($label). Run this again in a minute."
if port_busy "$port"; then
    fail_port_busy "$port"
fi
env_was_there=false
[[ ! -e "$env_dir" ]] || env_was_there=true
echo "Installing Media Preview Generator $version."
if [[ "$keep_env" == true ]]; then
    site_packages="$("$env_dir/bin/python" -I -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
    # Copied under another name first, so a .previous clone is always complete when rollback uses it.
    rm -rf "$site_packages.previous" "$site_packages.copying"
    # -p keeps the modification times that pip's caches and .pyc files compare.
    if ! cp -Rpc "$site_packages" "$site_packages.copying" 2>/dev/null; then
        rm -rf "$site_packages.copying"
        cp -Rp "$site_packages" "$site_packages.copying" \
            || fail "Couldn't copy $site_packages before replacing the app in it."
    fi
    mv "$site_packages.copying" "$site_packages.previous"
    app_replaced=true
else
    if [[ "$env_was_there" == true ]]; then
        # Set first: a signal between the two lines still rolls back (finish moves it back only if the copy exists).
        env_moved=true
        mv "$env_dir" "$previous_env"
    fi
    env_created=true
    "$micromamba" create --no-rc --no-env --offline -y -q -p "$env_dir" -f "$lock" \
        || fail "Couldn't set up the environment from the files already downloaded (see above). Run this again."
    printf '%s\n' "$lock_sha" >"$lock_sha_file"
fi
install_wheels "$wheels" || fail "Couldn't install version $version."
[[ "${MPG_WORKER_TEST_FAIL_AFTER_STOP:-}" != 1 ]] \
    || fail "Test failure requested (MPG_WORKER_TEST_FAIL_AFTER_STOP=1)."
mkdir -p "$(dirname "$agent")"
mv -f "$src_dir/$label.plist" "$agent"
load_agent "$agent"

new_real_python="$(real_python "$env_dir/bin/python")"
if [[ "$allow_firewall" == true || "$listed_before" == true ]]; then
    # A rebuilt python at the same path is a new binary, and macOS ties the entry to its signature.
    if [[ "$keep_env" != true ]] && firewall_lists "$new_real_python"; then
        firewall_remove "$new_real_python" || true
    fi
    if ! firewall_lists "$new_real_python"; then
        if allow_through_firewall "$new_real_python"; then firewall_added=true; fi
    fi
fi

wait_healthy "$health" 120 || fail "The node didn't answer on $health; see the logs in $log_dir."
done_ok=true
# The new node answers. The marker goes before any rollback copy is deleted: a crash while deleting one must not make
# the next run put that copy back over a good environment.
rm -f "$marker" "$previous_agent"
rm -rf "$previous_env"
[[ -z "$site_packages" ]] || rm -rf "$site_packages.previous"
for other_ffmpeg in "$ffmpeg_root"/*; do
    [[ "$other_ffmpeg" == "$ffmpeg_dir" || ! -e "$other_ffmpeg" ]] || rm -rf "$other_ffmpeg"
done
if [[ -n "$old_real_python" && "$old_real_python" != "$new_real_python" ]] && firewall_lists "$old_real_python"; then
    firewall_remove "$old_real_python" || true
fi
# micromamba's download cache goes too.
"$micromamba" clean --no-rc --no-env -a -y -q >/dev/null 2>&1 || true

# add_icon: the release's menu bar icon. A release that has none, or any failure, leaves the node as it is.
add_icon() {
    local _zip="${MPG_WORKER_TEST_ICON:-}"
    local _url="https://github.com/$repo/releases/download/$version/$icon_zip_name"
    if [[ -z "$_zip" ]]; then
        _zip="$src_dir/$icon_zip_name"
        local _status
        # The app is trusted as the rest of the release is: HTTPS, from this repository's release.
        if ! _status="$(download 120 -o "$_zip" -w '%{http_code}' "$_url" 2>/dev/null)"; then
            if [[ "${_status: -3}" == 404 ]]; then
                echo "Version $version has no menu bar icon. The node runs without it."
            else
                echo "Couldn't download the menu bar icon. The node runs without it. To add it, run the installer again."
            fi
            return 0
        fi
    fi
    if install_icon "$_zip"; then
        echo "Added Media Preview Node to the menu bar."
    else
        echo "Couldn't add the menu bar icon. The node runs without it. Run the installer again to add it." >&2
    fi
}
[[ "$with_icon" != true ]] || add_icon

# link_status: the node's own word on its connection to the app, from its health answer: the state (connecting,
# connected or refused) on the first line, then what is wrong, if anything. Nothing when the node doesn't say.
link_status() {
    curl -fsS --max-time 2 "$health" 2>/dev/null | "$env_dir/bin/python" -I -c '
import json, sys
try:
    app = json.load(sys.stdin)["app"]
    print(app["state"])
    print(app.get("problem") or "")
except (ValueError, KeyError, TypeError, AttributeError):
    pass
'
}

# report_link: waits up to link_wait_s for the node to be connected to the app, and says how it went. A refusal is final.
report_link() {
    local _deadline=$((SECONDS + link_wait_s)) _status _state="" _problem=""
    echo "Connecting to $app_url."
    while true; do
        _status="$(link_status || true)"
        _state="${_status%%$'\n'*}"
        _problem=""
        [[ "$_status" != *$'\n'* ]] || _problem="${_status#*$'\n'}"
        [[ "$_state" != connected && "$_state" != refused ]] || break
        (( SECONDS < _deadline )) || break
        sleep 1
    done
    if [[ "$_state" == connected ]]; then
        echo
        echo "Connected to $app_url"
        [[ -z "$_problem" ]] || echo "$_problem"
        echo "The worker node is running and starts at every login of $(id -un)."
        return 0
    fi
    echo >&2
    echo "The worker node is installed, but it didn't connect to $app_url." >&2
    [[ -z "$_problem" ]] || echo "The node says: $_problem" >&2
    echo "Check that this Mac can open $app_url, then copy a new command from Add node in the app and run it." >&2
    echo "The node's log: $log_dir/node.err.log" >&2
    return 1
}

if [[ -n "$app_url" ]]; then
    report_link || exit 1
else
    print_connection "worker node" "$port" "$key"
    if [[ -n "$old_port" && "$old_port" != "$port" ]]; then
        echo
        echo "The node moved from port $old_port to $port. In the app, change its address under Settings → Nodes."
    fi
fi
if [[ "$keep_env" != true && "$env_was_there" == true ]]; then
    echo
    echo "The Python build changed, so macOS asks again at the Mac's screen to let python reach network"
    echo "volumes. Click Allow: until then, jobs on network media wait."
fi
echo
echo "Mount your media on this Mac (Finder or SMB), then map each library's folder to it on the node's Media tab."
[[ -n "$app_url" ]] || firewall_hint "$allow_firewall"
