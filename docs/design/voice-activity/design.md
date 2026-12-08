# Voice activity for Plex subtitle auto-sync (#435)

Approved by the owner on 2026-12-08 ("do it ensure it works tho prove it live. make sure its as good or better than
plex this is mandatory"). Start here after a `/clear`; `plan.md` beside this file is the build plan.

## Why

Plex Pass users can turn on **Auto-Sync Subtitles**: Plex shifts an external SRT subtitle so it lines up with the
dialogue. It needs each video analysed first for voice activity (where people speak). Plex does that itself, slowly, on
the Plex machine, and fails on some files for good. Issue #435 asks the app to fill the gaps and to show in Library
Health how many files are missing it. The owner's bar: the app's results must be as good as Plex's or better.

## Goals

- A new job type, `voice`, beside `loudness`: the app's workers analyse each file and write the result into Plex the
  way Plex stores its own, so Plex's Auto-Sync works from it.
- Results identical to Plex's wherever the audio decodes the same, and never worse at aligning subtitles.
- Every file gets done, including the ones Plex gave up on.
- Library Health gets a Voice column per Plex library (done / missing); Emby and Jellyfin show "not applicable".
- Same job machinery as loudness: schedules, webhook follow-up after previews, Recently Added, the manual job modal,
  pause and cancel, results versions.

## Non-goals and anti-goals

- No Emby or Jellyfin support: neither has voice activity or subtitle auto-sync, nor anywhere to store it (Emby forum
  request since 2024-09 unanswered; Jellyfin discussion #11445 unanswered). Rewriting subtitle files on disk is ruled
  out: the app never writes under media paths except previews.
- No asking Plex to do the work (`PUT /library/metadata/{id}/voiceActivity`): proven to work, but it runs on the Plex
  machine and fails where Plex fails (below).
- Anti-goal: data that differs from Plex's where the input is the same, or anything that makes Plex re-analyse or
  distrust a file.

## How Plex does it (measured on a production Plex server, Plex 1.43.6.11212, and in `plexinc/pms-docker:1.43.6.11212-fa660d0cd`)

- **Model:** Silero VAD v4, `silero_vad.onnx`, 1,807,522 bytes, sha256
  `a35ebf52fd3ce5f1469b2a36158dba761bc47b973ea3382b3186ca15b1f5af28`, MIT. Identical to upstream
  `https://github.com/snakers4/silero-vad/raw/v4.0/files/silero_vad.onnx`.
- **Audio:** Plex Transcoder writes one track as 8 kHz mono FLAC with
  `aresample=async=1:ochl='mono':rematrix_maxval=0.000000dB:first_pts=0:min_hard_comp=0.01:osr=8000`
  (`-analyzeduration 20000000 -probesize 20000000`).
- **Track:** Plex logs "Selecting best audio stream for part ID N (language: en)": the first audio track in the owner
  account's language (`accounts.default_audio_language`, id 1), else the first audio track. Plex's support page says
  "first track"; that is wrong (14 of 14 multi-language files followed the language rule, e.g. Japanese first,
  English second → English analysed).
- **Detector:** `Plex Media Scanner --voice-activity-detection --print-voice-activity --files <flac>` prints
  `{"timestamps":[{"start":"mm:ss","end":"mm:ss"}]}`. Reproduced exactly (0 seconds different on 4 episodes, ~2 h) by
  Silero's `get_speech_timestamps` logic: 512-sample windows at 8000 Hz, LSTM state carried across windows, speech
  starts at probability >= 0.5, ends after the probability stays below 0.35 for 64 ms (512 samples), no minimum speech
  length, no padding; segment start and end in samples are floored to whole seconds; second `s` is speech when
  `start <= s < end`. A segment still open at the end runs to the last full window.
- **Stored result:** `com.plexapp.plugins.library.blobs.db`, table `blobs`
  (`id, blob, linked_type, linked_id, linked_guid, created_at, blob_type`), one row per part: `blob_type=8`,
  `linked_type='media_part'`, `linked_id=<media_parts.id>`, `linked_guid NULL`, `created_at` unix seconds (integer).
  Unique index on `(linked_type, linked_id, blob_type)`. No triggers on `blobs` or `media_parts`.
  The blob is `gzip(level 6, mtime 0)` of ASCII `0`/`1`, 25 characters per second, `floor(duration_ms / 1000)` seconds
  (`media_items.duration`). Python's `gzip.compress(text, compresslevel=6, mtime=0)` reproduces Plex's bytes exactly
  (6 of 6 blobs).
- **Done mark:** `"pv:voiceActivityDetectionVersion":"2"` in `media_parts.extra_data` (JSON form with the `url` mirror,
  written with `encode_extra_data`). Plex's butler re-selects parts where it is missing or lower. Plex also keeps
  `pv:vadErrorCount` there; it counts failures and is reset to `"0"` on success.
- **API:** `hasVoiceActivity="1"` on the `Media` element follows the blob (a part with the mark but no blob reads `0`);
  external SRT `Stream`s get `canAutoSync="1"`.
- **Sync:** Plex Web sends `autoAdjustSubtitle=1` with the transcode request; Plex fetches
  `/library/streams/{id}?autoAdjustSubtitle=1`, which returns the subtitle shifted. Plex caches the computed shift per
  subtitle and account in `media_stream_settings.extra_data`
  (`at:autoOffset` in ms, `at:autoOffsetResultCode`, `at:autoOffsetVersion` = 4) and reuses it, so a changed blob does
  not change the shift until that cache row is gone.

## Evidence that the app's results are as good or better

- **Exact on identical audio:** see Detector above.
- **32 random files from a production library, 8 codecs:** AAC 5/5, DTS 5/5, FLAC and stereo AC3 exact once the track rule is applied.
  Dolby (AC3 5.1, EAC3, TrueHD) differ on 0–3.9 % of seconds because Plex decodes Dolby with its own EAE decoder.
- **Dolby differences don't hurt sync:** against each file's own English subtitles, the app's and Plex's speech maps
  scored within ±0.01 F1 on 6 Dolby files (either way), and every simulated subtitle offset (21 per file, −30..+30 s)
  was recovered by both.
- **Live proof on a production server, 2026-12-08, one 124 min film with AC3 5.1:** Plex had failed on it 4 times.
  The app's data written → `hasVoiceActivity` 0→1, both SRTs `canAutoSync` 0→1, Plex shifted the external SRT by
  −0.5 s. App data moved +6 s / −4 s → Plex shifted +5.5 s / −4.5 s. Plex's own data for the same file (generated once a
  working subtitle was selected) was byte-identical to the app's, and gave the same three shifts.
- **Where Plex fails and the app doesn't:** all 744 files on that server without voice data carry `pv:vadErrorCount`. Plex's
  detection starts a transcode that includes the account's selected subtitle; when that subtitle is broken (a
  downloaded subtitle that returns 404), the transcode and the detection fail, forever. The app reads only the audio.
