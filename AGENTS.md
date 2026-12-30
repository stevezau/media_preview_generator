# Media Preview Generator

Makes the scrubbing previews (BIF files, Jellyfin trickplay) that Plex, Emby and Jellyfin show, with FFmpeg on GPU or
CPU workers. It also finds Intro & Credits markers and, for Plex, analyses loudness and finds voice activity. One
Docker container with a web UI and no CLI; nodes can also run natively.

[ARCHITECTURE.md](ARCHITECTURE.md) has the map and the reasons behind the design. Notes for one machine go in the
gitignored `CLAUDE.local.md`.

## Limits

- Agents never push to `dev` or `main`, and never touch a real media server or anyone's library.
- An agent merges into `dev` when the owner asks for that merge in chat, with `gh pr merge <number> --merge` as the
  whole command. Every merge into `dev` ships the `:dev` image to users. The owner merges into `main`, in the GitHub UI.
- The one merge an agent makes without asking is `python3 scripts/merge_low_risk.py <number>`, on its own pull request,
  once every check is green and nothing is left to fix. When it refuses, the merge waits for the owner: don't split or
  reword a change to get past it. A change to intro or credits detection first needs its results on real files, before
  and after, in the pull request.
- Try server behaviour on the test stack (`tests/integration/up.sh`).
- Write into media libraries and server config folders only what `.claude/rules/library-safety.md` lists, at the paths
  it lists.
- Never log or commit a token. Keep hostnames, IPs and personal paths out of everything committed.
- Paths from users, webhooks and servers go through `utils.sanitize_path()`, and through `safe_resolve_within()`
  (`allowed_paths.py`) when they must stay inside a folder.
- Web endpoints use `@login_required` or `@api_token_required`.
- Release only when the owner says "release": `.agents/skills/release/SKILL.md`.

## Commands

```bash
pip install -e ".[dev]"
pytest --no-cov tests/config/test_config.py       # the files that cover your change; the full suite runs on GitHub
pytest --no-cov -m tooling tests/test_x.py        # tests of CI, .claude/, docs/ and scripts/ are deselected without -m
pytest --no-cov -m e2e -n 8 tests/e2e/test_x.py   # never -n auto: the browsers exhaust the host's memory
ruff check . --fix && ruff format . && mypy
uv lock                                           # after a dependency change in pyproject.toml
python scripts/check_prose.py                     # after changing words a user reads
python scripts/generate_llms_full.py              # after changing docs/, and the tests that read it:
pytest --no-cov -m docs -n 8                      # also after changing a top-level Markdown file or a README
# before every push, about a minute: these fail most often on GitHub
ruff check . && ruff format --check . && mypy && pytest --no-cov -m "docs or tooling" -n 8
# after big e2e changes: CI splits them by these times
pytest --no-cov -m e2e -n 8 --timeout=120 --store-durations --clean-durations --durations-path=.test_durations_e2e
```

One pytest at a time, at most 8 workers: other sessions share the host. A hook refuses a second run; wait and retry.
`.agents/skills/scoped-tests/SKILL.md` maps changed files to tests.

## What the code doesn't tell you

- `settings.json` is the only source of truth. Env vars seed it on the first start, except the infrastructure ones. A
  schema change is a new step in `upgrade.py`, never an edit to a released one
  (`.agents/skills/settings-migration/SKILL.md`).
- Route modules stay thin; logic goes in the packages. Every file, however it arrived, goes through
  `process_canonical_path()`.
- Log with loguru. Call Plex through `retry_plex_call()`.
- A change a user notices updates `docs/` too: settings and endpoints in `reference.md`, the rest in the topic's own page
  or `guides.md`.
- Comments say why, not what, and hold no history.
- Write the test first. `git checkout <file>` to undo an experiment also wipes your uncommitted work.
- Conventional Commits. Tags are `X.Y.Z` without a `v`, plus `plugin-*`, `emby-plugin-*` and `marker-agent-*`.

## Read before you edit

Claude Code loads a rule when it reads a file the rule covers, not when it creates one.

- Anything that writes a preview, deletes one or takes a path from outside: `.claude/rules/library-safety.md`.
- Words a user reads (docs, app text, API errors, job logs, release notes): `.claude/rules/writing.md`.
- Tests: `.claude/rules/testing.md`.

## Working as a team

`.agents/skills/deliver-issue/SKILL.md` takes an issue to a merged pull request; `.agents/skills/review-pr/SKILL.md`
reviews someone else's, without running its code. `python .claude/hooks/review_paths.py` lists the reviewers a change
needs. Run them before opening a pull request: the required `ai-review` checks run the same ones. After changing a pull
request's base, push a commit or reopen it. [.claude/README.md](.claude/README.md) says what is enforced.

Merge `dev` into your branch only for a conflict, or when `dev` changed code yours relies on: each push reruns every
check. After a merge `dev` runs the tests again, and a red lint, unit, e2e or image build stops the `:dev` image.

To stop a mistake from coming back, use the first of these that can hold it: a lint rule or CI check, a test, a hook, a
skill, a line in this file.
