@../AGENTS.md

Hooks in `.claude/settings.json` can block:

- a pytest while another runs in this repo (wait and retry);
- a stop while the Python you edited fails ruff or its tests (fix it; the gate lets go after three tries);
- merges, `gh pr review`, label changes, protected and force pushes, and `gh api` writes other than a comment or a pull
  request's title or body. Those are the owner's to do on GitHub.

Ruff formats each Python file after an edit and leaves unused imports until the stop.
