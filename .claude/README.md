# How this repo works with AI agents

Media Preview Generator is built with a small team of Claude Code agents. Everything they use lives in the repo, so
anyone who clones it gets the same team. The rules every agent follows are in [AGENTS.md](../AGENTS.md); this page is
the map. For how the app itself works, see [ARCHITECTURE.md](../ARCHITECTURE.md).

## From issue to pull request

```
issue -> scout (facts) -> planner (plan) -> owner approves -> implementer (tests first, then code)
      -> verifier (tests, lint) -> reviewers in parallel -> fixes -> draft PR -> owner merges
```

The main session runs these steps by following [deliver-issue](../.agents/skills/deliver-issue/SKILL.md). A person
approves the plan before any code, and reads and merges every PR. Agents never merge, never push `dev` or `main`,
and never touch a real media server.

## The team

| Agent | Model | Job |
|---|---|---|
| [scout](agents/scout.md) | Haiku | Finds facts in the code, with `file:line`. No opinions. |
| [planner](agents/planner.md) | Opus | Turns an issue into a plan an implementer can follow without asking. |
| [implementer](agents/implementer.md) | Sonnet | Writes the tests first, then the code. |
| [verifier](agents/verifier.md) | Haiku | Runs tests, linters and builds. Reports pass or fail. |
| [code-review](agents/code-review.md) | Sonnet | Is it the simplest code, built from what exists, with tests that would fail if it were wrong? |
| [safety-review](agents/safety-review.md) | Sonnet (Opus on risky changes) | Library writes, secrets, auth, migrations, concurrency, FFmpeg. |
| [docs-review](agents/docs-review.md) | Haiku | Are the user-facing words right? |
| [architecture-review](agents/architecture-review.md) | Sonnet | Does the whole change fit the design: nothing written twice, keys that match, the layering in ARCHITECTURE.md? |

Each agent uses the cheapest model that does its job well.

## What's in this folder

- `agents/`: the team above. Each file states the agent's goal, input, output and when it is done.
- `rules/`: conventions per area (Python, tests, library safety, Docker, writing). Each loads when an agent opens a
  file it covers.
- `hooks/`: scripts that enforce rules instead of asking. See below.
- `skills/`: a link to [`.agents/skills/`](../.agents/skills/), step-by-step procedures shared with other AI tools
  (`deliver-issue`, `review-pr`, `scoped-tests`, `settings-migration`, `release`).
- `settings.json`: wires up the hooks (the MCP guard matches `mcp__.*` and decides by server name inside) and
  caps pytest at 8 workers. `CLAUDE.md`: loads AGENTS.md into Claude Code.

## What's enforced, not just asked

- After every edit to a Python file, ruff formats and lints it.
- Only one test run at a time on a machine.
- A session can't finish while the Python it changed fails ruff or its scoped tests. The gate lets go after three
  tries so a check that can't be fixed never traps a session.
- `python .claude/hooks/review_paths.py` prints the reviewers the current branch needs. Its path rules are the ones
  `ai-review` uses in CI.
- A pull request that changes a gate file fails `ai-review` until the owner reads it and overrides. Gate files are
  anything that runs commands or steers agents: `.github/workflows/`, `.github/actions/`, `.github/issue-bot/`,
  `.github/instructions/`, `.claude/`, `.agents/`, `.codex/`, `.gemini/`, `.cursor/`, `scripts/ai_review.py`,
  `ARCHITECTURE.md`, `.github/copilot-instructions.md`, `.mcp.json`, `.pre-commit-config.yaml` and every agent
  instruction file (`AGENTS.md`, `CLAUDE.md`, `GEMINI.md`). Paths match without regard to case. Dependabot bumps are reviewed normally; a bump of a gate file needs the override.
- A fork pull request gets no secrets, so its own `ai-review` run only waits. The owner's `@claude review` comment on its
  Conversation tab runs the same reviewers read-only on that head commit (`ai-review-fork.yml`) and records the required
  check on it. A new push needs a new comment. To review a commit you read, write its full 40-character hash on the
  same line: `@claude review <hash>`; without one, the comment is refused when the head arrived after it, with a
  comment on the pull request saying why. A re-run reviews nothing: comment again. A fork that changes a gate file
  runs no reviewer: it needs the owner's local review and the override label.
- Known limit of `ai-review`: when fork workflow runs need no approval, a fork can add its own workflow with a job
  named `ai-review (dev)`, and it runs without anyone's say. The fix is a repository setting only the owner can
  change: Settings, Actions, General, "Require approval for all external contributors". Turn it on.
- `no_merge_guard.py` is a tripwire for honest mistakes, not a security boundary. Don't extend it to chase deliberate
  bypasses; the GitHub rulesets are the boundary. Fix a common phrasing it misses or a false positive.
- CI checks the workflows and tests the rules for any job that runs Claude (`tests/test_ai_workflow_policy.py`).

## On GitHub

- **New issues:** a bot labels each one, links likely duplicates, and posts a short first reply: the code a bug
  most likely involves, a docs page that may answer it, or which details are missing. Its AI has no tools and
  writes no text: it picks from lists, code checks each pick, and the reply is built from fixed sentences
  ([triage.yml](../.github/workflows/triage.yml), [scripts/issue_bot.py](../scripts/issue_bot.py)). It writes as
  `stevezau-bot`, the owner's GitHub App, which has Issues access and nothing else; each run gets a one-hour token
  for this repo only.
- **Who's waiting:** `needs reply` means someone is waiting on the owner; `waiting response` means the bot asked
  the author for details. Unanswered requests close after three weeks ([stale.yml](../.github/workflows/stale.yml)).
- **`@claude`:** the owner can comment `@claude` on any issue or PR to ask questions or plan; `@claude go` builds. A fresh runner runs it
  read-only unless the comment says `go`. Nobody else's comment starts it ([claude.yml](../.github/workflows/claude.yml)).

### What keeps the bots safe

- The issue bot's AI has no tools and none of its words are posted. It returns choices (labels, related issues,
  up to two code files, up to two docs pages, missing details); code keeps only real labels, tracked files, known
  docs pages and issues the owner has worked on, then writes the reply from fixed sentences. A free-text filter
  was tried first and failed: harmful plain-English replies passed it. `tests/test_issue_bot.py` feeds every
  attack tried into every field.
- `@claude` answers only the owner, can't push `dev`, `main` or tags, can't edit `.claude/`, and has secrets
  scrubbed from what it runs. `tests/test_ai_workflow_policy.py` fails CI if a workflow gives Claude tools on a
  stranger's text.
- Every bot job can reach only GitHub, Anthropic and the package registries it needs.
- Rulesets: only the owner updates `dev` and `main` (pull request merges included) and only the owner creates or
  moves tags. CI publishes images, plugin releases and the docs site only for the owner's own push, and an
  `owner-pushes-only` job fails loudly on anyone else's. `tests/test_workflow_policy.py` pins both.
- The Jellyfin plugin manifest lists only release files uploaded by the owner or by CI.
- Still open: a hijacked `@claude` run could still add or replace a file on an existing GitHub release. The manifest ignores
  such files, but a person downloading from the release page would not know.

Contributing with your own AI tools? See [AI_POLICY.md](../AI_POLICY.md).