- **Cost:** about 4 s to extract and 6 s to detect per 22-minute episode on one CPU thread. No GPU needed.

## Facts measured before build (T0, production server, 2026-12-08, read-only)

- `blobs.db` schema, verbatim:
  ```sql
  CREATE TABLE 'blobs' ('id' INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL, 'blob' blob, 'linked_type' varchar(255), 'linked_id' integer, 'linked_guid' varchar(255), 'created_at' dt_integer(8), 'blob_type' integer)
  CREATE INDEX 'index_blobs_on_linked_type' ON 'blobs' ('linked_type')
  CREATE UNIQUE INDEX 'index_blobs_on_linked_type_linked_id_and_blob_type' ON 'blobs' ('linked_type', 'linked_id', 'blob_type')
  CREATE UNIQUE INDEX 'index_blobs_on_linked_type_linked_guid_and_blob_type' ON 'blobs' ('linked_type', 'linked_guid', 'blob_type')
  ```
  `blobs.db` also holds copies of other library tables (with ICU FTS triggers on those); none on `blobs`.
- Audio language codes are BCP 47 style: `en` 168,094, `en-US` 15,235, empty 4,684, `ja`, `de`, `ko`, `fr`, `es`,
  `ja-JP`, `pt-BR`, `es-419`, `zh`, `zxx` (no language). Account 1 `default_audio_language` = `en`.
- `blobs.db` is in WAL mode, its `-shm` exists (32 KiB) and Plex holds 5 open handles to it while running.
- Parts with the mark but no blob: 1. Blobs without the mark: 0.
- The proven extraction's FLAC is `s32` with 24 significant bits.
- Plex's own log for the forced run: "We're going to try to auto-select an audio stream for account 1" /
  "Selecting best audio stream for part ID N (language: en)".

## Decisions

- Job kind `voice`, CPU workers, built like `loudness` (`loudness/job.py`, `loudness/guard.py`, `loudness/plex_db.py`).
- Writes go through the existing local Plex database and Plex database node paths; the node gains capability
  `voice_v1` and a version bump.
- Plex only. Default off, per server and per library like loudness.
- When the app writes or replaces a part's voice data it clears Plex's cached `at:autoOffset*` for that part's subtitle
  streams, so Plex recomputes the shift from the new data.
- Track: owner account's explicitly selected audio stream for the part if set (unverified, no such part on the test server), else
  the language rule above.
- Model shipped in the image from the upstream v4.0 URL, pinned by sha256 like the credits OCR models.
