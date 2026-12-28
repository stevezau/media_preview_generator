# Contributing and development

Production runs in Docker with the web UI. This page is for working on the code.

Be respectful. Report a security problem privately: see the [security policy](SECURITY.md). Using an AI tool? Read
[AI_POLICY.md](AI_POLICY.md) first.

## How to contribute

### Reporting bugs

Check [existing issues](https://github.com/stevezau/media_preview_generator/issues) first, then use the
[bug report form](https://github.com/stevezau/media_preview_generator/issues/new?template=bug_report.yml).

### Suggesting features

Use the [feature request form](https://github.com/stevezau/media_preview_generator/issues/new?template=feature_request.yml).
Anything beyond a small fix needs an issue a maintainer has agreed to before you write it.

## Development setup<a id="prerequisites"></a><a id="quick-start"></a>

You need Python 3.11+, FFmpeg, Git, and Docker for image builds.

```bash
git clone https://github.com/stevezau/media_preview_generator.git
cd media_preview_generator
python -m venv venv
source venv/bin/activate  # Windows: .\venv\Scripts\activate
pip install -e ".[dev]"
pre-commit install        # optional: runs the checks on every commit
```

Run the web app (add `--reload` for live reload):

```bash
gunicorn --bind 127.0.0.1:8080 --worker-class gthread --workers 1 --threads 32 \
  "media_preview_generator.web.wsgi:app"
```

Keep `--workers 1`: job state, schedules and the frame cache live in the one process.

In the container, `DEV_RELOAD=true` turns on live reload.

## Checks

Before every push, run the docs and tooling tests, `ruff` and `mypy`. They take about a minute and fail most often on
GitHub.

```bash
pytest                          # unit tests (skips gpu, e2e, integration and tooling)
pytest tests/config/test_config.py -v   # one file
pytest -m "docs or tooling" --no-cov      # docs and repo tooling tests
ruff check . --fix && ruff format .
mypy                            # CI fails on any error
python scripts/check_prose.py   # wording of anything users read
```

- Browser tests: `pytest -m e2e -n 8 --no-cov`. Never use `-n auto` with them.
- Mock the Plex API and FFmpeg, and use the fixtures in `tests/conftest.py`. Conventions:
  [`.claude/rules/testing.md`](.claude/rules/testing.md).
- Real Plex, Emby and Jellyfin in Docker: [tests/integration/README.md](tests/integration/README.md).

## Code and commits

- Type hints on function signatures, Google-style docstrings, and [`loguru`](https://loguru.readthedocs.io/) for logs.
- [Conventional Commits](https://www.conventionalcommits.org/): `feat:`, `fix:`, `docs:`, `test:`, `chore:`.
- Branch from `dev`. `main` is the release branch.
- After changing a dependency in `pyproject.toml`, run `uv lock` with the uv version the `dev` extras install. To move
  one package without that, `uv lock --upgrade-package <name>`.
- A new endpoint goes in `web/routes/api_*.py` with `@api_token_required`, a test and a row in `docs/reference.md`.
- A new setting goes in `config/__init__.py`, in `_SAVE_SETTINGS_ALLOWED_FIELDS` (`web/routes/api_settings.py`, or saving
  it is ignored), in `config/limits.py` if it is a number, and in `docs/reference.md`.
- Code map and design: [ARCHITECTURE.md](ARCHITECTURE.md). Repo conventions: [AGENTS.md](AGENTS.md).

## Pull requests

Open pull requests against `dev`.

- Run the checks above and update the docs your change affects.
- Describe the change, link the issue, and add screenshots for UI changes.
- CI and an AI review check it, then the maintainer decides whether it goes in. A pull request from a fork gets its AI
  review when the maintainer asks for it.

## Docs

The docs site is Jekyll, from `docs/`. Don't use Liquid in pages (add `render_with_liquid: false` to a page that quotes
`{{ }}`). Preview it with Docker:

```bash
docker run --rm -it -p 4000:4000 -u "$(id -u):$(id -g)" -e HOME=/tmp -e BUNDLE_PATH=/tmp/bundle \
  -v "$PWD/docs:/docs" -w /docs ruby:3.4-bookworm \
  sh -c 'bundle install --quiet && bundle exec jekyll serve --host 0.0.0.0'
```

After changing anything under `docs/`, run `python scripts/generate_llms_full.py` and commit `docs/llms-full.txt`
(tests fail when it is out of date).

The screenshots come from the app with made-up servers and files:
`python tests/e2e/snapshots/regen_readme.py --out docs/images/`. It needs `playwright install chromium`. Set
`SCREENSHOT_SCRUB` to a comma-separated list of names to keep out of the pictures, such as your own domain.

## Docker build

```bash
docker build -t media-preview-generator:dev .
docker run --rm -p 8080:8080 -v $(pwd)/config:/config media-preview-generator:dev
```

## CI/CD for forks

| Workflows | What a fork needs to do |
|---|---|
| `ci.yml` (tests and images) | Change `DOCKER_IMAGE` at the top to your Docker Hub namespace |
| `ai-review.yml`, `claude.yml` | Add `CLAUDE_CODE_OAUTH_TOKEN`, or disable them |
| `triage.yml`, `stale.yml` | Set `client-id` in both to your own GitHub App and add its key (`triage.yml` also needs `CLAUDE_CODE_OAUTH_TOKEN`), or disable them |
| The others | Nothing |

Repository secrets (**Settings → Secrets and variables → Actions**):

| Secret | Used for |
|---|---|
| `DOCKER_USERNAME` / `DOCKER_PASSWORD` | Push the app image to Docker Hub (`ci.yml`) |
| `DOCKERHUB_TOKEN` | Sync `DOCKERHUB_README.md` to Docker Hub on tag pushes (`ci.yml`) |
| `CODECOV_TOKEN` | Upload coverage to Codecov (`ci.yml`) |
| `PLEX_CLAIM_TOKEN` | Optional: claims the test Plex server, for Plex Pass features (`ci.yml`) |
| `CLAUDE_CODE_OAUTH_TOKEN` | AI reviews and the issue bot |
| `TRIAGE_APP_PRIVATE_KEY` | The GitHub App that labels and closes issues |

## Releases

The maintainer releases from `main`, following [the release steps](.agents/skills/release/SKILL.md). The app's tag is
the bare version (`5.2.3`, no `v`). The plugins and the Plex database node have their own tags: `plugin-v10.11.X.Y`
(both Jellyfin builds), `emby-plugin-v*` and `marker-agent-v*`.

### Building the Jellyfin plugin locally

Pick the Jellyfin version with `-p:JellyfinAbi` (default `10.11`):

```bash
cd plugins/jellyfin
# Jellyfin 10.11 (.NET 9)
docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -v "$PWD:/src" -w /src mcr.microsoft.com/dotnet/sdk:9.0 \
    dotnet build -c Release -p:JellyfinAbi=10.11 -o out/10.11
# Jellyfin 12.0 (.NET 10): clear obj/ first when switching
rm -rf obj
docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -v "$PWD:/src" -w /src mcr.microsoft.com/dotnet/sdk:10.0 \
    dotnet build -c Release -p:JellyfinAbi=12.0 -o out/12.0
```

Run its tests the same way, one Jellyfin family at a time:

```bash
docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -v "$PWD:/src" -w /src mcr.microsoft.com/dotnet/sdk:9.0 \
    dotnet test tests -c Release -p:JellyfinAbi=10.11
```

Copy `out/<abi>/Jellyfin.Plugin.MediaPreviewBridge.dll` into `<jellyfin-config>/plugins/MediaPreviewBridge_<version>/` and restart Jellyfin.

### Building the Windows node

On Windows with Python 3.12 and a git clone with its tags (the build reads the app's version from them):

```powershell
powershell -ExecutionPolicy Bypass -File nodes\windows\build.ps1
```

This makes `dist\PlexDbNode\`, with `PlexDbNode.exe` and `PlexDbNode-debug.exe` (the same program with a console).
`nodes/standalone/smoke_test.py` checks a build against a throwaway Plex folder.

### Building the macOS node

On a Mac with Apple silicon, with Python 3.12 (`python3.12` on `PATH`, or `PYTHON=/path/to/python3.12`) and a git clone
with its tags:

```bash
nodes/macos/build.sh
```

This makes `dist/PlexDbNode/`. `install.sh` and `install-worker.sh` load `nodes/macos/_common.sh` from their own folder,
so any package that ships one of them ships `_common.sh` too.
