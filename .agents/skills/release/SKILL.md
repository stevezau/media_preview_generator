---
name: release
description: Use when the owner says "release" for media_preview_generator. Drafts the notes, suggests the version, opens the dev to main release PR for the owner to merge, and publishes the GitHub release after an explicit OK.
---

# Release

Run only when the owner says "release". "Finish" or "do it all" doesn't mean release.

Never push `dev` or `main`, never force-push, and never delete a tag or release. If a check below fails, stop and report;
don't repair a dirty tree or a diverged branch yourself.

## 1. Preflight

```bash
git fetch origin --quiet
git rev-parse --abbrev-ref HEAD                       # dev
git status --porcelain                                # empty
git rev-list --left-right --count origin/dev...dev    # 0  0
git log origin/dev..origin/main --no-merges --oneline # empty: main has nothing dev lacks
```

If `CREDITS_TEXT_CHANGES` or `SEASON_AUDIO_CHANGES` has a new entry since the last tag that isn't `EVERYTHING`, a redo
leaves files out. Read a random sample of those files again with the new version. One that comes out better stops the
release: widen the entry.

CI has no graphics cards. Run `pytest -m gpu --no-cov` on a machine that has them: a failure stops the release. If there is
no such machine, say so in the confirmation block.

## 2. Nodes, plugins and system packages

An app release rebuilds none of the Plex database node, the Emby plugin or the Jellyfin plugin. Each is built only from its
own tag, so a fix on `dev` reaches nobody until that tag is pushed.

```bash
python scripts/node_release_check.py --ref dev             # the node
python scripts/node_release_check.py --plugins --ref dev   # both plugins
```

- Exit 0: unchanged. Exit 2: stop and report.
- "Node code changed": run it again with `--bump` (only `AGENT_VERSION` and the two image tags change) and open a PR to
  `dev`, `chore(nodes): Plex database node <NEW>`.
- "AGENT_VERSION is X but the last node release is Y": it was bumped and never tagged. Release X now.
- A plugin it reports as "changed since" goes out with this release, at its newest tag's version plus one.
- When a node or plugin user will notice the change, add a line to the notes telling them to update.

CI caches the image's system packages, and Dependabot doesn't raise them. On a branch with its own PR to `dev`
(`chore(docker): refresh system packages`):

- set `ARG APT_PACKAGES_DATE` in the `Dockerfile` to today;
- raise both `linuxserver/ffmpeg:<version>-cli-lsNN` lines if a newer `lsNN` exists (`docker manifest inspect`), and check
  its labels against `_BASE_IMAGE_LABELS` in `tests/test_dockerfile_runtime.py`;
- raise `ARG JELLYFIN_FFMPEG_VERSION` if `jellyfin-ffmpeg8` has a newer release, with `ffmpeg_version` and its sha256 in
  `nodes/macos/install-worker.sh`.

After the owner merges either PR, start again from step 1.

## 3. Notes and version

```bash
LAST_TAG=$(git tag --list --sort=-v:refname | grep -E '^[0-9]+\.[0-9]+\.[0-9]+$' | head -1)   # empty: stop
git log "$LAST_TAG"..dev --pretty='%s'
```

- App tags are bare (`4.1.0`, no `v`): the tag sets the package version. The `plugin-v*`, `emby-plugin-v*` and
  `marker-agent-v*` tags belong to other parts; never count them here.
- Write the title and notes for the person upgrading, as `.claude/rules/writing.md` ("Release notes") says. The app shows
  them in its What's new popup. Run `python scripts/check_prose.py` on the draft.
- A `feat:` since the last tag raises MINOR, otherwise PATCH. A breaking change may be MAJOR: ask.

## 4. Confirmation

Show one block: the tag, the title, the notes, and a line each for the node and the plugins (unchanged, or the new tag). Say
that an OK means: open the release PR, the owner merges it, then publish, which can't be undone. Wait for an explicit OK. The
tag is the owner's to choose.

## 5. Publish

1. Open the PR as a draft. While it is open, `scripts/merge_low_risk.py` merges nothing, so what you read next is what
   ships.

   ```bash
   gh pr create --draft --base main --head dev --title "Release <TAG>" --body "<NOTES>"
   git fetch origin --quiet
   ```

2. Run `safety-review` with `model: opus` on `git diff origin/main...origin/dev`. CI gives a release PR only
   architecture-review, so this is the one safety read of what ships. A HIGH finding stops the release until it is fixed.
   Then run `gh pr ready`, give the owner the URL and wait until they say it is merged. They use a merge commit, not squash
   or rebase.

3. Tag the exact commit they made, not `main`, which can move:

   ```bash
   git fetch origin --quiet
   COMMIT=$(git rev-parse origin/main)
   gh release create "<TAG>" --target "$COMMIT" --title "<TITLE>" --notes "<NOTES>"
   ```

4. Then tag the same commit for the node and each plugin from step 2. The app tag comes first, so the node reports this app
   version.

   ```bash
   git tag -a "marker-agent-v<NEW>" "$COMMIT" -m "Plex database node <NEW>"   # emby-plugin-v<NEW>, plugin-v<NEW> (Jellyfin)
   git push --no-verify origin "marker-agent-v<NEW>"
   ```

5. Wait for each workflow and report every release URL. A job that failed on a registry rate limit (HTTP 429) can be rerun
   once the run ends.

If the PR can't merge or a tag already exists, stop and report. Never overwrite a tag.
