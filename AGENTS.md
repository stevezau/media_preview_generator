# Media Preview Generator

This file is for coding agents and the people steering them. Every tool reads it; Claude Code reaches it through
`.claude/CLAUDE.md`.

GPU-accelerated preview thumbnails (BIF files and Jellyfin trickplay) for Plex, Emby and Jellyfin. FFmpeg does
the work with hardware decoding (CUDA, VAAPI, QSV, VideoToolbox) in parallel workers. Docker is the only way to
deploy the app; worker and Plex database nodes may also run natively on macOS. The web UI is the only interface (no
CLI). The app also detects Intro & Credits markers and analyses loudness.

Before feature work, read [ARCHITECTURE.md](ARCHITECTURE.md) (ten-minute tour) and, if the feature has one, its
record under `docs/design/`. Environment-specific notes live in the gitignored `CLAUDE.local.md`.
Keep hostnames, IPs and personal paths out of everything committed.

## Commands

```bash
pip install -e ".[dev]"
gunicorn media_preview_generator.web.wsgi:app --bind 0.0.0.0:8080 --worker-class gthread --workers 1  # web UI

pytest --no-cov tests/test_config.py      # one file while editing (see Testing)
pytest                                    # full suite: parallel (xdist, worksteal), skips gpu + e2e + integration + tooling
pytest -m tooling --no-cov                # repo tooling: CI workflows, .claude hooks, docs site, dev scripts, markers_eval (CI `typecheck + tooling` job)
pytest -m tooling --no-cov tests/test_claude_hooks.py   # one tooling file: it is deselected without -m tooling
pytest -m e2e -n 8 --no-cov               # browser tests: never -n auto (see below)
ruff check . --fix && ruff format .
mypy                                      # CI fails on any error
# CI splits e2e by stored durations (pytest-split; unit splits by count). Regenerate after big e2e changes:
pytest -m e2e -n 8 --no-cov --timeout=120 --store-durations --clean-durations --durations-path=.test_durations_e2e   # e2e

python scripts/check_prose.py             # user-facing words (dashes, padding words); CI runs it
python scripts/generate_llms_full.py      # after editing docs/ (pages, _data/*.yml, nav); --check is the CI form
pytest -m tooling --no-cov -n 0 tests/test_docs_site.py   # builds the docs site

docker build -t media-preview-generator:dev .
```

## Architecture contract

```
media_preview_generator/
  config/ gpu/ jobs/ processing/ servers/ output/ markers/ loudness/ audio_jobs/ inspector/ search/ nodes/ library_health/
  web/            Flask app factory, routes (api_*.py per area), settings_manager, scheduler, webhooks
  plex_client.py  utils.py  upgrade.py  bif_reader.py
nodes/            remote worker and Plex database nodes (own CI)
emby-plugin/ jellyfin-plugin/   C# plugins (own CI)
tests/            flat tests/test_<topic>.py plus one folder per area; tests/e2e is Playwright
```

Data flow: Web UI -> `settings_manager` (settings.json) -> `load_config()` -> `job_runner` builds workers from
`gpu_config` -> `WorkerPool` -> `process_canonical_path()` (`processing/multi_server.py`) -> FFmpeg -> a
publisher in `output/` writes the preview.

- `servers/` talks to Plex, Emby and Jellyfin. `output/` writes previews. `processing/` routes a file to the servers
  that own it (`find_owning_servers`, then the per-item pin) and runs FFmpeg.
- `web/` is the only entry point. Route modules are thin; logic lives in the packages above.
- Python 3.11+; the Docker image is the only supported way to run the app in production.

## Testing

- Write the test first, then run only that file or `-k <name>`.
- Tests of what the app image doesn't ship (CI workflows, `.claude/`, the docs site, `scripts/`, `tools/`, the
  suite's own setup) carry `pytestmark = pytest.mark.tooling`. The unit shards skip them and the CI `typecheck + tooling` job runs
  them; a named file needs `-m tooling`, as e2e needs `-m e2e`. The stop gate sets `-m` itself, so it runs them.
- The full suite takes minutes and runs on GitHub (CI shards it). Locally run the scoped files plus
  `ruff check . && ruff format --check .`. `.agents/skills/scoped-tests/SKILL.md` says which files.
- On a shared host keep `PYTEST_XDIST_AUTO_NUM_WORKERS` at 8 (`.claude/settings.json` sets it) and run one pytest
  at a time. `.claude/hooks/pytest-serialize.sh` denies a pytest while another is in flight; wait and retry.
- `-m e2e`: cap at `-n 8`, never `-n auto`. Each worker starts about five Chromium processes, and enough of them
  exhaust the host's memory and get killed mid-test. CI runs e2e in 4 serial shards.
- External dependencies (Plex API, FFmpeg, filesystem) are mocked; see `.claude/rules/testing.md`.
- Break the code on purpose to prove a test has teeth only when the logic is risky. Undo it from a backup or by
  hand: `git checkout <file>` also wipes uncommitted work.

