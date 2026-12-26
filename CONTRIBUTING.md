# Contributing and development

The supported way to run the app in production is Docker and the web UI. This page is for developing and testing the code: it runs the web app locally.

## Code of conduct

Be respectful. This project is for Plex, Emby and Jellyfin users alike.

## How to contribute

### Reporting bugs

Check [existing issues](https://github.com/stevezau/media_preview_generator/issues) first, then open one with the [bug report form](https://github.com/stevezau/media_preview_generator/issues/new?template=bug_report.yml). It asks for the app version, your OS, GPU and Docker setup, and the relevant logs.

Report a security problem privately instead: see the [security policy](SECURITY.md).

### Suggesting features

Check [existing issues](https://github.com/stevezau/media_preview_generator/issues) for similar requests, then open one with the [feature request form](https://github.com/stevezau/media_preview_generator/issues/new?template=feature_request.yml). Describe the use case and your proposed solution.

## Development setup

### Prerequisites

- Python 3.11+
- FFmpeg installed locally (for testing media processing)
- Docker (for container builds)
- Git

### Quick start

```bash
git clone https://github.com/stevezau/media_preview_generator.git
cd media_preview_generator
python -m venv venv
source venv/bin/activate  # Linux/macOS (use .\venv\Scripts\activate on Windows)
pip install -e ".[dev]"

# Verify
pytest
ruff check .
mypy  # CI fails on any error
```

### Running the app

```bash
# Web UI with gunicorn, as in production
gunicorn \
  --bind 0.0.0.0:8080 \
  --worker-class gthread \
  --workers 1 --threads 8 \
  "media_preview_generator.web.wsgi:app"

# With live reload (the same as DEV_RELOAD=true in the container)
gunicorn --reload \
  --bind 127.0.0.1:8080 \
  --worker-class gthread \
  --workers 1 --threads 8 \
  "media_preview_generator.web.wsgi:app"
```

## Python package versions

`uv.lock` has the exact version and hash of every Python package, for every platform. The Docker image, CI and the
macOS worker installer install from it. After you change a dependency in `pyproject.toml`, run:

```bash
uv lock
```

Use the uv version that `pyproject.toml` pins in the `dev` extras (`pip install -e ".[dev]"` installs it). To move one
package without a change in `pyproject.toml`, run `uv lock --upgrade-package <name>`. Dependabot proposes updates and
edits `uv.lock` itself.

## Code style

### Python

- Format and lint with `ruff format` and `ruff check`.
- Type hints are required on function signatures.
- Docstrings use Google style with Args, Returns and Raises.
- Log with [`loguru`](https://loguru.readthedocs.io/), not stdlib `logging`.

```bash
# Check and fix
ruff check . --fix
ruff format .
```

### Pre-commit hook

Install [pre-commit](https://pre-commit.com/) to format on every commit:

```bash
pip install pre-commit
pre-commit install
```

It runs the checks in `.pre-commit-config.yaml`, ruff among them, before each commit.

### Commit messages

Follow [Conventional Commits](https://www.conventionalcommits.org/):

```
feat: Add AMD GPU support
fix: Handle missing BIF directory
docs: Update Docker configuration guide
test: Add tests for SettingsManager
```

## Testing

```bash
pytest                                          # Unit tests (skips gpu, e2e, integration and tooling)
pytest --cov=media_preview_generator             # With coverage
pytest tests/config/test_config.py -v                  # Specific file
pytest -m tooling --no-cov                      # Repo tooling and docs tests (skipped by default)
pytest tests/ --ignore=tests/e2e -x             # Quick tests only
```

### Writing tests

- Use the fixtures in `tests/conftest.py`.
- Mock external dependencies (Plex API, FFmpeg).
- Conventions and examples: `.claude/rules/testing.md`.

## Architecture

[ARCHITECTURE.md](ARCHITECTURE.md) has the code map and the main design decisions. Keep these in mind when changing the web tier:

- Run a single Gunicorn worker. Job state, schedules, and the in-memory frame cache all live in-process. Two or more Gunicorn workers would split that state, and one worker's job would be invisible to the other. The `gthread` worker class with a high thread count handles concurrency inside the one process.
- WebSocket transport is Flask-SocketIO in `threading` mode, so one Gunicorn worker serves REST and WebSocket without an event-loop framework like eventlet.
- Long jobs (a full library job can take hours) survive default reverse-proxy timeouts because the Dashboard follows progress over WebSocket, so no HTTP request stays open.

Running more than one process would mean moving that state (frame cache, scheduler, SocketIO) to a shared service such as Redis.

## Key development tasks

### Adding an API endpoint

1. Add route in the appropriate `web/routes/api_*.py` module:
   ```python
   @api.route('/new-endpoint')
   @api_token_required
   def new_endpoint():
       return jsonify({'data': 'value'})
   ```
2. Add test in `tests/`
3. Update API documentation in `docs/reference.md`

### Adding a configuration option

1. Add field to the `Config` dataclass in `config/__init__.py`
2. Add loading / defaulting logic in `load_config()` (also in `config/__init__.py`); path/validation helpers live in `config/paths.py` and `config/validation.py`
3. Add to `web/settings_manager.py` if the option is web-configurable
4. Update `mock_config` fixture in `tests/conftest.py`
5. Document in `docs/reference.md`

### Editing a docs page

The docs site is Jekyll (`docs/_config.yml`, theme in `docs/_layouts`, `docs/_includes`, `docs/assets`).
Pages are plain GitHub-flavoured Markdown so they also read well on github.com: no Liquid in pages
(add `render_with_liquid: false` to a page that quotes `{{ }}` template syntax).

Preview it with Docker, no Ruby needed:

```bash
docker run --rm -it -p 4000:4000 -u "$(id -u):$(id -g)" -e HOME=/tmp -e BUNDLE_PATH=/tmp/bundle \
  -v "$PWD/docs:/docs" -w /docs ruby:3.4-bookworm \
  sh -c 'bundle install --quiet && bundle exec jekyll serve --host 0.0.0.0'
```

After changing anything under `docs/` (a page, `_data/*.yml`, or the `nav` in `_config.yml`),
regenerate `docs/llms-full.txt` (every docs page in one file, for AI agents):

```bash
python scripts/generate_llms_full.py         # writes docs/llms-full.txt
python scripts/generate_llms_full.py --check # CI-style: exits non-zero if it's stale
```

`tests/test_llms_full.py` fails the build if `docs/llms-full.txt` drifts. `tests/test_docs_site.py`
builds the real site (host Bundler, or the `ruby` Docker image when there is no Ruby).

### Updating the screenshots

The README and docs site screenshots come from the app running with made-up servers and files:

```bash
python tests/e2e/snapshots/regen_readme.py --out docs/images/
```

It needs the Chromium that `playwright install chromium` downloads. Set `SCREENSHOT_SCRUB` to a comma-separated list
of names to keep out of the pictures, such as your own domain.

## Docker build

```bash
# Build the image
docker build -t media-preview-generator:dev .

# Run the development image
docker run --rm -p 8080:8080 -v $(pwd)/config:/config media-preview-generator:dev

# Multi-architecture build
docker buildx build --platform linux/amd64,linux/arm64 \
  -t stevezzau/media_preview_generator:dev --push .
```

## CI/CD for forks

The GitHub Actions workflows live in `.github/workflows/`:

| Workflow | Purpose | Fork action |
|---|---|---|
| `ci.yml` | Lint (ruff, actionlint), unit and e2e tests, integration tests, Docker image build/push for `dev` and tags | Change `DOCKER_IMAGE` (top of the file) to your Docker Hub namespace |
| `docker-pr.yml` | Builds per-PR Docker previews on GHCR (needs the `build-docker` label) | Nothing to change |
| `docker-pr-cleanup.yml` | Removes PR-preview images when PRs close | Nothing to change |
| `docs.yml`, `docs-check.yml` | Build and publish the Jekyll docs site; run the docs tests on docs-only pushes to `dev` | Nothing to change |
| `emby-plugin.yml`, `jellyfin-plugin.yml`, `plugins-ci.yml` | Build and release the Emby and Jellyfin plugins | Nothing to change |
| `marker-agent.yml` | Builds and publishes the Plex database node image to GHCR, and attaches the Windows and macOS node downloads to the release, on `marker-agent-v*` tags | Nothing to change |
| `windows-node.yml`, `macos-node.yml`, `macos-worker-node.yml` | Test the Windows and macOS nodes on pull requests that touch them | Nothing to change |
| `ai-review.yml`, `claude.yml` | AI review of pull requests, and answers to `@claude` | Needs `CLAUDE_CODE_OAUTH_TOKEN`; disable them if you don't use Claude |
| `triage.yml`, `stale.yml` | Label new issues and close quiet ones | Set `client-id` in both files to your own GitHub App and add its key; `triage.yml` also needs `CLAUDE_CODE_OAUTH_TOKEN`. Disable them otherwise |

Repository secrets (**Settings → Secrets and variables → Actions**):

| Secret | Used by | Purpose |
|---|---|---|
| `DOCKER_USERNAME` / `DOCKER_PASSWORD` | `ci.yml` | Push the app image to Docker Hub |
| `DOCKERHUB_TOKEN` | `ci.yml` (tag pushes) | Sync `DOCKERHUB_README.md` to the Docker Hub description |
| `CODECOV_TOKEN` | `ci.yml` | Upload test coverage to Codecov (drives the README coverage badge) |
| `PLEX_CLAIM_TOKEN` | `ci.yml` | Optional: claims the Plex container used by the real-server tests, for Plex Pass features. The tests run without it |
| `CLAUDE_CODE_OAUTH_TOKEN` | `ai-review.yml`, `claude.yml`, `triage.yml` | Run the AI reviews and the issue bot |
| `TRIAGE_APP_PRIVATE_KEY` | `triage.yml`, `stale.yml` | The GitHub App that labels and closes issues |

`docker-pr.yml`, `docker-pr-cleanup.yml` and `marker-agent.yml` publish to GHCR with the built-in `GITHUB_TOKEN`.

## Debugging

Set the log level to DEBUG in **Settings**, then open a shell in the container if you need one:

```bash
docker exec -it media-preview-generator /bin/bash
```

Check detected GPUs in the web UI under **Settings** → **Processing options** → **GPU device tuning**.

## Pull requests

Open pull requests against `dev`.

1. Before submitting:
   - All tests pass: `pytest` and `pytest -m tooling`
   - Code formatted: `ruff format .`
   - No lint errors: `ruff check .`
   - No type errors: `mypy`
   - Documentation updated if needed

2. In the description:
   - Describe the change
   - Link to related issues
   - Screenshots for UI changes

3. After the merge:
   - Delete your feature branch
   - Update your fork

Using an AI tool? Read [AI_POLICY.md](AI_POLICY.md) first.

## Releases

The maintainer merges a release pull request from `dev` into `main`, then publishes a GitHub release (steps: [.agents/skills/release/SKILL.md](.agents/skills/release/SKILL.md)). Its tag is the bare version (`5.2.3`, no `v`), and `setuptools-scm` reads the package version from it. GitHub Actions builds and pushes the Docker image from the tag. The release notes follow the "Release notes" rules in `.claude/rules/writing.md` and appear in the app's "What's new" popup.

The plugins and the Plex database node have their own tags, so an app release never includes them:

- `plugin-v10.11.X.Y` builds both Jellyfin DLLs (`10.11.X.Y` and `12.0.X.Y`) and attaches both zips to one release. `.github/workflows/jellyfin-plugin.yml` also deploys the updated `manifest.json` (two `versions` entries, `targetAbi` `10.11.0.0` and `12.0.0.0`) with the docs site, which is how Jellyfin's catalogue sees the new version. Pull requests that touch the plugin build both in `.github/workflows/plugins-ci.yml`.
- `emby-plugin-v*` builds the Emby plugin.
- `marker-agent-v*` builds the Plex database node image and attaches the Windows and macOS node downloads to the release.

### Building the Jellyfin plugin locally

There is one build per Jellyfin release family, picked with `-p:JellyfinAbi` (default `10.11`):

```bash
cd jellyfin-plugin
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

This makes `dist\PlexDbNode\` (about 25 MB) with `PlexDbNode.exe` (no window, what the logon entry runs) and `PlexDbNode-debug.exe` (the same program with a console). Only the Plex database role's libraries (`requirements-windows.txt`) are bundled, not FFmpeg or GPU libraries.

`nodes/standalone/smoke_test.py` starts a build against a throwaway Plex folder and checks it answers and sees the database held open. `.github/workflows/windows-node.yml` runs it on every change, then installs the build both ways (logon entry and `-AtStartup`), calls it and uninstalls it.

### Building the macOS node

On a Mac with Apple silicon, with Python 3.12 (`python3.12` on `PATH`, or `PYTHON=/path/to/python3.12`) and a git clone with its tags:

```bash
nodes/macos/build.sh
```

This makes `dist/PlexDbNode/` with the `PlexDbNode` program, signed ad hoc by PyInstaller. Windows and macOS share the entry point (`nodes/standalone/plex_db_node.py`), the smoke test and the bundled libraries (`nodes/windows/requirements-windows.txt`). `.github/workflows/macos-node.yml` runs the Plex database tests on a Mac, builds the node, smoke-tests it, then installs it with `install.sh`, calls it and uninstalls it. `install.sh` and `install-worker.sh` source `nodes/macos/_common.sh` from their own folder, so every package that ships one of them ships `_common.sh` beside it. `.github/workflows/macos-worker-node.yml` installs the newest release with `install-worker.sh`, calls it and uninstalls it.
