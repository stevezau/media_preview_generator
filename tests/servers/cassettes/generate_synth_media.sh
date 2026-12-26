#!/bin/bash
# Generate the synthetic show and movie that the "servers of your own" cassettes are recorded against
# (tests/servers/cassettes/README.md). VP9 and Opus, 640x360, with named chapters:
#
#   <output>/synth-chapters/Synth Chapters (2021)/Season 01/
#       Synth Chapters (2021) - S01E01.webm             120 s: intro 0:10-0:40, credits 1:40-2:00
#       Synth Chapters (2021) - S01E01 - Extended.webm  130 s: the same, then a 10 s last chapter
#       Synth Chapters (2021) - S01E02.webm             120 s: intro 0:17-0:47, credits 1:40-2:00
#   <output>/synth-movies/Synth Movie (2023)/
#       Synth Movie (2023) - 1080p.webm, - 720p.webm    120 s: two versions of one movie, credits 1:40-2:00
#
# Mount <output>/synth-chapters and <output>/synth-movies read-only in every server at /media/synth-chapters and
# /media/synth-movies: the cassettes hold those paths.
#
# Usage: generate_synth_media.sh <output folder>
set -euo pipefail

readonly SHOW="Synth Chapters (2021)"
readonly MOVIE="Synth Movie (2023)"

if [[ $# -ne 1 ]]; then
    echo "usage: $(basename "$0") <output folder>" >&2
    exit 2
fi
command -v ffmpeg >/dev/null || { echo "ffmpeg not found" >&2; exit 1; }

readonly SEASON_DIR="$1/synth-chapters/${SHOW}/Season 01"
readonly MOVIE_DIR="$1/synth-movies/${MOVIE}"
mkdir -p "$SEASON_DIR" "$MOVIE_DIR"

WORK_DIR="$(mktemp -d)"
readonly WORK_DIR
trap 'rm -rf "$WORK_DIR"' EXIT

# encode OUT CHAPTER...   (CHAPTER = "title|start second|end second|picture")
encode() {
    local out="$1"
    shift
    if [[ -f "$out" ]]; then
        echo "exists: $out"
        return
    fi
    local meta="${WORK_DIR}/chapters.txt"
    local partial="${WORK_DIR}/partial.webm"
    local -a inputs=()
    local pads="" chapter title start end picture source tone
    local count=0
    # The title tag keeps two files with the same chapters from being the same file.
    printf ';FFMETADATA1\ntitle=%s\n' "$(basename "$out" .webm)" >"$meta"
    for chapter in "$@"; do
        IFS='|' read -r title start end picture <<<"$chapter"
        printf '[CHAPTER]\nTIMEBASE=1/1\nSTART=%d\nEND=%d\ntitle=%s\n' "$start" "$end" "$title" >>"$meta"
        case "$picture" in
            intro) source="smptebars=s=640x360:r=24" tone=880 ;;
            credits) source="color=c=0x202040:s=640x360:r=24" tone=220 ;;
            *) source="testsrc2=s=640x360:r=24" tone=440 ;;
        esac
        inputs+=(-f lavfi -i "${source}:d=$((end - start))")
        inputs+=(-f lavfi -i "sine=f=${tone}:sample_rate=48000:d=$((end - start))")
        pads+="[$((count * 2 + 1)):v][$((count * 2 + 2)):a]"
        count=$((count + 1))
    done
    ffmpeg -nostdin -hide_banner -loglevel error -y -f ffmetadata -i "$meta" "${inputs[@]}" \
        -filter_complex "${pads}concat=n=${count}:v=1:a=1[v][a]" -map "[v]" -map "[a]" \
        -map_metadata 0 -map_chapters 0 \
        -c:v libvpx-vp9 -b:v 300k -deadline realtime -cpu-used 8 -row-mt 1 -g 48 -c:a libopus -b:a 64k "$partial"
    # Moved in only when complete, so a server scan never sees a half-written file.
    mv "$partial" "$out"
    echo "wrote:  $out"
}

readonly EPISODE_1=("Chapter 1|0|10|story" "Intro|10|40|intro" "Chapter 2|40|100|story" "Credits|100|120|credits")
encode "${SEASON_DIR}/${SHOW} - S01E01.webm" "${EPISODE_1[@]}"
encode "${SEASON_DIR}/${SHOW} - S01E01 - Extended.webm" "${EPISODE_1[@]}" "Chapter 3|120|130|story"
encode "${SEASON_DIR}/${SHOW} - S01E02.webm" \
    "Chapter 1|0|17|story" "Intro|17|47|intro" "Chapter 2|47|100|story" "Credits|100|120|credits"
for version in 1080p 720p; do
    encode "${MOVIE_DIR}/${MOVIE} - ${version}.webm" \
        "Opening|0|30|story" "Story|30|100|story" "End Credits|100|120|credits"
done
