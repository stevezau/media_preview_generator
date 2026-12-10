@../AGENTS.md

# Claude Code only

Hooks in `.claude/settings.json` may block you:

- A pytest while another is running on the host (wait and retry).
- A stop while the Python you edited fails ruff or its scoped tests (fix them; the gate lets go after three tries).
- A stop before the reviewers the branch's diff needs have run (set in `.claude/settings.json`;
  `{"env": {"MPG_REQUIRE_REVIEWERS": "0"}}` in the gitignored `.claude/settings.local.json` turns it off).
- A pull request merge, a merge, a label change, or any `gh api` write other than a comment, a check run or a pull request's title or body, `gh pr review`, a force push, a push to `dev`, `main` or `master`, or
  applying the `ai-review-override` label. The owner merges in the GitHub UI. This is a speed bump, not a boundary.

After each edit to a Python file, ruff formats and lints it. Unused imports are left until the stop gate.
