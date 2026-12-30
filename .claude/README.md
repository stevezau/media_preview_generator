# How this repo works with AI agents

A small team of Claude Code agents builds this app, and everything they use is in the repo. The rules they follow are in
[AGENTS.md](../AGENTS.md); how the app works is in [ARCHITECTURE.md](../ARCHITECTURE.md). Contributing with your own AI
tools: [AI_POLICY.md](../AI_POLICY.md).

```
issue -> scout (facts) -> planner (plan) -> owner approves -> implementer (tests first, then code)
      -> verifier (tests, lint) -> reviewers in parallel -> fixes -> PR -> owner says merge (low risk: the agent)
```

| Agent | Model | Job |
|---|---|---|
| [scout](agents/scout.md) | Haiku | Finds facts in the code |
| [planner](agents/planner.md) | Opus | Turns an issue into a plan |
| [implementer](agents/implementer.md) | Sonnet | Writes the tests and the code |
| [verifier](agents/verifier.md) | Haiku | Runs tests, linters and builds |
| [code-review](agents/code-review.md) | Sonnet | Simplest code, reuse, tests that can fail |
| [safety-review](agents/safety-review.md) | Sonnet, Opus on risky changes | Library writes, secrets, auth, migrations, concurrency, FFmpeg |
| [docs-review](agents/docs-review.md) | Haiku | The words a user reads |
| [architecture-review](agents/architecture-review.md) | Sonnet | The design of the whole change |

`agents/` has the team, `rules/` what loads with the files it covers, `hooks/` the scripts below, and `skills/` links to
[`.agents/skills/`](../.agents/skills/), procedures shared with other AI tools.

## What is enforced

- Ruff runs after every edit to a Python file. One test run at a time. A session can't finish while the Python it changed
  fails ruff or its tests; the gate lets go after three tries.
- `ai-review` in CI runs the reviewers `.claude/hooks/review_paths.py` picks, and must pass before a merge.
- A pull request that changes a gate file fails `ai-review` until the owner has read it and overrides. Gate files are
  what runs commands or steers agents (`is_gate_file` in `scripts/ai_review.py`). A release pull request is exempt: its
  changes passed the gate on `dev`.
- An agent merges into `dev` when the owner asks in chat. Without asking, it may merge only its own low-risk pull request,
  with [merge_low_risk.py](../scripts/merge_low_risk.py). Low risk is docs pages, new test files, and the code that only
  calculates where an intro or the credits are, with its tests: at most 800 lines, every check green, nothing above LOW
  in the AI review of that push, and no release pull request open. Keep a pull request a draft to stop it.
- Rulesets: `dev` and `main` take only pull requests with green required checks and can't be force-pushed or deleted.
  A pull request into `dev` needn't have the latest `dev` in it: that made every open one rerun its checks after each
  merge. Two that clash show up in the runs on `dev` after the second merge. A red lint, unit, e2e or image build there
  stops the `:dev` image; the Plex database node image, the Mac and Windows nodes and the plugins only show red.
  Only the owner creates or moves tags. A token with write access could still merge a green pull request. That publishes
  nothing: CI publishes images, plugins and the docs site only for the owner's own push.
- `no_merge_guard.py` lets an agent merge into `dev` (`gh pr merge <number> --merge` as the whole command) and use
  `gh api`. It refuses a merge into `main`, `gh pr review`, the override label, a push to `dev` or `main`, a force push, and a
  `gh api` call that merges, reviews, changes rulesets or branch protection, writes files, refs or releases, or sends a
  GraphQL mutation.
- The guard is a tripwire for honest mistakes: it can't tell whether the owner asked. Fix a common phrasing it misses or a
  false positive; don't chase deliberate bypasses. The rulesets are the boundary.

## On GitHub

- **New issues** ([triage.yml](../.github/workflows/triage.yml)): a bot labels each one, links likely duplicates and
  replies with the code a bug most likely involves, a docs page, or the details that are missing. Its AI has no tools and
  writes no text: it picks from lists, code checks each pick, and the reply is built from fixed sentences. Keep it that
  way: a filter on free text was tried and let harmful replies through. `tests/test_issue_bot.py` tries every known attack
  on every field. It writes as `stevezau-bot`, a GitHub App with Issues access to this repo only.
- **Labels:** `needs reply` waits on the owner, `waiting response` on the author. The owner's reply swaps the first for
  the second. Unanswered issues close after three weeks, feature requests don't
  ([stale.yml](../.github/workflows/stale.yml)).
- **`@claude`** ([claude.yml](../.github/workflows/claude.yml)) answers only the owner. It reads unless the comment says
  `@claude go`, which builds. It can't push `dev`, `main` or tags or edit `.claude/`, and secrets are scrubbed from what
  it runs.
- **Macs:** GitHub often has none free and cancels the job after about 15 minutes, so the run turns red untested.
  [mac-restart.yml](../.github/workflows/mac-restart.yml) starts the two Mac node workflows again on `dev` and on open
  pull requests, up to five times.
- `tests/test_ai_workflow_policy.py` fails if a workflow gives Claude tools on a stranger's text. Every bot job reaches
  only GitHub, Anthropic and the package registries it needs.
- Known gap: a hijacked `@claude` run could add or replace a file on an existing GitHub release. The Jellyfin plugin
  manifest ignores such files; a person downloading from the release page would not know.

### Fork pull requests

GitHub gives fork runs no secrets, so `ai-review` can't run there. Comment `@claude review` on the Conversation tab, read
the reply, then add `ai-review-override` and merge. A fork that changes CLAUDE.md or AGENTS.md gets no Claude review:
review it locally, then add the label.

Keep "Require approval for all external contributors" (Settings → Actions → General) on. Without it a fork could add a
workflow with a job named `ai-review (dev)` that passes.
