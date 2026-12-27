#!/bin/bash
# Generate the synthetic test clips for the media-processing test suite.
#
# Produces a short 640x360 HEVC Main10 clip tagged HDR10 (BT.2020 + SMPTE
# ST 2084), and two tiny clips that carry a Dolby Vision Profile 5 record. A
# real RPU needs a DV encoder, so those two are for reading, not for decoding.
#
# Run once and commit the output (< 1 MB). Not run in CI.
set -euo pipefail

FIXTURES_DIR="$(cd "$(dirname "$0")" && pwd)"
readonly FIXTURES_DIR

# Use jellyfin-ffmpeg if present; fall back to system ffmpeg.
if [ -x /usr/lib/jellyfin-ffmpeg/ffmpeg ]; then
    readonly FFMPEG="/usr/lib/jellyfin-ffmpeg/ffmpeg"
else
    readonly FFMPEG="ffmpeg"
fi

echo "==> Using ffmpeg: $FFMPEG"
echo "==> Output dir:   $FIXTURES_DIR"

# Reusable pattern input: a 1-second testsrc2 (animated bars + timer).
# 640x360 @ 24fps for 1s — keeps repo artifacts under 1 MB each while
# still carrying full HDR10 metadata in the container.
readonly PATTERN='testsrc2=size=640x360:rate=24:duration=1'

# HDR10: HEVC Main10 with BT.2020 + SMPTE ST 2084 + static metadata.
echo "==> Generating hdr10_tiny.mkv"
"$FFMPEG" -y -hide_banner -loglevel warning \
    -f lavfi -i "$PATTERN" \
    -c:v libx265 -preset ultrafast -crf 30 \
    -pix_fmt yuv420p10le \
    -x265-params "colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50):max-cll=1000,400" \
    "$FIXTURES_DIR/hdr10_tiny.mkv"

# A 2-minute black clip (about 4 KB) for a real Plex to scan as an episode: nodes/standalone/real_plex_proof.py writes an
# intro marker into it through the Plex database node.
echo "==> Generating black_120s.mkv"
"$FFMPEG" -v error -y -f lavfi -i color=black:s=64x36:r=1 -t 120 -c:v libx264 -preset veryslow -crf 51 \
    -pix_fmt yuv420p "$FIXTURES_DIR/black_120s.mkv"

# Dolby Vision Profile 5 records (about 1 KB each), for what MediaInfo says about them: a video that declares no
# colours, as true Profile 5 files do; one that declares its real ones, IPTPQc2 (matrix 15, which x265 can't write);
# and one that declares plain PQ, as some mislabelled web releases do. FFmpeg can't write the record without a DV
# encoder, so it is added to the MP4 and FFmpeg copies it into the MKV.
dv_profile5() { # <output> <x265 colour options> [<bitstream filter>]
    local mp4
    mp4="$(mktemp --suffix=.mp4)"
    "$FFMPEG" -v error -y -f lavfi -i color=gray:s=64x64:r=1 -t 2 -c:v libx265 -pix_fmt yuv420p10le \
        -x265-params "log-level=error:info=0$2" -tag:v hvc1 "$mp4"
    python3 "$FIXTURES_DIR/add_dv_profile5_record.py" "$mp4"
    "$FFMPEG" -v error -y -i "$mp4" -c copy -bsf:v "${3:-null}" -bitexact "$1"
    rm -f "$mp4"
}
readonly PQ=":colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc"
echo "==> Generating dv_profile5_undeclared.mkv, dv_profile5_declares_ipt.mkv and dv_profile5_declares_pq.mkv"
dv_profile5 "$FIXTURES_DIR/dv_profile5_undeclared.mkv" ""
dv_profile5 "$FIXTURES_DIR/dv_profile5_declares_ipt.mkv" "$PQ" hevc_metadata=matrix_coefficients=15
dv_profile5 "$FIXTURES_DIR/dv_profile5_declares_pq.mkv" "$PQ"

# A video whose transfer tag turns "reserved" half way (frames 0-19 bt709, 20-39 reserved), which FFmpeg's scaler
# refuses to convert. x265 writes the reserved value as an alternative-transfer SEI (atc-sei=3); h264_metadata doesn't
# reproduce it: FFmpeg reads that one as "unknown". setts gives the joined raw streams their timestamps.
reserved_part() { # <output> <extra x265 options>
    "$FFMPEG" -v error -y -f lavfi -i testsrc2=s=256x144:r=10:d=2 -c:v libx265 -preset veryfast -crf 35 \
        -x265-params "log-level=error:info=0:keyint=10:bframes=0:repeat-headers=1$2:colorprim=bt709:transfer=bt709:colormatrix=bt709" \
        -pix_fmt yuv420p -f hevc "$1"
}
echo "==> Generating reserved_transfer_midway.mkv"
reserved_dir="$(mktemp -d)"
reserved_part "$reserved_dir/bt709.hevc" ""
reserved_part "$reserved_dir/reserved.hevc" ":atc-sei=3"
cat "$reserved_dir/bt709.hevc" "$reserved_dir/reserved.hevc" > "$reserved_dir/joined.hevc"
"$FFMPEG" -v error -y -framerate 10 -i "$reserved_dir/joined.hevc" -c copy \
    -bsf:v "setts=ts=N/10/TB:duration=1/10/TB" "$FIXTURES_DIR/reserved_transfer_midway.mkv"
rm -r "$reserved_dir"

echo "==> Done"
ls -lh "$FIXTURES_DIR"/*.mkv
