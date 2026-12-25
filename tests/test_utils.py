"""
Tests for utils.py module.

Tests title formatting, path sanitization, Docker detection,
and working directory setup.
"""

import errno
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

import pytest

from media_preview_generator.utils import (
    cause_chain,
    format_display_title,
    get_config_dir,
    is_docker_environment,
    is_windows,
    niced,
    parse_bool,
    redact_secrets,
    redacted_traceback,
    sanitize_path,
    scratch_dir,
    setup_working_directory,
)


class TestRedactSecrets:
    """Exception text shown on a job or logged can carry a server's URL or headers; secrets in it are masked."""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("GET http://plex:32400/a?X-Plex-Token=abc123&type=4 failed",
             "GET http://plex:32400/a?X-Plex-Token=****&type=4 failed"),
            ("http://jf:8096/Items?api_key=abc123", "http://jf:8096/Items?api_key=****"),
            ("http://emby/Items?ApiKey=abc123&Ids=1", "http://emby/Items?ApiKey=****&Ids=1"),
            ("url=http://x/?access_token=abc123)", "url=http://x/?access_token=****)"),
            ("{'X-Emby-Token': 'abc123', 'Accept': 'json'}", "{'X-Emby-Token': '****', 'Accept': 'json'}"),
            ('MediaBrowser Client="app", Token="abc123"', 'MediaBrowser Client="app", Token="****"'),
            # The header this app sends (servers/_mediabrowser_auth.py) puts the token first.
            ('Authorization: MediaBrowser Token="abc123", Client="app"',
             'Authorization: **** Token="****", Client="app"'),
            ("Authorization: Bearer abc123", "Authorization: Bearer ****"),
            ("X-Plex-Token: abc123", "X-Plex-Token: ****"),
            ("X-Api-Key: abc123", "X-Api-Key: ****"),
            ("Proxy-Authorization: Basic abc123", "Proxy-Authorization: Basic ****"),
            ("--token=abc123", "--token=****"),
            ('{"api_key": "abc123"}', '{"api_key": "****"}'),
            ("password=hunter2 user=bob", "password=**** user=bob"),
            ("GET http://x/?plex_token=abc123&a=1", "GET http://x/?plex_token=****&a=1"),
            ("PlexToken=abc123", "PlexToken=****"),
            ("client_secret=abc123", "client_secret=****"),
            ("token=b'abc123'", "token=b'****'"),
            ("{'X-Plex-Token': b'abc123'}", "{'X-Plex-Token': b'****'}"),
            ("GET http://bob:hunter2@nas:8096/Items", "GET http://bob:****@nas:8096/Items"),
            ("", ""),
        ],
        ids=["plex-query", "api_key", "ApiKey", "access_token", "header-dict", "mediabrowser", "mediabrowser-token-first",
             "bearer", "header-token", "header-api-key", "header-proxy-authorization", "cli-flag", "json-key", "password",
             "suffix-_token", "suffix-Token", "suffix-_secret",
             "bytes-value", "bytes-value-quoted-key", "url-credentials", "empty"],
    )  # fmt: skip
    def test_masks_the_value_and_keeps_the_rest(self, text, expected):
        assert redact_secrets(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "nothing secret here: 42 files",
            "The Secret: Dare to Dream (2020).mkv",
            "Invalid token: 401",
            "Token count: 3",
            "tokens=5 secretary=bob",
            "http://plex:32400/library/sections/1/all",
            "b'abc'",
        ],
        ids=["clean", "title-with-secret", "invalid-token", "token-count", "longer-words", "url-with-port", "bytes"],
    )
    def test_leaves_text_that_only_mentions_a_secret_alone(self, text):
        # A ``:`` separates a secret only after a quoted key or a header's name; plain prose keeps its words.
        assert redact_secrets(text) == text

    @pytest.mark.parametrize(
        "run",
        [
            "-".join(["3f2a9c1e-7b4d-4e8a-9f0c-1a2b3c4d5e6f"] * 2800),  # ~100 KB of dash-joined UUIDs
            "a-" * 50000,
            "Zm9v_YmFy-" * 10000,  # base64url
        ],
        ids=["uuids", "dashes", "base64url"],
    )
    def test_a_long_run_of_joined_words_is_masked_in_linear_time(self, run):
        # Every log line goes through this on the logging thread; a match attempt at each word boundary of a long run
        # rescanned the run (a 100 KB line took over a minute).
        start = time.perf_counter()
        assert redact_secrets(f"token {run} X-Plex-Token=abc123") == f"token {run} X-Plex-Token=****"
        assert time.perf_counter() - start < 1.0

    def test_a_traceback_is_formatted_without_locals_and_masked(self):
        def fetch(token):
            raise ConnectionError(f"GET http://plex/?X-Plex-Token={token}")

        secret = "abc" + "123"  # not a literal: the traceback quotes the calling line's source
        try:
            fetch(secret)
        except ConnectionError as exc:
            text = redacted_traceback(exc)
        assert text.startswith("Traceback (most recent call last):")
        assert "in fetch" in text and "X-Plex-Token=****" in text and "abc123" not in text


class TestFormatDisplayTitle:
    """Test display title formatting."""

    def test_format_display_title_episode_short(self):
        """Test episode title that fits within width."""
        title = "Breaking Bad S01E01"
        result = format_display_title(title, "episode", title_max_width=30)

        # Should not be truncated
        assert "Breaking Bad" in result
        assert "S01E01" in result
        # Should be padded to exact width
        assert len(result) == 30

    def test_format_display_title_episode_long(self):
        """Test episode title truncation."""
        title = "A Very Long Show Name That Exceeds The Width S01E01"
        result = format_display_title(title, "episode", title_max_width=30)

        # Should preserve S01E01
        assert "S01E01" in result
        # Should be truncated
        assert "..." in result
        # Length should not exceed max
        assert len(result) <= 30

    def test_format_display_title_movie(self):
        """Test movie title formatting.

        Pin the exact padded string. The original ``or`` clause
        (``"Shawshank" in result or title in result``) was too permissive:
        a regression that returned ``"Shawshank XXXXXXX..."`` would still
        satisfy the first arm even though the title was corrupted.

        ``title_max_width=30`` and ``len(title)=24``, so the helper appends
        6 trailing spaces (utils.py:104-107) — assert the literal output.
        """
        title = "The Shawshank Redemption"
        result = format_display_title(title, "movie", title_max_width=30)

        # 24 chars + 6 padding spaces = 30
        assert result == "The Shawshank Redemption      ", f"unexpected formatted title: {result!r}"
        assert len(result) == 30

    def test_format_display_title_movie_long(self):
        """Test long movie title truncation."""
        title = "A Very Long Movie Title That Definitely Exceeds The Maximum Width"
        result = format_display_title(title, "movie", title_max_width=30)

        # Should be truncated
        assert "..." in result
        # Should not exceed max
        assert len(result) <= 30

    def test_format_display_title_preserves_season_episode(self):
        """Test that season/episode is always preserved."""
        title = "Super Long Show Name That Goes On And On S05E12"
        result = format_display_title(title, "episode", title_max_width=25)

        # Must preserve the season/episode
        assert "S05E12" in result


