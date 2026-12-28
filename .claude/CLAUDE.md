@../AGENTS.md

Hooks in `.claude/settings.json` can block:

- a pytest while another runs in this repo (wait and retry);
- a stop while the Python you edited fails ruff or its tests (fix it; the gate lets go after three tries);
- what stays the owner's to do on GitHub: a merge into `main`, `gh pr review`, the `ai-review-override` label, protected
  and force pushes, GraphQL mutations, and `gh api` writes that merge, review, or change rulesets, branch protection,
  files, refs or releases. Don't rephrase one to get past the hook. A command that only mentions one is refused too, so
  write such text with Edit or Write;
- a merge into `dev` that isn't `gh pr merge <number> --merge` as the whole command.

Ruff formats each Python file after an edit and leaves unused imports until the stop.
