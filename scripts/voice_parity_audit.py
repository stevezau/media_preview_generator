#!/usr/bin/env python3
"""Compare this app's voice activity with the data Plex wrote for the same parts. Read-only.

For each part that has a Plex voice activity blob, this decodes Plex's per-second speech map, picks the audio track the
way Plex does, analyses it with this app's detector, and prints one line per part:

    part|codec|channels|seconds|differing|pct|length_gap

``seconds`` are the seconds both maps cover. ``length_gap`` is Plex's map length minus this app's: Plex sizes its map to
the decoded audio, which can end a little before the file does, and some of its maps run on past the end of the file.
Neither changes the seconds the file has, so neither counts as differing.

then a summary by codec. Both Plex databases are opened read-only (``mode=ro``) and are never written.

    python3 scripts/voice_parity_audit.py --plex-config "/plex/Library/Application Support/Plex Media Server" \\
        --map /data=/media --sample 100 --seed 1

Exit status 1 when any part with a non-Dolby track (AAC, DTS, FLAC, stereo AC3 and anything else Plex decodes with
FFmpeg) differs by one second or more. Dolby tracks (AC3 with more than two channels, EAC3, TrueHD) are reported but
don't count: Plex decodes them with its own decoder.
"""

from __future__ import annotations

import argparse
import os
import random
import sqlite3
import sys
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from urllib.parse import quote

CHUNK = 500
# AC3 with more than this many channels is Dolby. Stereo AC3 decodes the same in Plex and FFmpeg.
_STEREO = 2
_DOLBY_CODECS = frozenset({"eac3", "truehd", "mlp"})

Analyzer = Callable[[str, int, int], list[bool]]


@dataclass(frozen=True)
class Row:
    """One compared part."""

    part_id: int
    codec: str
    channels: int | None
    seconds: int
    differing: int
    length_gap: int = 0

    @property
    def pct(self) -> float:
        return 100.0 * self.differing / self.seconds if self.seconds else 0.0

    @property
    def dolby(self) -> bool:
        return is_dolby(self.codec, self.channels)

    def line(self) -> str:
        channels = "" if self.channels is None else str(self.channels)
        return (
            f"{self.part_id}|{self.codec}|{channels}|{self.seconds}|{self.differing}|{self.pct:.2f}|{self.length_gap}"
        )


def is_dolby(codec: str, channels: int | None) -> bool:
    """Whether Plex decodes this track with its own Dolby decoder, so a difference is expected."""
    codec = codec.lower()
    if codec in _DOLBY_CODECS:
        return True
    return codec == "ac3" and (channels is None or channels > _STEREO)


def open_readonly(location: str) -> sqlite3.Connection:
    """Open a SQLite database read-only.

    Args:
        location: A file path, or a ``file:`` URI that already says ``mode=ro``.

    Raises:
        ValueError: A URI that doesn't ask for read-only.
    """
    if location.startswith("file:"):
        if "mode=ro" not in location:
            raise ValueError(f"{location!r} must include mode=ro")
        return sqlite3.connect(location, uri=True)
    return sqlite3.connect(f"file:{quote(os.path.abspath(location))}?mode=ro", uri=True)


def database_paths(plex_config: str) -> tuple[str, str]:
    """The library and blobs database locations under a Plex config folder (a path or a ``file:`` URI folder)."""
    base = os.path.join(plex_config, "Plug-in Support", "Databases")
    return (
        os.path.join(base, "com.plexapp.plugins.library.db"),
        os.path.join(base, "com.plexapp.plugins.library.blobs.db"),
    )


def parse_maps(values: Iterable[str]) -> list[tuple[str, str]]:
    """``PLEX=LOCAL`` prefixes, longest Plex prefix first.

    Raises:
        ValueError: An entry without ``=``.
    """
    pairs = []
    for value in values:
        plex, sep, local = value.partition("=")
        if not sep or not plex:
            raise ValueError(f"--map expects PLEX=LOCAL, got {value!r}")
        pairs.append((plex.rstrip("/"), local.rstrip("/")))
    return sorted(pairs, key=lambda pair: len(pair[0]), reverse=True)


