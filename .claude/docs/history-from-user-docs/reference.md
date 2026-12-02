# History moved out of docs/reference.md

Moved verbatim from `docs/reference.md` during the writing-rules rewrite. Each block names the heading it came from.

## From: Media Servers (Jellyfin plugin note, legacy flat keys)

Original lines 123-130.

````markdown
> **Runtime state, not persisted.** Whether Jellyfin's Media Preview Bridge plugin is installed
> is checked live and returned in the `/previews-readiness` payload. It isn't stored on the
> server entry.

**Legacy flat keys.** Top-level `plex_url`, `plex_token`, `plex_config_folder`, `selected_libraries`,
`path_mappings` and `exclude_paths` in `settings.json` are moved into the first Plex entry of
`media_servers[]` on first start. `GET /api/settings` still returns them, projected from that entry.
Write server settings through `/api/servers`.
````

## From: Processing Options > Worker groups (single-member echo)

Original lines 167-171.

````markdown

On a group with exactly one member, `GET` also echoes that member's `resource`, `device`, `count` and `job_types` at the
group level (read-only, kept for older clients). `PUT` accepts a group without `members` that carries those four
fields and treats it as one member. When `members` is present, a group-level field that disagrees with the only member
is rejected with `400`.
````

## From: Nodes (node record details)

Original lines 185-186.

````markdown
| `id` | Made by the app. Worker group members (`node`) and Plex servers (`markers.plex.agent.node_id`) use it. A record written into the file without one gets one when the app starts. |
| `node_uid` | The id the machine reported last; recorded by the app, never posted. Each request to a Plex database node names it, so another machine answering at that address refuses the request and writes nothing. |
````

## From: Per-GPU tuning (legacy fields row)

Original lines 228-228.

````markdown
| `enabled`, `workers` | | Legacy fields kept for compatibility. Groups control allocation. |
````

## From: Other Processing Settings (legacy keys intro, legacy rows)

Original lines 232-232.

````markdown
These are the top-level keys `POST /api/settings` accepts, besides `frame_reuse`, `markers` and the webhook keys described below. Other keys are ignored. The legacy Plex fields (`plex_url`, `plex_token`, `plex_name`, `plex_verify_ssl`, `plex_config_folder`, `media_path`, `plex_videos_path_mapping`, `plex_local_videos_path_mapping`, `path_mappings`) are written into the first Plex server instead.
````

## From: Other Processing Settings (cpu_threads and selected_libraries rows)

Original lines 236-236.

````markdown
| `cpu_threads` | none | `1` | Legacy CPU count. Once groups exist, posting it returns `409`; use the worker-groups API. |
````

## From: Other Processing Settings (selected_libraries row)

Original lines 247-247.

````markdown
| `selected_libraries` | Servers → Edit → Libraries | all | Legacy Plex library IDs. The per-server `libraries[].enabled` switches are the source of truth. |
````

## From: Frame Reuse Cache (example and alphabetical-order tip)

Original lines 300-302.

````markdown
### Frame Reuse Cache (frame_reuse)

When the same canonical file fires multiple webhooks within the cache TTL (e.g. Sonarr fires immediately, Plex's library.new follows 30 min later), this cache reuses the FFmpeg-extracted frames across siblings instead of re-running FFmpeg. The global `frame_reuse` setting controls it, under **Settings → Processing → Smart caching across servers**:
````

## From: Multi-disk libraries tip

Original lines 312-313.

````markdown
> [!TIP]
> **Multi-disk libraries (unraid shfs, mergerfs, JBOD):** pick **Random** as the Processing Order in **Start new job** or on a scheduled full-library scan. With alphabetical order, parallel workers tend to read sequential files from the same physical disk; shuffling spreads reads across disks so disk I/O stops being the bottleneck. Webhook jobs and Recently Added scans are unaffected — they touch too few files for ordering to matter.
````

## From: GPU fallback note

Original lines 315-320.

````markdown
> [!NOTE]
> When a GPU worker can't process a file (unsupported codec,
> hardware-accelerator error, driver crash), the file goes to another
> GPU that hasn't tried it. Once no GPU is left, the last worker retries
> on CPU in-place and the UI shows a warning badge with the reason.
> There is no separate fallback pool.
````

## From: Developer / harness-only variables

Original lines 354-362.

````markdown
### Developer / harness-only

Not for deployment. These override paths used in development and the accuracy harness, and are never migrated into
`settings.json`:

| Variable | Default | Description |
|----------|---------|-------------|
| `MEDIA_PREVIEW_TEXTDET_MODEL` | the Docker image's own copy (`/app/models/ch_PP-OCRv4_det_infer.onnx`) | Overrides the on-screen credit text model path, for development and the `tools/markers_eval credits-text` harness. |
| `MEDIA_PREVIEW_TEXTREC_MODEL` | the Docker image's own copy (`/app/models/latin_PP-OCRv5_rec_mobile.onnx`) | Overrides the path of the model that reads the card the credits start on (epilogue text), for development and the same harness. |
````

## From: Deprecated (no longer used)

Original lines 424-437.

````markdown
### Deprecated (no longer used)

These variables log a warning at startup and are not used as settings. Configure them in the web UI instead:

