---
name: scoped-tests
description: Use when you need to know which tests to run for a change, before running pytest, and before saying a change is done.
---

# Run the tests that cover a change

A green run of these files is enough for a branch. GitHub runs the full suite on the pull request.

## Which files

- Test files you changed.
- For `media_preview_generator/<area>/<name>.py`: `tests/<area>/test_<name>.py`, `tests/<area>/test_<name>_*.py`, and the
  same two names in `tests/`. For a nested module the area is the whole path (`tests/markers/credits/`); the stop gate looks
  only in the first folder (`tests/markers/`), so run those yourself.
- Names that differ: `web/routes/api_<x>.py` -> `tests/web/test_routes_<x>.py`; `web/routes/pages.py` ->
  `tests/web/test_routes_pages.py`; `jobs/preview_*.py` -> `tests/journeys/test_journey_preview_retry*.py` and
  `test_journey_start_job_async_branches.py`.
- No match by name: `rg -l "media_preview_generator\.<area>\.<name>|from \.<name> import" tests/`. Still nothing: write the
  test.
- Tooling, with `-m tooling`: `.claude/hooks/*.py` -> `tests/test_claude_hooks.py` (`review_paths.py` also
  `tests/test_review_paths.py`), `scripts/<name>.py` -> `tests/test_<name>.py`, `docs/` -> `tests/test_docs_*.py`,
  `tests/conftest.py` -> `tests/test_collection_order.py` and `tests/test_suite_config_isolation.py`. Scripts whose tests
  have another name are in `TOOLING_TESTS` (`.claude/hooks/stop_gate.py`).
- Words a user reads: `python scripts/check_prose.py`. After editing `docs/` or a README also `pytest --no-cov -m docs`
  (tests in every folder read those pages) and `python scripts/generate_llms_full.py --check`.

## How

- `pytest --no-cov <files> -q`: the coverage floor can't pass on a scoped run.
- One pytest at a time, at most 8 workers. A hook refuses a second run; wait and retry.
- `-m e2e -n 8` only when a page or flow it covers changed, never `-n auto`.
- Then `ruff check . && ruff format --check .` and `mypy`.
