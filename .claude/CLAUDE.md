@../AGENTS.md

# Claude Code only

Hooks in `.claude/settings.json` may block you:

- A pytest while another is running on the host (wait and retry).
- A stop while the Python you edited fails ruff or its scoped tests (fix them; the gate lets go after three tries).
- On GitHub only, a stop before the reviewers the diff needs have run (`MPG_REQUIRE_REVIEWERS=1`).

After each edit to a Python file, ruff formats and lints it. Unused imports are left until the stop gate.
