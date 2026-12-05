# AI agent setup: plan

Port the AI setup proven on the Shortlist repo to this repo: an in-repo agent team, enforcing hooks, `@claude`
on GitHub for the owner only, a no-tools issue bot, and a review skill. Modern, secure and simple; readable by a
stranger browsing the repo.

Reference implementation (read it, don't recreate from memory): the Shortlist repo (`stevezau/shortlist`,
branch `dev`). Map: `.claude/README.md`. Rules file: `AGENTS.md`.
Research and reasons: `.claude/docs/plans/ai-modernisation-plan.md` there.

## Owner decisions (2026-12-06)

- Issue bot does the same as Shortlist: labels, duplicate links, and a filtered first reply to strangers.
- `dev` becomes owner-only: a ruleset blocks every update to `dev` except the owner's, PR merges included.
  This closes the gap Shortlist left open, because `:dev` is a public image users pull.
- Full CI hardening: every action pinned by SHA, zizmor, CodeQL, Dependabot, and only the owner's push publishes.
- Opus is allowed for the planner agent and for independent security reviews of the issue bot.
- No tools on strangers' text, ever. `@claude` answers only the owner. No AI review runs automatically on PRs.

## How this repo differs from Shortlist

- Branches: `dev` is the default and working branch; `main` is the release branch. Release tags are `X.Y.Z`
  (no `v`), plus `plugin-*`, `emby-plugin-*`, `marker-agent-*`.
- CI (`.github/workflows/ci.yml`) publishes `stevezzau/media_preview_generator:dev` on every `dev` push and
  versioned images on tags. Users run `:dev`, so a bad merge ships to users.
- Real strangers file issues (50 of 54 in the last 90 days).
- No database migrations: the settings schema migrates in `media_preview_generator/upgrade.py`
  (`_CURRENT_SCHEMA_VERSION`, `_migrate_schema`). So Shortlist's migration-freeze hook does not apply.
- The suite is ~19k tests; pytest runs xdist with `--dist worksteal`. Cap at 8 workers on a shared host.
- Docs site: `https://mediapreviewgenerator.dev`. User-facing words follow `.claude/rules/writing.md`
  (`python scripts/check_prose.py` runs in CI).
- C# plugins (`emby-plugin/`, `jellyfin-plugin/`) and remote nodes (`nodes/`) have their own CI workflows.

## Piece by piece

Keep = copy and rename; adapt = rewrite for this repo; skip = not built, with the reason.

Rules and context
- `AGENTS.md` (adapt): primary rules file, under 200 lines. Built from today's `.claude/CLAUDE.md` plus
  Shortlist's Team, Architecture Review triggers and "Where a new rule goes" sections. `.claude/CLAUDE.md`
  becomes a stub that imports it (`@../AGENTS.md`) plus a short "Claude Code only" hooks note.
- Host-specific notes (machine names, local paths, lab hosts) leave committed files and go to the gitignored
  `CLAUDE.local.md` and `.claude/docs/local/`. Committed files say "the dev host" or similar.