def map_path(path: str, maps: Sequence[tuple[str, str]]) -> str:
    """The path as this machine sees it: the first matching Plex prefix swapped for its local one."""
    for plex, local in maps:
        if path == plex or path.startswith(plex + "/"):
            return local + path[len(plex) :]
    return path


def count_differing(plex_bits: Sequence[bool], ours: Sequence[bool]) -> int:
    """Seconds both maps cover where they disagree."""
    return sum(1 for plex_bit, our_bit in zip(plex_bits, ours, strict=False) if plex_bit != our_bit)


def summarize(rows: Iterable[Row]) -> list[tuple[str, int, int, int, float]]:
    """Per codec: ``(codec, parts, seconds, differing, pct)``, sorted by codec."""
    totals: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    for row in rows:
        entry = totals[row.codec]
        entry[0] += 1
        entry[1] += row.seconds
        entry[2] += row.differing
    return [
        (codec, parts, seconds, differing, 100.0 * differing / seconds if seconds else 0.0)
        for codec, (parts, seconds, differing) in sorted(totals.items())
    ]


def exit_code(rows: Iterable[Row]) -> int:
    """1 when any non-Dolby part differs by one second or more, else 0."""
    return int(any(not row.dolby and row.differing >= 1 for row in rows))


def compare_part(part, plex_blob: bytes, channels: int | None, codec: str, track_index: int, path: str, analyze) -> Row:
    """Analyse one part's chosen track and compare it with Plex's blob."""
    from media_preview_generator.voice import blob as voice_blob

    plex_bits = voice_blob.decode(plex_blob)
    ours = analyze(path, track_index, voice_blob.seconds_for(part.duration_ms or 0))
    return Row(
        part.part_id,
        codec,
        channels,
        min(len(plex_bits), len(ours)),
        count_differing(plex_bits, ours),
        len(plex_bits) - len(ours),
    )


def failed_part_ids(lib: sqlite3.Connection, blobs: sqlite3.Connection) -> list[int]:
    """Parts Plex counted a failure for (``pv:vadErrorCount``) that have no blob."""
    from media_preview_generator.markers.publishers.plex_db import decode_extra_data
    from media_preview_generator.voice.plex_db import ERROR_FIELD

    have = {row[0] for row in blobs.execute(*_blob_query("linked_id"))}
    found = []
    for part_id, extra in lib.execute("SELECT id, extra_data FROM media_parts WHERE deleted_at IS NULL ORDER BY id"):
        if part_id in have or not extra or ERROR_FIELD not in extra:
            continue
        try:
            fields, _ = decode_extra_data(extra)
        except Exception:  # noqa: BLE001 - an unreadable row is just not listed
            continue
        if ERROR_FIELD in fields:
            found.append(part_id)
    return found


def _blob_query(columns: str) -> tuple[str, tuple]:
    from media_preview_generator.voice import blob as voice_blob

    return (
        f"SELECT {columns} FROM blobs WHERE linked_type = ? AND blob_type = ? ORDER BY linked_id",  # noqa: S608
        (voice_blob.LINKED_TYPE, voice_blob.BLOB_TYPE),
    )


def choose_part_ids(
    blob_ids: Sequence[int], *, wanted: Sequence[int], sample: int | None, seed: int | None
) -> list[int]:
    """Which parts to compare: the ones asked for, else a seeded sample of the parts with a blob, else all of them."""
    if wanted:
        have = set(blob_ids)
        return [part_id for part_id in wanted if part_id in have]
    ids = sorted(blob_ids)
    if sample is not None and sample < len(ids):
        return sorted(random.Random(seed).sample(ids, sample))
    return ids


def _channels(lib: sqlite3.Connection, stream_id: int) -> int | None:
    row = lib.execute("SELECT channels FROM media_streams WHERE id = ?", (stream_id,)).fetchone()
    return row[0] if row else None


