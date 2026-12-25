"""
Tests for plex_client.py module.

Tests Plex server connection, retry logic, partial scans and path expansion.
"""

import logging
import os
import threading
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, call, patch

import pytest
import requests

from media_preview_generator import plex_client, utils
from media_preview_generator.config.paths import (
    expand_path_mapping_candidates,
    plex_path_to_local,
)
from media_preview_generator.plex_client import (
    VIDEO_EXTENSIONS,
    _expand_directory_to_media_files,
    _mismatch_covered_by_mappings,
    plex_server,
    retry_plex_call,
    trigger_plex_partial_scan,
)
from tests.conftest import tls_error


def _lines(caplog, level=logging.DEBUG) -> list[str]:
    """``LEVEL|message`` for each of the app's own log lines at ``level`` or above."""
    return [
        f"{record.levelname}|{record.getMessage()}"
        for record in caplog.records
        if record.levelno >= level and record.name.startswith("media_preview_generator")
    ]


class TestPlexServerConnection:
    """Test Plex server connection."""

    @patch("plexapi.server.PlexServer")
    @patch("media_preview_generator.plex_client._PlexSession")
    def test_plex_server_connection_success(self, mock_session, mock_plex_server, mock_config):
        """Test successful connection to Plex server.

        Pin the kwargs the SUT controls: URL/token (positional), timeout, and the
        configured session. A regression that flipped any of these to a default
        (e.g. dropping the timeout, or constructing a fresh session that bypasses
        retry/SSL config) would still satisfy a bare ``assert_called_once``.
        """
        mock_plex = MagicMock()
        mock_plex_server.return_value = mock_plex
        session_instance = mock_session.return_value

        result = plex_server(mock_config)

        assert result is mock_plex
        mock_plex_server.assert_called_once_with(
            mock_config.plex_url,
            mock_config.plex_token,
            timeout=mock_config.plex_timeout,
            session=session_instance,
        )

    @patch("plexapi.server.PlexServer")
    @patch("media_preview_generator.plex_client._PlexSession")
    def test_job_log_lines_do_not_carry_the_server_address(
        self, mock_session, mock_plex_server, mock_config, loguru_caplog
    ):
        """A job's log (INFO and up) is what a user reads and shares; the address is in app.log at DEBUG."""
        mock_config.server_display_name = "Plex"

        plex_server(mock_config)

        lines = _lines(loguru_caplog)
        assert [line for line in lines if line.startswith("INFO|")] == [
            "INFO|[Plex] Connecting to Plex...",
            "INFO|[Plex] Successfully connected to Plex",
        ]
        assert f"DEBUG|[Plex] Plex address: {mock_config.plex_url}" in lines

    @patch("plexapi.server.PlexServer")
    @patch("media_preview_generator.plex_client._PlexSession")
    def test_plex_server_connection_failure(self, mock_session, mock_plex_server, mock_config):
        """Test connection error handling."""
        mock_plex_server.side_effect = requests.exceptions.ConnectionError("Connection refused")

        with pytest.raises(ConnectionError):
            plex_server(mock_config)

    @patch("plexapi.server.PlexServer")
    @patch("media_preview_generator.plex_client._PlexSession")
    def test_plex_server_timeout(self, mock_session, mock_plex_server, mock_config):
        """Test timeout handling."""
        mock_plex_server.side_effect = requests.exceptions.ReadTimeout("Timeout")

        with pytest.raises(ConnectionError):
            plex_server(mock_config)

    def test_the_adapter_retries_only_the_replies_of_a_starting_plex(self):
        """A missing reply is retry_plex_call's: an adapter that retried it too would multiply the requests."""
        session = plex_client._PlexSession("http://plex:32400", "")

        adapter = session.get_adapter("http://plex:32400")
        assert session.get_adapter("https://plex:32400") is adapter
        retry = adapter.max_retries
        assert (retry.total, retry.connect, retry.read, retry.other) == (3, 0, False, 0)
        assert sorted(retry.status_forcelist) == [500, 502, 503, 504]
        assert "PUT" not in retry.allowed_methods

    @patch("plexapi.server.PlexServer")
    @patch("media_preview_generator.plex_client._PlexSession")
    def test_plex_server_respects_ssl_verify_setting(self, mock_session, mock_plex_server, mock_config):
        """Test that session.verify follows config.plex_verify_ssl."""
        mock_config.plex_verify_ssl = False
        mock_plex_server.return_value = MagicMock()

        plex_server(mock_config)

        session_instance = mock_session.return_value
        assert session_instance.verify is False


class TestPlexServerCertificateChecks:
    """Verify SSL certificate off: warn once per address; on: say why the certificate was refused (#471)."""

    @pytest.fixture(autouse=True)
    def _fresh_warnings(self, monkeypatch):
        monkeypatch.setattr(plex_client, "_unchecked_certificate_warned", set())

    @patch("plexapi.server.PlexServer")
    def test_unchecked_certificate_warns_once_per_address_when_verify_is_off(
        self, mock_plex_server, mock_config, loguru_caplog
    ):
        mock_config.plex_verify_ssl = False
        mock_config.server_display_name = "Plex"
        for _ in range(3):
            plex_server(mock_config)
        mock_config.plex_url = "https://other:32400"
        plex_server(mock_config)

        warnings = [line for line in _lines(loguru_caplog) if line.startswith("WARNING|")]
        assert (
            warnings
            == [
                "WARNING|[Plex] Plex's HTTPS certificate isn't checked: Verify SSL certificate is off on the server's "
                "Connection tab."
            ]
            * 2
        )

    @patch("plexapi.server.PlexServer")
    def test_no_certificate_warning_when_verify_is_on(self, mock_plex_server, mock_config, loguru_caplog):
        mock_config.plex_verify_ssl = True

        plex_server(mock_config)

        assert not [line for line in _lines(loguru_caplog) if line.startswith("WARNING|")]

    def test_refused_certificate_names_the_reason_when_verify_is_on(self, mock_config, monkeypatch, loguru_caplog):
        mock_config.plex_url = "https://192.168.178.2:32400"
        mock_config.plex_verify_ssl = True
        mock_config.server_display_name = None
        monkeypatch.setattr(plex_client, "_plex_outages", {})
        monkeypatch.setattr(plex_client.time, "sleep", lambda _seconds: None)
        refused = tls_error(
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed",
            verify_message="IP address mismatch, certificate is not valid for '192.168.178.2'.",
        )
        # The transport under the session: plex_server's own session is what logs the failure.
        monkeypatch.setattr(requests.Session, "request", MagicMock(side_effect=refused))
        with pytest.raises(ConnectionError):
            plex_server(mock_config)

        [error] = [line for line in _lines(loguru_caplog) if line.startswith("ERROR|")]
        assert error.startswith(
            "ERROR|Couldn't connect to Plex at https://192.168.178.2:32400. Couldn't verify the SSL certificate: "
            "IP address mismatch, certificate is not valid for '192.168.178.2'. If the certificate is your own"
        )
        assert "REQUESTS_CA_BUNDLE" in error
        assert "Check that Plex is running" not in error


