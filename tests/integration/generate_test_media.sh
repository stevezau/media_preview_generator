#!/bin/bash
# Generate synthetic test media for the multi-media-server integration stack.
#
# Uses ffmpeg's lavfi testsrc2 filter to produce 30-second clips in several
# codecs, exercising the same code paths the GPU pipeline hits for real media.
# A clip that already exists is kept.
#
# Files are placed into ``tests/integration/media/`` matching Plex's
# expected library layout (Movies/<title>/<title>.mkv,
# TV Shows/<show>/Season XX/<show> - SxxExx.mkv).

set -euo pipefail

readonly HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly MEDIA_DIR="${HERE}/media"
readonly DURATION=30

if ! command -v ffmpeg >/dev/null 2>&1; then
    echo "error: ffmpeg not found on PATH" >&2
    exit 1
fi

partial=""
trap '[[ -z "${partial}" ]] || rm -f "${partial}"' EXIT

# generate <path under media/> <WxH> <audio codec> <video codec> [video encoder options...]
generate() {
    local out="${MEDIA_DIR}/$1" size="$2" audio="$3" video="$4"
    shift 4

    if [[ -f "${out}" ]]; then
        echo "skipping (already exists): ${out}"
        return
    fi

    echo "generating ${out} (${video}, ${size}, ${DURATION}s)..."
    mkdir -p "$(dirname "${out}")"
    # Renamed into place only when it is complete, so an interrupted run never leaves a broken clip the next run
    # would keep. The servers may be scanning this folder: .partial is no video extension to them, which is also why
    # the format is named here.
    partial="${out}.partial"
    ffmpeg -loglevel error -y \
        -f lavfi -i "testsrc2=size=${size}:rate=30:duration=${DURATION}" \
        -f lavfi -i "sine=frequency=440:duration=${DURATION}" \
        -c:v "${video}" "$@" -pix_fmt yuv420p \
        -c:a "${audio}" -b:a 128k \
        -f matroska "${partial}"
    mv "${partial}" "${out}"
    partial=""
}

generate "Movies/Test Movie H264 (2024)/Test Movie H264 (2024).mkv" 1280x720 aac libx264
generate "Movies/Test Movie HEVC (2024)/Test Movie HEVC (2024).mkv" 1920x1080 aac libx265
generate "TV Shows/Test Show/Season 01/Test Show - S01E01 - Pilot.mkv" 1280x720 aac libx264
generate "TV Shows/Test Show/Season 01/Test Show - S01E02 - Two.mkv" 1280x720 aac libx264
# The encoder options below trade quality for speed: the tests need a valid stream, not a good picture.
generate "Movies/Test Movie VP9 (2024)/Test Movie VP9 (2024).mkv" 1280x720 libopus \
    libvpx-vp9 -deadline good -cpu-used 4 -row-mt 1
generate "Movies/Test Movie AV1 (2024)/Test Movie AV1 (2024).mkv" 1280x720 aac \
    libsvtav1 -preset 8 -crf 50

echo
echo "Done. Generated files under ${MEDIA_DIR}:"
find "${MEDIA_DIR}" -type f -name '*.mkv' | sort
