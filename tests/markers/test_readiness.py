"""Plex's Intro & Credits rows on Setup Health (``markers/readiness.py``), driven through ``previews_readiness``."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.servers import ConnectionResult, Library, PlexServer, ServerConfig, ServerType


class _MarkerReadinessHarness:
    """Drives ``previews_readiness`` with every non-marker probe stubbed out, for the classes below."""

    CONFIRMED = {"db_write_confirmed_at": "2026-01-01T00:00:00Z", "on_plex_redetect": "restore"}

    def _server(self, markers: dict | None, config_folder: str = "/plex", libraries: list | None = None):
        cfg = ServerConfig(
            id="plex-1",
            type=ServerType.PLEX,
            name="Plex",
            enabled=True,
            url="http://plex:32400",
            auth={"token": "t"},
            libraries=libraries or [],
            output={"plex_config_folder": config_folder},
            markers=markers if markers is not None else {},
        )
        return PlexServer(cfg)

    def _readiness(
        self,
        server,
        capability: dict | Exception | None,
        calls: list | None = None,
        *,
        library_detection: object = None,
        library_calls: list | None = None,
    ):
        """Run ``previews_readiness`` with every non-marker probe stubbed out.

        ``capability`` is what the status read reports; an exception is raised by it instead.
        ``library_detection`` is what ``get_library_marker_detection`` answers (an exception is raised); the
        library ids it was asked for land in ``library_calls``.
        """

        def read_library_detection(library_ids):
            if library_calls is not None:
                library_calls.append(list(library_ids))
            if isinstance(library_detection, Exception):
                raise library_detection
            return library_detection

        def status_payload(live, config):
            if calls is not None:
                calls.append((live, config.id))
            if isinstance(capability, Exception):
                raise capability
            return {
                "server_id": config.id,
                "server_type": "plex",
                "enabled": True,
                "settings": {},
                "capability": capability,
                "can_show": ["intro", "credits"],
                "libraries": [],
            }

        prefs = MagicMock(
            status_code=200,
            json=MagicMock(return_value={"MediaContainer": {"Setting": []}}),
            raise_for_status=MagicMock(),
        )
        with (
            patch.object(PlexServer, "test_connection") as tc,
            patch("media_preview_generator.servers.plex_connection.requests.get", return_value=prefs),
            patch.object(PlexServer, "get_vendor_extraction_status") as vs,
            patch.object(PlexServer, "get_library_marker_detection", side_effect=read_library_detection),
            patch("media_preview_generator.markers.inspect.server_status_payload", status_payload),
        ):
            tc.return_value = ConnectionResult(ok=True, message="Connected", version="1.43.0")
            vs.return_value = {"extracting_count": 0, "stopped_count": 0, "skipped_count": 0, "total": 0}
            return server.previews_readiness()

    @staticmethod
    def _capability(state: str, **details) -> dict:
        return {"state": state, "message": "", "details": details, "warning": ""}

    @staticmethod
    def _failing_critical(payload: dict) -> list[str]:
        """Ids of every failing critical check — what ``overall_ok`` is derived from."""
        return [
            check["id"]
            for section in payload["sections"]
            for check in section["checks"]
            if check["ok"] is False and check["severity"] == "critical"
        ]

    @staticmethod
    def _marker_checks(payload: dict) -> dict[str, dict]:
        """Every emitted Intro & Credits row, by id."""
        return {
            check["id"]: check
            for section in payload["sections"]
            if section["id"] == "markers"
            for check in section["checks"]
        }

    def _server_on(self, config_folder: str = "/plex"):
        """A Plex with Intro & Credits switched on and the database write confirmed.

        Pass ``str(tmp_path)`` whenever the test reads ``overall_ok`` or ``_failing_critical``: an unwritable
        config folder fails its own critical row and would stand in for the one under test.
        """
        return self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED}, config_folder)

    @staticmethod
    def _libraries() -> list:
        return [
            Library(id="1", name="Movies", remote_paths=(), kind="movie"),
            Library(id="2", name="TV Shows", remote_paths=(), kind="episode"),
            Library(id="3", name="Kids TV", remote_paths=(), kind="episode"),
        ]

    def _server_with_libraries(self, *, redetect: str = "restore", library_ids: list[str] | None = None):
        """Intro & Credits on, with a movie and two TV libraries; ``library_ids`` narrows the selection."""
        plex = {**self.CONFIRMED, "on_plex_redetect": redetect}
        markers = {"enabled": True, "library_ids": library_ids, "plex": plex}
        return self._server(markers, libraries=self._libraries())


class TestPlexMarkersReadiness(_MarkerReadinessHarness):
    """The Intro & Credits rows Plex's Setup Health card emits.

    Every row is read from the capability report the Intro & Credits tab already asks for, so these tests
    drive ``markers.inspect.server_status_payload`` — the one source of truth — and assert the rows it
    produces, not a second probe.
    """

    def test_feature_off_emits_only_the_one_row_and_probes_nothing(self):
        """A server that isn't sent markers gets one row, in All good, and no capability probe.

        The probe matters: reading the capability of every Plex server would lock its database for a user
        who never asked for markers.
        """
        calls: list = []
        server = self._server({"enabled": False, "library_ids": None, "plex": self.CONFIRMED})

        payload = self._readiness(server, self._capability("ready"), calls)

        section = next(s for s in payload["sections"] if s["id"] == "markers")
        assert section["title"] == "Intro & Credits"
        assert [c["id"] for c in section["checks"]] == ["markers_off"]
        row = section["checks"][0]
        assert row["label"] == "Intro & Credits is off for this server"
        # ``recommended`` + ``ok`` puts it in "All good"; ``info`` would be dropped by splitChecks.
        assert row["severity"] == "recommended"
        assert row["ok"] is True
        assert row["current"] is None and row["recommended"] is None
        assert row["reason"] == "Nothing here is checked until you switch it on."
        assert row["actions"] == {}
        assert calls == [], "the capability of a server with the feature off must never be probed"

    def test_a_server_with_no_markers_block_gets_the_off_row(self):
        """A server added before Intro & Credits existed reads as off, not as unknown."""
        payload = self._readiness(self._server(None), self._capability("ready"))
        assert list(self._marker_checks(payload)) == ["markers_off"]

    def test_everything_healthy_shows_four_passing_rows(self, tmp_path):
        """Feature on, capability READY: all four facts are known and good."""
        calls: list = []
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED}, str(tmp_path))
        capability = self._capability(
            "ready",
            plex_pass=True,
            lock_holder=True,
            fs_type="ext4",
            detection={"intro": "never", "credits": "never"},
        )

        payload = self._readiness(server, capability, calls)

        # The status is asked for THIS live client and THIS server's config — passing None would take
        # ``_preview_capability``'s "couldn't set up a connection" branch and every row below would vanish.
        assert calls == [(server, "plex-1")]
        checks = self._marker_checks(payload)
        assert set(checks) == {
            "markers_plex_pass",
            "markers_plex_tag_row",
            "markers_plex_db_local",
            "markers_plex_detection",
        }
        assert all(c["ok"] is True for c in checks.values())
        assert checks["markers_plex_pass"]["current"] == "active"
        assert checks["markers_plex_tag_row"]["current"] == "present"
        assert checks["markers_plex_db_local"]["current"] == "this machine"
        assert checks["markers_plex_detection"]["current"] == "Off"
        # A passing row never keeps the failure wording.
        assert checks["markers_plex_pass"]["label"] == "Plex Pass is active"
        assert checks["markers_plex_detection"]["label"] == "Plex's own detection is off"
        assert all(c["reason"] is None for c in checks.values())
        assert payload["overall_ok"] is True

    def test_no_plex_pass_is_critical_with_the_approved_copy(self, tmp_path):
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED}, str(tmp_path))
        capability = self._capability("needs_pass", plex_pass=False, lock_holder=True, fs_type="ext4")

        payload = self._readiness(server, capability)

        checks = self._marker_checks(payload)
        row = checks["markers_plex_pass"]
        assert row["label"] == "Skip buttons need Plex Pass"
        assert row["severity"] == "critical"
        assert row["ok"] is False
        assert (row["current"], row["recommended"]) == ("not active", "active")
        assert row["reason"] == "Nothing is written until the server has Plex Pass."
        assert row["tooltip"] == ("Plex only shows Skip Intro and Skip Credits to viewers on a server with Plex Pass.")
        # Nothing this app can toggle → no actions, so the card shows the shipped "Change in Plex UI" badge.
        assert row["actions"] == {}
        # The check stopped at Plex Pass, so the tag row and Plex's detection are simply unknown.
        assert "markers_plex_tag_row" not in checks
        assert "markers_plex_detection" not in checks
        # The database it got past IS known.
        assert checks["markers_plex_db_local"]["ok"] is True
        # ...and the Plex Pass row is what fails the card, not another probe in the wiring.
        assert self._failing_critical(payload) == ["markers_plex_pass"]
        assert payload["overall_ok"] is False

    def test_database_on_another_machine_is_critical_and_the_rest_unknown(self, tmp_path):
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED}, str(tmp_path))
        capability = self._capability("needs_local_db", fs_type="nfs4", db_path="/plex/db")

        payload = self._readiness(server, capability)

        checks = self._marker_checks(payload)
        assert list(checks) == ["markers_plex_db_local"]
        row = checks["markers_plex_db_local"]
        assert row["label"] == "Plex's library database isn't on this machine"
        assert row["severity"] == "critical"
        assert row["ok"] is False
        assert (row["current"], row["recommended"]) == ("another machine", "this machine")
        assert row["reason"] == (
            "Add a Plex database node on the Plex machine, or run this app on the same machine as Plex."
        )
        assert row["tooltip"] == (
            "Markers go straight into Plex's database, so this app must run on the Plex machine, or reach it "
            "through a Plex database node."
        )
        # No agent configured for this server, so this app itself must move — not the agent's badge.
        assert "fix_where" not in row
        assert self._failing_critical(payload) == ["markers_plex_db_local"]
        assert payload["overall_ok"] is False

    def test_plex_running_on_another_copy_of_the_database_is_the_same_row(self):
        """``lock_holder`` False + needs_local_db — a local file, but not the one Plex has open."""
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED})
        capability = self._capability(
            "needs_local_db", fs_type="ext4", lock_holder=False, db_path="/plex/db", plex_pass=True
        )

        payload = self._readiness(server, capability)

        checks = self._marker_checks(payload)
        assert checks["markers_plex_db_local"]["ok"] is False
        assert checks["markers_plex_db_local"]["current"] == "another machine"
        # Plex answered, so Plex Pass is known even though the write is refused.
        assert checks["markers_plex_pass"]["ok"] is True

    def test_missing_marker_list_is_critical_and_detection_is_a_recommendation(self):
        server = self._server_with_libraries(library_ids=["2"])
        capability = self._capability(
            "needs_plex_detection_once",
            plex_pass=True,
            lock_holder=True,
            fs_type="ext4",
            detection={"intro": "scheduled", "credits": "never"},
        )

        payload = self._readiness(
            server, capability, library_detection={"2": {"type": "show", "intro": True, "credits": True}}
        )

        checks = self._marker_checks(payload)
        tag = checks["markers_plex_tag_row"]
        assert tag["label"] == "Plex hasn't made its marker list yet"
        assert tag["severity"] == "critical"
        assert tag["ok"] is False
        assert (tag["current"], tag["recommended"]) == ("missing", "present")
        assert tag["reason"] == (
            "Turn on Plex's own intro detection for one library and play a file, then check again."
        )
        assert tag["tooltip"] == (
            "Plex builds this list the first time it finds a marker itself. This app never creates it."
        )
        detection = checks["markers_plex_detection"]
        assert detection["label"] == "Plex's own detection can replace your markers"
        assert detection["severity"] == "recommended"
        assert detection["ok"] is False
        assert (detection["current"], detection["recommended"]) == ("On", "Never")
        # Credits is ``never`` server-wide, so only the intro is Plex's to detect in TV Shows.
        assert detection["actions"]["disable"]["args"] == {"types": ["intro"]}

    @pytest.mark.parametrize(
        ("detection", "expected"),
        [
            ({"intro": "never", "credits": "never"}, True),
            ({"intro": "scheduled", "credits": "never"}, False),
            ({"intro": "never", "credits": "asap"}, False),
            ({"intro": None, "credits": "never"}, True),
        ],
    )
    def test_detection_row_matches_the_edit_tabs_rule(self, detection, expected):
        """Server-wide, the same rule as ``markers_server_tab.js plexDetectionOn``: anything but ``never`` is on."""
        server = self._server_with_libraries(library_ids=["2"])
        capability = self._capability("ready", plex_pass=True, lock_holder=True, fs_type="ext4", detection=detection)

        checks = self._marker_checks(
            self._readiness(
                server, capability, library_detection={"2": {"type": "show", "intro": True, "credits": True}}
            )
        )

        assert checks["markers_plex_detection"]["ok"] is expected

    @pytest.mark.parametrize("detection", [{"intro": None, "credits": None}, None, "nonsense"])
    def test_unreadable_detection_prefs_emit_no_row(self, detection):
        """Plex hides these prefs on a server without Plex Pass — an unknown fact says nothing."""
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED})
        capability = self._capability("ready", plex_pass=True, lock_holder=True, fs_type="ext4", detection=detection)

        assert "markers_plex_detection" not in self._marker_checks(self._readiness(server, capability))

    def test_a_capability_that_knows_nothing_emits_no_section(self):
        """No facts → no rows, rather than a guessed row: the card must not cry wolf."""
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED})

        payload = self._readiness(server, self._capability("unknown"))

        assert [s["id"] for s in payload["sections"] if s["id"] == "markers"] == []

    def test_a_check_that_failed_says_so_in_one_row(self):
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED})
        failed = self._capability("unknown")
        failed["message"] = "Couldn't check this server (OSError)"

        checks = self._marker_checks(self._readiness(server, failed))

        assert list(checks) == ["markers_unchecked"]
        row = checks["markers_unchecked"]
        assert (row["label"], row["ok"], row["severity"], row["reason"]) == (
            "Couldn't check Intro & Credits",
            False,
            "recommended",
            "Couldn't check this server (OSError)",
        )

    @pytest.mark.parametrize(
        ("state", "message", "details"),
        [
            ("misconfigured", "Plex database not found at /plex/x.db", {}),
            ("misconfigured", "Can't write /plex/x.db", {"db_path": "/plex/x.db", "unwritable": ["/plex/x.db"]}),
            ("unsupported_schema", "Plex's database has a layout this app doesn't know", {}),
            (
                "unreachable",
                "Plex doesn't have its database open through this folder right now",
                {"lock_holder": False},
            ),
            ("misconfigured", "", {}),
        ],
        ids=["no-database", "read-only", "unknown-layout", "not-held-open", "no-message"],
    )
    def test_a_refused_database_fails_the_section_with_the_checks_own_reason(self, tmp_path, state, message, details):
        """Every Intro & Credits file is skipped with this message, so Setup Health can't be all green."""
        capability = {**self._capability(state, plex_pass=True, **details), "message": message}

        payload = self._readiness(self._server_on(str(tmp_path)), capability)

        checks = self._marker_checks(payload)
        assert list(checks) == ["markers_plex_pass", "markers_plex_db"]
        row = checks["markers_plex_db"]
        assert (row["ok"], row["severity"]) == (False, "critical")
        assert row["reason"] == (
            message or "Markers aren't written until this is fixed. The Intro & Credits tab says why."
        )
        assert self._failing_critical(payload) == ["markers_plex_db"]
        assert row["fix_where"] == "app"

    def test_a_refused_database_behind_a_node_is_fixed_on_the_node(self, tmp_path):
        agent = {"state": "connected", "url": "http://plex-host:9494", "version": "1.2.0"}
        capability = {
            **self._capability("misconfigured", agent=agent, plex_pass=True),
            "message": "Plex database not found at /plex/x.db",
        }

        checks = self._marker_checks(self._readiness(self._server_on(str(tmp_path)), capability))

        assert checks["markers_plex_agent"]["ok"] is True
        assert (checks["markers_plex_db"]["ok"], checks["markers_plex_db"]["fix_where"]) == (False, "agent")

    def test_a_refusal_another_row_explains_gets_no_second_row(self, tmp_path):
        capability = self._capability("needs_local_db", fs_type="nfs4", db_path="/plex/x.db", plex_pass=True)

        checks = self._marker_checks(self._readiness(self._server_on(str(tmp_path)), capability))

        assert "markers_plex_db" not in checks and checks["markers_plex_db_local"]["ok"] is False

    def test_a_busy_database_is_not_a_refusal(self, tmp_path):
        capability = self._capability("unreachable", plex_pass=True, db_busy=True)

        assert "markers_plex_db" not in self._marker_checks(self._readiness(self._server_on(str(tmp_path)), capability))

    def test_unreadable_settings_say_the_check_failed_rather_than_off(self, tmp_path):
        """Settings that can't be read are unknown, not "off"."""
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED}, str(tmp_path))

        def boom(raw, server_type):
            raise RuntimeError("settings.json is unreadable")

        with patch("media_preview_generator.markers.settings.load_server", boom):
            payload = self._readiness(server, self._capability("ready", plex_pass=True, lock_holder=True))

        assert list(self._marker_checks(payload)) == ["markers_unchecked"]

    def test_a_failing_status_read_says_the_check_failed(self, tmp_path):
        """The Setup Health card survives an Intro & Credits status that raised."""
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED}, str(tmp_path))

        payload = self._readiness(server, RuntimeError("markers.db is unreadable"))

        assert (
            self._marker_checks(payload)["markers_unchecked"]["reason"] == "Couldn't check this server (RuntimeError)"
        )
        assert payload["overall_ok"] is True

    @pytest.mark.parametrize(
        "capability_kwargs",
        [
            {"state": "ready", "plex_pass": True, "lock_holder": True, "detection": {"intro": "never"}},
            {"state": "needs_pass", "plex_pass": False, "lock_holder": True},
            {"state": "needs_local_db", "fs_type": "nfs4"},
            {
                "state": "needs_plex_detection_once",
                "plex_pass": True,
                "lock_holder": True,
                "detection": {"intro": "scheduled"},
            },
        ],
    )
    def test_no_marker_row_is_ever_severity_info(self, capability_kwargs):
        """``shared_ui.js splitChecks`` drops every ``info`` row, so one here would never render."""
        kwargs = dict(capability_kwargs)
        state = kwargs.pop("state")
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED})

        payload = self._readiness(server, self._capability(state, **kwargs))

        rows = self._marker_checks(payload)
        assert rows, "expected at least one Intro & Credits row"
        assert all(row["severity"] in ("critical", "recommended") for row in rows.values())

    def test_the_section_sits_before_library_settings(self):
        """Mockup order: Intro & Credits rows read first inside a bucket."""
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED})
        capability = self._capability("ready", plex_pass=True, lock_holder=True, fs_type="ext4")

        ids = [s["id"] for s in self._readiness(server, capability)["sections"]]

        assert ids.index("markers") < ids.index("library_settings")