class TestPlexSessionVerify:
    """Verify SSL off must hold even when REQUESTS_CA_BUNDLE is set, since plexapi never passes verify per request."""

    def test_verify_off_wins_over_ca_bundle_when_request_passes_no_verify(self, monkeypatch, tmp_path):
        bundle = tmp_path / "ca.pem"
        bundle.write_text("")
        monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(bundle))
        session = plex_client._PlexSession("https://plex:32400", "")
        session.verify = False

        settings = session.merge_environment_settings("https://plex:32400/", {}, None, None, None)

        assert settings["verify"] is False

    def test_verify_on_uses_ca_bundle(self, monkeypatch, tmp_path):
        bundle = tmp_path / "ca.pem"
        bundle.write_text("")
        monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(bundle))
        session = plex_client._PlexSession("https://plex:32400", "")
        session.verify = True

        settings = session.merge_environment_settings("https://plex:32400/", {}, None, None, None)

        assert settings["verify"] == str(bundle)

    def test_explicit_request_verify_still_wins(self, monkeypatch, tmp_path):
        bundle = tmp_path / "ca.pem"
        bundle.write_text("")
        monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(bundle))
        session = plex_client._PlexSession("https://plex:32400", "")
        session.verify = False

        settings = session.merge_environment_settings("https://plex:32400/", {}, None, True, None)

        assert settings["verify"] == str(bundle)


class TestRetryPlexCall:
    """Test Plex API retry logic."""

    def test_retry_plex_call_success(self):
        """Test call succeeds on first try."""
        mock_func = MagicMock(return_value="success")

        result = retry_plex_call(mock_func, "arg1", "arg2", kwarg1="value1")

        assert result == "success"
        mock_func.assert_called_once_with("arg1", "arg2", kwarg1="value1")

    BUSY_PLEX_ERRORS = [
        ET.ParseError("syntax error"),
        ConnectionError("reset"),
        TimeoutError("timed out"),
        requests.exceptions.ConnectionError("refused"),
        requests.exceptions.Timeout("slow"),
    ]
    BUSY_PLEX_IDS = ["unreadable-reply", "connection", "timeout", "requests-connection", "requests-timeout"]

    @pytest.mark.parametrize("error", BUSY_PLEX_ERRORS, ids=BUSY_PLEX_IDS)
    def test_a_missing_or_unreadable_reply_is_tried_again(self, monkeypatch, error):
        waits: list[float] = []
        monkeypatch.setattr(plex_client.time, "sleep", waits.append)
        mock_func = MagicMock(side_effect=[error, "success"])

        assert retry_plex_call(mock_func) == "success"

        assert mock_func.call_count == 2
        assert waits == [2.5]

    @pytest.mark.parametrize("error", BUSY_PLEX_ERRORS, ids=BUSY_PLEX_IDS)
    def test_the_last_error_is_raised_after_three_retries_with_longer_waits(self, monkeypatch, error):
        waits: list[float] = []
        monkeypatch.setattr(plex_client.time, "sleep", waits.append)
        mock_func = MagicMock(side_effect=error)

        with pytest.raises(type(error)):
            retry_plex_call(mock_func)

        assert mock_func.call_count == 4
        assert waits == [2.5, 3.75, 5.625]

    def test_an_unexpected_error_is_not_retried(self):
        mock_func = MagicMock(side_effect=ValueError("Some other error"))

        with pytest.raises(ValueError):
            retry_plex_call(mock_func, max_retries=2)

        assert mock_func.call_count == 1

    def test_a_cancel_ends_the_wait_and_raises_the_last_error(self, monkeypatch):
        waits: list[float] = []
        monkeypatch.setattr(plex_client.time, "sleep", waits.append)
        mock_func = MagicMock(side_effect=requests.exceptions.Timeout("slow"))

        with pytest.raises(requests.exceptions.Timeout):
            retry_plex_call(mock_func, cancel_check=lambda: len(waits) >= 2)

        assert mock_func.call_count == 1
        assert waits == [0.5, 0.5]

    def test_a_wait_that_is_not_cancelled_lasts_its_whole_delay(self, monkeypatch):
        waits: list[float] = []
        monkeypatch.setattr(plex_client.time, "sleep", waits.append)
        mock_func = MagicMock(side_effect=[requests.exceptions.Timeout("slow"), "success"])

        assert retry_plex_call(mock_func, retry_delay=1.2, cancel_check=lambda: False) == "success"
        assert sum(waits) == pytest.approx(1.2)


class _SlowPlex(BaseHTTPRequestHandler):
    """A Plex on localhost: ``/`` answers, every other path does what ``server.mode`` says."""

    def _answer(self):
        if self.path != "/":
            self.server.requests.append((self.command, self.path))
            if self.server.mode == "hang":
                self.server.release.wait(10)
                return
        body = b'<MediaContainer version="1.43.0" friendlyName="test"/>'
        self.send_response(503 if self.path != "/" and self.server.mode == "starting" else 200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_PUT = _answer

    def log_message(self, *args):
        pass


class TestRequestsSentToPlex:
    """One layer retries, so a Plex that doesn't answer gets a known number of requests."""

    @pytest.fixture
    def server(self, monkeypatch):
        monkeypatch.setattr(plex_client, "_plex_outages", {})
        monkeypatch.setattr(plex_client.time, "sleep", lambda _seconds: None)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _SlowPlex)
        httpd.mode, httpd.requests, httpd.release = "hang", [], threading.Event()
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        yield httpd
        httpd.release.set()
        httpd.shutdown()
        httpd.server_close()

    @pytest.fixture
    def plex(self, server, mock_config):
        mock_config.plex_url = f"http://127.0.0.1:{server.server_address[1]}"
        mock_config.plex_timeout = 0.3
        return plex_server(mock_config)

    @pytest.mark.parametrize(("max_retries", "requests_sent"), [(3, 4), (0, 1)])
    def test_a_wrapped_read_is_sent_once_per_try(self, server, plex, max_retries, requests_sent):
        with pytest.raises(requests.exceptions.ReadTimeout):
            retry_plex_call(plex.query, "/library/sections", max_retries=max_retries)

        assert len(server.requests) == requests_sent

    def test_a_read_nobody_wrapped_still_gets_its_retries(self, server, plex):
        with pytest.raises(requests.exceptions.ReadTimeout):
            plex.query("/library/sections")

        assert len(server.requests) == 4

    def test_a_put_is_never_sent_again(self, server, plex):
        with pytest.raises(requests.exceptions.ReadTimeout):
            plex.query("/library/metadata/1/analyze", method=plex._session.put)

        assert server.requests == [("PUT", "/library/metadata/1/analyze")]

    def test_a_starting_plex_is_retried_by_the_adapter_alone(self, server, plex):
        server.mode = "starting"

        with pytest.raises(requests.exceptions.RetryError):
            retry_plex_call(plex.query, "/library/sections")

        assert len(server.requests) == 4


