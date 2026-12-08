@../AGENTS.md

# Claude Code only

Hooks in `.claude/settings.json` may block you:

- A pytest while another is running on the host (wait and retry).
- A stop while the Python you edited fails ruff or its scoped tests (fix them; the gate lets go after three tries).
- A stop before the reviewers the branch's diff needs have run (set in `.claude/settings.json`; `MPG_REQUIRE_REVIEWERS=0` turns it off for one session).

After each edit to a Python file, ruff formats and lints it. Unused imports are left until the stop gate.
