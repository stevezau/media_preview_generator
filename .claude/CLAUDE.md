@../AGENTS.md

Hooks in `.claude/settings.json` can block:

- a pytest while another runs in this repo (wait and retry);
- a stop while the Python you edited fails ruff or its tests (fix it; the gate lets go after three tries);
- any merge but `gh pr merge <number>` into `dev` as the whole command, `gh pr review`, the `ai-review-override` label,
  protected and force pushes, GraphQL mutations, and `gh api` writes that merge, review, or change rulesets, branch
  protection, files, refs or releases. Those are the owner's to do on GitHub: don't rephrase one to get past the hook. A
  command that only mentions one is refused too, so write such text with Edit or Write.

Ruff formats each Python file after an edit and leaves unused imports until the stop.