class TestSanitizePath:
    """Test path sanitization."""

    @patch("os.name", "nt")
    def test_sanitize_path_windows(self):
        """Test Windows path conversion."""
        path = "/data/movies/test.mkv"
        result = sanitize_path(path)

        # Should convert to backslashes
        assert "\\" in result
        assert "/" not in result

    @patch("os.name", "posix")
    def test_sanitize_path_unix(self):
        """Unix paths remain unchanged: no slash conversion, normpath is idempotent."""
        # Real os.path.normpath under POSIX leaves an already-normalised path
        # alone — no need to mock it. Mocking it would only test that our
        # mock returns what we told it to.
        path = "/data/movies/test.mkv"
        result = sanitize_path(path)

        assert result == path
        # Backslashes never appear on POSIX output.
        assert "\\" not in result

    @patch("os.name", "posix")
    def test_sanitize_path_unix_normalises_redundant_separators(self):
        """Real normpath collapses //, /./, and /foo/.. on POSIX."""
        # This is what we actually rely on from os.path.normpath — exercising
        # it without a mock catches a regression if someone removed the
        # normalize step or replaced it with a no-op.
        assert sanitize_path("/data//movies/./test.mkv") == "/data/movies/test.mkv"
        assert sanitize_path("/data/movies/../movies/test.mkv") == "/data/movies/test.mkv"

    @patch("os.name", "nt")
    def test_sanitize_path_unc_keeps_its_double_backslash_when_on_windows(self):
        assert sanitize_path("//server/share/videos/movie.mkv") == "\\\\server\\share\\videos\\movie.mkv"

    @patch("os.name", "nt")
    def test_sanitize_path_collapses_dot_segments_with_ntpath_rules_when_on_windows(self):
        import ntpath

        with patch("media_preview_generator.utils.os.path", ntpath):
            assert sanitize_path("C:/Users/Test/../Videos/./movie.mkv") == "C:\\Users\\Videos\\movie.mkv"

    @patch("os.name", "nt")
    @pytest.mark.parametrize(
        ("server_path", "local_path", "expected"),
        [
            ("D:/PlexMedia/Movies/movie.mkv", "C:/Media/Movies/movie.mkv", "C:\\Media\\Movies\\movie.mkv"),
            ("//server/media/Movies/movie.mkv", "C:/Media/Movies/movie.mkv", "C:\\Media\\Movies\\movie.mkv"),
        ],
    )
    def test_a_path_mapping_with_windows_prefixes_resolves_then_sanitizes(self, server_path, local_path, expected):
        from media_preview_generator.config import path_to_canonical_local

        prefix = server_path.rsplit("/Movies", 1)[0]
        mappings = [{"plex_prefix": prefix, "local_prefix": "C:/Media", "webhook_prefixes": []}]
        canonical = path_to_canonical_local(server_path, mappings)
        assert canonical == local_path
        assert sanitize_path(canonical) == expected

    @patch("os.name", "nt")
    def test_sanitize_path_windows_mixed(self):
        """Test Windows handles mixed slashes."""
        path = "/data\\movies/test.mkv"
        result = sanitize_path(path)

        # All slashes should be backslashes
        assert "/" not in result
        assert "\\" in result


class TestSafeResolveWithin:
    """Security tests for ``_safe_resolve_within`` — the actual path-traversal
    boundary that webhook + API routes call before opening user-supplied paths.

    ``sanitize_path`` (above) is a cosmetic separator-conversion helper only.
    The security contract is enforced here:
    - rejects null-byte injection (PEP 446 / CWE-158)
    - rejects ``..`` escapes after normpath collapse
    - rejects absolute paths that point outside ``allowed_root``
    - rejects symlink escapes (realpath resolves links before the guard)
    - allows exact-root match
    - allows root=='/' (catch-all)

    These tests existed nowhere before audit batch 4 — the function had
    zero coverage despite being the project's primary defence against
    directory traversal.
    """

    def test_null_byte_injection_returns_none(self, tmp_path):
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        result = _safe_resolve_within(f"{tmp_path}/foo\x00.mkv", str(tmp_path))
        assert result is None, "null-byte must short-circuit BEFORE realpath"

    def test_dotdot_traversal_rejected(self, tmp_path):
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        # /tmp/pytest-of-data/.../allowed/../../../etc/passwd → /etc/passwd
        result = _safe_resolve_within(f"{tmp_path}/../../../../../../etc/passwd", str(tmp_path))
        assert result is None, "dot-dot traversal must be rejected"

    def test_absolute_path_outside_root_rejected(self, tmp_path):
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        result = _safe_resolve_within("/etc/passwd", str(tmp_path))
        assert result is None, "absolute path outside root must be rejected"

    def test_symlink_escape_rejected(self, tmp_path):
        """Symlinks pointing outside ``allowed_root`` must be rejected after realpath."""
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        outside = tmp_path.parent / "outside-target"
        outside.mkdir()
        (outside / "secret.txt").write_text("secret")

        link = tmp_path / "evil-link"
        link.symlink_to(outside)

        # The link itself is INSIDE allowed_root, but realpath resolves it
        # to /tmp/outside-target which is NOT — must be rejected.
        result = _safe_resolve_within(str(link / "secret.txt"), str(tmp_path))
        assert result is None, "symlink escape must be caught by realpath guard"

    def test_path_inside_root_allowed(self, tmp_path):
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        target = tmp_path / "subdir" / "file.mkv"
        target.parent.mkdir()
        target.touch()

        result = _safe_resolve_within(str(target), str(tmp_path))
        assert result is not None
        assert result == str(target.resolve()), "valid in-root path must resolve to its realpath"

    def test_exact_root_match_allowed(self, tmp_path):
        """Exact root match returns the resolved root path (not just non-None).

        The old ``is not None`` check passed for any non-None return, so a
        regression that returned ``""`` or ``"/"`` would slip through.
        Production returns ``os.path.realpath(allowed_root)`` when input
        equals root (_helpers.py:84-85) — pin that contract.
        """
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        result = _safe_resolve_within(str(tmp_path), str(tmp_path))
        assert result == os.path.realpath(str(tmp_path)), f"exact root match must return realpath(root); got {result!r}"

    def test_root_equals_filesystem_root_allows_anything(self, tmp_path):
        """When ``allowed_root='/'`` the guard is a no-op (intentional —
        operators who want unconstrained file access set MEDIA_ROOT='/')."""
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        target = tmp_path / "x.mkv"
        target.touch()
        assert _safe_resolve_within(str(target), "/") == os.path.realpath(str(target))

    def test_relative_path_is_resolved_against_cwd_before_the_check(self, tmp_path, monkeypatch):
        """A relative path is normalised and anchored at the CWD; a ``..`` that stays inside the root is fine."""
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        sub = tmp_path / "sub"
        sub.mkdir()
        (sub / "x.mkv").touch()
        monkeypatch.chdir(tmp_path)

        assert _safe_resolve_within("sub/../sub/x.mkv", str(tmp_path)) == os.path.realpath(str(sub / "x.mkv"))
        assert _safe_resolve_within("../outside.mkv", str(tmp_path)) is None

    def test_prefix_confusion_with_sibling_path_rejected(self, tmp_path):
        """A path that shares the allowed_root's name as a PREFIX but is in
        a sibling directory must be rejected.

        Classic security boundary bug — without the trailing separator
        in the startswith check (``root_real + os.sep`` at _helpers.py
        line 88), an allowed_root of ``/data`` would let ``/data-attacker``
        through because ``"/data-attacker".startswith("/data")`` is True.
        Production correctly appends the os.sep to defeat this; the
        test pins it so a refactor that drops the sep is caught loudly.
        """
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        # Build sibling: tmp_path is /tmp/.../X; sibling is /tmp/.../X-evil
        sibling = tmp_path.parent / (tmp_path.name + "-evil")
        sibling.mkdir()
        (sibling / "secret.txt").write_text("secret")

        # /tmp/.../X-evil/secret.txt is OUTSIDE /tmp/.../X — must reject
        # despite the shared name prefix.
        result = _safe_resolve_within(str(sibling / "secret.txt"), str(tmp_path))
        assert result is None, (
            f"prefix confusion: {sibling}/secret.txt was allowed under {tmp_path} — "
            "the trailing-separator guard at _helpers.py is missing or broken"
        )

    def test_nonexistent_path_inside_root_still_resolves(self, tmp_path):
        """A path that doesn't exist on disk yet must still resolve when it
        WOULD be inside allowed_root — webhook routes are called for
        files Sonarr/Radarr just downloaded, and the BIF write path
        always references not-yet-existing output filenames.

        ``os.path.realpath`` of a nonexistent path returns the path
        as-given (with .. collapsed). The startswith guard should still
        pass cleanly. A regression that started requiring the path to
        exist would break every fresh-download webhook.
        """
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        not_yet = tmp_path / "subdir" / "fresh_download.mkv"
        # Don't create it — that's the whole point.
        result = _safe_resolve_within(str(not_yet), str(tmp_path))
        assert result is not None, (
            "a nonexistent in-root path must still resolve — Sonarr webhook fires before "
            "the file lands locally; we still need to map+queue it"
        )
        assert str(not_yet) in result or str(not_yet.parent) in result


