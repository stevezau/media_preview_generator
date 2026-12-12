# Results versions: redo older results only when the user says so

Approved by the owner on 2026-12-07 ("build it.. test it prove it").

## Why

An upgrade that improves how a feature works makes the app redo files on its own. Intro & Credits does this today:
every bump of a reader version (`markers/versions.py`) makes the next Intro & Credits job read every file again, which
can keep a large library busy for a night or two. Users who just upgraded don't expect that and can't stop it. The owner
wants every job type to work the same way: after an upgrade nothing already done is redone, and the app offers to redo
the older results, with a choice.

## Goals

- After an upgrade, no feature redoes a finished file because the app's code changed. New files and files that changed
  on disk always use the new code.
- When a release improves a feature's results, one card in the notification bell offers, per feature, **Redo them**
  (start a job that redoes only the older results) or **Keep**.
- The choice stays reachable after the card is gone: each feature's settings page shows how many results (or which
  results) are older, with a **Redo** button, while any are older.
- **Check again** on a single file in the Inspector always uses the newest code.
- One mechanism for all job types: previews, Intro & Credits, loudness analysis, chapter thumbnails.

## Non-goals

- No change to what counts as "changed on disk" (size/mtime/fingerprint rules stay).
- No release-notes text in the card beyond one line per feature.
- No per-library choice in the card (Redo covers every library the feature is turned on for; the settings line and the
  Dashboard's own jobs cover finer choices).

## Anti-goals

- A card or redo that appears on an upgrade that didn't change a feature's results.
- Redoing a result the user edited or locked (Intro & Credits locked markers), or one made by Plex itself (Plex's own
  chapter images, Plex's own loudness analysis).
- Losing the improvement silently: a user who ignores the card must still be able to find and run the redo later.

## Facts from the code (origin/dev 2db050d5)

- Only Intro & Credits redoes work on a version change. Previews, loudness analysis and chapter thumbnails redo a file
  only when its source changed, its output is missing, or a force flag is set.
- Intro & Credits stores each answer's version per file and re-asks any answer from another version on every normal run
  (`pipeline.py` `_stale_evidence` ~1567, `_answer_from_another_version` ~1587, `_detector_pending` ~1620-1652). The
  expensive ones are credit text (`CREDITS_TEXT_VERSION`, decode + OCR) and season audio (`SEASON_AUDIO_VERSION`,
  audio analysis). The cheap ones are server markers, online sources, chapters (API or file reads, seconds) and the
  decision rules (`DECIDE_RULES_VERSION`, re-decide from stored answers, no read).
- Previews: Plex bundles are content-addressed with no record of when or by which version they were made; Emby and
  Jellyfin outputs have a `.meta` sidecar (`output/journal.py`). There's no app-side table of generated previews.
  `force_generate` → `regenerate` bypasses the skip check (`multi_server.py` ~1989, ~2467).
- Chapter thumbnails run inside previews jobs; each item's `Chapters` folder has a manifest with a `profile` that
  includes `"version": 1` (`processing/chapters.py` ~228), and `regenerate` redoes them.
- Loudness: `ANALYSIS_VERSION = "0.02"` is written into Plex's database per stream, `has_analysis` requires it equal, and
  `_marked` refuses to touch an item whose stored version differs (`loudness/plex_db.py` ~138, ~296). So today a bump of
  `ANALYSIS_VERSION` would make the app refuse every item it analysed before. Loudness jobs have no force flag.
- Notifications (`web/notifications.py`, `static/js/notifications.js`) support one same-site link button plus Dismiss.
- `last_seen_version` and `_pending_migration_notice` (`upgrade.py`) show the one-shot notice pattern; settings schema is
  at 24.

## Approaches

1. **Per-feature results version + "redo older" jobs (chosen).** Each feature declares a results version that a
   developer bumps only when a release changes what the feature produces. Normal jobs never redo for a version
   reason. A job started with a `redo_older` option redoes exactly the results older than the current version. The
   card and the settings lines start those jobs. One mechanism, explicit, and dormant until someone bumps a version.
2. **Global approval flag per feature.** Normal jobs hold older results until the user approves; approval flips a
   setting and every later normal job redoes them. Simpler UI, but the redo then happens at an unknown later time
   inside unrelated jobs, and "Keep" vs "approved" state has to be tracked forever. Rejected.
3. **Spread automatic redos over many nights.** No choice, just less pain per night. The owner wants a choice. Rejected.

## Design

### Results versions registry

A new module (e.g. `media_preview_generator/results_versions.py`) lists the features and their current results version,
with one user-facing line describing the last improvement:

- `previews`: starts at 1.
- `chapter_thumbnails`: tied to the chapter manifest profile version (1 today).
- `loudness`: its own results version, separate from Plex's `ANALYSIS_VERSION` string, starting at 1.
- `intro_credits`: derived from the expensive marker readers (credit text and season audio versions). Cheap re-checks
  are not part of it.

Bumping a feature's version is the only thing a developer does to trigger the offer, plus updating its line.

### What "older" means per feature

- **Intro & Credits:** a file whose stored credit-text or season-audio answer has another version than the current one,
  excluding locked types. Exact, from the markers store; countable with one query.
- **Previews:** an output made before this install first ran the current previews results version. Settings record, per
  feature, the version last seen and when it was first seen (`since`). For Emby/Jellyfin the `.meta` sidecar also
  records the results version (new field) so it's exact; for Plex bundles the output file's mtime is compared with
  `since`. Counting older previews needs a library walk, so the card and settings say "made before <date>" without a
  number.
- **Chapter thumbnails:** the manifest's `profile.version` older than current (exact, it's already stored). Plex's own
  chapter images are never touched.
- **Loudness:** the app records its results version per analysed item (builder to choose: a column/table in the app's
  own database keyed like the existing loudness resume/silent tables, or a field it already writes). Items analysed by
  Plex itself are never redone. `_marked` must allow the app to replace its own older analysis during a redo job, and
  only then.

### Jobs

- Normal runs (schedules, webhooks, Recently added, Dashboard jobs without the option) never redo for a version reason.
  For Intro & Credits this means stale credit-text and season-audio answers are kept and used as they are; cheap
  re-checks stay automatic (owner's call accepted: they cost seconds and fix wrong markers).
- A `redo_older` job option (API + job config, carried through retries like `force_generate`) redoes exactly the older
  results, skipping up-to-date ones. It's available for previews (covers chapter thumbnails too), Intro & Credits and
  loudness jobs.
- Inspector **Check again** on one file behaves as `redo_older` for that file.

### Upgrade detection and settings

- A settings key (e.g. `results_versions`) holds per feature `{"seen": n, "since": iso_time, "offer": "pending" |
  "redo" | "keep"}`. At startup, a feature whose current version is greater than `seen` gets `seen` = current,
  `since` = now, `offer` = "pending".
- Migration to schema 25: existing installs get `seen` = current for previews, chapter thumbnails and loudness (nothing
  pending). For Intro & Credits, `offer` = "pending" when the markers store holds older expensive answers, so installs
  upgrading into this release (including the production server, mid re-read) get the choice instead of an automatic re-read. Fresh
  installs: everything current, nothing pending.

### The card

One notification in the bell while any feature's offer is pending:

```
This update improves results                                        x
  Intro & Credits: better credits detection. 4,812 files read earlier.
    [ Redo them ]  [ Keep ]
  Previews: <line>. Previews made before 7 Dec 2026.
    [ Redo them ]  [ Keep ]
```

- **Redo them** starts a `redo_older` job of that feature for every library it's on for, sets `offer` = "redo", and
  links to the Dashboard.
- **Keep** sets `offer` = "keep".
- The card goes away when no feature is pending. Dismissing the card with x is the same as Keep for every feature in it.
- Needs notifications to support several buttons per card that POST to same-site endpoints (CSRF/auth as the other
  notification endpoints).

### Settings lines

On each feature's settings page, while it has older results: one line ("4,812 files were read by an earlier version of
Intro & Credits." / "Previews made before 7 Dec 2026 use an earlier version.") with a **Redo** button that starts the
same job. Hidden when nothing is older.

## Constraints

- Writing rules in `.claude/rules/writing.md` for every user-facing string (no history words, no dashes, sentence case,
  glossary names).
- Settings schema change → `upgrade.py` migration and Architecture Review.
- Never write outside preview outputs; never touch Plex-made chapter images or Plex's own loudness analysis.
- Tests mock Plex/FFmpeg/filesystem per `.claude/rules/testing.md`.

## Decisions from the builder check (my calls, marked as such)

- **Loudness baseline (my call):** the app writes loudness in Plex's own format and version, so an app analysis can't be
  told from Plex's native one. The app records its own results version per analysed stream in its own database from
  this release on; only recorded streams can ever be "older". Streams analysed before this release, and every stream
  Plex analysed, are never redone. A later bump therefore offers only streams the app analysed after this release.
- **Scope per feature (my call):** `redo_older` takes the features to redo, e.g. `["chapter_thumbnails"]` or
  `["previews", "chapter_thumbnails"]`, so Redo for chapter thumbnails doesn't redo kept previews. The scope is carried
  through retries like `force_generate`.
- **Previews baseline (my call):** a `.meta` sidecar without the new field counts as version 1. A bump offers every
  preview made before `since` (Plex: output mtime; Emby/Jellyfin: sidecar version). Previews at the app's output path
  that Plex itself made are redone like ours; this is what `force_generate` already does.
- **Intro & Credits version (my call):** the registry holds the pair (credit-text version, season-audio version) and
  "seen" stores the pair; any difference makes the offer pending. A `redo_older` Intro & Credits job re-reads only the
  stale expensive answers; cheap detectors run exactly as on a normal run.
- **Worker nodes (my call):** nodes already must run the master's build (readiness version check), so they hold the
  same versions. The `redo_older` scope travels with the work wherever `force_generate` / `force` travels today.
- **Re-bump (my call):** a bump while an offer is "pending", "keep" or "redo" resets `since` and sets the offer back to
  "pending". **A failed or cancelled redo job (my call):** the offer stays "redo"; the settings line, which shows while
  any result is older, is the way back. The card doesn't return.

## Left to the builder

- Module and endpoint names, the exact settings key layout, where loudness records its results version.
- How the settings line is fetched (one small endpoint per feature or a shared one).
- Whether the Plex-bundle mtime check needs a small margin for clock skew on network storage.

## How it's proven

- Unit tests per feature for: normal run holds, `redo_older` redoes only older, locked/Plex-made results untouched.
- Migration tests for schema 25 (existing install with and without stale marker answers; fresh install).
- e2e: the card renders with two features, Redo starts jobs, Keep clears, settings line appears/disappears.
- Lab proof on a throwaway server: bump each feature's version in a lab build and show a normal job redoes nothing,
  the card appears, Redo redoes only the older files.
