# Architecture

The app is one Docker container: a Flask web app, a pool of workers and FFmpeg. It makes the scrubbing previews that
Plex, Emby and Jellyfin show, finds Intro & Credits markers and, for Plex, analyses loudness and finds voice activity.

## One preview

```
 trigger    a manual job, a schedule, a webhook or a Recently added scan names a media path      web/, jobs/
 routing    find every configured server whose enabled libraries contain the path                servers/ownership.py
 frames     FFmpeg decodes on the worker's device and extracts one frame per interval            processing/
 publish    a BIF for Plex (its config folder) and Emby (beside the video); trickplay sheets
            for Jellyfin (beside the video, or in its config folder)                             output/
 refresh    tell the server to pick the preview up, where it needs telling                       servers/
```

One FFmpeg pass serves every server that owns the file. A job pinned to one server publishes only there.

## Where things are

```
media_preview_generator/        the Python package
nodes/                          installers and images for worker nodes and Plex database nodes
plugins/                        C# plugins for Emby and Jellyfin
docker/                         what the image starts with, and the loudness analyser it builds
tests/                          one folder per area of the package; tests/e2e drives the web UI with Playwright
scripts/                        repo checks, docs generation, model downloads, release and CI helpers;
                                claude-cli/ locks the Claude Code version the CI bots run
docs/                           the user docs site (mediapreviewgenerator.dev)
.claude/ .agents/               the AI agents, their rules and skills
```

Inside `media_preview_generator/`, start here:

- `web/`: `app.py` builds the Flask app, `routes/` has one thin module per area, `jobs.py` is the saved job store and
  `settings_manager.py` reads and writes `settings.json`. Every webhook address queues through `queue_webhook_files`.
- `jobs/`: `run_processing` (`orchestrator.py`) runs a job, `JobDispatcher` shares the workers between jobs, and
  `resolve_per_item_pin` (`worker.py`) decides which servers a file may go to. Code here and in `markers/` and
  `audio_jobs/` runs without a request, so it uses the job store and the settings directly.
- `processing/`: `process_canonical_path` (`multi_server.py`) is the entry point for one file. `preview_publish.py` makes
  its frames once and writes them for every server.
- `servers/`: one client per server type behind `MediaServer` (`base.py`).
- `output/`: one publisher per file layout behind `OutputAdapter` (`base.py`). `journal.py` keeps the `.meta` notes that
  say whether an output is current.
- `gpu/`: finds the graphics cards and what each can do.
- `media/`: what ffprobe and FFmpeg say about a file. `subprocesses/`: starts, watches, pauses and kills them.
- `markers/`: `pipeline.py` takes a file through its steps. Answers come from `sources/`, `credits/` and `audio/`;
  `decide.py` turns stored answers into markers; `publishers/` writes them to each server. The order of the intro rules is
  two lists: `_INTRO_PASSES` (`intro_passes.py`, which answers are asked) and `_INTRO_STAGES` (`decide.py`, what one asking
  tries). Code asks a decision for its rule id and a stored answer for its `state`, never for the words of a reason.
- `plex_db/`: reads and writes Plex's own database safely, here or through a Plex database node. Markers, loudness and
  voice activity all go through it, and it imports none of them.
- `loudness/` and `voice/` don't import each other. What they share is in `audio_jobs/`.
- `library_health/`, `inspector/`, `search/`: the data behind those pages.
- `results_versions/`: which version of a feature made a result, and the offer to redo older ones.
- `nodes/`: the app's side of nodes; `server/` is the program a node runs; `desktop/` is the Windows tray beside a
  Plex database node, which talks to the node only over its local address and may not import `server/`. The Mac's menu
  bar icon is `nodes/macos/icon/`. A Plex database node installs only a few packages, so the modules it loads may import
  no others (`tests/nodes/test_plex_db_node_imports.py`).
- `config/` loads settings into `Config`; `upgrade.py` migrates them; `allowed_paths.py` holds the folders a path from a
  browser or webhook may be in; `job_kinds.py` is the contract for job types other than previews.

## Design decisions

- **`settings.json` is the only source of truth.** Env vars seed it on the first start. Only infrastructure values
  (`CONFIG_DIR`, `WEB_PORT`, `PUID`, `PGID`, `TZ`, `CORS_ORIGINS`) stay live env vars.
- **Workers follow their device.** A worker group is a set of workers on one device with its own settings. When a GPU
  can't run a file (`CodecNotSupportedError`), another GPU that runs the same kind of job tries it, and the last GPU to
  fail reruns it on its CPU. A disk stall or read error goes straight to the CPU rerun.
- **One entry point per file.** Webhooks, scans and schedules all reach `process_canonical_path`, so a file is handled the
  same way however it arrived. A server's notification publishes only to that server. A Plex event on the shared
  `/api/webhooks/incoming` address and a body with only a path go to every owning server.