class TestTriggerPlexPartialScan:
    """Test targeted Plex partial scan behavior for unresolved webhook paths."""

    @patch("requests.get")
    def test_empty_input_returns_empty_without_http_calls(self, mock_get):
        """Empty unresolved path list should short-circuit."""
        result = trigger_plex_partial_scan(
            plex_url="http://plex:32400",
            plex_token="token",
            unresolved_paths=[],
        )

        assert result == []
        mock_get.assert_not_called()

    @patch("requests.get")
    def test_longest_prefix_match_wins(self, mock_get):
        """More specific section root should be chosen before a broader one."""
        sections_response = MagicMock()
        sections_response.raise_for_status = MagicMock()
        sections_response.json.return_value = {
            "MediaContainer": {
                "Directory": [
                    {"key": "1", "Location": [{"path": "/data"}]},
                    {"key": "2", "Location": [{"path": "/data/tv"}]},
                ]
            }
        }
        refresh_response = MagicMock(status_code=200)
        mock_get.side_effect = [sections_response, refresh_response]

        result = trigger_plex_partial_scan(
            plex_url="http://plex:32400",
            plex_token="token",
            unresolved_paths=["/data/tv/Show/Season 01/Episode 01.mkv"],
        )

        assert result == ["/data/tv/Show/Season 01/Episode 01.mkv"]
        assert mock_get.call_args_list[1] == call(
            "http://plex:32400/library/sections/2/refresh",
            params={"path": "/data/tv/Show"},
            headers={"X-Plex-Token": "token"},
            timeout=10,
            verify=True,
        )

    @patch("requests.get")
    def test_path_mapping_expansion_triggers_scan_for_mapped_plex_path(self, mock_get):
        """Webhook aliases should expand into Plex-native paths before scanning."""
        sections_response = MagicMock()
        sections_response.raise_for_status = MagicMock()
        sections_response.json.return_value = {
            "MediaContainer": {
                "Directory": [
                    {"key": "9", "Location": [{"path": "/data_disk/tv"}]},
                ]
            }
        }
        refresh_response = MagicMock(status_code=200)
        mock_get.side_effect = [sections_response, refresh_response]

        result = trigger_plex_partial_scan(
            plex_url="https://plex.example:32400",
            plex_token="token",
            unresolved_paths=["/data/tv/Example Show/Season 01/S01E01.mkv"],
            path_mappings=[
                {
                    "plex_prefix": "/data_disk",
                    "local_prefix": "/mnt/media",
                    "webhook_prefixes": ["/data"],
                }
            ],
            verify_ssl=False,
        )

        assert result == ["/data/tv/Example Show/Season 01/S01E01.mkv"]
        assert mock_get.call_args_list[0].kwargs["verify"] is False
        assert mock_get.call_args_list[1] == call(
            "https://plex.example:32400/library/sections/9/refresh",
            params={"path": "/data_disk/tv/Example Show"},
            headers={"X-Plex-Token": "token"},
            timeout=10,
            verify=False,
        )

    @pytest.mark.parametrize(
        ("unresolved_path", "location_path", "expected_scan_folder"),
        [
            (
                "/data/tv/Test Show/Season 01/Test Show - S01E01.mkv",
                "/data/tv",
                "/data/tv/Test Show",
            ),
            (
                "/data/movies/Test Movie (2024)/Test Movie (2024).mkv",
                "/data/movies",
                "/data/movies/Test Movie (2024)",
            ),
        ],
    )
    @patch("requests.get")
    def test_scan_folder_targets_series_or_movie_root(
        self,
        mock_get,
        unresolved_path,
        location_path,
        expected_scan_folder,
    ):
        """Partial scan should target the top-level show/movie folder."""
        sections_response = MagicMock()
        sections_response.raise_for_status = MagicMock()
        sections_response.json.return_value = {
            "MediaContainer": {"Directory": [{"key": "3", "Location": [{"path": location_path}]}]}
        }
        refresh_response = MagicMock(status_code=200)
        mock_get.side_effect = [sections_response, refresh_response]

        result = trigger_plex_partial_scan(
            plex_url="http://plex:32400",
            plex_token="token",
            unresolved_paths=[unresolved_path],
        )

        assert result == [unresolved_path]
        assert mock_get.call_args_list[1].kwargs["params"] == {"path": expected_scan_folder}

    @patch("requests.get")
    def test_sections_request_error_returns_empty(self, mock_get):
        """Section lookup failures should be logged and treated as non-fatal."""
        mock_get.side_effect = requests.RequestException("boom")

        result = trigger_plex_partial_scan(
            plex_url="http://plex:32400",
            plex_token="token",
            unresolved_paths=["/data/tv/Show/Season 01/Episode 01.mkv"],
        )

        assert result == []

    @patch("requests.get")
    def test_refresh_http_error_is_handled_gracefully(self, mock_get):
        """Non-200 refresh responses should not be reported as scanned."""
        sections_response = MagicMock()
        sections_response.raise_for_status = MagicMock()
        sections_response.json.return_value = {
            "MediaContainer": {"Directory": [{"key": "7", "Location": [{"path": "/data/movies"}]}]}
        }
        refresh_response = MagicMock(status_code=500)
        mock_get.side_effect = [sections_response, refresh_response]

        result = trigger_plex_partial_scan(
            plex_url="http://plex:32400",
            plex_token="token",
            unresolved_paths=["/data/movies/Broken Movie/Broken Movie.mkv"],
        )

        assert result == []

    @patch("requests.get")
    def test_multi_drive_scans_all_matching_candidates(self, mock_get):
        """Expanded path mappings should scan every matching Plex drive root."""
        sections_response = MagicMock()
        sections_response.raise_for_status = MagicMock()
        sections_response.json.return_value = {
            "MediaContainer": {
                "Directory": [
                    {"key": "1", "Location": [{"path": "/drive1/tv"}]},
                    {"key": "2", "Location": [{"path": "/drive2/tv"}]},
                    {"key": "3", "Location": [{"path": "/drive3/tv"}]},
                ]
            }
        }
        mock_get.side_effect = [
            sections_response,
            MagicMock(status_code=200),
            MagicMock(status_code=200),
            MagicMock(status_code=200),
        ]

        result = trigger_plex_partial_scan(
            plex_url="http://plex:32400",
            plex_token="token",
            unresolved_paths=["/data/tv/Test Show/Season 01/Test Show - S01E01.mkv"],
            path_mappings=[
                {
                    "plex_prefix": "/drive1",
                    "local_prefix": "/drive1",
                    "webhook_prefixes": ["/data"],
                },
                {
                    "plex_prefix": "/drive2",
                    "local_prefix": "/drive2",
                    "webhook_prefixes": ["/data"],
                },
                {
                    "plex_prefix": "/drive3",
                    "local_prefix": "/drive3",
                    "webhook_prefixes": ["/data"],
                },
            ],
        )

        assert result == ["/data/tv/Test Show/Season 01/Test Show - S01E01.mkv"]
        assert mock_get.call_args_list[1:] == [
            call(
                "http://plex:32400/library/sections/1/refresh",
                params={"path": "/drive1/tv/Test Show"},
                headers={"X-Plex-Token": "token"},
                timeout=10,
                verify=True,
            ),
            call(
                "http://plex:32400/library/sections/2/refresh",
                params={"path": "/drive2/tv/Test Show"},
                headers={"X-Plex-Token": "token"},
                timeout=10,
                verify=True,
            ),
            call(
                "http://plex:32400/library/sections/3/refresh",
                params={"path": "/drive3/tv/Test Show"},
                headers={"X-Plex-Token": "token"},
                timeout=10,
                verify=True,
            ),
        ]

    @pytest.mark.parametrize(
        "replies",
        [
            [requests.RequestException("boom")],
            ["sections", MagicMock(status_code=403)],
            ["sections", requests.RequestException("boom")],
        ],
        ids=["no-library-list", "scan-refused", "scan-unanswered"],
    )
    @patch("requests.get")
    def test_a_failed_scan_request_names_the_server_and_claims_nothing_was_saved(
        self, mock_get, replies, loguru_caplog
    ):
        """It is sent on arrival, for files Plex doesn't list yet and by audio jobs: often nothing has been saved."""
        sections = MagicMock()
        sections.json.return_value = {"MediaContainer": {"Directory": [{"key": "7", "Location": [{"path": "/m"}]}]}}
        mock_get.side_effect = [sections if reply == "sections" else reply for reply in replies]
        trigger_plex_partial_scan("http://plex:32400", "token", ["/m/A/a.mkv"], server_display_name="Den")

        [line] = _lines(loguru_caplog, logging.WARNING)
        assert line.partition("|")[2].startswith("[Den] ")
        assert "saved" not in line


