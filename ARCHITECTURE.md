# Architecture

Media Preview Generator makes the scrubbing previews that Plex, Emby and Jellyfin show when you drag along a video's
timeline. It runs as one Docker container: a Flask web app, a pool of workers and FFmpeg. The web UI is the only
interface. The same container also finds Intro & Credits markers and, for Plex, analyses loudness and finds voice
activity. This page is the ten-minute tour. For what the app does and how to run it, see [README.md](README.md).

## The main parts and one preview

```
                       one Docker container
 +--------------------------------------------------------------+
 |  Web UI + API (web/)  --- settings.json, schedules, webhooks |
 |        |                                                     |
 |        v                                                     |
 |  jobs/  dispatcher -> worker pool -> processing/ -> FFmpeg   |
 |                                          |                   |
 |                                          v                   |
 |                                   output/ publishers         |
 +--------------------------------------------------------------+
       |                  |                       |
       v                  v                       v
   Plex config        next to the video       Jellyfin config
   folder (BIF)       (Emby BIF, Jellyfin     folder (off-media
                      trickplay)              trickplay)

 One file:
   1. trigger    a manual job, a schedule, a webhook or a Recently added scan names a media path
   2. routing    find every configured server whose enabled libraries contain the path
   3. frames     FFmpeg decodes on the GPU (or CPU) and extracts one frame per interval
   4. publish    each owning server's publisher packs the frames: a BIF for Plex and Emby,
                 trickplay sheets for Jellyfin
   5. refresh    the server is told to pick the new preview up, where it needs telling
```

One FFmpeg pass serves every server that owns the file. A job pinned to one server publishes only there.

## Code map

```
media_preview_generator/   the Python package
nodes/                     remote worker nodes and Plex database nodes (own CI)
emby-plugin/ jellyfin-plugin/   C# plugins for the two servers (own CI)
tests/                     one folder per area of the package; tests/test_<topic>.py is for its top-level modules and
                           the repo's own tooling; tests/e2e is Playwright
tools/issue-bot/           the locked Claude Code CLI the CI bots run
scripts/                   repo checks (check_prose.py), docs generation, model downloads, release and CI helpers
docs/                      the user docs site (mediapreviewgenerator.dev)
.claude/ .agents/          the AI agent team, rules and skills
```

Inside `media_preview_generator/`:

- `web/`: `app.py` (Flask app factory, SocketIO), `auth.py` (access tokens, `@login_required`,
  `@api_token_required`), `settings_manager.py` (`settings.json`), `scheduler.py` (APScheduler),
  `jobs.py` (`JobManager`, the saved jobs; its parts are `job_base.py`, `job_control.py`, `job_file_results.py`,
  `job_logs.py`, `job_recovery.py`, `job_retention.py` and `job_storage.py`), `job_models.py` (what a job is),
  `job_gate.py` (which job may start next), `job_start.py`, `job_scope.py`, `job_details.py` (what the Jobs page adds
  to a job), `webhooks.py` and `webhook_router.py`
  (every webhook address queues through `queue_webhook_files`; its `Grouping` says whether files join one job or get
  their own; `webhook_batching.py` holds what is waiting), `routes/` (one `api_*.py` module per area, thin),
  `server_entry.py` (reading and checking a server from the browser), `plex_libraries.py`, `system_info.py`,
  `templates/`, `static/`.