- `.claude/rules/*.md` (keep ours, add path-scope front matter where missing). New `library-safety.md` (adapt
  from Shortlist's `plex-safety.md`): write only preview outputs, the allowed paths per server type, path
  sanitization, routing a file to the right server.
- Skills move to `.agents/skills/`; `.claude/skills` becomes a symlink to `../.agents/skills`.

Agents (`.claude/agents/`, each states goal, input, output, done-when, and pins a model)
- scout (haiku), planner (opus), implementer (sonnet), verifier (haiku), simplifier (sonnet): keep.
- test-lens (haiku): keep, tuned to this repo's bug shapes 1, 2, 7, 8 in `architecture-review.md`.
- docs-lens (haiku): adapt to `writing.md` and its glossary, `check_prose.py`, `generate_llms_full.py`.
- library-lens (sonnet): replaces privacy-lens. Can this change write outside preview outputs, corrupt a
  user's library, misroute a file to the wrong server, or skip path sanitization?
- architecture-review (opus): keep ours (the eight shapes); align its front matter with the others.

Skills (`.agents/skills/`)
- deliver-issue (adapt): issue to PR with gates; on GitHub it stops after the plan until the owner approves.
- review-pr (adapt): never runs, installs or checks out the PR's code.
- scoped-tests (adapt): map changed files to their test files.
- settings-migration (adapt from write-migration): how to add a schema step in `upgrade.py`.
- release (keep ours): it already holds this repo's tag order and traps.
- privacy-change, write-migration: skip (no equivalents here; library-lens and settings-migration cover them).

Hooks (`.claude/hooks/`, wired in `.claude/settings.json`, tests in `tests/test_claude_hooks.py`)
- ruff_after_edit.py: keep (ignore F401, F841, RUF100 while editing).
- pytest-serialize.sh: keep (count only processes whose `/proc/<pid>/comm` starts with python or pytest).
  `settings.json` env sets `PYTEST_XDIST_AUTO_NUM_WORKERS=8`.
- stop_gate.py: adapt. Edited Python must pass ruff and its scoped tests; gives up after 3 blocks; waits for
  another pytest. With `MPG_REQUIRE_REVIEWERS=1` (GitHub only) it also requires the reviewers the diff needs:
  test-lens for `.py`/`.js`; library-lens for `output/`, `processing/`, `servers/`, `markers/` publishers,
  `web/webhooks.py`, `utils.py`; docs-lens for `docs/`, `web/templates/`, `web/static/`, `README.md`.
- migration_freeze_guard.py: skip (no migration files).

CI hardening (`.github/`)
- Pin every `uses:` to a full commit SHA with a `# vX.Y.Z` comment, including composite actions in
  `.github/actions/`.
- zizmor in CI next to actionlint; fix findings or add a justified inline ignore.
- CodeQL workflow (python, javascript-typescript, actions).
- `.github/dependabot.yml`: github-actions, pip, docker, and npm for `.github/issue-bot`.
- Only the owner's push publishes images; an `owner-pushes-only` job fails loudly on any other push.
- `tests/test_workflow_policy.py`: every action SHA-pinned; only the owner's push publishes.
- Skip: release-reuses-green-run and the type-check ratchet (the repo already has a typecheck job).

GitHub bots
- `claude.yml` (adapt): owner comments only (`author_association == 'OWNER'`); official Claude app via OIDC;
  `CLAUDE_CODE_OAUTH_TOKEN`; `--model sonnet`; specific `--allowedTools`; `--append-system-prompt` naming the
  skills; runner installs Python deps and `bubblewrap socat`; `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB`;
  `MPG_REQUIRE_REVIEWERS=1`; harden-runner in egress block mode; fork PRs skipped.
- `triage.yml`, `stale.yml`, `scripts/issue_bot.py`, `scripts/issue_context.py`, `.github/issue-bot/`
  (adapt): two no-tools Claude calls on `opened` only, code is the only writer, strict reply filter, rate
  limits, labels via the `stevezau-bot` app token. Topic labels and missing-detail prompts fit this app; links
  allowed only to this repo's issues and `mediapreviewgenerator.dev`. `Pending User` is renamed
  `waiting response`.
- `tests/test_issue_bot.py` (one case per attack) and `tests/test_ai_workflow_policy.py` (no empty
  `--tools ""`; no tool-holding Claude on stranger events unless owner-gated; triage model only on `opened`;
  bot jobs mint the app token and lack `issues: write`; every Claude job has harden-runner).

Docs
- `.claude/README.md` (the map, with "What keeps the bots safe"), `AI_POLICY.md`, `ARCHITECTURE.md`.

## Build order

Three lanes from `dev`, each its own PR: (A) rules, agents, skills, hooks and docs; (B) CI hardening;
(C) GitHub bots. Then Architecture Review on B and C, independent security reviews of the issue bot, merge
in order B, C, A, then the owner's one-time setup and a live proof.

## Owner's one-time setup

- Install the Claude GitHub App and `stevezau-bot` on this repo.
- In an SSH terminal (not Claude's `!` prefix, which saves an empty secret):
  `gh secret set CLAUDE_CODE_OAUTH_TOKEN` and `gh secret set TRIAGE_APP_PRIVATE_KEY`.
- Rulesets and labels are created by the build session through the API.

## Live proof

One throwaway issue through the owner path and the stranger path (deleted after); one `@claude deliver` and
`go` on a small real issue; a check that a non-owner comment skips the job.