class TestPlexLibraryMarkerSettings(_MarkerReadinessHarness):
    """Each Intro & Credits library's own "Intro markers" / "Credits markers" setting (Edit library → Advanced).

    While one is off, Plex serves no marker of that type in the library, its own or ours, so no skip button shows
    (proven on production 2026-09-24). A setting that is off is a must-fix row with a "Turn on"; nothing offers to
    turn one off. The note under the rows offers Plex's server-wide Never instead, which stops Plex's detection and
    hides nothing.
    """

    INTRO = "enableIntroMarkerGeneration"
    CREDITS = "enableCreditsMarkerGeneration"
    ALL_ON = {
        "1": {"type": "movie", "intro": None, "credits": True},
        "2": {"type": "show", "intro": True, "credits": True},
        "3": {"type": "show", "intro": True, "credits": True},
    }
    BOTH_REASON = (
        'Plex\'s "Intro markers" and "Credits markers" are off for this library, and Plex then hides every skip '
        "marker in it, this app's included."
    )
    BOTH_NOTE = (
        "Don't want Plex detecting intros itself? Set Plex's server-wide \"Generate intro video markers\" and "
        '"Generate credits video markers" to Never instead. That stops Plex\'s detection and keeps skip buttons '
        "working."
    )

    def _payload(
        self,
        server,
        library_detection: object,
        *,
        detection: dict | None = None,
        library_calls: list | None = None,
    ) -> dict:
        detection = detection or {"intro": "scheduled", "credits": "asap"}
        capability = self._capability("ready", plex_pass=True, lock_holder=True, fs_type="ext4", detection=detection)
        return self._readiness(server, capability, library_detection=library_detection, library_calls=library_calls)

    def _hidden(self, payload: dict) -> list[dict]:
        return [c for c in self._marker_checks(payload).values() if c["id"].startswith("markers_plex_library_markers")]

    def test_a_library_with_its_settings_off_is_a_must_fix_row_with_turn_on(self):
        tv_off = {**self.ALL_ON, "2": {"type": "show", "intro": False, "credits": False}}

        payload = self._payload(self._server_with_libraries(library_ids=["2"]), tv_off)

        [row] = self._hidden(payload)
        assert row["id"] == "markers_plex_library_markers_2"
        assert row["label"] == "TV Shows: skip buttons are hidden"
        assert (row["severity"], row["ok"]) == ("critical", False)
        assert row["reason"] == self.BOTH_REASON
        assert (row["current"], row["recommended"]) == ("off", "on")
        assert (row["fix_action"], row["fix_label"]) == ("enable", "Turn on")
        assert list(row["actions"]) == ["enable"], "Turn on is the only fix: nothing turns a library's markers off"
        assert "bulk" not in row, "Turn on is in Fix must-fix items / Fix all"
        action = row["actions"]["enable"]
        assert action["action"] == "turn_on_plex_library_markers"
        assert action["args"] == {"library_id": "2", "prefs": [self.INTRO, self.CREDITS]}
        assert action["confirm"]["kind"] == "button"
        assert "TV Shows" in action["confirm"]["body"]
        assert "turn_off" not in json.dumps(payload), "no Turn off action anywhere in Setup Health"
        assert "markers_plex_library_markers_2" in self._failing_critical(payload)
        assert payload["overall_ok"] is False

    def test_the_note_offers_server_wide_never_for_the_types_that_are_off(self):
        tv_off = {**self.ALL_ON, "2": {"type": "show", "intro": False, "credits": False}}

        [row] = self._hidden(self._payload(self._server_with_libraries(library_ids=["2"]), tv_off))

        note = row["note"]
        assert note["text"] == self.BOTH_NOTE
        assert note["button"] == "Set server-wide to Never"
        assert note["action"]["action"] == "set_plex_detection_never"
        assert note["action"]["args"] == {"types": ["intro", "credits"]}
        assert note["action"]["confirm"]["kind"] == "button"

    @pytest.mark.parametrize(
        ("library_id", "entry", "reason", "prefs"),
        [
            (
                "1",
                {"type": "movie", "intro": None, "credits": False},
                'Plex\'s "Credits markers" is off for this library, and Plex then hides every credits marker in it, '
                "this app's included.",
                [CREDITS],
            ),
            (
                "2",
                {"type": "show", "intro": False, "credits": True},
                'Plex\'s "Intro markers" is off for this library, and Plex then hides every intro marker in it, '
                "this app's included.",
                [INTRO],
            ),
        ],
        ids=["movies-credits-off", "tv-intro-off"],
    )
    def test_only_the_types_actually_off_are_named(self, library_id, entry, reason, prefs):
        payload = self._payload(
            self._server_with_libraries(library_ids=[library_id]), {**self.ALL_ON, library_id: entry}
        )

        [row] = self._hidden(payload)
        assert row["reason"] == reason
        assert row["actions"]["enable"]["args"] == {"library_id": library_id, "prefs": prefs}

    def test_the_note_names_only_the_types_in_scope(self):
        movies_off = {**self.ALL_ON, "1": {"type": "movie", "intro": None, "credits": False}}

        [row] = self._hidden(self._payload(self._server_with_libraries(library_ids=["1"]), movies_off))

        assert row["note"]["text"] == (
            "Don't want Plex detecting credits itself? Set Plex's server-wide \"Generate credits video markers\" to "
            "Never instead. That stops Plex's detection and keeps skip buttons working."
        )
        assert row["note"]["action"]["args"] == {"types": ["credits"]}

    def test_one_note_under_the_last_hidden_library(self):
        both_off = {
            **self.ALL_ON,
            "1": {"type": "movie", "intro": None, "credits": False},
            "2": {"type": "show", "intro": False, "credits": True},
        }

        rows = self._hidden(self._payload(self._server_with_libraries(library_ids=["1", "2"]), both_off))

        assert [row["label"] for row in rows] == [
            "Movies: skip buttons are hidden",
            "TV Shows: skip buttons are hidden",
        ]
        assert "note" not in rows[0]
        assert rows[1]["note"]["action"]["args"] == {"types": ["intro", "credits"]}

    @pytest.mark.parametrize(
        ("redetect", "detection"),
        [
            ("restore", {"intro": "never", "credits": "never"}),
            ("keep_plex", {"intro": "scheduled", "credits": "asap"}),
            ("restore", {"intro": None, "credits": None}),
        ],
        ids=["plex-already-never-detects", "keep-plexs-wants-its-detection", "server-prefs-unreadable"],
    )
    def test_no_note_when_server_wide_never_isnt_wanted_or_changes_nothing(self, redetect, detection):
        tv_off = {**self.ALL_ON, "2": {"type": "show", "intro": False, "credits": False}}
        server = self._server_with_libraries(redetect=redetect, library_ids=["2"])

        [row] = self._hidden(self._payload(server, tv_off, detection=detection))

        assert row["label"] == "TV Shows: skip buttons are hidden"
        assert "note" not in row

    def test_every_library_showing_its_markers_is_one_passing_row(self):
        payload = self._payload(self._server_with_libraries(), self.ALL_ON)

        [row] = self._hidden(payload)
        assert row["id"] == "markers_plex_library_markers"
        assert row["label"] == "Plex shows skip buttons in your Intro & Credits libraries"
        assert (row["severity"], row["ok"]) == ("critical", True)
        assert (row["current"], row["recommended"]) == ("on", "on")
        assert row["actions"] == {}

    @pytest.mark.parametrize(
        "library_detection",
        [
            RuntimeError("down"),
            None,
            {"2": {"type": "show", "intro": None, "credits": None}},
            {"2": {"type": "show", "intro": True, "credits": None}},
        ],
        ids=["read-raised", "no-section-list", "library-unreadable", "older-plex-without-credits-pref"],
    )
    def test_a_setting_that_couldnt_be_read_emits_no_row(self, library_detection):
        payload = self._payload(self._server_with_libraries(library_ids=["2"]), library_detection)
        assert self._hidden(payload) == []

    @pytest.mark.parametrize(
        ("redetect", "detection"),
        [("keep_plex", {"intro": "scheduled", "credits": "asap"}), ("restore", {"intro": "never", "credits": "never"})],
        ids=["keep-plexs", "detection-never"],
    )
    def test_the_selected_libraries_are_read_whatever_plexs_detection_does(self, redetect, detection):
        # Hiding doesn't depend on Plex's detection: "Keep Plex's" loses Plex's own skip buttons the same way.
        calls: list = []
        tv_off = {**self.ALL_ON, "2": {"type": "show", "intro": False, "credits": False}}

        payload = self._payload(
            self._server_with_libraries(redetect=redetect), tv_off, detection=detection, library_calls=calls
        )

        assert calls == [["1", "2", "3"]]
        assert [row["label"] for row in self._hidden(payload)] == ["TV Shows: skip buttons are hidden"]

    def test_the_confirm_body_escapes_the_library_name(self):
        """``_openConfirmModal`` renders the body as HTML."""
        library = Library(id="2", name="<b>TV</b>", remote_paths=(), kind="episode")
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED}, libraries=[library])

        [row] = self._hidden(self._payload(server, {"2": {"type": "show", "intro": False, "credits": True}}))

        body = row["actions"]["enable"]["confirm"]["body"]
        assert "&lt;b&gt;TV&lt;/b&gt;" in body and "<b>" not in body
        assert row["label"] == "<b>TV</b>: skip buttons are hidden", "the page escapes the label itself"


