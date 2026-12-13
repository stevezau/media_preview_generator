# Architecture

Media Preview Generator makes the scrubbing previews that Plex, Emby and Jellyfin show when you drag along a video's
timeline. It runs as one Docker container: a Flask web app, a pool of workers and FFmpeg. The web UI is the only
interface. The same container also finds Intro & Credits markers and analyses loudness. This page is the ten-minute
tour. For what the app does and how to run it, see [README.md](README.md).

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
tests/                     flat tests/test_<topic>.py plus one folder per area; tests/e2e is Playwright
tools/markers_eval/        offline evaluation for Intro & Credits detection
scripts/                   repo checks (check_prose.py), docs generation, release helpers
docs/                      the user docs site (mediapreviewgenerator.dev) and, under docs/design/, design records
.claude/ .agents/          the AI agent team, rules and skills
```

Inside `media_preview_generator/`:

- `web/`: `app.py` (Flask app factory, SocketIO), `auth.py` (access tokens, `@login_required`,
  `@api_token_required`), `settings_manager.py` (`settings.json`), `scheduler.py` (APScheduler),
  `webhooks.py` and `webhook_router.py`, `routes/` (one `api_*.py` module per area), `templates/`, `static/`.
- `config/`: the `Config` dataclass, `load_config()`, paths and validation.
- `upgrade.py`: first-start migration of env vars and the settings schema steps (`_migrate_schema`).
- `jobs/`: `orchestrator.py` (`run_processing`), `dispatcher.py` (`JobDispatcher`, several jobs at once),
  `worker.py` (`Worker`, `WorkerPool`, `resolve_per_item_pin`), `gpu_fallback.py` (GPU to CPU).
- `servers/`: one client per server type (`plex.py`, `emby.py`, `jellyfin.py`) behind `MediaServer` in `base.py`;
  `registry.py` (`ServerRegistry`) and `ownership.py` (`find_owning_servers`) decide who owns a path.
- `processing/`: `multi_server.py` (`process_canonical_path`, the per-file entry point), `ffmpeg_runner.py`,
  `filter_chain.py`, `hdr_detection.py`, `frame_cache.py`, `retry_cascade.py`, `generator.py` (`generate_bif`).
- `output/`: `OutputAdapter` in `base.py` and one publisher per layout: `plex_bundle.py`, `emby_sidecar.py`,
  `jellyfin_trickplay.py`. `journal.py` keeps the `.meta` notes that tell whether an output is current.
- `gpu/`: GPU discovery for NVIDIA, AMD, Intel and Apple, VAAPI and Vulkan probes, FFmpeg capabilities.
- `markers/`: Intro & Credits detection (`sources/`, `credits/`, `audio/`), the decision (`decide.py`) and one
  publisher per server (`publishers/`).
- `loudness/`, `library_health/`, `inspector/`, `search/`: loudness analysis, the Library Health checks, the
  Inspector page's per-file status, and library search.
- `audio_jobs/`: the Plex audio-job runner that loudness and voice activity share.
- `nodes/`: the app's side of remote nodes (`registry.py`, `client.py`, `executor.py`).
- `plex_client.py` (Plex API with `retry_plex_call`), `bif_reader.py` (BIF parsing for the web viewer),
  `utils.py` (`sanitize_path`, `is_docker_environment`), `worker_groups.py`, `version_check.py`.

## Key design decisions

- **`settings.json` is the only source of truth.** Env vars only seed it on first start. Everything is editable in
  the UI and survives a container rebuild. Only infrastructure values (`CONFIG_DIR`, `WEB_PORT`, `PUID`, `PGID`,
  `TZ`, `CORS_ORIGINS`) stay live env vars. A schema change is a step in `upgrade.py`.
- **Workers follow their device.** A worker group is a set of workers on one device (a GPU or the CPU) with its own
  settings. A GPU worker uses the GPU and a CPU worker uses the CPU. The one fallback is GPU to CPU when FFmpeg
  raises `CodecNotSupportedError`.
- **One entry point per file.** Webhooks, full scans and schedules all reach `process_canonical_path`, so a file is
  handled the same way whichever way it arrived. A job can pin itself to one server; a webhook from Emby or
  Jellyfin pins to the sender.
- **Write only preview outputs.** The three publishers are the only code that writes under a media or server
  folder. Their rules are in [.claude/rules/library-safety.md](.claude/rules/library-safety.md).
- **Atomic writes.** A BIF is packed to a temp file and renamed over the old one. Jellyfin trickplay goes to a
  staging folder and is renamed into place. A crash leaves the old preview.
- **Skip what is current.** The `.meta` journal records the source file's identity next to Emby and Jellyfin
  outputs, so a re-run skips a file that hasn't changed. Plex's bundle path is derived from the file's hash, so a
  changed file lands at a new path.
- **Docker only for the app.** The container is the supported deployment of the app; the worker and Plex database
  nodes may also run natively on macOS. `utils.is_docker_environment()` gates container-specific behaviour.

## Testing and CI

- **Unit tests:** pytest with xdist (`--dist worksteal`) and a 70 percent coverage floor. Plex, Emby, Jellyfin,
  FFmpeg and the filesystem are mocked. Shared fixtures are in `tests/conftest.py`. HTTP behaviour is recorded
  in cassettes (`tests/cassettes/`, `tests/test_servers_*_vcr.py`).
- **End to end:** Playwright drives the web UI (`tests/e2e/`, `-m e2e`).
- **CI** (`.github/workflows/ci.yml`): `lint` (ruff, prose check, actionlint), `typecheck` (mypy and the tooling tests), `unit` tests feeding the required `test` check and `e2e`, both
  split into shards by stored durations (`.test_durations`, `.test_durations_e2e`), then the Docker image build and publish. The plugins
  and nodes have their own workflows.
- **Branches:** `dev` is the working branch and publishes the `:dev` image on every push. `main` moves only at
  release time, and `X.Y.Z` tags publish versioned images. The release steps are in
  [.agents/skills/release/SKILL.md](.agents/skills/release/SKILL.md).

## Where AI agents fit

The repo is built with a small team of Claude Code agents: a scout, planner, implementer, verifier, and three
reviewers. A person approves each plan before code is written and reads and merges every pull request. Agents never
merge, never push `dev` or `main`, and never touch a real media server. Hooks enforce the coding rules and the
tests. The map is in [.claude/README.md](.claude/README.md); the rules agents follow are in [AGENTS.md](AGENTS.md).

## Where to read next

- [README.md](README.md): what the app does and how to run it.
- [nodes/README.md](nodes/README.md): worker nodes and Plex database nodes.
- [.claude/rules/library-safety.md](.claude/rules/library-safety.md): what the app may write, and where.
- [docs/design/](docs/design/): design records for larger features.
- [CONTRIBUTING.md](CONTRIBUTING.md) and [AI_POLICY.md](AI_POLICY.md): how to contribute.
