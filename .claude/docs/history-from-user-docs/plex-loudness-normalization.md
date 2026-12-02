# Plex loudness page: internals removed from the user docs

Source: docs/plex-loudness-normalization.md, headings "What it runs" and the Setup Health and Turning it on
paragraphs. Removed in the writing cleanup because they are internals (field names, FFmpeg flags, database
checks) the reader cannot act on. Moved verbatim.

## Turning it on (verification paragraph)

The app compares Plex's live identity with the mounted config, checks the database schema and WAL mode, and
matches the file's size and Plex bundle hash before analysis. Inside the write transaction it checks the file and
stream snapshot again. A changed source is left unwritten and checked again later.

## What it runs


For every audio track that Plex has no loudness for yet, the app uses the loudnorm filter observed in Plex Media Server
1.43.4:

```
ffmpeg -reinit_filter 0 -i FILE -map 0:TRACK -af loudnorm=I=-16:TP=-1:LRA=9:print_format=json -f null -
```

and stores loudnorm's measurements in the track's `extra_data`, under the names Plex uses: `ln:loudness`, `ln:peak`,
`ln:lra`, `ln:threshold`, `ln:gainOffset` and `ln:loudnessAnalysisVersion`. The values are the ones loudnorm prints,
as Plex stores them, and the rest of the track's data is kept. Decoding audio gains nothing from a GPU, so the
analysis runs only in CPU worker groups. Its FFmpeg runs at the "Loudness analysis nice level" setting (default 10), so when
the CPU is busy, preview and Intro & Credits FFmpeg get most of it. The entire audio track is measured; the source media is never rewritten.
Silent tracks and audio too short for an integrated measurement use Plex's observed `-inf` loudness and `inf` gain
values, with the remaining fields validated. Invalid or incomplete reports are not stored.

`-reinit_filter 0` keeps one filter graph for the whole track. Without it, a change mid-track (even just AC3 downmix
metadata) restarts loudnorm, and its last report covers only the tail. If the track's audio format really changes, the
track is measured again with `-drop_changed 1`, and the result is stored only when FFmpeg dropped at most 10 frames of
the new format. Older releases stored `-inf` for some of these tracks, so a track holding `-inf` is measured once more
when the app reaches its Plex database directly (not through a Plex database node).

Once every original indexed audio track of a movie or episode (across its live versions) has loudness, the app also marks the item itself, as
Plex does: `ln:loudnessAnalysisVersion` in the item's `extra_data` (`metadata_items`). Plex checks that mark, not the
tracks, before it analyses an item, so without it Plex would analyse the item again. Only that field is written; Plex's
title-search triggers on the table don't fire on it, and the app refuses to write if a trigger could.

EAC3 (Dolby Digital Plus) tracks are the one exception. Plex decodes them with its own Dolby decoder, which only runs
inside Plex and applies no dynamic range compression, so the app adds `-drc_scale 0` for them. FFmpeg and Plex use
different decoder builds, so measurements need not be identical for every codec or source.

Tracks Plex (or an earlier job) already analysed are skipped: a file whose tracks and item are all done never reaches
a worker, and one whose tracks are done but whose item isn't marked yet is only marked.
The same file listed twice in Plex is analysed once and written to both.
Tracks FFmpeg can't decode (for example AV3A "Audio Vivid"), and tracks whose audio format changes for too long to
measure, are skipped, remembered, and don't count as to do in Library Health.
Existing partial or unrecognised loudness metadata is also preserved. Such a track reports a failure with advice to
run Plex's native analysis, instead of overwriting data the app cannot verify.


## Undoing it (journal internals)

Before committing each write, the app saves an undo record in `loudness-writes.jsonl` in its config folder. The
record identifies the exact Plex database file and audio source as well as the track's (or item's) data before and
after. If this initial record cannot be saved, the database write is rolled back. After committing, the app adds a
confirmation to the journal. Undo only replays confirmed writes: a crash or rollback cannot make it undo a later
native Plex result. If saving the confirmation fails, the database write remains and the app warns; keep the journal
for recovery, because that unconfirmed record will not be replayed automatically.