class TestPlexDetectionRow(_MarkerReadinessHarness):
    """The "Plex's own detection" row: Plex's detection overwrites ours under "Use ours", and the fix is its server-wide
    Never — never a library's own setting, which would hide every marker there."""

    ALL_ON = TestPlexLibraryMarkerSettings.ALL_ON

    def _row(self, server, detection: dict, *, library_detection: object = None) -> dict:
        capability = self._capability("ready", plex_pass=True, lock_holder=True, fs_type="ext4", detection=detection)
        payload = self._readiness(server, capability, library_detection=library_detection)
        return self._marker_checks(payload)["markers_plex_detection"]

    def test_server_never_is_all_good_whatever_the_libraries_say(self):
        row = self._row(
            self._server_with_libraries(), {"intro": "never", "credits": "never"}, library_detection=self.ALL_ON
        )

        assert (row["ok"], row["severity"]) == (True, "recommended")
        assert row["label"] == "Plex's own detection is off"
        assert (row["current"], row["recommended"]) == ("Off", "Off")
        assert row["actions"] == {}

    @pytest.mark.parametrize(
        "library_detection",
        [ALL_ON, {**ALL_ON, "2": {"type": "show", "intro": False, "credits": False}}],
        ids=["library-on", "library-off-and-about-to-be-turned-on"],
    )
    def test_server_on_recommends_server_wide_never(self, library_detection):
        row = self._row(
            self._server_with_libraries(library_ids=["2"]),
            {"intro": "scheduled", "credits": "scheduled"},
            library_detection=library_detection,
        )

        assert (row["ok"], row["severity"]) == (False, "recommended")
        assert row["label"] == "Plex's own detection can replace your markers"
        assert (row["current"], row["recommended"]) == ("On", "Never")
        assert row["reason"] == "Plex settings → Library → Generate intro and credits video markers → Never."
        assert (row["fix_action"], row["fix_label"]) == ("disable", "Set server-wide to Never")
        # Never reaches every library: only this row's own button (and its confirm) sets it, never "Fix all".
        assert row["bulk"] is False
        action = row["actions"]["disable"]
        assert action["action"] == "set_plex_detection_never"
        assert action["args"] == {"types": ["intro", "credits"]}
        assert list(row["actions"]) == ["disable"]
        assert "libraries" not in row, "no per-library buttons any more"

    def test_only_the_types_plex_detects_server_wide_and_in_these_libraries_are_set(self):
        row = self._row(
            self._server_with_libraries(library_ids=["1", "2"]),
            {"intro": "never", "credits": "scheduled"},
            library_detection=self.ALL_ON,
        )
        assert row["actions"]["disable"]["args"] == {"types": ["credits"]}

    def test_intro_detection_doesnt_reach_a_movie_library(self):
        row = self._row(
            self._server_with_libraries(library_ids=["1"]),
            {"intro": "scheduled", "credits": "never"},
            library_detection=self.ALL_ON,
        )

        assert (row["ok"], row["severity"]) == (True, "recommended")
        assert row["label"] == "Plex's own detection doesn't reach your Intro & Credits libraries"
        assert (row["current"], row["recommended"], row["actions"]) == (None, None, {})

    @pytest.mark.parametrize("library_detection", [RuntimeError("down"), None], ids=["read-raised", "no-section-list"])
    def test_libraries_that_couldnt_be_read_still_get_the_server_wide_fix(self, library_detection):
        row = self._row(
            self._server_with_libraries(library_ids=["2"]),
            {"intro": "scheduled", "credits": "scheduled"},
            library_detection=library_detection,
        )

        assert (row["ok"], row["current"], row["recommended"]) == (False, "On", "Never")
        assert row["actions"]["disable"]["args"] == {"types": ["intro", "credits"]}

    def test_keep_plex_never_warns(self):
        row = self._row(
            self._server_with_libraries(redetect="keep_plex"),
            {"intro": "scheduled", "credits": "scheduled"},
            library_detection=self.ALL_ON,
        )

        assert (row["ok"], row["severity"]) == (True, "recommended")
        assert row["label"] == "Keeping Plex's own markers: its detection can stay on"
        assert (row["current"], row["recommended"], row["reason"], row["actions"]) == (None, None, None, {})

    def test_intro_and_credits_off_on_the_server_has_no_detection_row(self):
        calls: list = []
        markers = {"enabled": False, "library_ids": None, "plex": self.CONFIRMED}
        server = self._server(markers, libraries=self._libraries())

        payload = self._readiness(server, self._capability("ready"), library_detection=self.ALL_ON, library_calls=calls)

        assert list(self._marker_checks(payload)) == ["markers_off"]
        assert calls == []

    def test_the_row_keeps_its_id_so_a_dismissal_still_applies(self):
        """One id for every variant: the Dismiss the user already clicked keeps hiding the warning."""
        rows = [
            self._row(self._server_with_libraries(redetect=redetect), detection, library_detection=self.ALL_ON)
            for redetect, detection in [
                ("restore", {"intro": "scheduled", "credits": "scheduled"}),
                ("keep_plex", {"intro": "scheduled", "credits": "scheduled"}),
                ("restore", {"intro": "never", "credits": "never"}),
            ]
        ]
        assert {row["id"] for row in rows} == {"markers_plex_detection"}