## Conventions

- Branches: `dev` is the default and working branch and every green `dev` push publishes the `:dev` image that users
  pull. `main` is the release branch. Tags are `X.Y.Z` (no `v`), plus `plugin-*`, `emby-plugin-*` and
  `marker-agent-*`. Releases follow `.agents/skills/release/SKILL.md` and only when the owner says "release".
- Conventional Commits (`feat:`, `fix:`, `docs:`, `test:`, `chore:`).
- Configuration: `settings.json` is the only source of truth. Env vars are one-time seeds migrated on first start.
  Infrastructure vars (`CONFIG_DIR`, `WEB_PORT`, `PUID`, `PGID`, `TZ`, `CORS_ORIGINS`) stay active.
  A schema change is a step in `upgrade.py` (`.agents/skills/settings-migration/SKILL.md`).
- GPU config is per device in settings (`gpu_config`: enabled, workers, ffmpeg_threads).
- Errors: custom exceptions, and `retry_plex_call()` with backoff for the Plex API. `CodecNotSupportedError` drives
  the FFmpeg fallback.
- Docker: `utils.is_docker_environment()` for container-specific behaviour.
- Throwaway lab servers for proofs: `docs/design/lab-servers.md`. Remove them afterwards.

## Security

- Never log or commit tokens. The Plex token comes from the web UI settings or the one-time `PLEX_TOKEN` seed.
- Web endpoints use `@login_required` or `@api_token_required`.
- Paths from users or webhooks go through `utils.sanitize_path()` and `_safe_resolve_within()` (`web/routes/_helpers.py`).
- Write only preview outputs: Plex BIFs into the Plex config folder; Emby BIFs and default-layout Jellyfin trickplay
  next to the video (so those users need a writable media mount); off-media Jellyfin trickplay into Jellyfin's
  config folder. Never write anything else under media paths. Details: `.claude/rules/library-safety.md`.

## Rules by area

Read the rules file for the files you touch before editing them. Claude Code loads a rule when it reads a file the
rule covers, not when it creates one, so open the rule yourself before writing a new file.

- Anything that writes previews or reads paths from outside (`output/`, `processing/`, `servers/`, `markers/`
  publishers, `web/webhooks.py`, `utils.py`): `.claude/rules/library-safety.md`.
- Python: `.claude/rules/python.md`. Tests: `.claude/rules/testing.md`.
- Docs-affecting code and `docs/`: `.claude/rules/docs.md`. Dockerfile and compose: `.claude/rules/docker.md`.
  Shell scripts: `.claude/rules/shell.md`.
- Every word a user reads (README, docs site, app UI, API and job-log text, release notes):
  `.claude/rules/writing.md`, including its glossary. Code comments: `.claude/rules/commenting.md`.

## Team

The agents are in `.claude/agents/`; each file states its goal, input, output and when it is done. In tools that
don't read that folder, follow the same split by hand. The main session orchestrates: for a whole issue it follows
`.agents/skills/deliver-issue/SKILL.md`, and to review a pull request `.agents/skills/review-pr/SKILL.md`, which
never runs the pull request's code. `python .claude/hooks/review_paths.py` lists the reviewers a change needs and when `safety-review` uses Opus.

Never paste raw command output or whole files into the main session. Agents never merge pull requests and
never push to `dev` or `main`. The owner merges in the GitHub UI. "Merge" in chat means "ready for me to merge". Agents
never touch a real media server or the user's library. The main session may edit code; the implementer is the
option for a large settled change.

Two things enforce this: the required checks `ai-review (dev)` and `ai-review (main)` (one per base branch; after
changing a pull request's base, push a commit or close and reopen it so the new base's check runs) run the reviewers a
pull request needs, and a local guard (`.claude/hooks/no_merge_guard.py`) refuses a pull request
merge, a merge, a label change, or any `gh api` write other than a comment or a pull request's title or body, `gh pr review`, a force push, a push to `dev` or `main`, and applying `ai-review-override`, and the
GitHub MCP equivalents. The stop gate (`.claude/hooks/stop_gate.py`) only runs ruff and the scoped tests; it does not
check reviewers, so run the ones the change needs before opening a pull request: `python .claude/hooks/review_paths.py`
prints them, and that file holds the path rules (including when `safety-review` uses Opus). The guard is a speed bump, not a
boundary; the GitHub ruleset and the `ai-review` checks are the boundary. An agent running under the owner's login can still add the `ai-review-override` label, so the label is
a speed bump locally too; the boundary there is the owner reading the pull request before it merges.

## Where a new rule goes

When a review finds a mistake worth preventing, encode it at the highest rung that can hold it: a lint rule or CI
check, then a test, then a hook in `.claude/settings.json`, then a skill in `.agents/skills/`, and only last a line
in this file. Prose is a request; the rest are enforced.