def audit(
    lib: sqlite3.Connection,
    blobs: sqlite3.Connection,
    part_ids: Sequence[int],
    analyze: Analyzer,
    maps: Sequence[tuple[str, str]],
    *,
    out=None,
    err=None,
) -> list[Row]:
    """Compare each part, printing a line per part to ``out`` and a line per part that couldn't be compared to ``err``."""
    from media_preview_generator.voice.plex_db import _parts
    from media_preview_generator.voice.tracks import choose_track

    out = out or sys.stdout
    err = err or sys.stderr
    rows: list[Row] = []
    for start in range(0, len(part_ids), CHUNK):
        chunk = list(part_ids[start : start + CHUNK])
        marks = ",".join("?" * len(chunk))
        for part in _parts(lib, f"mp.id IN ({marks})", chunk):
            chosen = choose_track(
                part.tracks, selected_stream_id=part.selected_stream_id, default_language=part.default_language
            )
            row = blobs.execute(
                "SELECT blob FROM blobs WHERE linked_type = ? AND blob_type = ? AND linked_id = ?",
                (*_blob_query("blob")[1], part.part_id),
            ).fetchone()
            if chosen is None or row is None or row[0] is None:
                print(f"{part.part_id}|skipped|no audio track or no blob", file=err)
                continue
            track = chosen[0]
            try:
                result = compare_part(
                    part,
                    bytes(row[0]),
                    _channels(lib, track.stream_id),
                    track.codec,
                    track.index,
                    map_path(part.file, maps),
                    analyze,
                )
            except Exception as exc:  # noqa: BLE001 - one bad file never stops the audit
                print(f"{part.part_id}|error|{type(exc).__name__}: {exc}", file=err)
                continue
            rows.append(result)
            print(result.line(), file=out)
    return rows


def print_summary(rows: Sequence[Row], out=None) -> None:
    """The per-codec totals, then the verdict line."""
    out = out or sys.stdout
    print("\ncodec|parts|seconds|differing|pct", file=out)
    for codec, parts, seconds, differing, pct in summarize(rows):
        print(f"{codec}|{parts}|{seconds}|{differing}|{pct:.2f}", file=out)
    bad = sum(1 for row in rows if not row.dolby and row.differing >= 1)
    print(f"\n{len(rows)} parts compared, {bad} non-Dolby parts differ", file=out)


def _default_analyzer(ffmpeg: str, nice_level: int) -> Analyzer:
    from media_preview_generator.voice import analyze

    def run(path: str, stream_index: int, n_seconds: int) -> list[bool]:
        return analyze.run(
            ffmpeg,
            path,
            stream_index,
            n_seconds,
            nice_level=nice_level,
            timeout_s=analyze.timeout_for(n_seconds * 1000),
        )

    return run


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Compare this app's voice activity with Plex's, read-only.")
    parser.add_argument("--plex-config", required=True, help="Plex Media Server config folder, as seen from here")
    parser.add_argument("--map", action="append", default=[], metavar="PLEX=LOCAL", help="path prefix swap, repeatable")
    parser.add_argument("--sample", type=int, help="compare this many random parts that have a Plex blob")
    parser.add_argument("--seed", type=int, help="seed for --sample, to repeat a sample")
    parser.add_argument("--part-id", type=int, action="append", default=[], help="compare this part, repeatable")
    parser.add_argument("--ffmpeg", default="ffmpeg", help="ffmpeg to extract audio with")
    parser.add_argument(
        "--failed", action="store_true", help="list parts with a Plex error count and no blob, then exit"
    )
    return parser


def main(argv: Sequence[str] | None = None, *, analyze: Analyzer | None = None) -> int:
    args = build_parser().parse_args(argv)
    lib_path, blobs_path = database_paths(args.plex_config)
    lib, blobs = open_readonly(lib_path), open_readonly(blobs_path)
    try:
        if args.failed:
            for part_id in failed_part_ids(lib, blobs):
                print(part_id)
            return 0
        sql, params = _blob_query("linked_id")
        blob_ids = [row[0] for row in blobs.execute(sql, params)]
        part_ids = choose_part_ids(blob_ids, wanted=args.part_id, sample=args.sample, seed=args.seed)
        rows = audit(lib, blobs, part_ids, analyze or _default_analyzer(args.ffmpeg, 0), parse_maps(args.map))
        print_summary(rows)
        return exit_code(rows)
    finally:
        lib.close()
        blobs.close()


if __name__ == "__main__":
    sys.exit(main())
