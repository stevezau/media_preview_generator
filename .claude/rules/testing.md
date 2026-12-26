---
paths:
  - "tests/**/*.py"
---

# Tests

- `tests/<area>/test_<module>.py`, the area being the module's folder in the package. Tests of top-level modules and of
  the repo's own tooling sit in `tests/`.
- Tests of what the app image doesn't ship (workflows, `.claude/`, docs site, `scripts/`, the suite's setup) carry
  `pytestmark = pytest.mark.tooling`. One that reads `docs/` or a top-level Markdown file also carries
  `pytest.mark.docs`, or docs-only pushes skip it. The other markers are in `pyproject.toml`.
- Media servers and the network are always faked outside `tests/integration`. Real files and SQLite under `tmp_path` are
  fine, and so is real FFmpeg on a short generated clip, with a skip when it isn't installed.
- From `tests/conftest.py`: `mock_config` (a real `Config` on temp folders; assign a field to change it), `flask_app`,
  `client`, `auth_headers`, `loguru_caplog` (`caplog` that sees loguru), and the function `write_bif`. A module that sets
  `SHARED_FLASK_APP` builds the app once for all its tests (`tests/module_app.py`).
- Patch a name where it is looked up. `plex_client` imports `PlexServer` inside the function that uses it, so patch
  `plexapi.server.PlexServer`.

## Assert what the code controls

A dispatcher bug hid for months: the test checked that `process_canonical_path` was called and with which path, never
which `server_id_filter` it was given. Assert every argument the code under test decides. If dropping a parameter
wouldn't fail the test, the parameter isn't tested.

```python
call = mock_process.call_args
assert call.kwargs["canonical_path"] == "/data/x.mkv"
assert call.kwargs["server_id_filter"] == "plex-default"
```

## Test every case of a branch

When code branches on a value (server type, pin, auth method, `retry_attempt` 0 or more), write a case for each value
that behaves differently. The same bug sat in the Plex case, and only the Jellyfin case had a test.
