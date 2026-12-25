---
name: release
description: Use when the user wants to cut a release of media_preview_generator — opens the dev to main release PR for the owner to merge, drafts plain-English release notes from the commits since the last tag, suggests the next semver tag, and publishes a GitHub release after explicit confirmation.
---

# Release

Cuts a release: opens a release pull request from `dev` to `main`, waits for the owner to merge it in the GitHub UI,
then publishes a GitHub release (which creates the version tag atomically). The agent never pushes `dev` or `main`.
The owner merges the release PR with a merge commit, not squash or rebase, so `main` contains `dev` but is no
longer identical to it. The git tag drives the package version (`pyproject.toml` uses setuptools-scm with
`write_to = _version.py`), so the tag must be bare semver with **no `v` prefix** (`4.1.0`, not `v4.1.0`).

Run only when the user explicitly asks to release. Per project policy, "finish"
or "do it all" does NOT authorize a release on its own.

## Guardrails

- Never force-push. Never delete tags or releases.
- Never touch `/data` (read-only Plex media).
- The `plugin-v*`, `emby-plugin-v*` and `marker-agent-v*` tags belong to separate components — ignore them entirely
  when finding the last release or computing the next version. Step 2b still checks all three on every release,
  because an app release rebuilds none of them.
- Stop and report if any preflight check fails. Do not "fix" a dirty tree or
  divergence automatically.

## Procedure

### 1. Preflight

```bash
git rev-parse --abbrev-ref HEAD          # must be "dev"
git status --porcelain                   # must be empty (clean tree)
git fetch origin --quiet
git rev-list --left-right --count origin/dev...dev    # must print "0<TAB>0": local dev equals origin/dev
git log origin/dev..origin/main --no-merges --oneline # must be empty: main has nothing dev lacks but merge commits
```

- Branch is not `dev` → stop, tell the user to switch to `dev`.
- Tree is dirty → stop, list the uncommitted files.
- Local `dev` is ahead of or behind `origin/dev` (either count is not 0) → stop. The agent can't push `dev`; the
  owner pushes or merges first.
- `main` has commits `dev` lacks (other than merge commits from earlier releases) → stop. It has diverged. Report and
  let the user resolve it.

Everything downstream (notes, release PR, tag) describes `origin/dev`, which the preflight made equal to local `dev`.

CI has no graphics cards, so the tests marked `gpu` never run there. Run them on a machine that has graphics cards with
`pytest -m gpu --no-cov`. A failure stops the release. If no such machine is available, say so in the confirmation
block.

### 2. Find the last release and draft notes

```bash
LAST_TAG=$(git tag --list --sort=-v:refname | grep -E '^[0-9]+\.[0-9]+\.[0-9]+$' | head -1)
git log "$LAST_TAG"..dev --pretty='%s'   # commit subjects since last release
git diff "$LAST_TAG"..dev --stat         # files touched, for context
```

If `$LAST_TAG` is empty (no semver tag found) → stop and report. Do not run the
`git log`/`git diff` with an empty left side; `..dev` would dump the entire
history and silently mis-scope the notes.

Write release notes for **end users**, not commit-speak:

- **Title**: short, plain English, names the headline change
  (e.g. "Stale-mount diagnostics & job-log polish"). No version number.
- **Description**: tight bullets grouped as **New** (from `feat:`) and
  **Fixes** (from `fix:`). Translate each into what a user notices. Drop
  pure-internal commits (`test:`, `chore:`, refactors) unless user-visible.
- Follow `.claude/rules/writing.md` ("Release notes"): one line per change, issue link at the end, a **Before you
  upgrade** section when the reader must act, no internal names, `@` mentions, measurements or dashes. The body is
  shown in the app's "What's new" popup, so run `python scripts/check_prose.py` on a draft file before publishing.

### 2b. Do the Plex database node or the plugins need a release too?

The node (Docker image, Windows zip, macOS tar.gz) is built only from a `marker-agent-vX.Y.Z` tag. Node fixes on dev
reach nobody until that tag is pushed, so check on every release:

```bash
python scripts/node_release_check.py --ref dev
```

- Exit 0: the node is unchanged since its last release. Nothing to do; say so in the confirmation block.
- Exit 1, "Node code changed": the node goes out with this release. Run it again with `--bump`, check the diff (only
  `AGENT_VERSION` and the two image tags change), and put the bump on a branch with its own PR to `dev`
  (`chore(nodes): Plex database node <NEW>`). The owner merges it; then restart from step 1. If the commits since
  the last node tag changed what a node user sees, add a line to the notes telling them to update the node (link the
  node release).
- Exit 1, "AGENT_VERSION is X but the last node release is Y": dev was bumped and never tagged. Release X with it.
- Exit 2: stop and report.

The Emby and Jellyfin plugins are also built only from their own tags (`emby-plugin-vX.Y.Z.W`,
`plugin-v10.11.X.Y`):

