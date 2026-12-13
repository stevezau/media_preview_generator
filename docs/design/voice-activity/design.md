# Voice activity for Plex subtitle auto-sync (#435)

Approved by the owner on 2026-12-08 ("do it ensure it works tho prove it live. make sure its as good or better than
plex this is mandatory").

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

- Job kind `voice`, CPU workers, built like `loudness` (`audio_jobs/runner.py`, `loudness/guard.py`, `loudness/plex_db.py`).
- Writes go through the existing local Plex database and Plex database node paths; the node gains capability
  `voice_v1` and a version bump.
- Plex only. Default off, per server and per library like loudness.
- When the app writes or replaces a part's voice data it clears Plex's cached `at:autoOffset*` for that part's subtitle
  streams, so Plex recomputes the shift from the new data.
- Track: owner account's explicitly selected audio stream for the part if set (unverified, no such part on the test server), else
  the language rule above.
- Model shipped in the image from the upstream v4.0 URL, pinned by sha256 like the credits OCR models.

## Built after the first release of the design

Each section points at the code on `dev`. Work still in an open pull request says so.

### Plex's own voice job (Setup Health, #531)

Plex's own detection keeps running next to this app and replaces this app's data. Measured live: Plex replaced this
app's voice data for newly added files 30 s to 6 min after the app wrote it. 16 files were replaced that way before
Plex's job was set to Never, and none in the 24 h after. So the owner decided Setup Health may turn Plex's job off
(an earlier version of this design left that out of scope).

- `servers/voice_readiness.py` builds the Plex voice activity section: four checks (databases and node, libraries,
  CPU workers, model) and, when `/:/prefs` is readable, the row for Plex's `GenerateVADBehavior`.
- `servers/plex_native_job_row.py` is the row's shape, shared with loudness. Fix actions: `set_plex_voice_never` (Plex's
  server-wide setting to Never, route `set_plex_voice_activity_never` in `web/routes/api_servers.py`) when no other
  library needs Plex's job, else `set_plex_voice_library_off` (the per-library `enableVoiceActivityGeneration` in this
  app's libraries only, route `set_plex_voice_library_activity_off`). Both ask for confirmation and are never
  part of a bulk fix. The fix shows only when voice activity can be stored, a library is chosen and a CPU worker group
  takes the job.

### Library Health "unavailable"

`library_health/plex.py` reads the set of parts with a voice blob once per server (`_read_voice_blobs`). When that
read fails (the database or node can't be read), the Voice cell is `CellState.UNAVAILABLE` with the reason, not 0 done.
`library_health.js` shows the reason in place of the counts. A part counts as done only with both the blob and the
current version mark (`_voice_done`).

### Dashboard speed and time left (#535)

`voice/job.py` `_progress` keeps the last 10 s of (wall clock, audio seconds) readings (`SPEED_WINDOW_S`). Speed is
the audio covered over that window, and needs a span of at least 2 s (`SPEED_MIN_SPAN_S`), else it is 0. The
time left is the unanalysed audio divided by the speed. After a pause the speed recovers within one window. The
backend sends `0.0x` for "not measured yet"; `app.js` shows that as a dash.

### Results versions: `voice.db`

`voice/written.py` records each blob this app writes with `registry.VOICE_VERSION` and its sha256, in
`<CONFIG_DIR>/voice.db`. Only a recorded part can be older. A `redo_older` job replaces a blob only while Plex still
holds the recorded sha256 (`plex_db.write_part(replace_own=...)`), so Plex's own data is never overwritten. A clean
redo ends with `forget_older`.

On `dev` the key is Plex's part hash alone, so two servers holding the same file share a record. PR #540
re-keys it per `(server_id, part_hash)` in a new table,
`written_by_server`. Old `written_parts` rows are copied once as server `""` (unattributed, since nothing says which
server wrote them) and the old table stays for a rolled-back release. A server looks up its own record, then `""`.
Forgetting acts on one server's rows only; `forget_older` and `count_older` cover every row. After that change,
update this section.

### Helper subprocess, pause and the death signal (#533, #534)

`voice/analyze.py` runs `voice/helper.py` as its own process (`python -m ...voice.helper`) so ONNX Runtime never
loads in the web app. The helper starts FFmpeg, feeds 8 kHz audio to the model and prints one JSON line of bits.
Exit 2 is an FFmpeg failure or audio much shorter than the length it is judged against (a truncated file); exit 3 is a
model problem. That length is the shorter of Plex's length and where the file's video and audio end, probed only when
the audio is short. Timeout is three times the file's length, between 10 min and 4 h; paused time doesn't count.

- Pause (#533): `analyze._run_helper` holds new starts during a pause and, for a running one, stops the helper's
  session with SIGSTOP through `markers/freeze.py` (`Freeze.hold`), then continues it on resume. Cancel and timeout
  kill the whole session, so FFmpeg goes too.
- Death signal (#534): `utils.dies_with_caller` starts the helper, and `utils.dies_with_parent` starts the helper's
  FFmpeg, behind `setpriv --pdeathsig KILL`. A web worker that gunicorn restarts no longer leaves a frozen FFmpeg
  behind. The signal fires when the starting thread ends, so it is used only for children that thread waits for.

### Node operation `voice.analyze`

`media_preview_generator/nodes/server/ops.py` `voice_analyze`, op `voice.analyze` (`OP_VOICE_ANALYZE`), runs `analyze.run` with the node's own FFmpeg on one track and returns the bits.
A job on a remote worker analyses on the node (`voice_run` in `nodes/remote_ops.py`); the Plex database writes stay on the app side.

### Retry and "Retried because"

Voice shares loudness's runner (`audio_jobs/runner.py`), so a file that can't be done yet (a server hasn't indexed
it as it is now, or the file wasn't found and missing-file retry is on) is retried in a hidden attempt under the
global retry settings. The attempt's `retry_reason` (`_retry_reason` in `audio_jobs/runner.py`) counts
`pending_by_server` (files per server they waited on) and `stale_paths` (retried files with no server named as
waiting, which in practice are files not found) and feeds the job dialog's "Retried N× because
..." line (`job_modal.js`).

### Fallback to another audio track (departs from Plex)

Plex analyses one track and, if it fails, the file fails for good. This app tries the next track when FFmpeg has no
decoder for the chosen one (`VoiceNoDecoder`, for example AV3A). `voice/tracks.py` `fallback_tracks` orders the others:
same language as the chosen track by index, then the rest by index. `VoiceContext.speech_map` logs each switch and
reuses a result across servers. The data then describes a different track than Plex would have picked; for a file Plex
can't analyse at all, that beats no data.

### Shared runner (PR #537, merged)

PR #537 moved the runner both kinds use out of `loudness/job.py` into `audio_jobs/` (`kind.py`, `runner.py`, plus
`chain`, `inputs`, `deleted_sources`) under public names. It was a pure move. Loudness records get the same
per-server keying in the loudness per-server PR.

### Evaluation against Plex

- **Dolby sync, 60 files:** mean F1 against each file's own English subtitles was 0.772 for this app and 0.774 for
  Plex. Offset recovery (simulated subtitle shifts) was identical on 59 of 60 files.
- **Blob length against Plex's listed duration, on a live server:** 0.3% of this app's blobs differ by a second or more
  (Plex later trimmed the listed duration), against 5.2% of Plex's own blobs.