- **Write only preview outputs.** The three preview publishers and `processing/chapters.py` are the only code that writes
  files under a media or server folder. Markers, loudness and voice activity go through a server's API or into Plex's own
  database. The rules are in [library-safety.md](.claude/rules/library-safety.md).
- **A busy file waits inside its job.** An Intro & Credits file that Plex's busy database refused is held by its job
  (`JobTracker.held`) and queued again 3 minutes later (`ItemOutcome.retry_in_s`), up to 3 times. It goes back to the
  checking stage, holds no worker while it waits, and only its last run is counted. A preview file is held in the same
  list (`FileMustWait`) but goes on as soon as what it waits for is done. One whose chapter thumbnails need Plex to
  analyse it first then goes straight to a worker, after 5 minutes at the latest. One that another job is making is
  checked again, after 10 minutes at the latest. While more than 10 files are ahead of it at Plex, a file keeps its
  worker for up to 30 seconds first, which slows a big scan down to Plex's pace. A preview's CPU rerun waits on its
  worker.
- **A file another job of its kind has is waited for without a worker.** For loudness, voice activity and Intro &
  Credits, a file that another job of the same kind is working on is held the same way (`FileMustWait`) and checked again
  when that job is done with it. When that job is paused with the file stopped where it is, and the waiting job isn't
  paused too (`file_waits.left_to_paused_job`), the waiting job finishes without it (outcome `*_left_to_job`), with no
  retry (a file already put aside is left only once that has lasted 30 seconds); an Intro & Credits file already held for Plex's busy database keeps that retry. An Intro & Credits CPU rerun
  waits for the file on its worker.
- **Atomic writes.** A preview is built beside its target and renamed over it, so a crash leaves the old one.
- **Skip what is current.** The `.meta` note beside an Emby or Jellyfin preview records the source file's identity. Plex's
  path comes from the file's hash, so a changed file lands at a new path.
- **An upgrade never redoes finished work by itself.** Redoing a large library can take nights, so when a release improves
  a feature's results the app offers **Redo** or **Keep**. Raise the feature's version only when its
  results change; `results_versions/registry.py` says where each one is. A new version of an Intro & Credits detector also
  says which answers it can change (`markers/changes.py`), so a redo reads only those files. A redo never
  replaces locked markers, or chapter images and loudness that Plex made.
- **Only a Mac worker node that calls the app updates itself.** The app sends a version and a commit, never a script or an
  address. The node installs a commit only once GitHub says it is in the history of this project's `main` or `dev`, and
  reads the outcome from disk after its restart (`nodes/server/self_update.py`). A container can't replace itself without control of Docker,
  so the page gives a command for every other node.
- **A wrong skip is worse than a missing one.** Detection rules are general: nothing is tuned to one file, show or library.
- **An intro is the title sequence**, with the theme montage before its card when that montage is the same in every
  episode. A recap, a cold open, a network ident and an episode title card are not part of it.
- **Credits are found by reading words.** Plex marks any text near the end, which also skips signs, scoreboards and
  epilogue cards. Here a section counts only when its words are credit roles or names. Names over the final scene count;
  when people still talk or the scene goes on behind them, the credits start after it (`credits/final_scene.py`).
- **A marker type's answer is a list of spans**, so a scene between two credits sections is never skipped. Plex and
  Jellyfin get every section. Emby holds one credits start per item and gets the first.
- **Voice activity matches Plex's own detector**: the same model, audio filter and track choice, so Plex's subtitle sync
  works from it as from its own. When FFmpeg can't decode that track, another one is tried.
- **A worker node may call the app** (`APP_URL`), so it needs no open port and its address may change. It trades a
  one-time code for a key of its own, then holds a request open for messages and posts the answers back in pieces
  (`nodes/link/`; on the node `nodes/server/link*.py`). The messages are the ordinary node calls, run on the node's own
  routes, so the rest of the app can't tell the two kinds of node apart. Codes and waiting
  messages live in memory, so the app has to stay one process. Plex database nodes are always called by address.
- **Freed memory is handed back.** glibc keeps what the many threads free, so the app and each node on Linux ask it
  to release that every few minutes (`memory_trim.py`).
- **Docker only for the app.** Worker nodes also run natively on macOS, and Plex database nodes on macOS or Windows.

## CI and branches

`ci.yml` runs lint, type checks, unit tests (split by count) and browser tests (split by the times in
`.test_durations_e2e`), then builds the image. HTTP behaviour is recorded in cassettes (`tests/servers/cassettes/`). The
plugins and nodes have their own workflows.

`dev` is the working branch, and every green push publishes the `:dev` image. `main` moves only at a release, and an
`X.Y.Z` tag publishes the versioned image.