class _FakePlex:
    """Stands in for ``requests.get``: answers the section list and records every scan request."""

    def __init__(self, sections: dict[str, str] | None = None) -> None:
        self.sections = sections or {"2": "/data/tv"}
        self.scan_status: int | Exception = 200
        self.scans: list[tuple[str, str]] = []
        self.before_scan = None
        self._lock = threading.Lock()

    def get(self, url, **kwargs):
        if url.endswith("/library/sections"):
            response = MagicMock()
            response.json.return_value = {
                "MediaContainer": {
                    "Directory": [
                        {"key": key, "title": f"Library {key}", "Location": [{"path": path}]}
                        for key, path in self.sections.items()
                    ]
                }
            }
            return response
        with self._lock:
            self.scans.append((url, kwargs["params"]["path"]))
        if self.before_scan is not None:
            self.before_scan()
        if isinstance(self.scan_status, Exception):
            raise self.scan_status
        return MagicMock(status_code=self.scan_status)


class TestPartialScanThrottle:
    """One scan request per (server, section, folder) per minute, across every caller in the process.

    Production: 2,633 partial scans in 3.6 days; 456 of one series folder in 62 minutes, as each of 127 single-file
    webhook jobs nudged it on arrival, on every retry and after publishing. The request de-duped only within one call.
    """

    SHOW = "/data/tv/Show"
    EP1 = "/data/tv/Show/Season 01/Show - S01E01.mkv"
    EP2 = "/data/tv/Show/Season 02/Show - S02E05.mkv"

    @pytest.fixture
    def plex(self):
        fake = _FakePlex()
        with patch("requests.get", side_effect=fake.get):
            yield fake

    @pytest.fixture
    def clock(self, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr(plex_client, "_monotonic", lambda: now[0])
        return now

    @staticmethod
    def _scan(path: str, *, url: str = "http://plex:32400") -> list[str]:
        return trigger_plex_partial_scan(plex_url=url, plex_token="token", unresolved_paths=[path])

    @pytest.mark.parametrize("second", [EP1, EP2], ids=["same-file", "another-file-of-the-show"])
    def test_same_folder_twice_sends_one_request(self, plex, clock, second):
        first_result = self._scan(self.EP1)
        clock[0] += 30
        second_result = self._scan(second)

        assert plex.scans == [("http://plex:32400/library/sections/2/refresh", self.SHOW)]
        assert first_result == [self.EP1]
        assert second_result == [second]

    def test_suppressed_request_is_not_logged_as_a_scan(self, plex, clock, loguru_caplog):
        self._scan(self.EP1)
        loguru_caplog.clear()

        self._scan(self.EP2)

        assert _lines(loguru_caplog, logging.INFO) == []
        assert [line for line in _lines(loguru_caplog) if "suppressed" in line] == [
            f"DEBUG|Partial scan suppressed for section 2: {self.SHOW} (requested less than 60s ago)"
        ]

    def test_different_folder_sends_both(self, plex, clock):
        self._scan(self.EP1)
        self._scan("/data/tv/Other Show/Season 01/Other Show - S01E01.mkv")

        assert [folder for _url, folder in plex.scans] == [self.SHOW, "/data/tv/Other Show"]

    def test_same_folder_in_a_different_section_sends_both(self, plex, clock):
        self._scan(self.EP1)
        plex.sections = {"7": "/data/tv"}
        self._scan(self.EP1)

        assert plex.scans == [
            ("http://plex:32400/library/sections/2/refresh", self.SHOW),
            ("http://plex:32400/library/sections/7/refresh", self.SHOW),
        ]

    def test_same_folder_on_a_different_server_sends_both(self, plex, clock):
        self._scan(self.EP1)
        self._scan(self.EP1, url="http://other-plex:32400")

        assert plex.scans == [
            ("http://plex:32400/library/sections/2/refresh", self.SHOW),
            ("http://other-plex:32400/library/sections/2/refresh", self.SHOW),
        ]

    def test_same_server_with_and_without_a_trailing_slash_is_one_server(self, plex, clock):
        self._scan(self.EP1)
        self._scan(self.EP1, url="http://plex:32400/")

        assert len(plex.scans) == 1

    def test_sends_again_once_the_minute_has_passed(self, plex, clock):
        self._scan(self.EP1)
        clock[0] += 59.9
        self._scan(self.EP1)
        assert len(plex.scans) == 1

        clock[0] += 0.1
        assert self._scan(self.EP1) == [self.EP1]
        assert [folder for _url, folder in plex.scans] == [self.SHOW, self.SHOW]

        clock[0] += 59.9
        self._scan(self.EP1)
        assert len(plex.scans) == 2

    def test_request_that_fails_after_its_minute_leaves_a_newer_requests_minute_alone(self, plex, clock):
        def outlive_the_minute_then_fail():
            # While the first request is still out its minute ends, and another caller's request gets through.
            plex.before_scan = None
            clock[0] += 61
            assert self._scan(self.EP2) == [self.EP2]
            plex.scan_status = requests.ConnectionError("timed out")

        plex.before_scan = outlive_the_minute_then_fail
        assert self._scan(self.EP1) == []

        plex.scan_status = 200
        clock[0] += 1
        assert self._scan(self.EP1) == [self.EP1]
        # The one that failed and the newer one; the third is inside the newer one's minute.
        assert [folder for _url, folder in plex.scans] == [self.SHOW, self.SHOW]

    @pytest.mark.parametrize("failure", [500, requests.ConnectionError("plex is down")], ids=["refused", "unreachable"])
    def test_failed_request_does_not_start_the_minute(self, plex, clock, failure):
        plex.scan_status = failure
        assert self._scan(self.EP1) == []

        plex.scan_status = 200
        clock[0] += 1
        assert self._scan(self.EP1) == [self.EP1]
        assert [folder for _url, folder in plex.scans] == [self.SHOW, self.SHOW]

    def test_threads_racing_for_one_folder_send_one_request(self, plex, clock):
        callers = 8
        barrier = threading.Barrier(callers)
        results: list[list[str]] = []

        def call_scan() -> None:
            barrier.wait(timeout=5)
            results.append(self._scan(self.EP1))

        threads = [threading.Thread(target=call_scan) for _ in range(callers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        assert plex.scans == [("http://plex:32400/library/sections/2/refresh", self.SHOW)]
        assert results == [[self.EP1]] * callers

    def test_caller_arriving_while_the_request_is_in_flight_sends_none(self, plex, clock):
        in_flight, release = threading.Event(), threading.Event()

        def hold() -> None:
            in_flight.set()
            assert release.wait(timeout=5)

        plex.before_scan = hold
        first = threading.Thread(target=self._scan, args=(self.EP1,))
        first.start()
        try:
            assert in_flight.wait(timeout=5)
            plex.before_scan = None
            assert self._scan(self.EP2) == [self.EP2]
        finally:
            release.set()
            first.join(timeout=10)

        assert len(plex.scans) == 1


class TestPathMappingProduction:
    """Tests against the real path-mapping helpers in ``config.paths``.

    The previous ``TestPathMapping`` class only exercised ``str.replace`` —
    it never invoked any project code, and one case actively bug-locked the
    wrong behaviour (``/database`` -> ``/mediabase``). These tests pin the
    contract of the production helpers (``plex_path_to_local``,
    ``expand_path_mapping_candidates``).
    """

    def _row(self, plex_prefix: str, local_prefix: str, webhook_prefixes=None) -> dict:
        """Build a single normalised path-mapping row."""
        return {
            "plex_prefix": plex_prefix,
            "local_prefix": local_prefix,
            "webhook_prefixes": list(webhook_prefixes or []),
        }

    def test_plex_path_to_local_basic_mapping(self):
        """Standard Plex prefix -> local prefix substitution."""
        mappings = [self._row("/data", "/media")]
        assert plex_path_to_local("/data/Movies/x.mkv", mappings) == "/media/Movies/x.mkv"

    def test_plex_path_to_local_partial_prefix_avoidance(self):
        """``/database`` must NOT be mapped by a ``/data`` rule.

        Pins the production fix to the bug-locking case the deleted
        ``test_path_mapping_partial_match_avoided`` froze in place. If
        ``_path_matches_prefix`` regresses to a substring check this fails.
        """
        mappings = [self._row("/data", "/media")]
        assert plex_path_to_local("/database/x.mkv", mappings) == "/database/x.mkv"

    def test_plex_path_to_local_trailing_slash_equivalence(self):
        """``/data`` and ``/data/`` in the prefix produce the same output."""
        without_slash = [self._row("/data", "/media")]
        with_slash = [self._row("/data/", "/media/")]
        assert plex_path_to_local("/data/Movies/x.mkv", without_slash) == "/media/Movies/x.mkv"
        assert plex_path_to_local("/data/Movies/x.mkv", with_slash) == "/media/Movies/x.mkv"
        assert plex_path_to_local("/data/Movies/x.mkv", without_slash) == plex_path_to_local(
            "/data/Movies/x.mkv", with_slash
        )

    def test_plex_path_to_local_no_mappings_returns_input(self):
        """Empty mapping list returns the path unchanged."""
        assert plex_path_to_local("/anywhere/x.mkv", []) == "/anywhere/x.mkv"

    def test_plex_path_to_local_nested_paths_preserved(self):
        """Deeply nested suffix is preserved verbatim after the prefix swap."""
        mappings = [self._row("/mnt/user/media", "/media")]
        actual = plex_path_to_local("/mnt/user/media/tv/show/Episode.mkv", mappings)
        assert actual == "/media/tv/show/Episode.mkv"

    def test_plex_path_to_local_case_sensitivity_preserved(self):
        """Linux semantics: case mismatch means no mapping is applied."""
        mappings = [self._row("/data", "/media")]
        # ``/Data`` differs from ``/data`` by case — no mapping should fire.
        assert plex_path_to_local("/Data/x.mkv", mappings) == "/Data/x.mkv"

    def test_expand_path_mapping_candidates_bidirectional_fanout(self):
        """A mapping row fans out a path into both Plex and local equivalents.

        Whichever side of the mapping the input path matches, the helper must
        produce the equivalent on the other side. The original input is always
        first, and duplicates are de-duplicated.
        """
        mappings = [self._row("/data", "/media")]

        from_plex = expand_path_mapping_candidates("/data/Movies/x.mkv", mappings)
        assert from_plex[0] == "/data/Movies/x.mkv"
        assert "/media/Movies/x.mkv" in from_plex

        from_local = expand_path_mapping_candidates("/media/Movies/x.mkv", mappings)
        assert from_local[0] == "/media/Movies/x.mkv"
        assert "/data/Movies/x.mkv" in from_local

        # No duplicates introduced.
        assert len(from_plex) == len(set(from_plex))
        assert len(from_local) == len(set(from_local))

    def test_expand_path_mapping_candidates_webhook_alias(self):
        """Webhook prefix should expand into the local-prefix equivalent.

        Row: webhook ``/data`` aliases the on-disk ``/data_disk`` mount. A
        webhook payload of ``/data/x.mkv`` must produce a ``/data_disk/x.mkv``
        candidate so we can match it against the actual file.
        """
        mappings = [
            self._row("/plex_data", "/data_disk", webhook_prefixes=["/data"]),
        ]
        candidates = expand_path_mapping_candidates("/data/x.mkv", mappings)
        assert candidates[0] == "/data/x.mkv"
        assert "/data_disk/x.mkv" in candidates
        # Webhook -> Plex form also fans out (used for cross-matching against
        # Plex-reported locations).
        assert "/plex_data/x.mkv" in candidates


class TestExpandDirectoryToMediaFiles:
    """Test directory-to-media-file expansion for manual trigger / webhook paths."""

    @pytest.mark.parametrize("bdmv", ["BDMV", "bdmv"])
    @pytest.mark.parametrize(
        ("start", "found"),
        [
            ("Films", ["Films/Loose.m2ts", "Films/Rip (2001)/Extra.mkv"]),
            ("Films/Rip (2001)", ["Films/Rip (2001)/Extra.mkv"]),
            # A folder with no videos is passed on as it is (and logged), like an empty one.
            ("Films/Rip (2001)/{bdmv}", ["Films/Rip (2001)/{bdmv}"]),
            ("Films/Rip (2001)/{bdmv}/STREAM", ["Films/Rip (2001)/{bdmv}/STREAM"]),
        ],
    )
    def test_a_disc_rips_clips_are_left_out(self, tmp_path, bdmv, start, found):
        stream = tmp_path / "Films" / "Rip (2001)" / bdmv / "STREAM"
        stream.mkdir(parents=True)
        (stream / "00000.m2ts").write_text("")
        (stream.parent.parent / "Extra.mkv").write_text("")
        (tmp_path / "Films" / "Loose.m2ts").write_text("")

        result = _expand_directory_to_media_files([str(tmp_path / start.format(bdmv=bdmv))])

        assert [os.path.relpath(p, tmp_path) for p in result] == [p.format(bdmv=bdmv) for p in found]

    def test_video_files_discovered_recursively(self, tmp_path):
        """Directory with nested season folders expands into all media files."""
        show_dir = tmp_path / "Show (2024) [tvdb-12345]"
        s01 = show_dir / "Season 01"
        s02 = show_dir / "Season 02"
        s01.mkdir(parents=True)
        s02.mkdir(parents=True)

        (s01 / "S01E01.mkv").write_text("")
        (s01 / "S01E02.mp4").write_text("")
        (s02 / "S02E01.avi").write_text("")
        (s01 / "S01E01.srt").write_text("")
        (show_dir / "poster.jpg").write_text("")

        result = _expand_directory_to_media_files([str(show_dir)])

        assert len(result) == 3
        basenames = [os.path.basename(p) for p in result]
        assert "S01E01.mkv" in basenames
        assert "S01E02.mp4" in basenames
        assert "S02E01.avi" in basenames
        assert "S01E01.srt" not in basenames
        assert "poster.jpg" not in basenames

    @pytest.mark.parametrize("second_is_folder", [True, False], ids=["then-a-folder", "then-a-file"])
    def test_a_cancel_after_the_first_folder_keeps_its_files_only(self, tmp_path, second_is_folder):
        first, second = tmp_path / "Show A", tmp_path / "Show B"
        first.mkdir()
        (first / "S01E01.mkv").write_text("")
        if second_is_folder:
            second.mkdir()
            (second / "S01E01.mkv").write_text("")
        else:
            second = tmp_path / "movie.mkv"
            second.write_text("")
        cancelled = False

        def cancel_check():
            return cancelled

        walk = os.walk

        def walk_then_cancel(top, *args, **kwargs):
            nonlocal cancelled
            yield from walk(top, *args, **kwargs)
            cancelled = True  # the job is cancelled once the first folder has been walked

        with patch("media_preview_generator.plex_client.os.walk", side_effect=walk_then_cancel):
            result = _expand_directory_to_media_files([str(first), str(second)], cancel_check=cancel_check)

        assert result == [str(first / "S01E01.mkv")]

    def test_empty_directory_passes_through(self, tmp_path):
        """Directory with no media files passes through as-is for downstream error reporting."""
        empty_dir = tmp_path / "empty"
        empty_dir.mkdir()
        (empty_dir / "readme.txt").write_text("")

        result = _expand_directory_to_media_files([str(empty_dir)])

        assert result == [str(empty_dir)]

    def test_nonexistent_path_passes_through(self):
        """Path that doesn't exist on disk passes through unchanged (file or unmapped path)."""
        fake_path = "/nonexistent/media/Movie (2024)/movie.mkv"

        result = _expand_directory_to_media_files([fake_path])

        assert result == [fake_path]

    def test_file_path_passes_through(self, tmp_path):
        """An existing file path is returned unchanged (not treated as a directory)."""
        video = tmp_path / "movie.mkv"
        video.write_text("")

        result = _expand_directory_to_media_files([str(video)])

        assert result == [str(video)]

    def test_mixed_files_and_directories(self, tmp_path):
        """Mix of file paths and directory paths expands correctly."""
        show_dir = tmp_path / "Show"
        show_dir.mkdir()
        (show_dir / "S01E01.mkv").write_text("")
        (show_dir / "S01E02.mkv").write_text("")

        standalone = tmp_path / "movie.mp4"
        standalone.write_text("")

        result = _expand_directory_to_media_files([str(standalone), str(show_dir)])

        assert len(result) == 3
        assert result[0] == str(standalone)
        assert all(os.path.basename(p).endswith(".mkv") for p in result[1:])

    def test_results_are_sorted_within_directory(self, tmp_path):
        """Media files from a single directory are returned in sorted order."""
        show_dir = tmp_path / "Show"
        show_dir.mkdir()
        (show_dir / "S01E03.mkv").write_text("")
        (show_dir / "S01E01.mkv").write_text("")
        (show_dir / "S01E02.mkv").write_text("")

        result = _expand_directory_to_media_files([str(show_dir)])

        basenames = [os.path.basename(p) for p in result]
        assert basenames == ["S01E01.mkv", "S01E02.mkv", "S01E03.mkv"]

    def test_all_video_extensions_recognized(self, tmp_path):
        """Every extension in VIDEO_EXTENSIONS is picked up from a directory."""
        media_dir = tmp_path / "media"
        media_dir.mkdir()
        for ext in utils.VIDEO_EXTENSIONS:
            (media_dir / f"test{ext.upper()}").write_text("")
        (media_dir / "test.txt").write_text("")

        result = _expand_directory_to_media_files([str(media_dir)])

        assert len(result) == len(utils.VIDEO_EXTENSIONS)
        assert {".m2ts", ".mpg", ".mpeg"} <= utils.VIDEO_EXTENSIONS

    def test_a_season_scan_still_leaves_out_the_three_unmeasured_types(self):
        assert VIDEO_EXTENSIONS == {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".wmv", ".mov", ".flv", ".webm"}

    @pytest.mark.parametrize("target", [".", ".."], ids=["to-itself", "to-its-parent"])
    def test_a_link_back_into_the_walk_lists_each_video_once(self, tmp_path, target):
        season = tmp_path / "Show" / "Season 01"
        season.mkdir(parents=True)
        (season / "e.mkv").write_text("")
        (season / "loop").symlink_to(target)

        result = _expand_directory_to_media_files([str(tmp_path / "Show") + "/"])

        assert result == [str(season / "e.mkv")]

    def test_two_links_to_one_show_give_both_paths(self, tmp_path):
        """A server may know the files by either path, so neither is dropped."""
        real = tmp_path / "real"
        real.mkdir()
        (real / "e.mkv").write_text("")
        root = tmp_path / "library"
        root.mkdir()
        (root / "A").symlink_to(real)
        (root / "B").symlink_to(real)

        result = _expand_directory_to_media_files([str(root)])

        assert result == [str(root / "A" / "e.mkv"), str(root / "B" / "e.mkv")]

    def test_an_unreadable_subfolder_is_named_in_the_log(self, tmp_path, loguru_caplog):
        show = tmp_path / "Show"
        for season in ("Season 1", "Season 2"):
            (show / season).mkdir(parents=True)
            (show / season / "e.mkv").write_text("")
        locked = str(show / "Season 2")
        scandir = os.scandir

        def refuse_one(path):
            if path == locked:
                raise PermissionError(13, "Permission denied", path)
            return scandir(path)

        with patch("os.scandir", refuse_one):
            result = _expand_directory_to_media_files([str(show)])

        assert result == [str(show / "Season 1" / "e.mkv")]
        [line] = _lines(loguru_caplog, logging.WARNING)
        assert locked in line and "Permission denied" in line

    def test_mapped_directory_expanded_via_path_mappings(self, tmp_path):
        """Directory that only exists under a mapped prefix is expanded."""
        local_root = tmp_path / "data_disk" / "TV Shows" / "Show (2024)"
        s01 = local_root / "Season 01"
        s01.mkdir(parents=True)
        (s01 / "S01E01.mkv").write_text("")
        (s01 / "S01E02.mkv").write_text("")

        mappings = [
            {
                "plex_prefix": "/data",
                "local_prefix": str(tmp_path / "data_disk"),
                "webhook_prefixes": [],
            }
        ]
        webhook_path = "/data/TV Shows/Show (2024)"

        result = _expand_directory_to_media_files([webhook_path], mappings)

        assert len(result) == 2
        basenames = [os.path.basename(p) for p in result]
        assert "S01E01.mkv" in basenames
        assert "S01E02.mkv" in basenames
        assert all(str(tmp_path / "data_disk") in p for p in result)

    def test_unmapped_nonexistent_directory_passes_through(self):
        """Path that doesn't exist even after mapping passes through unchanged."""
        mappings = [
            {
                "plex_prefix": "/plex",
                "local_prefix": "/local",
                "webhook_prefixes": [],
            }
        ]
        path = "/data/TV Shows/Nonexistent Show"

        result = _expand_directory_to_media_files([path], mappings)

        assert result == [path]

    def test_walk_stops_when_job_cancelled_mid_walk(self, tmp_path):
        """A cancel during a big library walk stops it at the next folder, not after minutes of listing."""
        for n in range(5):
            season = tmp_path / "Show" / f"Season {n}"
            season.mkdir(parents=True)
            (season / "e.mkv").write_bytes(b"x")
        checks = iter([False, False, True])

        result = _expand_directory_to_media_files([str(tmp_path / "Show")], cancel_check=lambda: next(checks, True))

        assert result == []

    def test_walk_lists_everything_when_not_cancelled(self, tmp_path):
        """The cancel check alone doesn't change what a full walk returns."""
        for n in range(3):
            season = tmp_path / "Show" / f"Season {n}"
            season.mkdir(parents=True)
            (season / "e.mkv").write_bytes(b"x")

        result = _expand_directory_to_media_files([str(tmp_path / "Show")], cancel_check=lambda: False)

        assert result == sorted(str(tmp_path / "Show" / f"Season {n}" / "e.mkv") for n in range(3))


class TestMismatchCoveredByMappings:
    """Tests for _mismatch_covered_by_mappings helper."""

    def test_exact_webhook_prefix_match(self):
        """Returns True when a mapping row has the webhook prefix in webhook_prefixes."""
        mappings = [
            {
                "remote_prefix": "/series",
                "local_prefix": "/series",
                "webhook_prefixes": ["/Volumes/NAS2/series"],
            }
        ]
        assert _mismatch_covered_by_mappings("/Volumes/NAS2/series", "/series", mappings)

    def test_plex_and_local_cover_mismatch(self):
        """Returns True when remote_prefix and local_prefix span the mismatch."""
        mappings = [
            {
                "remote_prefix": "/media",
                "local_prefix": "/data/media",
                "webhook_prefixes": [],
            }
        ]
        assert _mismatch_covered_by_mappings("/data/media", "/media", mappings)

    def test_no_mapping_configured(self):
        """Returns False when no mappings are configured."""
        assert not _mismatch_covered_by_mappings("/data/media", "/media", [])

    def test_unrelated_mapping_not_matched(self):
        """Returns False when the configured mapping covers different prefixes."""
        mappings = [
            {
                "remote_prefix": "/movies",
                "local_prefix": "/mnt/movies",
                "webhook_prefixes": ["/nas/movies"],
            }
        ]
        assert not _mismatch_covered_by_mappings("/data/tv", "/tv", mappings)

    def test_case_insensitive(self):
        """Matching is case-insensitive for cross-platform paths."""
        mappings = [
            {
                "remote_prefix": "/Series",
                "local_prefix": "/Series",
                "webhook_prefixes": ["/Volumes/NAS2/Series"],
            }
        ]
        assert _mismatch_covered_by_mappings("/volumes/nas2/series", "/series", mappings)

    def test_trailing_slashes_ignored(self):
        """Trailing slashes on prefixes don't affect matching."""
        mappings = [
            {
                "remote_prefix": "/media/",
                "local_prefix": "/data/media/",
                "webhook_prefixes": [],
            }
        ]
        assert _mismatch_covered_by_mappings("/data/media/", "/media/", mappings)

    def test_none_mappings(self):
        """Returns False when mappings is None."""
        assert not _mismatch_covered_by_mappings("/data", "/media", None)

    def test_multiple_rows_second_matches(self):
        """Returns True when the second mapping row covers the mismatch."""
        mappings = [
            {
                "remote_prefix": "/movies",
                "local_prefix": "/mnt/movies",
                "webhook_prefixes": [],
            },
            {
                "remote_prefix": "/tv",
                "local_prefix": "/tv",
                "webhook_prefixes": ["/nas/tv"],
            },
        ]
        assert _mismatch_covered_by_mappings("/nas/tv", "/tv", mappings)

    @pytest.mark.parametrize("key", ["remote_prefix", "plex_prefix"], ids=["current-key", "legacy-key"])
    def test_the_server_side_prefix_is_read_from_either_key(self, key):
        mappings = [{key: "/media", "local_prefix": "/data/media", "webhook_prefixes": []}]
        assert _mismatch_covered_by_mappings("/data/media", "/media", mappings)


class TestPlexOutageLogging:
    """A Plex outage logs one error per cause, then debug lines, and says when Plex is back."""

    @pytest.fixture(autouse=True)
    def _fresh_outage_state(self, monkeypatch):
        monkeypatch.setattr(plex_client, "_plex_outages", {})
        monkeypatch.setattr(plex_client.time, "sleep", lambda _seconds: None)

    UP = 200
    DOWN = requests.exceptions.ConnectionError("Connection refused")

    @staticmethod
    def _call(mock_config, caplog, outcome) -> list[str]:
        """Connect once with every request answered by ``outcome``; the lines at INFO-less-progress levels."""

        def transport(self, method, url, *args, **kwargs):
            if isinstance(outcome, Exception):
                raise outcome
            response = requests.Response()
            response.status_code = outcome
            response._content = b'<MediaContainer version="1.43.0" friendlyName="test"/>'
            return response

        mock_config.server_display_name = "Plex"
        caplog.clear()
        with patch.object(requests.Session, "request", transport):
            try:
                plex_server(mock_config)
            except ConnectionError:
                pass
        quiet = (
            "INFO|[Plex] Connecting",
            "INFO|[Plex] Successfully",
            "DEBUG|[Plex] Plex address",
            "DEBUG|[Plex] Couldn",
        )
        return [line for line in _lines(caplog) if not line.startswith(quiet) and "(try " not in line]

    def test_first_failure_is_an_error_repeats_are_debug_and_recovery_is_info(self, mock_config, loguru_caplog):
        [first] = self._call(mock_config, loguru_caplog, self.DOWN)
        assert first.startswith(f"ERROR|[Plex] Can't reach Plex at {mock_config.plex_url} ")
        assert "Further failures are logged at debug level until Plex answers." in first
        assert "job" not in first

        for _ in range(3):
            [again] = self._call(mock_config, loguru_caplog, self.DOWN)
            assert again.startswith("DEBUG|[Plex] Still can't reach Plex at ")

        assert self._call(mock_config, loguru_caplog, self.UP) == ["INFO|[Plex] Plex is reachable again"]
        assert self._call(mock_config, loguru_caplog, self.UP) == []

        [new_outage] = self._call(mock_config, loguru_caplog, self.DOWN)
        assert new_outage.startswith("ERROR|")

    def test_a_refused_certificate_is_one_error_and_another_cause_than_no_reply(self, mock_config, loguru_caplog):
        refused = tls_error("certificate verify failed", verify_message="certificate has expired")

        assert self._call(mock_config, loguru_caplog, self.DOWN)[0].startswith("ERROR|[Plex] Can't reach Plex")
        assert self._call(mock_config, loguru_caplog, refused)[0].startswith(
            "ERROR|[Plex] Couldn't connect to Plex at "
        )
        assert self._call(mock_config, loguru_caplog, refused)[0].startswith("DEBUG|")

    def test_an_error_reply_from_a_starting_plex_counts_as_an_outage_too(self, mock_config, loguru_caplog):
        down = requests.exceptions.RetryError("too many 503 error responses")

        assert self._call(mock_config, loguru_caplog, down)[0].startswith("ERROR|")
        assert self._call(mock_config, loguru_caplog, down)[0].startswith("DEBUG|")

    def test_two_servers_have_their_own_outages(self, mock_config, loguru_caplog):
        mock_config.plex_url = "http://plex-a:32400"
        assert self._call(mock_config, loguru_caplog, self.DOWN)[0].startswith("ERROR|")
        assert self._call(mock_config, loguru_caplog, self.DOWN)[0].startswith("DEBUG|")

        mock_config.plex_url = "http://plex-b:32400"
        assert self._call(mock_config, loguru_caplog, self.DOWN)[0].startswith("ERROR|")

        # B answering ends only B's outage: A is still down, and B is quiet.
        assert self._call(mock_config, loguru_caplog, self.UP) == ["INFO|[Plex] Plex is reachable again"]
        mock_config.plex_url = "http://plex-a:32400"
        assert self._call(mock_config, loguru_caplog, self.DOWN)[0].startswith("DEBUG|")
