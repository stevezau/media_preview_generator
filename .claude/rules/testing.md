---
paths:
  - "tests/**/*.py"
---

# Testing Conventions

## Structure

- Files: `tests/<area>/test_{module}.py`, the area being the module's folder in the package. Top-level modules and the
  repo's own tooling: `tests/test_{module}.py`
- Classes: `Test{ClassName}` or `Test{FunctionGroup}`
- Methods: `test_{behavior}_when_{condition}`
- Pattern: Arrange / Act / Assert

## Fixtures (from tests/conftest.py)

- `mock_config` -- a real `Config` with test values and temp folders under `tmp_path`; assign to a field to override it
- `flask_app`, `client`, `auth_headers` -- the web app, its test client and a valid access token header. A module
  that sets `SHARED_FLASK_APP` (see `tests/module_app.py`) builds the app once for all its tests
- `loguru_caplog` -- `caplog` that also sees loguru messages
- `write_bif` -- a function to import from `tests.conftest`; writes a small valid BIF
- `tmp_path` -- pytest built-in for temp directories

## Mocking Patterns

Subprocess (FFmpeg):
```python
@patch('media_preview_generator.processing.ffmpeg_runner.subprocess.Popen')
def test_ffmpeg(mock_popen, mock_config):
    mock_popen.return_value = MagicMock(returncode=0)
```

File system:
```python
def test_bif(tmp_path, mock_config):
    images_dir = tmp_path / "images"
    images_dir.mkdir()
    (images_dir / "00001.jpg").write_bytes(b'\xff\xd8\xff')
```

Plex API:
```python
# plex_client imports PlexServer inside the function that uses it, so patch it where it is defined.
@patch('plexapi.server.PlexServer')
def test_plex(mock_plex_class, mock_config):
    mock_server = MagicMock()
    mock_plex_class.return_value = mock_server
```

## Markers

They are listed with their meaning under `markers` in `pyproject.toml`.

## Rules

- Media servers and the network are always faked, except in the live-server suite (`tests/integration`)
- Real files and SQLite databases under `tmp_path` are fine. So is real FFmpeg on a short generated clip, with a
  skip when FFmpeg isn't installed; mock it when the test is about the command or about a failure
- New functionality requires corresponding tests
- Use `monkeypatch` for env vars, `MagicMock` for objects

## Asserting boundary calls

When a test mocks a downstream call, **assert the kwargs the SUT controls — not just that the call happened**. A dispatcher → `process_canonical_path` bug hid for months because the test only checked `kwargs["canonical_path"]` and ignored `kwargs["server_id_filter"]`. The buggy code still called `process_canonical_path` once per item — the call count was right; the *arguments* were wrong.

```python
# BAD — bug-blind: passes regardless of which server_id_filter was forwarded
mock_process.assert_called_once()

# GOOD — asserts the contract the SUT is responsible for
call = mock_process.call_args
assert call.kwargs["canonical_path"] == "/data/x.mkv"
assert call.kwargs["server_id_filter"] == "plex-default"
```

Rule of thumb: if removing a parameter from the SUT wouldn't break the test, the test isn't covering that parameter.

## Cover the matrix, not one cell

When a function branches on the type/state of an input (originator type, auth method, vendor, retry stage), write tests for **every cell** that produces different downstream behavior — not just the one happy path. That dispatcher's tests covered "Jellyfin pin" but not "Plex pin"; the buggy `if server_cfg.type is not ServerType.PLEX` branch was the one that mattered, and it had zero coverage.

Quick checklist when writing tests for a branchy function:
- List every distinct value the branching variable takes (ServerType.PLEX, .EMBY, .JELLYFIN; `pin=None` vs `pin="x"`; `retry_attempt=0` vs `>0`).
- Multiply: that's your test matrix. Most cells need a row.
- If a row would just duplicate another, add a one-liner explaining *why* they collapse — otherwise write it.