class TestNodeHints:
    """A node logs the app's GPU, FFmpeg and logging lines, but has none of the app's screens."""

    APP = {
        "gpu_settings_hint": "Settings → Processing options → GPU device tuning",
        "cpu_workers_hint": "Settings → Workers",
        "gpu_details_hint": "Settings → Processing options → GPU device tuning",
        "log_viewer_hint": "the live web log viewer",
        "working_folder_hint": ("the working folder", "mount a bigger, writable disk at the container's temp folder"),
        "debug_logging_hint": "enable Debug logging (Settings → Logging)",
    }
    NODE = {
        "gpu_settings_hint": "the app's Settings → Workers",
        "cpu_workers_hint": "the app's Settings → Workers",
        "gpu_details_hint": "this node's Overview tab on the app's Nodes page",
        "log_viewer_hint": "this node's Log tab on the app's Nodes page",
        "working_folder_hint": ("the node's temp folder", "choose another folder (NODE_TEMP_DIR)"),
        "debug_logging_hint": "set LOG_LEVEL=DEBUG on the node and read its console output (docker logs, or the node's log files on a Mac)",
    }

    @pytest.mark.parametrize("hint", sorted(APP))
    def test_the_app_keeps_its_wording_and_a_node_names_what_it_has(self, monkeypatch, hint):
        from media_preview_generator import utils

        monkeypatch.delenv("MODE", raising=False)
        assert getattr(utils, hint)() == self.APP[hint]

        monkeypatch.setenv("MODE", "node")
        assert getattr(utils, hint)() == self.NODE[hint]

    def test_a_node_says_its_temp_folder_is_where_an_io_error_may_come_from(self, monkeypatch):
        from media_preview_generator.processing import generator

        monkeypatch.setenv("MODE", "node")

        advice = generator.gpu_fallback_advice(generator.FALLBACK_IO_ERROR)

        assert "the node's temp folder isn't full" in advice and "Settings" not in advice

    def test_a_folder_its_user_may_not_write_names_whose_user_to_let_in(self, monkeypatch):
        from media_preview_generator.processing import generator

        refused = generator.WorkingFolderError(errno.EACCES, "Permission denied", "/scratch/task/frames")
        monkeypatch.setenv("MODE", "node")

        assert generator.working_folder_failure(refused) == (
            "Couldn't write the thumbnails: the node's temp folder /scratch/task/frames can't be written to "
            "(Permission denied). Let the node's user write to it (in Docker, check PUID and PGID), or choose another "
            "folder (NODE_TEMP_DIR)."
        )
        monkeypatch.delenv("MODE")
        assert "Let the app's user write to it" in generator.working_folder_failure(refused)

    @pytest.mark.parametrize("kind", ["codec", "hwaccel", "signal", "stopped_part_way"])
    def test_a_nodes_gpu_to_cpu_retry_advice_names_no_screen_of_the_apps_own_devices(self, monkeypatch, kind):
        # A node's GPUs and CPU are worker-group members in the app; the app's GPU tuning doesn't list them.
        from media_preview_generator.processing import generator

        monkeypatch.setenv("MODE", "node")

        advice = generator.gpu_fallback_advice(kind)

        assert "Processing options" not in advice and "Settings → CPU" not in advice, advice
        assert "the app's" in advice or "this node's" in advice, advice

    def test_the_apps_retry_advice_names_screens_it_has(self, monkeypatch):
        from media_preview_generator.processing import generator

        monkeypatch.delenv("MODE", raising=False)

        assert "under Settings → Workers." in generator.gpu_fallback_advice(generator.FALLBACK_CODEC)
        assert "under Settings → Processing options → GPU device tuning." in generator.gpu_fallback_advice(
            generator.FALLBACK_HWACCEL
        )

    def test_the_apps_gpu_hints_name_a_heading_the_settings_page_shows(self, monkeypatch):
        """The GPU section's heading is "GPU device tuning"; only its anchor is still gpu-configuration."""
        from pathlib import Path

        from media_preview_generator import utils
        from media_preview_generator.processing import generator

        templates = Path(utils.__file__).parent / "web" / "templates"
        menu = (templates / "base.html").read_text()
        headings = {
            heading.strip()
            for heading in re.findall(
                r'class="settings-subheading"[^>]*>(?:<i [^>]*></i>)?([^<]+)', (templates / "settings.html").read_text()
            )
        }
        monkeypatch.delenv("MODE", raising=False)

        for text in (
            utils.gpu_settings_hint(),
            utils.gpu_details_hint(),
            generator.gpu_fallback_advice(generator.FALLBACK_HWACCEL),
        ):
            found = re.search(r"Settings → ([^→]+) → ([^.,)]+)", text)
            assert found is not None, text
            assert f"'{found.group(1).strip()}'" in menu and found.group(2).strip() in headings, text

    @pytest.mark.parametrize("code", [errno.ENOSPC, errno.EROFS, errno.EACCES])
    def test_the_apps_working_folder_failure_names_no_settings_screen(self, monkeypatch, code):
        """Nothing in the app's Settings sets its working folder, so the fix is a bigger or writable disk for it."""
        from media_preview_generator.processing import generator

        monkeypatch.delenv("MODE", raising=False)

        message = generator.working_folder_failure(generator.WorkingFolderError(code, "x", "/tmp/job/frames"))

        assert "Settings" not in message, message
        assert message.endswith(", or mount a bigger, writable disk at the container's temp folder."), message

    def test_a_working_folder_elsewhere_gets_its_bigger_disk_where_it_is(self, monkeypatch):
        """TMP_FOLDER=/transcode puts the frames on /transcode: a disk at the container's temp folder changes nothing."""
        from media_preview_generator.processing import generator

        monkeypatch.delenv("MODE", raising=False)
        monkeypatch.setattr(tempfile, "gettempdir", lambda: "/tmp")
        full = generator.WorkingFolderError(errno.ENOSPC, "No space left on device", "/transcode/frame_cache/frames-0")

        message = generator.working_folder_failure(full, "/transcode")

        assert "container's temp folder" not in message, message
        assert message.endswith("Free up space there, or mount a bigger, writable disk at /transcode."), message

    @pytest.mark.parametrize("tmp_folder", [None, "/tmp", "/tmp/"])
    def test_the_default_working_folder_keeps_the_containers_temp_folder(self, monkeypatch, tmp_folder):
        from media_preview_generator import utils

        monkeypatch.delenv("MODE", raising=False)
        monkeypatch.setattr(tempfile, "gettempdir", lambda: "/tmp")

        assert utils.working_folder_hint(tmp_folder) == (
            "the working folder",
            "mount a bigger, writable disk at the container's temp folder",
        )

    def test_a_node_keeps_its_own_temp_folder_whatever_the_apps_working_folder(self, monkeypatch):
        from media_preview_generator import utils

        monkeypatch.setenv("MODE", "node")

        assert utils.working_folder_hint("/transcode") == (
            "the node's temp folder",
            "choose another folder (NODE_TEMP_DIR)",
        )