| Variable | Replacement |
|----------|--------------|
| `GPU_SELECTION` | Worker groups (**Settings → Workers**). On first start it seeds the saved GPU list only. |
| `GPU_THREADS` | Worker groups. On first start it seeds the initial allocation only; it never overrides saved groups. |
| `FFMPEG_THREADS` | Per-GPU `ffmpeg_threads` in **Settings → Processing → GPU device tuning**. On first start it seeds the saved value only. |
| `PLEX_LIBRARIES` | Per-server library switches (**Servers → Edit → Libraries**). On first start it seeds the selection only. |
| `REGENERATE_THUMBNAILS` | Tick **Regenerate** when starting a job. |
| `SORT_BY` | Pick **Processing Order** when starting a job. |
| `NICE_LEVEL` | Removed. Loudness analysis has its own nice level under **Settings → Processing options**. |
| `FALLBACK_CPU_THREADS` | Removed. A GPU worker retries on the CPU in place. |
````

## From: One-time seed values (migrated on first start)

Original lines 439-446.

````markdown
### One-time seed values (migrated on first start)

On first run, these variables are copied into settings.json. After that, settings.json is the source of truth:

- `PLEX_URL`, `PLEX_TOKEN`, `PLEX_CONFIG_FOLDER`, `PLEX_VERIFY_SSL`, `PLEX_TIMEOUT`
- `PLEX_BIF_FRAME_INTERVAL` / `THUMBNAIL_INTERVAL` (alias), `THUMBNAIL_QUALITY`, `TONEMAP_ALGORITHM`, `CPU_THREADS`
- `MEDIA_PATH`, `TMP_FOLDER`, `LOG_LEVEL`
- `PLEX_VIDEOS_PATH_MAPPING`, `PLEX_LOCAL_VIDEOS_PATH_MAPPING` (see [Path Mappings](#path-mappings))
````

## From: Web Interface Settings

Original lines 450-452.

````markdown
## Web Interface Settings

The web UI is served by [gunicorn](https://gunicorn.org/) with thread workers. Docker starts it, so you only need this outside Docker. The port and related settings (`WEB_PORT`, `CORS_ORIGINS`, `HTTPS`, `DEV_RELOAD`) are in [Infrastructure Variables](#infrastructure-variables).
````

## From: Webhook Settings (webhook_delay row and retry rows)

Original lines 463-466.

````markdown
| `webhook_delay` | `60` | Yes | Default initial delay for all webhook ingestion URLs (UI slider: 10–300; runtime bounds: 1–3600). Universal/per-server routes wait per job; source-specific routes reset their batch timer on new files, capped by a maximum batch age of the greater of 10 minutes and its longest accepted delay. An optional `delay` URL parameter overrides this value for that request; see [Webhook delay parameter](#webhook-delay-parameter). |
| `webhook_secret` | *(empty)* | Yes | Dedicated secret for webhook auth (falls back to API token) |
| `webhook_retry_count` | `5` | Processing → Retry policy | Retry attempts for files a server hasn't indexed yet. See [Other Processing Settings](#other-processing-settings). |
| `webhook_retry_delay` | `30` | Processing → Retry policy | Base retry delay in seconds. |
````

## From: Intro & Credits > Global settings (credits_window row)

Original lines 514-514.

````markdown
| `credits_window` | object | `{"tv_s": null, "movie_s": null}` | Settings → Intro & Credits → Advanced → "Where to look for credits". How far from the end of a file on-screen credit text is searched for; credits already rolling where it begins are followed back 120 s at a time, only as far as a start the last-quarter rule and the movie cap would still keep. `tv_s` applies to TV episodes, `movie_s` to movies and files of unknown kind. Each is `null` (Automatic: last 450 s of an episode, 900 s of a movie) or one of `300`, `600`, `900`, `1200`, `1800` seconds; anything else is refused with a 400 naming the key. A key left out means Automatic, and a partial post merges over the stored value. A longer window decodes longer for every file. A window you choose also lets credits start that far before the end even where the last-quarter-of-the-file rule would refuse them, and a movie window above 15 minutes raises the 900 s cap on how far before the end a movie's credits may start. Automatic keeps both rules exactly as before. Changing it decides files again, and files already read on another window are read again. A stored value that isn't valid is treated as Automatic (logged). |
````

## From: Intro & Credits > Global settings (sources rows)

Original lines 515-518.

````markdown
| `sources` | array | see above | Evidence sources, in checking/precedence order. Reordering in the UI reorders this array. |
| `sources[].id` | one of `chapters`, `theintrodb`, `introdb`, `skipdb`, `season_audio`, `credits_text`, `server_markers` | — | `credits_text` runs where text detection is available (see `GET /api/markers/sources/local`); it decides credits alone. `season_audio` runs where ffmpeg has chromaprint (see `GET /api/markers/sources/local`); it decides an intro alone when nothing else answers, and confirms one another source found. Its previous-season hint is stored as `season_audio_previous` evidence (not a settings id). |
| `sources[].enabled` | bool | varies | `theintrodb` defaults to `false` (used without the vendor's written permission); the rest default to `true`. |
| `sources[].api_key` | string | `""` | `theintrodb` only. Optional. `GET`/`POST /api/settings` mask a set key as `****`; posting `****` back keeps the stored key unchanged. Never logged. |
````

## From: Intro & Credits > Global settings (publish rule and version re-runs)

Original lines 520-535.

````markdown
There is no publish rule setting. Every file is decided the same way: chapters decide alone unless two other
independent sources agree on something different; any other source needs an independent source to agree, except that
on-screen credit text (credits) and season audio (intros) may decide alone. IntroDB, TheIntroDB, SkipDB, the
previous-season hint (`season_audio_previous`) and markers already on servers never decide alone, and season audio (or `season_audio_previous`) with markers already on servers isn't an agreeing
pair on its own. An agreeing server marker doesn't hold season audio back (it decides as if alone, credited to
`season_audio` only); the hint with only a server's marker decides nothing. An old `publish_when` key in a saved or posted block is ignored.
An intro season audio decided alone keeps asking the
online sources on their schedule.

After an update that raises a detector's or reader's version (credit text, season audio, server markers, chapters,
online parsers), the next manual or scheduled **Find markers** run refreshes stale answers as needed and applies the
current decision rules. Startup creates no upgrade jobs and completion creates no further upgrade batches. Each
run that decides a file records its rules version (`decide_rules` in `version_reruns`). A marker that changed rules
alone would leave out stays while a server has it and no new or changed answer disagrees, with reason
"kept: published before a rule change". Legacy queued jobs keep their saved batch (`version_rerun_files`) for restart
recovery, but do not schedule another batch. Use a user-created Find markers cron schedule for recurring checks.
````

## From: Per-server settings (emby.on_emby_redetect row)

Original lines 563-563.

````markdown
| `emby.on_emby_redetect` | `"restore"` \| `"keep_emby"` | `"restore"` | Edit → Processing → Intro & Credits "When Emby has its own markers": `restore` is "Use ours", `keep_emby` is "Keep Emby's". Markers from Emby's own intro detection (Emby Premiere) or another plugin: `restore` has the Media Preview Bridge for Emby plugin replace them with ours (`ReplaceOwn`); `keep_emby` leaves a type Emby has markers of and shows ours only for the other types (row message e.g. "1 marker(s); keeping Emby's intro"). The plugin still stores ours for a kept type and shows them once Emby's are gone; the next job that checks the file records them as ours again (or writes them, when it finds none of Emby's left). Remembered per server item in `markers.db`. **A marker you adjust or lock in the Inspector overrides this setting for its type**: it is sent with `ReplaceOwn` anyway and the row says "Replaced Emby's own marker…". |
````

## From: Per-server settings (plex.on_plex_redetect row)

Original lines 565-565.

````markdown
| `plex.on_plex_redetect` | `"restore"` \| `"keep_plex"` | `"restore"` | Edit → Processing → Intro & Credits "When Plex has its own markers": `restore` is "Use ours", `keep_plex` is "Keep Plex's". What a job does when Plex shows markers of a decided type that aren't ours: `restore` writes ours over them; `keep_plex` keeps Plex's markers of that type on every later run (forced ones included) until the setting is switched to `restore` or Plex has none of that type left (row message e.g. "Keeping Plex's credits", or "1 marker(s); keeping Plex's credits"). Under `keep_plex`, "not ours" means not what the job would write and not what the item record says this app left there, so markers on an item with no record of that type (a first publish, a reset `markers.db`, a re-added server) are kept too. Decided per type, and remembered per server item in `markers.db`. Markers that are gone are written again either way. A type whose every Plex marker can't be right for the file (it starts or ends after the file does, or has no length) is never kept: the file is read for that type and ours are written. A type whose Plex markers were made for an earlier file at the path (no `pv:` record of them on the file Plex has now, and older than its `media_parts.updated_at`) doesn't stop the file being read and isn't a second opinion; ours replaces it when the file gives an answer (row message e.g. "Replaced Plex's intro: it was detected for an earlier file"), and it is kept when it gives none. **A marker you adjust or lock in the Inspector overrides this setting for its type**: its rows and `pv:` key are written over Plex's own and the row says "Replaced Plex's own marker…". |
````

## From: Per-server settings (plex.agent.node_id row)

Original lines 568-568.

````markdown
| `plex.agent.node_id` | string \| `null` | `null` | The `id` of a node in `nodes`. A newly chosen node must still be on the Nodes page and, once it has answered, have its Plex database role on (400 otherwise). Kept while `enabled` is `false`. An older block holding `url` and `token` becomes a node when the app upgrades. |
````

## From: Plex database node (legacy variable names and protocol)

Original lines 576-589.

````markdown
`media_preview_generator/markers/publishers/plex_remote.py`. It takes a node's own settings
([A node's own settings](#a-nodes-own-settings)), plus:

| Variable | Notes |
|---|---|
| `AGENT_TOKEN` | The old name of `NODE_KEY`. Used when `NODE_KEY` isn't set. |
| `AGENT_PORT` | The old name of `NODE_PORT`. Used when `NODE_PORT` isn't set. |
| `PLEX_CONFIG` | Compose only: Plex's config folder on the node's host, mounted at `/plex`. Required. |
| `AGENT_BIND` | Compose only: the host address to publish on. Default `0.0.0.0`. |

Every request carries the key and the protocol the app speaks. Every answer carries the node's version and its
protocols. A mismatch in either direction is refused before anything is written. Once the app has recorded the node's
id (`node_uid`), every request names it too (protocol 2), so another machine given the same key and address refuses
the request. The app checks the node again while that work waits.
````

## From: Job kind intro_credits (config keys, retries, season jobs, cleanup)

Original lines 591-648.

````markdown
### Job kind `intro_credits`

Intro & Credits jobs are a distinct `kind` (alongside `previews`) on the same `Job`/`jobs.db` row shape as preview
jobs (see [Jobs Endpoints](#jobs-endpoints)) — same queue, priority levels, pause/cancel and dashboard, routed to
`markers`-specific check/process functions instead of the preview pipeline. `config` (the job's `config_json`
column) holds:

| Key | Type | Notes |
|---|---|---|
| `kind` | `"intro_credits"` | Always this value for a markers job. |
| `source` | string | What created it: `manual`, `schedule`, `inspector` (re-detect, or the job an editor save queues), `inspector_season` (Season view **Publish**), `season` (a Season follow-up job), `reconcile` (Check servers), `recently_added` (the follow-up of a scheduled Recently Added scan), or a webhook source name (`sonarr`, `radarr`, `plex`, `retry`, …). |
| `libraries` | `[{"server_id", "library_id"}]` | Libraries to enumerate. Empty with no `file_paths` = every library Intro & Credits goes to. |
| `file_paths` | array of strings | Explicit files/folders instead of libraries (webhook follow-ups, Inspector re-detect, retries). |
| `follows_job_id` | string \| `null` | The Recently Added preview job that listed this job's files, shown as its companion. Never waited for. |
| `files_sealed` | bool | Present once a webhook follow-up has read its `file_paths`: no more files join it after that. Also retained for legacy Season jobs. |
| `force` | bool | Re-detect files already decided, asking every source again. |
| `webhook_item_id_hints` | `{path: {server_id: item_id}}` | Item ids a vendor webhook already supplied, so the job skips a lookup. |
| `server_id` | string | Present only on a job pinned to one server: it publishes there only. A follow-up gets its preview job's pin as the preview workers resolve it per file (the webhook's or schedule's own pin; else an Emby or Jellyfin webhook, or a file a Recently Added scan listed from Emby or Jellyfin, pins it to that server). Its retries and verify job keep it. |
| `retry_attempt` | int | Present only on a retry job: which retry this is (1-based). |
| `verify_chain` | bool | Present only on a retry queued by a verify job or by another retry in its chain: it queues no verify job. |
| `chain_attempt` | int | Present only on a verify job queued by a retry: the retries already used, so the verify job's own retry goes on counting. |
| `retry_delay` | int | Present only on a retry or verify job: seconds waited before it took a slot. |
| `retry_not_before` | ISO-8601 timestamp | Present only on a job queued to wait (a retry, verify job or version batch; also legacy TheIntroDB recheck jobs): the due time. It survives a restart without waiting again in full, and the restart revival ages the job from it (`requeue_max_age_minutes`), not from when it was queued. When automatic restart recovery is enabled, a global or per-job pause exempts held work from the age limit; the existing hold still blocks processing. Ordinary unpaused stale work retains the configured limit. |
| `slot_wait_since` | ISO-8601 timestamp | The last time the job was seen waiting for a slot (preview jobs carry it too), refreshed at most once a minute while it waits. A restart ages a job from the latest of this and when it started or was created; a job that never started also from its due time (`retry_not_before`, or a preview retry's `scheduled_at`) and, for a follow-up, its preview job's end. A job queued behind a long scan is therefore aged by the downtime only. A Re-run drops it. |
| `verify` | bool | Present only on a verify job: the delayed check of files published after they were replaced. It queues no further verify job, and doesn't retry a file gone from disk. |
| `reconcile` | bool | Present only on a Check servers job: it lists the files of drifted published items (and of items whose last publish failed, files with a locked marker a server never received, and decided files to ask servers again about) instead of libraries or paths. |
| `paused_by_schedule` | bool | Set when a schedule's stop time paused the job: that schedule's next start (or **Run now**) resumes it. Any resume, and a pause by hand, clears it (a job cancelled while so paused keeps it); a Re-run drops it. |

Retries (files not yet on disk, not yet in a server's library, or on a Plex whose Plex Pass check didn't answer)
reuse the webhook preview-retry backoff (`webhook_retry_count` / `webhook_retry_delay`) and cap at **500 files** per
retry job — a bigger backlog waits for the next run. A retry job's `file_paths` are the paths the job was given (a
webhook's own paths, not the first mapped disk's), with their `webhook_item_id_hints`. A job that publishes to
replaced files also queues one verify job (`verify: true`, named "Verify: …") for them, due after three times the
first retry delay (at least 600 s); none when `webhook_retry_count` is 0. Only jobs for sent files (webhooks and
retries, not `manual`/`inspector` or library runs) queue one. A job whose read-back of a server failed completes with
the warning `Couldn't check what N file(s) show on <server>`. A job where an online source's daily budget ran out
partway through completes with one warning per source that ran out (see `GET /api/markers/sources/usage` above for
the same state in Settings), and doesn't queue a retry for those files — nothing was stored for the source, so the
next scheduled or manual run for the same files asks it again on its own. Recurring checks use user-created **Find markers** cron schedules; there is no automatic weekly online re-check or
post-reset TheIntroDB job. A database's stored "no entry" is asked again by the next run that includes the file once
it is older than 14 to 28 days (fixed per file, from its `files` row id). TheIntroDB also isn't
asked about a series (keyed by the tmdb/tvdb/imdb id it's sent) for 7 days once 3 of its episodes got "no entry"
while none has an answer: none recorded in `series_lookups`, and no file under the show's folder with a stored
TheIntroDB answer holding a marker. The 7 days run from the pause's start (`series_pauses` in `markers.db`); "no
entry" answers during it don't extend it, the next pause needs 3 new ones after it ends, an answer with a marker ends
it, and a forced run (`force`, Inspector re-detect) always asks.

When another episode changes a season's intro-chapter checks or season audio answers, affected episodes are
refreshed by the next manual or scheduled Find markers run that includes them. No additional `source: "season"`
job is created on completion, cancellation, failure, or restart. Inspector Season view **Publish** remains an
explicit way to run the season. Legacy queued Season jobs can still finish their saved files and retain their
history; they do not pass pending sibling requests into new jobs. Every job that completes, except Season, retry and verify
jobs, then starts a background cleanup once it has given back its slot (at most one running, and at most one start an
hour). It checks up to 2,000 fingerprinted files on disk for at most 60 s, those checked longest ago first, and clears
the cached fingerprints (and the matches made with them) of files gone from a folder that still exists, or marked missing for 30 days. The app log
line, not the job's, is `Cleared the cached audio fingerprints of N file(s) no longer on disk`. A webhook's file joins a
webhook job that hasn't read its files yet (renamed "Intro & Credits · N files") while it stays within 500 files,
instead of queuing another: one from the same sender with the same pin, or one already covering its season folder.
````

## From: Check servers

Original lines 650-678.

````markdown
**Check servers** (`reconcile: true`, `source: "reconcile"`, named "Intro & Credits · Check servers") is created by
`POST /api/markers/reconcile`, and by an internal job that runs it by default at 04:30 while Intro & Credits is on
anywhere (during quiet hours or Pause All the queued job waits for processing to resume). It is not a user schedule. LOW priority unless the request sets one.
While it runs, its config also carries `check_servers_listing` (the files it listed), so a run revived after a restart checks those same files; the key is dropped when the job ends.
Only one is queued or running at a time: asking again (a **Re-run** of a finished one included) returns that job. It
reads back every item this app published (`item_publish_state` with status `written`) on each enabled server with
Intro & Credits on, 500 items per call (Plex one item per connection under the lock proof; Jellyfin and Emby one
request per item, stopping a server after 20 failed reads in a row; a read that got no HTTP answer isn't followed by an
"is the item gone?" request), and lists only the files of items that aren't `ours` any more (`missing`, `replaced`,
`versions_changed`, `gone`, or a kept type on a server now set to `restore`). For `missing`, `replaced` and
`versions_changed` the Plex item's current version files (optimized copies left out, mapped through the server's path
mappings) are listed too. Items whose last publish failed (status `failed`) aren't read back: their files are listed 1
day after the failure, then 2, 4, 8 and 16 days after each retry, at most 5 retries per failure (a success, or a new
failure after one, starts over); an item whose files don't fit the run's remaining files waits untaken. A pause during
the read-back holds the job until resume. It
also lists files with decided credits or preview whose stored answer from an enabled server (Intro & Credits on or not)
is empty or unusable and that show none of ours on that server's item, re-reading that server's own markers once the
answer is 1 day old, then 2, 4, 8 and 16 days after each re-read that stays empty or fails, and not after the fifth; a
file taken for a server isn't taken again within a day. At most 500 files per run (100 of them kept for those re-reads
while more drifted files wait); drifted items take turns across runs, with the warning "N more changed file(s) are
checked on a later run". An item the server no longer has is dropped quietly when no runnable file here belongs to it,
or when its file's row was "not in library" and the server confirmed the item missing: that file gets one retry job
(the normal retry above, `source: "reconcile"`, attempt 1; like `manual` jobs, it and its retries queue no not-on-disk
retry and no verify job) and the item is dropped only once that retry is queued. A run cancelled or failed before
then, or with `webhook_retry_count` 0, drops nothing, so the next run confirms the item again. Check servers queues no
other retry (a later run lists what still waits). Other warnings: `Skipped <server>: <reason>`,
`Couldn't check <server>`, `Couldn't check <server>: no connection to it`, `Couldn't read what N item(s) show on <server>`.
With nothing to list it completes at once (log "Every server checked still shows what this app
published").
````

## From: Outcome keys (ordering and extras)

Original lines 695-707.

````markdown
Per-server row statuses (`markers.outcomes.ServerStatus`) use the same `markers_written` / `markers_up_to_date` /
`markers_skipped` / `markers_waiting` / `failed` keys, plus `markers_none` (nothing to
publish on that server). A file's overall outcome shows what still needs something, first match wins: any server
failed → failed; any server waiting with a retry queued (not indexed yet, Plex Pass unconfirmed) → waiting; any
written → published; any server waiting → waiting; any up to date → up to date; any with nothing to publish → no
markers; otherwise skipped. So one server that is still
waiting (or failed) is never hidden behind another server that was written or is up to date. Retries and verify jobs
read the per-server rows, not this outcome.

Extras are never checked: a file with a Plex extra suffix (`-trailer`, `-featurette`, `-behindthescenes`,
`-deleted`, `-interview`, `-scene`, `-short`, `-other`, `-sample`) or directly inside an extras folder (`Trailers`,
`Featurettes`, `Extras`, `Behind The Scenes`, `Deleted Scenes`, `Interviews`, `Scenes`, `Shorts`, `Other`, `Samples`)
is `markers_skipped` before it is probed or looked up, whether it came from a folder, a webhook or a library listing.
````

## From: Decided-by counts (counting rules)

Original lines 719-729.

````markdown
Any job's `progress.cpu_fallback_files` counts the files a GPU worker ran on the CPU because its GPU failed (`0`
when none did); the job summary shows it as "N files ran on the CPU because the GPU failed".

A file counts once per decided marker type, under one group: its marker's sources (source ids from Settings, joined
with `+`, in your source order). A marker a chapter set counts as `chapters` even when other sources agreed (a chapter
decides on its own; they only confirmed or trimmed it); markers already on servers (`server_markers`, importer copies
included) are named only when they were the one other opinion a single source needed; the user's own marker is
`user`. A file counts when its run ends with any outcome but `failed`, so a file whose every server was skipped still
counts what its sources decided, while a file not found, with no server, or an extra never counts. A job revived after a restart counts the files it carries from what the markers store holds for them. The
Dashboard shows these as **Decided by** under the job's per-server breakdown, biggest group first, at most five groups
per type (the rest add up under "other").
````

## From: GET /api/markers/sources/usage (resets_at)

Original lines 781-784.

````markdown
returned. `low_priority_exhausted` is `true` once a full-library backfill (LOW priority) lookup against that source
would be refused right now — no budget left, or only the share reserved for higher-priority jobs remains.
`resets_at` is always the daily budget's day boundary in the user's words (`"00:00 UTC"`), never the source's own
reset header (TheIntroDB's can't be trusted — see `ratelimit.py`).
````

## From: Job kind loudness

Original lines 1001-1007.

````markdown
### Job kind `loudness`

Same `Job` row, queue, priorities, pause and cancel as the other kinds (see [Jobs Endpoints](#jobs-endpoints)). `config`
holds `kind` (`"loudness"`), `source`, `libraries` (`[{"server_id", "library_id"}]`; empty with no `file_paths` = every
library loudness goes to), `file_paths`, and the originating `server_id` when pinned to one server. A webhook's file
joins a waiting webhook loudness job from the same sender with the same pin. Automatic jobs start, a webhook's after
the webhook delay, as soon as a loudness worker is free. File outcomes:
````

## From: Path Mappings (legacy env semicolon pair)

Original lines 1062-1071.

````markdown
### Legacy env (semicolon pair)

| Variable | Description |
|----------|-------------|
| `PLEX_VIDEOS_PATH_MAPPING` | Path(s) as Plex sees them; semicolon-separated for multiple roots (seed value, first-boot only) |
| `PLEX_LOCAL_VIDEOS_PATH_MAPPING` | Path as this app sees them (seed value, first-boot only) |

The saved `path_mappings` on each `media_servers[]` entry take precedence.
Existing semicolon-based values are converted into mapping rows on the first
enabled Plex entry at migration time.
````

## From: Authentication (CSRF and session notes)

Original lines 1130-1160.

````markdown
**Scripts: always send the API token in one of these headers.** A request with a valid API token needs nothing
else. A wrong one gets `401 {"error": "Authentication required"}`.

**CSRF token (browser sessions).** A request that relies on the signed-in browser session instead of the API token
must also send the page's CSRF token on every `POST`, `PUT`, `PATCH` and `DELETE`. This stops a page on another site
from using your signed-in browser to change settings or start jobs. The app's own pages do it for you: every page
carries the token in `<meta name="csrf-token">` and sends it as the `X-CSRFToken` header, and the login form sends it
as a hidden `csrf_token` field. Without it (or with a stale one) the request is refused with `400`:

```json
{"error": "This page's security token is missing or out of date. Reload the page and try again. Scripts: send the API token in an Authorization: Bearer or X-Auth-Token header instead."}
```

- `GET` requests never need it.
- The webhook receivers (`POST /api/webhooks/radarr`, `/sonarr`, `/sportarr`, `/custom`, `/plex`, `/incoming` and
  `/server/{server_id}`) never need it: they check their own webhook secret on every call.
- The setup wizard sends it too, including before setup is finished when its routes need no sign-in.
- With `AUTH_METHOD=external` or `proxy`, browser requests still need it; scripts behind the proxy should send the API token.
- A browser request that says it came from another origin (the browser-set `Sec-Fetch-Site` header is anything but
  `same-origin` or `none`) is refused even with a valid token: another app on the same host, on a different port,
  counts as the same site for cookies. Requests without the header (older browsers, scripts) rely on the token alone.
- The token lasts as long as the browser's signed-in session, up to 7 days after its last visit. Signing in starts a
  new session, so nothing from before it (a token another page may have read) stays valid. With
  `AUTH_METHOD=external` this app never sees a sign-in, so the `Sec-Fetch-Site` check above is what refuses such a
  token; its **Logout** only clears this app's session (sign out at your proxy or VPN).
- Signing out (`POST /logout`, the nav's **Logout**; opening `/logout` only asks), or changing the API token, ends
  **this browser's** session, and a tab still open from before has to be reloaded. Other browsers stay signed in:
  each session lives in a signed cookie in its browser, and the app keeps no list of sessions to end, even when the
  API token changes. To sign every browser out, delete `flask_secret.key` from the config folder (or change
  `FLASK_SECRET_KEY`, if you set it) and restart the container: every session cookie stops being valid, and each
  browser signs in again with the current token.
````

## From: GET /api/settings (legacy values)

Original lines 1323-1327.

````markdown
The Plex fields and `path_mappings` / `exclude_paths` are projected from the first Plex server. The response also includes
`plex_videos_path_mapping`, `plex_local_videos_path_mapping`, `gpu_threads` and `ffmpeg_threads` (legacy values).
`incoming_job_priority` is `1` (high), `2` (normal) or `3` (low).

> **path_mappings keys**: `remote_prefix` is the canonical key (works for Plex, Emby and Jellyfin). The old `plex_prefix` is still accepted as an alias on read.
````

## From: POST /api/settings (legacy allocation fields)

Original lines 1341-1345.

````markdown
Use the dedicated [worker-groups API](#worker-group-endpoints) for allocation. Once groups exist, posting legacy
`cpu_threads` or GPU `enabled`/`workers` allocation fields returns `409` with guidance instead of overwriting groups.
GPU tuning-only entries merge into stored device settings. `GET /api/settings` also returns `worker_groups` (with the single-member echo above) and
`worker_groups_revision`. Zero workers cause resource waiting, not a global pause. Saving capacity never clears a
manual or schedule hold.
````

## From: Worker group endpoints (persisted capacity waits)

Original lines 1456-1458.

````markdown
Persisted pending capacity waits and their saved checkpoints are restored independently of
`auto_requeue_on_restart`. Pending dependency followers also retain their waiting state. This does not clear manual,
schedule or global holds. Ordinary interrupted running jobs continue to follow the automatic crash-requeue setting.
````

## From: POST /api/schedules (config.job_kinds migration, tick bookkeeping)

Original lines 1701-1724.

````markdown
`priority` (optional, `1`|`2`|`3`) pins the schedule. Omit it — or send
`null` on a `PUT` — to leave the schedule unpinned, which is the default: a
`recently_added` schedule then follows the global `incoming_job_priority`
setting (High out of the box), and a `full_library` schedule runs at Normal.
On `PUT`, an absent `priority` key leaves an existing pin untouched; an
explicit `null` clears it.

`config.job_kinds` is a non-empty list of `"previews"`, `"intro_credits"` and `"loudness"` (returned in that order); a tick runs every kind listed. An unknown kind or an empty list returns `400`. A config without it is read as before: `job_type: "intro_credits"` becomes `["intro_credits"]` over the whole library, `"recently_added"` becomes all three kinds, anything else `["previews"]`. A legacy Check servers schedule (`job_type: "intro_credits"` with `reconcile`) is deleted at startup with a WARNING, because Check servers is automatic now.

`config.job_type` says which files the kinds run on:

- `"full_library"` *(default — optional, omit to get the same behaviour)* — the whole library. Each ticked kind is queued as its own job on the same tick, in the schedule's libraries (`library_ids`); a kind that fails to start doesn't stop the others. Previews processes the items missing previews. The config accepts the same [media filters](#per-job-media-filters) as `POST /api/jobs`, which apply to every kind. `priority` applies to every kind; unpinned, Previews follows its usual default and Intro & Credits and loudness run at Low. `server_id` is set when every chosen library is on one server, and `""` on a `PUT` clears the pin. `config.libraries` (optional) is a list of `{"server_id", "library_id"}` objects, the exact libraries picked (Start new job sends the same pairs); an invalid list returns `400`, and an absent one means the flat `library_ids` plus `server_id` apply. Picks on several servers create one job per kind over all the pairs; a file the servers share is processed once. A kind is skipped while an earlier job of the same kind from the schedule is still pending or running.
- `"recently_added"` — schedule runs one Recently Added scan instead; the ticked kinds are what happens to the files it finds. Previews are generated only when `"previews"` is ticked; the other ticked kinds are queued as follow-ups for those files, and with Previews unticked the scan only lists the files and queues the follow-ups. Nothing found, nothing queued. Requires `config.lookback_hours` (float, clamped to 0.25–720). Scans only items added within the lookback window (Plex `addedAt`, Emby/Jellyfin `DateCreated`), counted back from when the job was created (a job that waited for a slot, or was revived after a restart, still covers that window; a tick while the schedule's last scan hasn't started queues nothing, widening that scan's window when this tick looks further back), as one preview job with a Files-panel row per file, the usual retry for files a server hasn't indexed yet, and revival after a restart. When `library_id` is `null`, the scan falls back to the globally selected libraries in Settings (or every supported library when no global filter is set); when set, only that section is scanned. Works for Plex, Emby, and Jellyfin — each vendor's processor implements `scan_recently_added` against its native API.

A start tick (or `POST /api/schedules/{id}/run`) first resumes every job of the schedule that its stop time paused and that its kinds still cover (a Recently Added schedule always covers its scan job), and then queues nothing that tick. Manual and schedule holds are independent in `config.pause_reasons`: a start tick removes only the schedule hold, and a manual resume removes only the manual hold. A stop tick adds its schedule hold even when the job is already manually paused. The compatibility `paused_by_schedule` flag reflects the schedule hold. Deleting a schedule leaves its paused jobs paused and logs a WARNING naming each; so does a `PUT` that changes the kinds or `job_type` so that its start ticks no longer resume a job its stop time paused.

Media filters are cleared when saving a Recently Added schedule. Filter
validation also runs before creating or updating a whole-library schedule; invalid
values return HTTP 400 without changing the saved schedule.

Scheduled ticks during global pause are skipped rather than saved for a catch-up run. Repeated starts for an
unchanged scope can reuse an unstarted pending request; Recently Added can widen its pending lookback. Started
passes and their parked remaining work are not expanded by later ticks. Worker availability does not create jobs
and does not change a schedule's start/stop times.
````

## From: Inspector: file loudness streams

Original lines 1842-1856.

````markdown
- `loudness`: per-server Plex audio measurements, read without starting analysis or changing metadata. Each row
  contains `server_id`, `server_name`, `server_type`, `enabled` (this file's library opt-in, not database write
  readiness), `source`, `source_note`, `state`, `note` and `streams`. State is `available`, `not_analysed`, `partial`,
  `unavailable` or `unsupported`. `available` means Plex reports recognized measurements and normalization capability;
  it does not prove that Plex has reanalysed a same-size replacement at the same path.

Each loudness stream identifies `item_id`, `part_id`, `part_file` (basename), `stream_id`, `index`, `codec`, `language`,
`channels`, `title` and `default`. Its result contains `state`, `note`, `analysis_version`, `normalization_available`,
`integrated_lufs`, `true_peak_dbtp`, `lra_lu`, `threshold_lufs` and `gain_offset_db`. `normalization_available` describes
Plex's capability, not the player's Normalize Loudness switch. Measurements are finite JSON numbers or null;
recognized native silence/short-track sentinel values use the strings `"-inf"` and `"inf"` where applicable. Invalid
or unknown reports remain distinguishable from measurements that are absent. Complete native values remain
visible when the app's loudness opt-in is off.

`400` when `path` isn't an absolute path inside the media folder.
````

## From: Inspector: frames implementation

Original lines 1866-1872.

````markdown
Only a file the app already knows is read: it has to be a video inside a server library and the media folder
(normalised, no `..`), and either markers.db has it or a server holding it lists it (remembered for 10 minutes).
ffmpeg seeks (`-ss` before the input) and reads one frame a second on the CPU at low priority (`nice`), HDR10 and
HLG tone-mapped with the previews' tone-map setting; at most two reads run at a time, and one still running after
30 seconds is killed. Answers are cached in a private 64 MB folder under the system temp folder; nothing is written
next to the media. `400` for a bad query or a path that isn't a video in a library; `404` for a file the app doesn't
know; `502` when ffmpeg can't read the frames; `503` when both reads were busy for 2 seconds (the page asks again).
````

## From: Webhook delay parameter (batch bookkeeping)

Original lines 1887-1893.

````markdown
On `/radarr`, `/sonarr`, `/sportarr`, `/custom`, and legacy `/plex`, each accepted new file resets its source/server batch deadline using that request's effective delay. The latest request sets the timer if values differ within one batch, subject to a maximum batch age equal to the greater of 600 seconds and the longest delay accepted into that batch. The age is measured from its first file, so late arrivals can receive less than the full delay; arrivals after the limit open a new batch. Ignored duplicates do not reset the deadline. The batch age limit is persisted with the job.

On `/incoming` and `/server/<server_id>`, each resolved file version keeps its own job and initial deadline. The wait starts when that job is queued, after any vendor API lookup needed to resolve the payload. Jobs retain their vendor item IDs, publisher pin, and optional `regenerate` flag. Later arrivals do not reset other jobs' deadlines; existing duplicate suppression still applies. When `delay` is omitted they use the global `webhook_delay`. Use `delay=1` for the shortest supported wait.

All pending webhook deadlines are persisted and restored by automatic restart recovery. Processing still honors pause and worker availability. **Fire now** skips the remaining initial wait; automatic retries use their separate retry backoff, and manual **Reprocess** starts without the original batching delay.

Initial media-server scan requests on source-specific import routes remain immediate; the delay controls job processing.
````

## From: POST /api/setup/preview-file-path (legacy name)

Original lines 1222-1222.

````markdown
`path_mappings` is optional and defaults to an empty list. `plex_prefix` is accepted as the legacy name
````

## From: Intro & Credits (job notes: season and cleanup, listing rules)

Original lines 650-653.

````markdown
**Check servers** (`reconcile: true`, `source: "reconcile"`, named "Intro & Credits · Check servers") is created by
`POST /api/markers/reconcile`, and by an internal job that runs it by default at 04:30 while Intro & Credits is on
anywhere (during quiet hours or Pause All the queued job waits for processing to resume). It is not a user schedule. LOW priority unless the request sets one.
While it runs, its config also carries `check_servers_listing` (the files it listed), so a run revived after a restart checks those same files; the key is dropped when the job ends.
````