class TestPlexMarkerAgentReadiness(_MarkerReadinessHarness):
    """The row for the Plex marker agent — the whole write path for a Plex on another machine.

    ``AGENT_UNAVAILABLE`` returns from ``capability()`` before Plex Pass, the marker list, the database and
    detection are read, so without this row a Plex writing no markers at all showed either no Intro & Credits
    section (Plex unreachable too) or, when Plex still answered over HTTP, a lone green "Plex Pass is active".
    """

    @staticmethod
    def _agent(state: str = "connected", url: str = "http://plex-host.lan:9494", **extra) -> dict:
        return {"url": url, "version": "1.0.0", "state": state, "machine_identifier": "", **extra}

    def _agent_row(self, capability: dict) -> dict:
        server = self._server({"enabled": True, "library_ids": None, "plex": self.CONFIRMED})
        return self._marker_checks(self._readiness(server, capability))["markers_plex_agent"]

    @pytest.mark.parametrize(
        ("agent", "label", "current", "reason"),
        [
            (
                {"state": "unreachable"},
                "The Plex database node isn't answering",
                "can't be reached",
                "Markers wait here until it answers again. Nothing is lost.",
            ),
            (
                {"state": "rejected"},
                "The Plex database node refused this app's key",
                "key refused",
                "Set the same key on the node and on the Nodes page.",
            ),
            (
                {"state": "incompatible"},
                "The Plex database node and this app are different versions",
                "version mismatch",
                "The Intro & Credits tab says which of the two to update.",
            ),
            (
                {"state": "connected", "wrong_plex": True},
                "The Plex database node is beside a different Plex",
                "wrong Plex server",
                "Check which node this server uses in Edit → Connection: markers would have gone into the wrong database.",
            ),
            # Connected and refused anyway, but NOT the wrong Plex: the agent answered something this app can't
            # decode. Inferring "wrong Plex" from connected-yet-refused would send the user to change a correct
            # address, so this cell has to read as "not answering" instead.
            (
                {"state": "connected"},
                "The Plex database node isn't answering",
                "can't be reached",
                "Markers wait here until it answers again. Nothing is lost.",
            ),
        ],
        ids=[
            "unreachable",
            "rejected",
            "incompatible",
            "connected-to-the-wrong-plex",
            "connected-but-the-answer-was-unreadable",
        ],
    )
    def test_every_refused_agent_state_is_its_own_must_fix_row(self, agent, label, current, reason):
        row = self._agent_row(self._capability("agent_unavailable", agent=self._agent(**agent), plex_pass=True))

        assert row["label"] == label
        assert row["severity"] == "critical"
        assert row["ok"] is False
        assert (row["current"], row["recommended"]) == (current, "connected")
        assert row["reason"] == reason
        # Nothing this app can toggle for the user → the card shows the read-only badge, not a fix button.
        assert row["actions"] == {}
        # The fix happens on the agent's own machine, not in Plex's admin UI — servers.js reads this to swap
        # the badge to "Fix on the agent".
        assert row["fix_where"] == "agent"

    @pytest.mark.parametrize(
        ("state", "label", "current"),
        [
            ("disabled", "The Plex database node is turned off", "turned off"),
            ("no_node", "This server's Plex database node isn't on the Nodes page", "no node"),
        ],
    )
    def test_a_node_this_app_refused_to_use_is_fixed_in_this_app(self, state, label, current):
        row = self._agent_row(self._capability("agent_unavailable", agent=self._agent(state)))

        assert (row["label"], row["current"], row["ok"], row["severity"]) == (label, current, False, "critical")
        # The fix is on the Nodes page or in Edit → Connection: servers.js shows "Fix in this app".
        assert row["fix_where"] == "app"

    def test_a_working_agent_is_a_passing_row(self):
        capability = self._capability("ready", agent=self._agent(), plex_pass=True, lock_holder=True, fs_type="ext4")

        row = self._agent_row(capability)

        assert row["label"] == "The Plex database node is connected"
        assert row["ok"] is True
        assert (row["current"], row["recommended"]) == ("connected", "connected")
        assert row["reason"] is None

    @pytest.mark.parametrize(
        "agent",
        [{"url": "http://a:9494"}, {"url": "http://a:9494", "state": ""}, {"state": "something-new"}],
        ids=["no-state-key", "empty-state", "unknown-state"],
    )
    def test_a_state_this_build_doesnt_know_reads_as_cant_be_reached(self, agent):
        """The same fallback the Edit tab's badge uses (``markers_server_tab.js AGENT_BADGES``)."""
        row = self._agent_row(self._capability("agent_unavailable", agent=agent))

        assert row["current"] == "can't be reached"
        assert row["ok"] is False

    def test_a_refusal_with_no_agent_block_still_emits_the_row(self):
        """Defensive: the row exists so this state is never silent, whatever the details carry."""
        row = self._agent_row(self._capability("agent_unavailable"))

        assert row["current"] == "can't be reached"
        assert row["severity"] == "critical"

    def test_a_plex_with_no_agent_gets_no_agent_row(self):
        capability = self._capability("ready", plex_pass=True, lock_holder=True, fs_type="ext4")
        assert "markers_plex_agent" not in self._marker_checks(self._readiness(self._server_on(), capability))

    def test_an_unavailable_agent_fails_the_card_instead_of_looking_healthy(self, tmp_path):
        """The regression: Plex still answers over HTTP, so ``plex_pass`` is known and used to be the only row —
        a green "Plex Pass is active" on a server no marker can reach."""
        capability = self._capability("agent_unavailable", agent=self._agent("unreachable"), plex_pass=True)

        payload = self._readiness(self._server_on(str(tmp_path)), capability)

        checks = self._marker_checks(payload)
        assert list(checks) == ["markers_plex_agent", "markers_plex_pass"]
        assert self._failing_critical(payload) == ["markers_plex_agent"]
        section = next(s for s in payload["sections"] if s["id"] == "markers")
        assert (section["ok"], section["severity"]) == (False, "critical")
        assert payload["overall_ok"] is False

    def test_an_unavailable_agent_on_an_unreachable_plex_still_emits_the_row(self, tmp_path):
        """The cell the other test's ``plex_pass`` hides: with no fact at all the section used to be None."""
        payload = self._readiness(
            self._server_on(str(tmp_path)), self._capability("agent_unavailable", agent=self._agent("unreachable"))
        )

        assert list(self._marker_checks(payload)) == ["markers_plex_agent"]
        assert self._failing_critical(payload) == ["markers_plex_agent"]
        assert payload["overall_ok"] is False

    def test_the_agent_row_reads_first(self):
        """It is the gate: when it fails nothing past it was even checked."""
        capability = self._capability("ready", agent=self._agent(), plex_pass=True, lock_holder=True, fs_type="ext4")
        assert list(self._marker_checks(self._readiness(self._server_on(), capability)))[0] == "markers_plex_agent"

    def test_the_states_are_the_ones_the_transport_sets(self):
        """`readiness` keeps its own copy of the state names; a rename in the transport must not drift past it."""
        from media_preview_generator.markers import readiness
        from media_preview_generator.markers.publishers import plex_remote

        assert set(readiness.AGENT_STATES) == {
            plex_remote.AGENT_UNREACHABLE,
            plex_remote.AGENT_REJECTED,
            plex_remote.AGENT_INCOMPATIBLE,
            plex_remote.AGENT_NO_ROLE,
            plex_remote.AGENT_DISABLED,
            plex_remote.AGENT_NO_NODE,
            plex_remote.AGENT_UNCONFIRMED_NODE,
        }
        assert readiness.AGENT_FIXED_IN_APP == {
            plex_remote.AGENT_DISABLED,
            plex_remote.AGENT_NO_NODE,
            plex_remote.AGENT_UNCONFIRMED_NODE,
        }
        assert readiness.AGENT_RECOMMENDED == plex_remote.AGENT_CONNECTED
        assert readiness.AGENT_FALLBACK_STATE == plex_remote.AGENT_UNREACHABLE

    def test_the_database_row_names_the_agents_machine_when_an_agent_did_the_check(self):
        """The check ran on the agent's machine, so "this machine" would be about the wrong container —
        and the fix would tell the user to move the app the agent exists to leave where it is."""
        capability = self._capability("needs_local_db", agent=self._agent(), fs_type="nfs4", db_path="/agent/db")

        row = self._marker_checks(self._readiness(self._server_on(), capability))["markers_plex_db_local"]

        assert row["label"] == "The Plex database node isn't on the machine with Plex's database"
        assert (row["current"], row["recommended"]) == ("another machine", "the node's machine")
        assert row["reason"] == (
            "Run the Plex database node on the Plex machine, with Plex's config folder on a local disk."
        )
        assert "run this app on the same machine as Plex" not in row["reason"]
        assert "The Plex database node does this write" in row["explanation"]
        # Every piece of the row's copy switches together — a tooltip still saying "this app must run on the
        # Plex machine" would contradict the label right next to it.
        assert row["tooltip"] == (
            "Markers go straight into Plex's database, so the Plex database node must run on the Plex machine "
            "with that machine's own copy of Plex's config folder."
        )
        # The fix happens on the agent's own machine, not in Plex's admin UI.
        assert row["fix_where"] == "agent"

    def test_an_agent_that_can_write_says_so_without_claiming_this_machine(self):
        capability = self._capability("ready", agent=self._agent(), plex_pass=True, lock_holder=True, fs_type="ext4")

        row = self._marker_checks(self._readiness(self._server_on(), capability))["markers_plex_db_local"]

        assert row["label"] == "The Plex database node is on the machine with Plex's database"
        assert row["ok"] is True
        assert (row["current"], row["recommended"]) == ("the node's machine", "the node's machine")
        assert row["fix_where"] == "agent"