- `config/`: the `Config` dataclass, `load_config()`, paths and validation.
- `upgrade.py`: first-start migration of env vars and the settings schema steps (`_migrate_schema`).
- `jobs/`: `orchestrator.py` (`run_processing`), `dispatcher.py` (`JobDispatcher`, several jobs at once; its
  parts are `job_tracker.py` and the `dispatch_*.py` files),
  `worker.py` (`Worker`, `WorkerPool`, `resolve_per_item_pin`), `gpu_fallback.py` (files in a row
  that needed the CPU, per GPU), `file_results.py` (each file's outcome to its job's Files panel), `scan_jobs.py`
  (starts a library scan), `group_settings.py` (applies saved worker groups to the running workers),
  `lifecycle.py` (the steps every kind of job's runner shares).
- `jobs/`, `markers/` and `audio_jobs/` run jobs without a request: they read and write the job store
  (`web/jobs.py`, `get_job_manager`) and the settings (`web/settings_manager.py`, `get_settings_manager`) directly.
- `servers/`: one client per server type (`plex.py`, `emby.py`, `jellyfin.py`, with their parts in `plex_*.py` and
  `jellyfin_*.py`) behind `MediaServer` in `base.py`;
  `registry.py` (`ServerRegistry`) and `ownership.py` (`find_owning_servers`) decide who owns a path;
  `legacy.py` reads a single-Plex setup's flat `plex_*` settings as one server.
- `processing/`: `multi_server.py` (`process_canonical_path`, the per-file entry point), `preview_publish.py` (one
  file's previews, made once and written for every server), `publish_server.py` (one server's copy),
  `preview_frames.py` (its frames and their cache), `preview_sources.py` (what exists already and can be reused),
  `preview_cleanup.py`, `publish_results.py`, `generator.py` (`generate_images`: a file's frames),
  `ffmpeg_runner.py`, `filter_chain.py`, `hdr_detection.py`, `frame_cache.py`, `retry_cascade.py`, `ffmpeg_exits.py`
  (what an FFmpeg failure means), `keyframes.py`.
- `output/`: `OutputAdapter` in `base.py` and one publisher per layout: `plex_bundle.py`, `emby_sidecar.py`,
  `jellyfin_trickplay.py`, built by `factory.py` from a server's settings. `bif_writer.py` packs frames into a BIF,
  `journal.py` keeps the `.meta` notes that
  tell whether an output is current, `temp_files.py` the temp files writes go through, `delete_preview.py` removes a
  file's previews and `plex_hash.py` derives Plex's bundle hash.
- `gpu/`: GPU discovery for NVIDIA, AMD, Intel and Apple, VAAPI and Vulkan probes, FFmpeg capabilities; `cache.py`
  keeps what was found, `vulkan_diagnosis.py` says why Vulkan doesn't work and what to change.
- `markers/`: Intro & Credits. `pipeline.py` (`check_item`, `process_item`) takes a file through its steps, which are
  the `pipeline_*.py` files and `intro_passes.py`. The answers come from `sources/` (chapters, online databases,
  servers), `credits/` (credit text) and `audio/` (`season.py` and `season_*.py`: what a season's episodes share).
  `decide.py` and `decide_*.py` turn stored answers into markers, `store.py` and `store_*.py` keep both in
  `markers.db`, and `publishers/` has one publisher per server.
  Each decision carries a rule id and notes (`decision_rules.py`); code asks those, never the words of its reason. A stored
  answer's `state` works the same way.
  The order of the intro rules is written as two lists: `_INTRO_PASSES` in `intro_passes.py` (which stored answers are
  asked, until one gives an intro) and `_INTRO_STAGES` in `decide.py` (what one asking tries).
- `plex_db/`: reading and writing Plex's own database safely (locks, value encoding, what to write; `remote.py` asks
  a Plex database node to do it; `winplatform.py` and `macplatform.py` answer for those systems). Markers, loudness and
  voice activity all go through it, in the app and on a node. It imports none of the three.
- `loudness/`, `voice/`: loudness analysis and voice activity for Plex. Neither imports the other: what they share
  (the job runner, the settings block, which files are done, the follow-up jobs) is in `audio_jobs/`, whose
  `file_fault.py` says whether a failure is about the file.
- `library_health/`, `inspector/`, `search/`: the Library Health checks, the Inspector page's per-file status, and
  library search.
- `results_versions/`: which results version of a feature made a result, and the offer to redo older ones.
- `nodes/`: the app's side of nodes (`registry.py`, `client.py`, `executor.py`), and in `server/` the program a node
  runs.
- `plex_client.py` (Plex API with `retry_plex_call`), `bif_reader.py` (BIF parsing for the web viewer),
  `utils.py` (`sanitize_path`, `is_docker_environment`), `path_mapping.py` (a server's paths and this app's),
  `marker_types.py` (what a marker is and the limits it must fit), `version_check.py`, `release_notes.py` (What's New),
  `logging_config.py`.
- Jobs and scheduling: `job_kinds.py` (the contract for job types other than previews),
  `job_sources.py` (what started a job: its names, and whether a sender listed its files), `worker_groups.py`,
  `quiet_hours.py`, `join_delay.py`, `scan_filters.py`, `shutdown.py`.
- `allowed_paths.py`: the folders a path from a browser or webhook may be in (`safe_resolve_within`).
- Small shared modules, kept free of app imports where a Plex database node loads them: `bounded_process.py` (run a
  child process without waiting on it without limit), `supervise.py` (run a long one under the job's pause, cancel and
  time limit), `ffmpeg_text.py` (reading FFmpeg's stderr),
  `display_rotation.py`, `media_length.py` (when a file is cut short), `rating_key.py`, `time_of_day.py`,
  `freeze.py` (stops a running subprocess while processing is paused),
  `setting_values.py` (read a hand-edited setting as its type), `sqlite_maintenance.py`.

## Key design decisions

- **`settings.json` is the only source of truth.** Env vars only seed it on first start. Everything is editable in
  the UI and survives a container rebuild. Only infrastructure values (`CONFIG_DIR`, `WEB_PORT`, `PUID`, `PGID`,
  `TZ`, `CORS_ORIGINS`) stay live env vars. A schema change is a step in `upgrade.py`.
- **Workers follow their device.** A worker group is a set of workers on one device (a GPU or the CPU) with its own
  settings. A GPU worker uses the GPU and a CPU worker uses the CPU. When a GPU can't run a file
  (`CodecNotSupportedError`), another GPU that runs the same kind of job tries it, and the last GPU to fail it reruns
  it on its CPU. A disk stall or read error goes straight to the CPU rerun.
- **One entry point per file.** Webhooks, full scans and schedules all reach `process_canonical_path`, so a file is
  handled the same way whichever way it arrived. A job can pin itself to one server. A server's notification pins
  to the sender: any server's on its own `/api/webhooks/server/<id>` URL, Plex's on `/api/webhooks/plex` (when the
  payload identifies it), and Emby's or Jellyfin's on `/incoming`. A Plex event on `/incoming` and a path-only body go to
  every owning server.
- **Write only preview outputs.** The three preview publishers and the chapter thumbnail writer
  (`processing/chapters.py`) are the only code that writes files under a media or server folder. Markers, loudness and
  voice activity go through a server's API or into Plex's own database. The rules are in
  [.claude/rules/library-safety.md](.claude/rules/library-safety.md).
- **Atomic writes.** A BIF is packed to a temp file and renamed over the old one. Jellyfin trickplay goes to a
  staging folder and is renamed into place. A crash leaves the old preview.
- **Skip what is current.** The `.meta` journal records the source file's identity next to Emby and Jellyfin
  outputs, so a re-run skips a file that hasn't changed. Plex's bundle path is derived from the file's hash, so a
  changed file lands at a new path.
- **An upgrade never redoes expensive finished work by itself.** Redoing a large library can take nights, so when a
  release improves a feature's results the app offers **Redo** or **Keep**. A developer raises the feature's version in
  `results_versions/registry.py` (for Intro & Credits, next to the code that reads the file) only when its results
  change. The cheap Intro & Credits re-checks do run again automatically. A redo never replaces locked markers, or
  chapter images and loudness that Plex made itself.
- **Markers never trade story for coverage.** A wrong skip is worse than a missing one, and detection rules are
  general: nothing is tuned to one file, show or library.
- **Credits are checked by reading words.** Plex marks any on-screen text near the end as credits, which also skips
  signs, scoreboards and epilogue cards. The roll is found from its text boxes, and any other section counts only
  when its words are credit roles or names. Names over the final scenes count as credits; epilogue sentences and
  dedications are story. An episode whose last scene still plays behind the names (people talk, or the place from
  before the names goes on) starts its credits after it. With people talking and under 3 s of cards or logos after it,
  those credits and a credits chapter on the scene are dropped, unless the names are Japanese, Chinese or Korean
  (`credits/final_scene.py`). Everyday words in an episode's story, such as a sign, are no credits either, nor is
  any text there without credit roles or a list of names when the audio is all in languages with Latin letters.
- **A marker type's answer is a list of spans.** Credits can have several sections, so a scene inside them is never
  skipped. Plex and Jellyfin get every section. Emby holds one credits start per item and gets the first.
- **An intro is the title sequence**, with the theme montage before its card when that montage is the same in every
  episode. A recap, a cold open, a network ident and an episode title card are not part of it.
- **Voice activity matches Plex's own detector**: the same model, audio filter and track choice, so Plex's subtitle
  sync works from it as from its own. The one difference: when FFmpeg can't decode that track, another one is tried.
- **Docker only for the app.** The container is the supported deployment of the app; worker nodes may also run
  natively on macOS, and Plex database nodes on macOS or Windows. `utils.is_docker_environment()` gates
  container-specific behaviour.

## Testing and CI

- **Unit tests:** pytest with xdist (`--dist worksteal`) and a 70 percent coverage floor. Plex, Emby, Jellyfin,
  FFmpeg and the filesystem are mocked. Shared fixtures are in `tests/conftest.py`. HTTP behaviour is recorded
  in cassettes (`tests/servers/cassettes/`, `tests/servers/test_*_vcr.py`).
- **End to end:** Playwright drives the web UI (`tests/e2e/`, `-m e2e`).
- **CI** (`.github/workflows/ci.yml`): `lint` (ruff, prose check, actionlint), `typecheck` (mypy and the tooling
  tests), `unit` tests feeding the required `test` check and `e2e`, both split into shards (e2e by the durations stored
  in `.test_durations_e2e`), then the Docker image build and publish. The plugins
  and nodes have their own workflows.
- **Branches:** `dev` is the working branch and publishes the `:dev` image on every push. `main` moves only at
  release time, and `X.Y.Z` tags publish versioned images. The release steps are in
  [.agents/skills/release/SKILL.md](.agents/skills/release/SKILL.md).

## Where AI agents fit

The repo is built with a small team of Claude Code agents: a scout, planner, implementer, verifier and
reviewers. A person approves each plan before code is written and reads and merges every pull request. Agents never
merge, never push `dev` or `main`, and never touch a real media server. Hooks enforce the coding rules and the
tests. The map is in [.claude/README.md](.claude/README.md); the rules agents follow are in [AGENTS.md](AGENTS.md).

## Where to read next

- [README.md](README.md): what the app does and how to run it.
- [nodes/README.md](nodes/README.md): worker nodes and Plex database nodes.
- [.claude/rules/library-safety.md](.claude/rules/library-safety.md): what the app may write, and where.
- [CONTRIBUTING.md](CONTRIBUTING.md) and [AI_POLICY.md](AI_POLICY.md): how to contribute.
