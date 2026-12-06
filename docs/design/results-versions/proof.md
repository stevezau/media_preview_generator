# Results versions: lab proof

Run on 2026-12-06 (UTC) against the branch `stevezau/results-versions` at e6061e03, on throwaway containers named
`rvlab-*` (all removed afterwards). Short times below are UTC, `19:MM:SS`.

## Setup

- Lab Plex `plexinc/pms-docker:1.43.6.11212-fa660d0cd`, unclaimed (no Plex Pass), reached through the nginx
  token-stripping proxy from `docs/design/lab-servers.md`. Library: synthetic clips made with FFmpeg in a scratch folder
  (4 TV episodes of 100 s with three chapters each, 1 movie of 60 s), mounted `:ro`. Nothing under `/data*` was used.
- Base image: `docker build -t rvlab-base:1 .` in the worktree. Bumped image: `FROM rvlab-base:1` plus `sed` on the
  installed package: `PREVIEWS_VERSION`, `CHAPTER_THUMBNAILS_VERSION`, `LOUDNESS_VERSION` 1 to 2, `CREDITS_TEXT_VERSION`
  14 to 15, `SEASON_AUDIO_VERSION` 10 to 11, and a non-empty `improvement` for each feature. It replaced the base
  container on the same `/config` volume.
- The app was configured through its API: Plex server, Intro & Credits on the TV library, loudness on both libraries,
  chapter thumbnails on. `GET /api/results-versions` before the swap: all four features `offer: null`.

## Results

### 1. Image built, lab Plex running: PASS

`docker build` finished; `rvlab-plex` answers `/identity` (`claimed="0"`, version 1.43.6.11212). The app connected
(`POST /api/servers/test-connection` returned `Connected`) and listed both libraries.

### 2. Baseline results: PASS for previews, chapters, Intro & Credits; loudness partial (lab limit)

Previews (4 BIFs), chapter manifests (`profile.version` 1), Intro & Credits answers (`credits_text` 14,
`season_audio` 3010 for each of 3 episodes), and 4 rows in `loudness.db` `measured_streams` at `results_version` 1.
One marker pair on S01E01 was locked through `POST /api/markers/item/markers` (intro 0:02 to 0:14, credits 1:20 to 1:40).
Raw baseline listing is the "before" side of every diff below.

Lab limit: an unclaimed Plex never reports `canNormalizeLoudness="1"`, so every loudness job ends
`loudness_waiting` ("Plex hasn't turned on loudness for audio track 1"). The app still measures a file once and records
it in `loudness.db`; later jobs stop at that check before measuring. The loudness checks below prove what that allows
and nothing more. A claimed Plex is needed for a clean loudness job.

### 3. Bump and swap: PASS

```
$ docker exec rvlab-app python3 -c "...registry.current_version(k)..."   # bumped image
{'previews': (2,), 'chapter_thumbnails': (2,), 'intro_credits': (15, 3011), 'loudness': (2,)}
```

Snapshot of every output (BIF mtimes, chapter manifests, `markers.db` answers, `loudness.db`) right after the swap was
identical to the baseline snapshot (`diff` printed nothing).

### 4. A normal job of each feature redoes nothing: PARTIAL (one bug, one lab limit)

Previews, normal job over all 4 items, FFmpeg not started (no "starting FFmpeg" line), BIF mtimes unchanged:
`19:06:49 / 19:06:08 / 19:06:47 / 19:06:46` before and after. Chapter manifests: the first normal job after the bump
rewrote them at `version: 2`, but that was Plex's doing: I had run Plex's own analyze on the items after the chapters
were made, and a second analyze (before the next job) caused the same rewrite on the bumped image. So I put the three
manifests back to `"version":1` (mtime reset) with Plex left alone, ran a normal previews job, and `diff` of the
snapshots printed nothing: manifests stayed `version 1`, BIFs unchanged. (The manifest edit was made by hand on the
lab volume.)

Intro & Credits, normal job over 3 episodes: credit text was not read again (`Checking credit text... none found (saved
2026-12-06)`, `credits_text` still 14), BUT season audio was read again on S01E02 and S01E03:

```
Lab Show S01E03 · Reading season audio on the CPU…
Lab Show S01E03 · Season audio: no match (0 s)
-Lab Show - S01E02.mp4 season_audio  3010          +Lab Show - S01E02.mp4 season_audio  3011
```

BUG, see "Bugs found" below. S01E01 (both types locked) was not read (`Checking season audio... saved 2026-12-06`).

Loudness, normal job: `loudness.db` rows identical (4 rows at version 1, same `recorded_at`); the job ended
`loudness_waiting` before measuring anything (lab limit above).

### 5. The bell card lists the pending features: PASS

