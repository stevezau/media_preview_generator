---
name: scoped-tests
description: Use when you need to know which tests to run for a change, before running pytest, and before saying a change is done.
---

# Run the tests that cover a change

The full suite runs on GitHub, never locally. Locally you run only what covers your change,
which takes seconds.

## Pick the files

1. Test files you changed: run them.
2. For each changed module `media_preview_generator/<area>/<name>.py` (or `<name>.py` at the top level), run what
   exists of:
   - `tests/<area>/test_<name>.py` and `tests/<area>/test_<name>_*.py`
   - `tests/test_<name>.py` and `tests/test_<name>_*.py`

   Some names differ: `web/routes/api_<x>.py` and `pages.py` -> `tests/web/test_routes_<x>.py` / `test_routes_pages.py`,
   `markers/credits/detector*.py` -> `tests/markers/credits/test_detector*.py`, `jobs/preview_*.py` ->
   `tests/journeys/test_journey_preview_retry*.py` and `test_journey_start_job_async_branches.py`.

   Tests sit in a folder per area of the package. Loose `tests/test_<topic>.py` files are for its top-level modules
   and the repo's own tooling. `.claude/hooks/stop_gate.py` uses this same mapping.
3. If nothing matches by name, find the tests that import the module:
   `rg -l "media_preview_generator\.<area>\.<name>|from \.<name> import" tests/`.
4. User-facing text (README, `docs/`, templates, UI strings): `python scripts/check_prose.py`. After editing
   `docs/`, also `python scripts/generate_llms_full.py --check`.
5. Tooling sources have tests too: `.claude/hooks/*.py` -> `tests/test_claude_hooks.py` (`review_paths.py` also
   `tests/test_review_paths.py`), `scripts/<name>.py` -> `tests/test_<name>.py` (`TOOLING_TESTS` in
   `.claude/hooks/stop_gate.py` lists the scripts whose tests have another name), `tests/conftest.py` ->
   `tests/test_collection_order.py` and `tests/test_suite_config_isolation.py`, `docs/` -> `tests/test_docs_*.py`. Run them with `-m tooling`.
6. If nothing covers the change, say so; write the test.

## Run them

- `pytest --no-cov <files> -q`, or `-k <name>` while iterating on one test. A file marked `tooling` (hooks,
  workflows, docs site, scripts) is deselected by default: add `-m tooling`. `--no-cov` because the
  coverage floor can't pass on a scoped run.
- One pytest at a time on a shared host, at most 8 workers (`PYTEST_XDIST_AUTO_NUM_WORKERS=8`). A hook denies a
  second run; wait and retry.
- Never `-m e2e` unless the change is in a page or flow e2e covers, and then `-n 8` at most, never `-n auto`.
- Then `ruff check . && ruff format --check .`, and `mypy` when you changed type-annotated code.

## When it's enough

A green scoped run is the bar for a branch. CI runs the full suite on the pull request.