def _running(pid: int) -> bool:
    """A process that exists and isn't a zombie waiting to be reaped."""
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as handle:
            return handle.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def _cmdline(pid: int) -> bytes:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            return handle.read()
    except OSError:
        return b""


def _is_the_child(pid: int) -> bool:
    """The child has exec'd (past setpriv, or past the fork of the node's Python): its own command line."""
    argv = _cmdline(pid).split(b"\0")
    return argv[0] == sys.executable.encode() and argv[1:3] == [b"-c", b"import time; time.sleep(60)"]


class TestDiesWithCaller:
    COMMAND = ["/usr/bin/ffmpeg", "-i", "/data/a.mkv"]

    def test_the_apps_ffmpeg_and_a_node_off_linux_start_as_they_always_did(self, monkeypatch):
        from media_preview_generator import utils

        monkeypatch.delenv("MODE", raising=False)
        monkeypatch.setattr(utils, "is_docker_environment", lambda: False)
        assert utils.dies_with_caller(self.COMMAND) == (self.COMMAND, None)

        monkeypatch.setenv("MODE", "node")
        monkeypatch.setattr(utils.sys, "platform", "darwin")
        assert utils.dies_with_caller(self.COMMAND) == (self.COMMAND, None)

    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="PR_SET_PDEATHSIG is Linux's")
    def test_the_app_in_docker_puts_setpriv_in_front(self, monkeypatch):
        # A restarted web worker must not leave its FFmpeg (or one frozen by a pause) running in the container.
        from media_preview_generator import utils

        monkeypatch.delenv("MODE", raising=False)
        monkeypatch.setattr(utils, "is_docker_environment", lambda: True)
        monkeypatch.setattr(utils, "_setpriv", lambda: "/usr/bin/setpriv")

        assert utils.dies_with_caller(self.COMMAND) == (
            ["/usr/bin/setpriv", "--pdeathsig", "KILL", "--", *self.COMMAND],
            None,
        )

    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="PR_SET_PDEATHSIG is Linux's")
    def test_the_app_in_docker_without_a_setpriv_that_can_gets_no_preexec_fn(self, monkeypatch):
        # A preexec_fn isn't safe beside the app's many threads.
        from media_preview_generator import utils

        monkeypatch.delenv("MODE", raising=False)
        monkeypatch.setattr(utils, "is_docker_environment", lambda: True)
        monkeypatch.setattr(utils, "_setpriv", lambda: None)

        assert utils.dies_with_caller(self.COMMAND) == (self.COMMAND, None)

    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="PR_SET_PDEATHSIG is Linux's")
    def test_the_app_outside_docker_starts_as_it_always_did(self, monkeypatch):
        from media_preview_generator import utils

        monkeypatch.delenv("MODE", raising=False)
        monkeypatch.setattr(utils, "is_docker_environment", lambda: False)
        monkeypatch.setattr(utils, "_setpriv", lambda: "/usr/bin/setpriv")

        assert utils.dies_with_caller(self.COMMAND) == (self.COMMAND, None)

    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="PR_SET_PDEATHSIG is Linux's")
    def test_a_linux_node_puts_setpriv_in_front_and_needs_no_preexec_fn(self, monkeypatch):
        # A preexec_fn makes every FFmpeg start a full fork running Python in the child, beside the node's threads.
        from media_preview_generator import utils

        monkeypatch.setenv("MODE", "node")
        monkeypatch.setattr(utils, "_setpriv", lambda: "/usr/bin/setpriv")

        assert utils.dies_with_caller(self.COMMAND) == (
            ["/usr/bin/setpriv", "--pdeathsig", "KILL", "--", *self.COMMAND],
            None,
        )

    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="PR_SET_PDEATHSIG is Linux's")
    def test_without_a_setpriv_that_can_it_falls_back_to_a_preexec_fn(self, monkeypatch):
        from media_preview_generator import utils

        monkeypatch.setenv("MODE", "node")
        monkeypatch.setattr(utils, "_setpriv", lambda: None)

        args, preexec = utils.dies_with_caller(self.COMMAND)

        assert args == self.COMMAND and callable(preexec)

    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="PR_SET_PDEATHSIG is Linux's")
    def test_a_setpriv_without_pdeathsig_is_not_used(self, monkeypatch, tmp_path):
        from media_preview_generator import utils

        old = tmp_path / "setpriv"
        old.write_text("#!/bin/sh\necho 'setpriv: unrecognized option --pdeathsig' >&2\nexit 1\n")
        old.chmod(0o755)
        monkeypatch.setenv("PATH", str(tmp_path))
        utils._setpriv_checked.cache_clear()
        try:
            assert utils._setpriv() is None
        finally:
            utils._setpriv_checked.cache_clear()

    def test_a_setpriv_check_that_couldnt_run_is_asked_again(self, monkeypatch):
        # A worker whose first check hit a full process table would otherwise run unprotected until it restarts.
        from media_preview_generator import utils

        monkeypatch.setattr(utils.shutil, "which", lambda name: "/usr/bin/setpriv")
        answers = iter([OSError(11, "Resource temporarily unavailable"), subprocess.CompletedProcess([], 0)])

        def run(*args, **kwargs):
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(utils.subprocess, "run", run)
        utils._setpriv_checked.cache_clear()
        try:
            assert utils._setpriv() is None
            assert utils._setpriv() == "/usr/bin/setpriv"
            assert utils._setpriv() == "/usr/bin/setpriv"  # kept once known: no third check
        finally:
            utils._setpriv_checked.cache_clear()

    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="PR_SET_PDEATHSIG is Linux's")
    @pytest.mark.parametrize("way", ["setpriv", "preexec_fn", "app in Docker"])
    def test_a_nodes_ffmpeg_dies_with_the_node_killed_outside_docker(self, way):
        # Outside Docker (no PID namespace) a node that exited or was killed left its FFmpeg running. In Docker the
        # app's web worker can be restarted while the container lives on: its FFmpeg must die with it too.
        if way != "preexec_fn" and not __import__("shutil").which("setpriv"):
            pytest.skip("no setpriv on this machine")
        node = (
            "import subprocess, sys, time\n"
            "from media_preview_generator import utils\n"
            f"if {way == 'preexec_fn'!r}:\n"
            "    utils._setpriv = lambda: None\n"
            f"if {way == 'app in Docker'!r}:\n"
            "    utils.is_docker_environment = lambda: True\n"
            "args, preexec = utils.dies_with_caller([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "ffmpeg = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, preexec_fn=preexec)\n"
            "print(ffmpeg.pid, flush=True)\n"
            "time.sleep(60)\n"
        )
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        started = subprocess.Popen(
            [sys.executable, "-c", node], cwd=repo,
            env={**{k: v for k, v in os.environ.items() if k != "MODE"}, **({} if way == "app in Docker" else {"MODE": "node"})},
            stdout=subprocess.PIPE, text=True,
        )  # fmt: skip
        try:
            pid = int(started.stdout.readline().strip())
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not _is_the_child(pid):
                time.sleep(0.02)  # setpriv becomes the child (same pid) once it has set the signal
            assert _is_the_child(pid)
            started.kill()  # SIGKILL: the node gets no chance to stop its FFmpeg itself
            started.wait(10)
        finally:
            started.stdout.close()
        deadline = time.monotonic() + 10
        while _running(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        still_running = _running(pid)
        if still_running:
            os.kill(pid, signal.SIGKILL)

        assert not still_running


class TestDiesWithParent:
    COMMAND = ["/usr/bin/ffmpeg", "-i", "/data/a.mkv"]

    def test_off_linux_the_command_is_as_it_is(self, monkeypatch):
        from media_preview_generator import utils

        monkeypatch.setattr(utils.sys, "platform", "darwin")
        assert utils.dies_with_parent(self.COMMAND) == self.COMMAND

    def test_without_a_setpriv_that_can_the_command_is_as_it_is(self, monkeypatch):
        from media_preview_generator import utils

        monkeypatch.setattr(utils.sys, "platform", "linux")
        monkeypatch.setattr(utils, "_setpriv", lambda: None)
        assert utils.dies_with_parent(self.COMMAND) == self.COMMAND

    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="PR_SET_PDEATHSIG is Linux's")
    def test_the_child_dies_with_the_process_that_started_it(self):
        from media_preview_generator import utils

        # The voice helper's FFmpeg: the helper is killed (the OOM killer, or a kill while a pause holds them both).
        if utils._setpriv() is None:
            pytest.skip("no setpriv with --pdeathsig on this machine")
        parent = (
            "import subprocess, sys, time\n"
            "from media_preview_generator import utils\n"
            "args = utils.dies_with_parent([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "child = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "print(child.pid, flush=True)\n"
            "time.sleep(60)\n"
        )
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        started = subprocess.Popen([sys.executable, "-c", parent], cwd=repo, stdout=subprocess.PIPE, text=True)
        try:
            pid = int(started.stdout.readline().strip())
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not _is_the_child(pid):
                time.sleep(0.02)
            assert _is_the_child(pid)
            started.kill()
            started.wait(10)
        finally:
            started.stdout.close()
        deadline = time.monotonic() + 10
        while _running(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        still_running = _running(pid)
        if still_running:
            os.kill(pid, signal.SIGKILL)

        assert not still_running


class TestIsWindows:
    """Test Windows platform detection."""

    @patch("os.name", "nt")
    def test_is_windows_on_windows(self):
        """Test detection on Windows platform."""
        result = is_windows()
        assert result is True

    @patch("os.name", "posix")
    def test_is_windows_on_posix(self):
        """Test detection on POSIX platform (Linux/macOS)."""
        result = is_windows()
        assert result is False


class TestGetConfigDir:
    @pytest.mark.parametrize(
        ("value", "folder"),
        [(None, "/config"), ("", "/config"), ("  ", "/config"), ("/srv/mpg", "/srv/mpg")],
        ids=["unset", "empty", "blank", "set"],
    )
    def test_a_blank_variable_means_the_default_folder(self, monkeypatch, value, folder):
        if value is None:
            monkeypatch.delenv("CONFIG_DIR", raising=False)
        else:
            monkeypatch.setenv("CONFIG_DIR", value)

        assert get_config_dir() == folder


class TestParseBool:
    @pytest.mark.parametrize("default", [True, False])
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (True, True),
            (False, False),
            (1, True),
            (0, False),
            ("true", True),
            ("FALSE", False),
            (" on ", True),
            ("off", False),
        ],
    )
    def test_a_known_value_beats_the_default(self, value, expected, default):
        assert parse_bool(value, default) is expected

    @pytest.mark.parametrize("default", [True, False])
    @pytest.mark.parametrize("value", [None, "", "ture", 2, [], {}])
    def test_anything_else_is_the_default(self, value, default):
        assert parse_bool(value, default) is default