```
$ GET /api/system/notifications   (id "results_versions", title "This update improves results")
Previews: sharper thumbnails. Previews made before 6 Dec 2026 use an earlier version.      [Redo them] [Keep]
Chapter thumbnails: cleaner chapter images. Chapter thumbnails made before 6 Dec 2026 ... [Redo them] [Keep]
Intro & Credits: better credits detection. 2 files were read by an earlier version ...    [Redo them] [Keep]
Loudness analysis: more exact loudness readings. 4 audio tracks were analysed ...         [Redo them] [Keep]
```

Screenshot: `proof-card.png` (Playwright, real backend). The four settings lines showed on the Settings page.
Counts match a direct sqlite count: Intro & Credits 2 = 3 files with a stale `credits_text`/`season_audio` answer minus
1 file with both types locked; loudness 4 = `select count(*) from measured_streams where results_version<2`.

A new file (S01E04) added after the bump was made with the new versions: `credits_text 15`, `season_audio 3011`,
chapter manifest `version 2`, loudness row at `results_version 2`, and the card's counts did not include it.

### 6. Redo and Keep: PASS (Intro & Credits, previews, chapters), PARTIAL (loudness)

- `POST /api/results-versions/previews/redo` returned `{"job_ids":[...]}` and the job config carried
  `redo_older: ['previews']`. The job logged `Redoing an older preview: ...` for the 3 older episodes and the movie; their
  BIFs went from `19:06:4x` to `19:24:32..34`. The new S01E04 BIF (`19:23:19`) and every chapter manifest (`version 1`)
  were not touched. `offer` became `redo`, `show` became false, and the card lost the Previews section after the job
  ended clean.
- `POST .../chapter_thumbnails/keep` changed nothing on disk; the Settings line stayed; the card dropped the section.
  Clicking Redo on that Settings line (Playwright) started a `chapter_thumbnails` job: manifests for the 3 older episodes
  went to `version 2` and new image files; BIFs and S01E04's chapter files were unchanged; the line was gone afterwards.
  Plex's own chapter images were not exercised in this lab; that claim is covered by unit tests only.
- `POST .../intro_credits/redo`: `Reading credit text on the CPU` for S01E02 and S01E03 only; `credits_text` 14 to 15
  for exactly those two files in `markers.db`. S01E01 (locked intro and credits) and S01E04 (current) rows and run
  times were identical before and after. The count went 2 to 0 and the line was gone.
- `POST .../loudness/redo`: the 4 older rows went to `results_version 2` (new `recorded_at`); S01E04's row was not
  re-measured; count 4 to 0 and the line was gone. The job itself stays `loudness_waiting` on the unclaimed Plex (lab
  limit), so I cancelled its retry chain.

### 7. Fresh install of the bumped image: PASS

New empty `/config`, bumped image: `GET /api/results-versions` gave `offer: null`, `show: false` for all four features,
the notifications list held only the unrelated `vulkan_software_fallback` card, and `settings.json` recorded
`seen` = the bumped versions for every feature with `offer: null`.

## Not covered

Emby and Jellyfin sidecar `results_version` (both need their plugin to publish; left to unit tests), a Redo cancelled
mid-way, Inspector Regenerate preview and Re-detect, worker nodes.

## Bugs found

1. A normal Intro & Credits job re-reads season audio after `SEASON_AUDIO_VERSION` is bumped.
   - Command: the same normal `POST /api/markers/jobs` over the TV library on the bumped image.
   - Expected: stale season-audio answers are held until Redo (design: normal runs never redo for a version reason);
     the job log shows no `Reading season audio` line and `season_audio` stays 3010.
   - Actual: S01E02 and S01E03 logged `Reading season audio on the CPU...`, `season_audio` went 3010 to 3011 and
     `detector_runs.run_at` changed. Credit text (`CREDITS_TEXT_VERSION`) was held correctly.
   - Cause seen in code: `markers/audio/season.py` `_signature` hashes `SEASON_AUDIO_VERSION` into the signature
     (`json.dumps([SEASON_AUDIO_VERSION, items])`), so the detector's own `season_audio_due` is true after any bump, and
     `_detector_pending` asks again for a file decided by chapters alone. The Redo for season audio therefore has
     nothing left to redo for such files, and the offer's count understates the work. Credit text and the
     version-hold in `_answer_counts_as_current` are not involved.
   - Fixed in b5dee7a4: a season-audio run by an earlier version over the same season files counts as current until a
     redo (`season_audio_due`). `tests/markers/audio/test_season.py::...::test_either_version_bumped_alone_makes_the_answer_due`
     now asserts a normal run isn't due after a bump; it fails on the code before the fix and passes after.