```bash
python scripts/node_release_check.py --plugins --ref dev
```

- Exit 0: neither changed. Say so in the confirmation block.
- Exit 1: each plugin it names goes out with this release. Propose its next version (the newest of its tags, plus
  one) for the confirmation block, and add a line to the notes when its users will notice the change.
- Exit 2: stop and report.

### 2c. Refresh the image's system packages

CI caches the image's apt layer by its text, and Dependabot raises neither an apt pin nor the base image's `-lsNN`
suffix. So on every release, in one branch with its own PR to `dev` (`chore(docker): refresh system packages`):

- Set `ARG APT_PACKAGES_DATE` in the `Dockerfile` to today. That rebuilds the layer with current packages.
- Look for a newer `linuxserver/ffmpeg:8.1.2-cli-lsNN` (`docker manifest inspect` on the next numbers). If there is
  one, raise both `FROM` lines, and check its labels (`docker image inspect`) against `_BASE_IMAGE_LABELS` in
  `tests/test_dockerfile_runtime.py`.
- Look for a newer `jellyfin-ffmpeg8` release. If there is one, raise `ARG JELLYFIN_FFMPEG_VERSION` in the
  `Dockerfile`, and `ffmpeg_version` with its sha256 in `nodes/macos/install-worker.sh` (a test keeps the two equal).

The owner merges it; then restart from step 1.

### 3. Suggest the next version

Parse the commit subjects from step 2 against `$LAST_TAG` (MAJOR.MINOR.PATCH):

- Any `feat:` since the last tag → bump **MINOR**, reset PATCH (`4.0.1` → `4.1.0`).
- Otherwise → bump **PATCH** (`4.0.1` → `4.0.2`).
- Breaking changes (`feat!:`, `BREAKING CHANGE`) → confirm a MAJOR bump with the user.

Propose the computed version and **ask the user to confirm or type a different
tag**. Always wait for their answer — the tag is theirs to decide.

### 4. Confirmation gate

Show the user one block: final **tag**, **title**, **description**, and from step 2b the **Plex database node** line
(unchanged, or `marker-agent-v<NEW>`) and the **plugins** line (unchanged, or each new plugin tag). State plainly that approving runs **open the release PR → owner merges it →
publish release** (and the node and plugin tags when there are any), and that publishing is the point of no return (it triggers any
CI/release pipeline). Wait for an explicit OK. Do not proceed on silence or ambiguity.

### 5. Publish (only after OK)

First run `safety-review` with `model: opus` on `git diff origin/main...dev`. The release pull request gets only
architecture-review in CI, so this is the one safety read of what ships. Fix HIGH findings first, and stop and report
if one can't be fixed. Then open the release pull request, and stop and tell the owner its URL:

```bash
gh pr create --base main --head dev --title "Release <TAG>" --body "<NOTES>"
```

The owner merges it in the GitHub UI. It needs the `ai-review (main)` check, which runs
architecture-review on release pull requests. After changing a pull request's base, push a commit or close and reopen
it so the new base's check runs. Wait for the owner to say it is merged, then publish against the merged commit:

```bash
git fetch origin --quiet
COMMIT=$(git rev-parse origin/main)       # the merge commit the owner made
gh release create "<TAG>" --target "$COMMIT" --title "<TITLE>" --notes "<NOTES>"
```

Pass the captured `$COMMIT` SHA as `--target`, not `main` — this tags the exact
merged commit, even if `main` advances concurrently. Tag pushes stay allowed.
`gh release create` creates the tag and publishes the release in one step.
Report the release URL it prints.

When step 2b bumped the node, tag the same commit right after the app release (the app tag first, so the node reports
this app version):

```bash
git tag -a "marker-agent-v<NEW>" "$COMMIT" -m "Plex database node <NEW>"
git push --no-verify origin "marker-agent-v<NEW>"
```

`marker-agent.yml` then builds the Docker image, the Windows zip and the macOS tar.gz, and publishes the node release
(not marked latest, so the app's update check still sees the app release). Wait for it and report its URL. A job that
fails on a registry rate limit (HTTP 429) is not the code: rerun the failed jobs once the run finishes.

When step 2b named a plugin, tag the same commit with its new version and push it:

```bash
git tag -a "emby-plugin-v<NEW>" "$COMMIT" -m "Emby plugin <NEW>"     # or "plugin-v<NEW>" for Jellyfin
git push --no-verify origin "emby-plugin-v<NEW>"
```

`emby-plugin.yml` or `jellyfin-plugin.yml` then builds and publishes that plugin's release. Wait for it and report its
URL.

## Failure handling

- The release PR can't merge (conflicts, or `ai-review` failing) → stop and report. The owner decides; never force
  anything.
- `gh release create` fails because the tag already exists → stop and report;
  do not overwrite. The user picks a new tag or deletes the bad one themselves.