class TestIsDockerEnvironment:
    """Test Docker environment detection."""

    @patch("os.path.exists")
    def test_is_docker_environment_dockerenv(self, mock_exists):
        """Test detection via /.dockerenv file."""
        mock_exists.side_effect = lambda path: path == "/.dockerenv"

        result = is_docker_environment()
        assert result is True

    @patch("os.path.exists")
    def test_is_docker_environment_container_env(self, mock_exists):
        """Test detection via container env variable."""
        mock_exists.return_value = False

        with patch.dict("os.environ", {"container": "docker"}):
            result = is_docker_environment()
            assert result is True

    @patch("os.path.exists")
    def test_is_docker_environment_docker_container_env(self, mock_exists):
        """Test detection via DOCKER_CONTAINER env variable."""
        mock_exists.return_value = False

        with patch.dict("os.environ", {"DOCKER_CONTAINER": "true"}, clear=True):
            result = is_docker_environment()
            assert result is True

    @patch("os.path.exists")
    def test_is_docker_environment_podman_marker_file(self, mock_exists):
        """Podman leaves /run/.containerenv instead of /.dockerenv."""
        mock_exists.side_effect = lambda path: path == "/run/.containerenv"

        with patch.dict("os.environ", {}, clear=True):
            assert is_docker_environment() is True

    @patch("os.path.exists")
    def test_is_docker_environment_ignores_the_host_name(self, mock_exists):
        """A machine that is merely named like Docker isn't a container."""
        mock_exists.return_value = False

        with patch.dict("os.environ", {"HOSTNAME": "docker-01"}, clear=True):
            assert is_docker_environment() is False

    @patch("os.path.exists")
    def test_is_docker_environment_not_docker(self, mock_exists):
        """Test non-Docker environment."""
        mock_exists.return_value = False

        with patch.dict("os.environ", {}, clear=True):
            result = is_docker_environment()
            assert result is False


class TestSetupWorkingDirectory:
    """Test working directory setup."""

    def test_setup_working_directory(self):
        """Test creates unique directory."""
        with tempfile.TemporaryDirectory() as tmpdir:
            result = setup_working_directory(tmpdir)

            # Should create a subdirectory
            assert os.path.exists(result)
            assert os.path.isdir(result)
            assert result.startswith(tmpdir)
            # Should contain a unique identifier
            assert "plex_previews_" in result

    def test_setup_working_directory_unique(self):
        """Test that multiple calls create unique directories."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dir1 = setup_working_directory(tmpdir)
            dir2 = setup_working_directory(tmpdir)

            # Should be different directories
            assert dir1 != dir2
            assert os.path.exists(dir1)
            assert os.path.exists(dir2)

    def test_setup_working_directory_creates_if_missing(self):
        """Test creates directory if it doesn't exist."""
        with tempfile.TemporaryDirectory() as tmpdir:
            base_path = os.path.join(tmpdir, "subdir")

            # base_path doesn't exist yet
            result = setup_working_directory(base_path)

            # Should create the full path
            assert os.path.exists(result)
            assert os.path.isdir(result)


class TestAtomicJsonSaveWithBackup:
    """Backup-then-write helper for hand-editable config files.

    Backups are now timestamped: ``config.json.YYYYMMDD-HHMMSS.bak``. The
    helper prunes oldest beyond ``CONFIG_BACKUP_KEEP`` (default 10) on
    each save. Legacy single ``config.json.bak`` files left over from
    earlier app versions are not migrated; they coexist and age out.
    """

    @pytest.fixture()
    def advancing_clock(self, monkeypatch):
        """Make every ``datetime.now`` in utils land one second after the last, so saves get distinct suffixes."""
        import datetime as _dt

        ticks = iter(range(10_000))
        base = _dt.datetime(2026, 1, 1, tzinfo=_dt.UTC)

        class _Clock(_dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return base + _dt.timedelta(seconds=next(ticks))

        monkeypatch.setattr("media_preview_generator.utils.datetime", _Clock)

    def _list_timestamped_baks(self, dirpath, stem):
        return sorted(p for p in dirpath.iterdir() if p.name.startswith(f"{stem}.") and p.name.endswith(".bak"))

    def test_first_write_no_bak(self, tmp_path):
        """When the target doesn't exist, no .bak is created."""
        from media_preview_generator.utils import atomic_json_save_with_backup

        target = tmp_path / "config.json"
        atomic_json_save_with_backup(str(target), {"hello": "world"})
        assert target.exists()
        assert self._list_timestamped_baks(tmp_path, "config.json") == []

    def test_subsequent_write_creates_timestamped_bak_with_old_contents(self, tmp_path):
        """The new backup holds the file contents *before* the write."""
        import json as _json

        from media_preview_generator.utils import atomic_json_save_with_backup

        target = tmp_path / "config.json"
        atomic_json_save_with_backup(str(target), {"v": 1})
        atomic_json_save_with_backup(str(target), {"v": 2})

        assert _json.loads(target.read_text())["v"] == 2
        baks = self._list_timestamped_baks(tmp_path, "config.json")
        assert len(baks) == 1
        # Filename shape: config.json.YYYYMMDD-HHMMSS.bak
        suffix = baks[0].name[len("config.json.") : -len(".bak")]
        assert len(suffix) == 15 and suffix[8] == "-"
        assert _json.loads(baks[0].read_text())["v"] == 1

    def test_keeps_history_across_many_writes(self, tmp_path, advancing_clock):
        """Multiple saves accumulate timestamped backups (vs. the old rolling single)."""
        from media_preview_generator.utils import atomic_json_save_with_backup

        target = tmp_path / "config.json"
        for v in range(5):
            atomic_json_save_with_backup(str(target), {"v": v})
        baks = self._list_timestamped_baks(tmp_path, "config.json")
        # 5 saves → 4 backups (the first save had no prior contents to back up).
        assert len(baks) == 4

    def test_prunes_oldest_beyond_retention(self, tmp_path, monkeypatch, advancing_clock):
        """CONFIG_BACKUP_KEEP caps how many history entries are kept."""
        from media_preview_generator.utils import atomic_json_save_with_backup

        monkeypatch.setenv("CONFIG_BACKUP_KEEP", "3")
        target = tmp_path / "config.json"
        for v in range(6):
            atomic_json_save_with_backup(str(target), {"v": v})
        baks = self._list_timestamped_baks(tmp_path, "config.json")
        assert len(baks) == 3

    def test_legacy_single_bak_is_not_disturbed(self, tmp_path):
        """A legacy plain .bak from an older app version stays alongside the new
        timestamped backups so users can still restore from it."""
        from media_preview_generator.utils import atomic_json_save_with_backup

        target = tmp_path / "config.json"
        target.write_text('{"v": 1}')
        legacy = tmp_path / "config.json.bak"
        legacy.write_text('{"v": "legacy"}')

        atomic_json_save_with_backup(str(target), {"v": 2})

        assert legacy.exists()
        assert legacy.read_text() == '{"v": "legacy"}'

    def test_prune_drops_anything_older_than_max_age_days(self, tmp_path):
        """Age-based pruning deletes backups whose mtime is older than
        ``max_age_days``, independent of the count cap. With ``keep=10`` and
        ``max_age_days=7``, a 30-day-old backup must still be deleted even
        though the count cap is nowhere near exceeded."""
        import time

        from media_preview_generator.utils import _prune_old_backups

        target = tmp_path / "config.json"
        target.write_text("{}")
        old_bak = tmp_path / "config.json.20260101-000000.bak"
        old_bak.write_text("{}")
        recent_bak = tmp_path / "config.json.20260501-000000.bak"
        recent_bak.write_text("{}")
        # Backdate the "old" one to 30 days ago so age-based pruning fires.
        old_mtime = time.time() - (30 * 86400)
        os.utime(str(old_bak), (old_mtime, old_mtime))

        _prune_old_backups(str(target), keep=10, max_age_days=7)

        assert not old_bak.exists(), "30-day-old backup should be pruned at max_age_days=7"
        assert recent_bak.exists(), "recent backup must survive"

    def test_prune_max_age_zero_disables_age_check(self, tmp_path):
        """``max_age_days=0`` keeps everything regardless of age, so
        existing installs (default 0) keep behaving exactly as before."""
        import time

        from media_preview_generator.utils import _prune_old_backups

        target = tmp_path / "config.json"
        target.write_text("{}")
        ancient = tmp_path / "config.json.20200101-000000.bak"
        ancient.write_text("{}")
        old_mtime = time.time() - (1000 * 86400)  # ~3 years
        os.utime(str(ancient), (old_mtime, old_mtime))

        _prune_old_backups(str(target), keep=10, max_age_days=0)

        assert ancient.exists()

    # What a deploy script and older app versions leave next to settings.json. They sort AFTER the app's own
    # digit-led names, so pruning "the oldest by name" used to delete the app's backups first and then these.
    _FOREIGN_BAKS = ("settings.json.pre-312.bak", "settings.json.pre-upgrade.bak", "settings.json.bak")
    _OWN_BAKS = tuple(f"settings.json.2026090{day}-120000.bak" for day in range(1, 9))

    def _seed_baks(self, tmp_path, names):
        target = tmp_path / "settings.json"
        target.write_text('{"v": "live"}')
        for name in names:
            (tmp_path / name).write_text(f'{{"from": "{name}"}}')
        return target

    def _bak_names(self, tmp_path):
        return sorted(p.name for p in tmp_path.iterdir() if p.name.endswith(".bak"))

    @pytest.mark.parametrize(
        ("suffix", "is_own"),
        [
            (".20260429-211544.bak", True),
            (".bak", False),  # legacy single backup
            (".pre-312.bak", False),
            (".2026042-9211544.bak", False),  # dash in the wrong place
            (".20260429-21154.bak", False),  # one digit short
            (".20260429-2115ab.bak", False),
            (".20260429-211544.old.bak", False),
            (".20260429-211544.bak.tmp", False),
        ],
    )
    def test_timestamped_backups_lists_only_the_apps_own_names(self, tmp_path, suffix, is_own):
        from media_preview_generator.utils import timestamped_backups

        target = self._seed_baks(tmp_path, [f"settings.json{suffix}"])

        assert timestamped_backups(str(target)) == ([f"{target}{suffix}"] if is_own else [])

    def test_timestamped_backups_are_oldest_first(self, tmp_path):
        from media_preview_generator.utils import timestamped_backups

        target = self._seed_baks(tmp_path, reversed(self._OWN_BAKS + self._FOREIGN_BAKS))

        assert timestamped_backups(str(target)) == [str(tmp_path / name) for name in self._OWN_BAKS]

    def test_prune_keeps_the_newest_own_backups_and_never_deletes_foreign_ones(self, tmp_path):
        from media_preview_generator.utils import _prune_old_backups

        target = self._seed_baks(tmp_path, self._OWN_BAKS + self._FOREIGN_BAKS)

        _prune_old_backups(str(target), keep=3)

        assert self._bak_names(tmp_path) == sorted(self._OWN_BAKS[-3:] + self._FOREIGN_BAKS)

    def test_prune_does_not_count_foreign_backups_towards_the_limit(self, tmp_path):
        from media_preview_generator.utils import _prune_old_backups

        target = self._seed_baks(tmp_path, self._OWN_BAKS[:2] + self._FOREIGN_BAKS)

        _prune_old_backups(str(target), keep=3)  # 2 own + 3 foreign: 5 files, but only 2 count

        assert self._bak_names(tmp_path) == sorted(self._OWN_BAKS[:2] + self._FOREIGN_BAKS)

    def test_prune_by_age_never_deletes_foreign_backups(self, tmp_path):
        import time

        from media_preview_generator.utils import _prune_old_backups

        target = self._seed_baks(tmp_path, self._OWN_BAKS[:1] + self._FOREIGN_BAKS)
        old_mtime = time.time() - (30 * 86400)
        for name in self._OWN_BAKS[:1] + self._FOREIGN_BAKS:
            os.utime(str(tmp_path / name), (old_mtime, old_mtime))

        _prune_old_backups(str(target), keep=10, max_age_days=7)

        assert self._bak_names(tmp_path) == sorted(self._FOREIGN_BAKS)

    def test_save_next_to_foreign_backups_keeps_its_own_newest_and_all_foreign_ones(self, tmp_path, monkeypatch):
        import json as _json

        from media_preview_generator import utils

        monkeypatch.setattr(utils, "_backup_retention", lambda: 3)
        target = self._seed_baks(tmp_path, self._OWN_BAKS + self._FOREIGN_BAKS)

        utils.atomic_json_save_with_backup(str(target), {"v": "new"})

        own = [name for name in self._bak_names(tmp_path) if name not in self._FOREIGN_BAKS]
        assert own[:2] == list(self._OWN_BAKS[-2:])
        assert len(own) == 3, own
        assert _json.loads((tmp_path / own[2]).read_text()) == {"v": "live"}
        for name in self._FOREIGN_BAKS:
            assert (tmp_path / name).read_text() == f'{{"from": "{name}"}}'

    def test_saves_within_one_second_keep_the_file_as_it_was_before_the_first(self, tmp_path, monkeypatch):
        """A settings migration saves ~7 times in a second; the backup must be the pre-migration file."""
        import json as _json
        from datetime import datetime as _real_datetime

        from media_preview_generator import utils

        class _FrozenClock:
            @staticmethod
            def now(tz=None):
                return _real_datetime(2026, 9, 1, 12, 0, 0, tzinfo=tz)

        monkeypatch.setattr(utils, "datetime", _FrozenClock)
        target = tmp_path / "config.json"
        target.write_text('{"v": "before"}')

        for v in ("step1", "step2", "after"):
            utils.atomic_json_save_with_backup(str(target), {"v": v})

        assert _json.loads(target.read_text()) == {"v": "after"}
        assert self._bak_names(tmp_path) == ["config.json.20260901-120000.bak"]
        assert _json.loads((tmp_path / "config.json.20260901-120000.bak").read_text()) == {"v": "before"}

    @pytest.mark.parametrize("untouched_days", [0, 30], ids=["just-edited", "untouched-for-a-month"])
    def test_a_fresh_backup_is_not_pruned_by_age_however_old_the_file_was(self, tmp_path, monkeypatch, untouched_days):
        """With ``config_backup_max_age_days`` set, the backup of a file last modified before the cutoff was deleted
        in the same save: the copy carried the file's modified time, and pruning is by the backup's."""
        import json as _json
        import pathlib

        from media_preview_generator import utils

        monkeypatch.setattr(utils, "_backup_max_age_days", lambda: 7)
        target = tmp_path / "config.json"
        target.write_text('{"v": "before"}')
        modified = time.time() - untouched_days * 86400
        os.utime(target, (modified, modified))

        utils.atomic_json_save_with_backup(str(target), {"v": "after"})

        backups = utils.timestamped_backups(str(target))
        assert len(backups) == 1, "the backup just made was pruned"
        assert _json.loads(pathlib.Path(backups[0]).read_text()) == {"v": "before"}
        assert time.time() - os.path.getmtime(backups[0]) < 60  # made now, whenever the file was last modified

    def test_backup_file_returns_the_path_it_wrote(self, tmp_path):
        from media_preview_generator.utils import backup_file, timestamped_backups

        target = tmp_path / "config.json"
        target.write_text('{"v": 1}')

        written = backup_file(str(target))

        assert timestamped_backups(str(target)) == [written]
        assert (tmp_path / os.path.basename(written)).read_text() == '{"v": 1}'

    @pytest.mark.parametrize("save", ["backup_file", "atomic_json_save_with_backup"])
    def test_a_copy_that_fails_half_way_leaves_nothing_under_a_backup_name(self, tmp_path, monkeypatch, save):
        import pathlib
        import shutil as _shutil

        from media_preview_generator import utils

        target = tmp_path / "config.json"
        target.write_text('{"v": 1, "padding": "xxxxxxxxxxxxxxxx"}')

        def disk_full(src, dst, **kwargs):
            pathlib.Path(dst).write_text('{"v"')
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(_shutil, "copy2", disk_full)
        if save == "backup_file":
            with pytest.raises(OSError):
                utils.backup_file(str(target))
        else:
            utils.atomic_json_save_with_backup(str(target), {"v": 2})

        assert [p.name for p in tmp_path.iterdir()] == ["config.json"]

    def test_a_backup_keeps_the_files_mode(self, tmp_path):
        from media_preview_generator.utils import backup_file

        target = tmp_path / "config.json"
        target.write_text("{}")
        target.chmod(0o640)

        assert os.stat(backup_file(str(target))).st_mode & 0o777 == 0o640

    def test_backup_failure_does_not_block_primary_write(self, tmp_path, monkeypatch, loguru_caplog):
        """If shutil.copy2 raises, the primary write still happens."""
        import json as _json
        import shutil as _shutil

        from media_preview_generator import utils

        target = tmp_path / "config.json"
        target.write_text('{"v": 1}')

        def boom(*a, **kw):
            raise OSError("fake disk error")

        monkeypatch.setattr(_shutil, "copy2", boom)
        # This should NOT raise — backup is best-effort.
        utils.atomic_json_save_with_backup(str(target), {"v": 2})
        assert _json.loads(target.read_text())["v"] == 2
        assert f"Couldn't back up {target}" in loguru_caplog.text
        assert "fake disk error" in loguru_caplog.text


class TestScratchDir:
    def test_a_node_uses_its_own_temp_folder(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MODE", "node")
        monkeypatch.setenv("NODE_TEMP_DIR", f"  {tmp_path}  ")
        assert scratch_dir() == str(tmp_path)

    def test_a_node_without_one_uses_the_temp_folder_its_tasks_use_and_the_app_the_system_one(
        self, monkeypatch, tmp_path
    ):
        # The image sets no NODE_TEMP_DIR: FFmpeg's logs went to the system temp folder while the node swept
        # <system temp>/mpg-node for the ones a killed node left behind.
        import tempfile

        from media_preview_generator.nodes.server.tasks import default_temp_root

        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        monkeypatch.setenv("MODE", "node")
        monkeypatch.setenv("NODE_TEMP_DIR", "")
        assert scratch_dir() == default_temp_root() == str(tmp_path / "mpg-node")
        monkeypatch.delenv("MODE")
        monkeypatch.setenv("NODE_TEMP_DIR", "/elsewhere")  # a node's setting: the app has no use for it
        assert scratch_dir() == str(tmp_path)


class TestCauseChain:
    def test_walks_each_raised_from_exception_in_order(self):
        root = OSError("disk")
        middle = ValueError("parse")
        middle.__cause__ = root
        top = RuntimeError("job")
        top.__cause__ = middle
        assert list(cause_chain(top)) == [top, middle, root]

    def test_stops_where_the_chain_loops_back(self):
        # A loop made a plain __cause__ walk spin forever while holding the GIL (a production server, 2026-10-28).
        itself = RuntimeError("raised from itself")
        itself.__cause__ = itself
        first, second = ValueError("a"), ValueError("b")
        first.__cause__, second.__cause__ = second, first
        assert list(cause_chain(itself)) == [itself]
        assert list(cause_chain(first)) == [first, second]


class TestNiced:
    ARGS = ["ffmpeg", "-i", "a.mkv"]

    def test_default_level_is_10(self):
        with patch("media_preview_generator.utils.shutil.which", return_value="/usr/bin/nice"):
            assert niced(self.ARGS) == ["/usr/bin/nice", "-n", "10", *self.ARGS]

    def test_level_is_passed_to_nice(self):
        with patch("media_preview_generator.utils.shutil.which", return_value="/usr/bin/nice"):
            assert niced(self.ARGS, 15) == ["/usr/bin/nice", "-n", "15", *self.ARGS]

    @pytest.mark.parametrize("level", [0, -1])
    def test_level_zero_or_less_leaves_the_command_alone(self, level):
        with patch("media_preview_generator.utils.shutil.which", return_value="/usr/bin/nice"):
            assert niced(self.ARGS, level) == self.ARGS

    def test_no_nice_on_path_leaves_the_command_alone(self):
        with patch("media_preview_generator.utils.shutil.which", return_value=None):
            assert niced(self.ARGS, 10) == self.ARGS

    def test_windows_leaves_the_command_alone(self):
        with (
            patch("media_preview_generator.utils.os.name", "nt"),
            patch("media_preview_generator.utils.shutil.which", return_value="C:/msys/nice.exe"),
        ):
            assert niced(self.ARGS, 10) == self.ARGS


class TestAtomicWriteBytes:
    def test_writes_the_exact_bytes_and_syncs_before_the_rename(self, tmp_path, monkeypatch):
        from media_preview_generator import utils

        calls = []
        real_replace = os.replace
        monkeypatch.setattr(utils.os, "fsync", lambda fd: calls.append("fsync"))
        monkeypatch.setattr(utils.os, "replace", lambda src, dst: (calls.append("replace"), real_replace(src, dst)))

        utils.atomic_write_bytes(str(tmp_path / "blob"), b"\x00\xff")

        assert (tmp_path / "blob").read_bytes() == b"\x00\xff"
        assert calls[:2] == ["fsync", "replace"]

    def test_a_failed_write_keeps_the_old_file_and_no_temp(self, tmp_path, monkeypatch):
        from media_preview_generator import utils

        (tmp_path / "blob").write_bytes(b"old")

        def no_space(fd):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(utils.os, "fsync", no_space)
        with pytest.raises(OSError):
            utils.atomic_write_bytes(str(tmp_path / "blob"), b"new")

        assert [p.name for p in tmp_path.iterdir()] == ["blob"]
        assert (tmp_path / "blob").read_bytes() == b"old"

    def test_does_not_create_a_missing_folder(self, tmp_path):
        from media_preview_generator import utils

        with pytest.raises(FileNotFoundError):
            utils.atomic_write_bytes(str(tmp_path / "gone" / "blob"), b"x")
