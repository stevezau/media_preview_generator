"""Setup Health for Plex voice activity: the database, the libraries, CPU workers and the model."""

from unittest.mock import MagicMock, patch

from media_preview_generator.markers.credits.textdet import ModelError
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from media_preview_generator.servers.voice_readiness import voice_readiness_section

_CAPABILITY = "media_preview_generator.voice.guard.voice_capability"
_CAPACITY = "media_preview_generator.worker_groups.future_capacity"
_MODEL = "media_preview_generator.servers.voice_readiness.verify_pinned"


def _cfg(voice, libraries=None) -> ServerConfig:
    return ServerConfig(
        id="p1",
        type=ServerType.PLEX,
        name="Plex",
        enabled=True,
        url="http://plex",
        auth={},
        libraries=libraries
        if libraries is not None
        else [
            Library(id="1", name="Films", remote_paths=(), enabled=True, kind="movie"),
            Library(id="3", name="Music", remote_paths=(), enabled=True, kind="track"),
        ],
        voice=voice,
    )


def _section(config, *, ready=True, message="", capacity=2, model=None):
    with (
        patch(_CAPABILITY, return_value=MagicMock(ready=ready, message=message)),
        patch(_CAPACITY, return_value=capacity),
        patch(_MODEL, side_effect=model),
    ):
        return voice_readiness_section(MagicMock(), config)


def _check(section, check_id):
    return next(check for check in section["checks"] if check["id"] == check_id)


def test_off_gives_no_section():
    with patch(_CAPABILITY) as capability:
        assert voice_readiness_section(MagicMock(), _cfg({"enabled": False})) is None
        assert voice_readiness_section(MagicMock(), None) is None
    capability.assert_not_called()


def test_ready():
    section = _section(_cfg({"enabled": True, "library_ids": None}))

    assert section["id"] == "plex_voice"
    assert section["ok"] is True
    assert [check["ok"] for check in section["checks"]] == [True] * len(section["checks"])
    assert {check["id"] for check in section["checks"]} >= {
        "voice_registration",
        "voice_libraries",
        "voice_workers",
        "voice_model",
    }
    # Plex's own voice job is never switched off from here.
    assert all(not check["actions"] for check in section["checks"])


def test_db_not_ready():
    section = _section(_cfg({"enabled": True}), ready=False, message="Update the node to 1.3.0")

    check = _check(section, "voice_registration")
    assert (section["ok"], check["ok"], check["severity"]) == (False, False, "critical")
    assert check["reason"] == "Update the node to 1.3.0"


def test_no_cpu_group():
    section = _section(_cfg({"enabled": True}), capacity=0)

    check = _check(section, "voice_workers")
    assert (section["ok"], check["ok"]) == (False, False)
    assert "Plex voice activity for a CPU device" in check["reason"]
    assert check["help_url"] == "/settings#section-workers"


def test_checks_fixed_in_this_app_are_badged_so():
    """Without ``fix_where`` the Setup Health card badges a row "Change in Plex", which sends users to the wrong UI."""
    section = _section(_cfg({"enabled": True}), ready=False, capacity=0, model=ModelError("missing"))

    where = {check["id"]: check.get("fix_where") for check in section["checks"]}
    assert where == {
        "voice_registration": None,
        "voice_libraries": "app",
        "voice_workers": "app",
        "voice_model": "app",
    }


def test_no_libraries():
    config = _cfg({"enabled": True}, libraries=[Library("3", "Music", (), True, "track")])

    section = _section(config)

    check = _check(section, "voice_libraries")
    assert (section["ok"], check["ok"]) == (False, False)
    assert "movie or TV" in check["reason"]
    assert check["explanation"] == (
        "<p>Choose at least one movie or TV library in the Voice column of the server's Libraries tab.</p>"
    )


def test_model_missing():
    section = _section(_cfg({"enabled": True}), model=ModelError("Needs the voice activity model"))

    check = _check(section, "voice_model")
    assert (check["ok"], check["reason"]) == (False, "Needs the voice activity model")


def test_failed_probe_is_unhealthy():
    with patch(_CAPABILITY, side_effect=RuntimeError("offline")), patch(_CAPACITY, return_value=1), patch(_MODEL):
        section = voice_readiness_section(MagicMock(), _cfg({"enabled": True}))
    assert not section["ok"]
    assert "Check the Plex connection" in _check(section, "voice_registration")["reason"]


_READ_PREFS = "media_preview_generator.servers.plex_scheduled_jobs.read_library_prefs"
_VOICE_PREF = "enableVoiceActivityGeneration"


def _plex_server(*extra_sections, sections_error=None):
    server = MagicMock()
    sections = [MagicMock(key="1", type="movie"), *(MagicMock(key=key, type=kind) for key, kind in extra_sections)]
    if sections_error:
        server._connect.return_value.library.sections.side_effect = sections_error
    else:
        server._connect.return_value.library.sections.return_value = sections
    return server


def _plex_row(mode="asap", *, server=None, switches=None, ready=True, message="", capacity=2, config=None):
    server = server or _plex_server()
    config = config or _cfg({"enabled": True, "library_ids": None})
    prefs = {"GenerateVADBehavior": mode}
    with (
        patch(_CAPABILITY, return_value=MagicMock(ready=ready, message=message)),
        patch(_CAPACITY, return_value=capacity),
        patch(_MODEL),
        patch(_READ_PREFS, return_value={"1": {_VOICE_PREF: True}} if switches is None else switches),
    ):
        section = voice_readiness_section(server, config, prefs)
    rows = [c for c in section["checks"] if c["id"] == "voice_plex_detection"]
    return section, (rows[0] if rows else None)


def test_plex_never_is_ok():
    section, row = _plex_row("never")
    assert row["ok"] is True and section["ok"] is True
    assert row["label"] == "Plex's own voice activity detection is off"
    assert row["actions"] == {} and row["reason"] is None


def test_plex_on_with_no_other_video_library_offers_server_wide_never():
    section, row = _plex_row("asap")
    assert row["ok"] is False and section["ok"] is False
    assert row["label"] == "Plex also makes voice activity data"
    assert row["current"] == "As a scheduled task and when media is added; on in Films"
    assert row["recommended"] == "Never"
    assert row["fix_label"] == "Set to Never" and row["fix_action"] == "disable"
    assert row["actions"]["disable"]["action"] == "set_plex_voice_never"
    assert row["reason"] == (
        "Plex also makes voice activity data for new files in Films, replacing this app's within minutes and "
        "repeating the work on the Plex machine's CPU."
    )
    assert row["bulk"] is False and row["meta"] == {"flag": "GenerateVADBehavior"}
    assert row["severity"] == "recommended" and "fix_where" not in row


def test_a_music_library_does_not_count_for_voice():
    _, row = _plex_row(server=_plex_server(("9", "artist")))
    assert row["actions"]["disable"]["action"] == "set_plex_voice_never"


def test_another_movie_or_tv_library_gets_the_per_library_fix():
    _, row = _plex_row(server=_plex_server(("5", "show")))
    assert row["recommended"] == "Off in Films"
    assert row["fix_label"] == "Turn off in this app's libraries"
    action = row["actions"]["disable"]
    assert action["action"] == "set_plex_voice_library_off"
    assert action["args"] == {"library_ids": ["1"]}
    assert "Films" in action["confirm"]["body"] and "every other library" in action["confirm"]["body"]


def test_off_in_every_library_of_this_app_is_ok():
    section, row = _plex_row(server=_plex_server(("5", "show")), switches={"1": {_VOICE_PREF: False}})
    assert row["ok"] is True and section["ok"] is True
    assert row["label"] == "Plex's own voice activity detection is off in this app's libraries"
    assert row["actions"] == {}


def test_unreadable_library_list_offers_no_action():
    _, row = _plex_row(server=_plex_server(sections_error=RuntimeError("down")))
    assert row["ok"] is False and row["actions"] == {}
    assert "Couldn't read Plex's libraries. Try Setup Health again." in row["reason"]


def test_unready_writer_offers_no_action():
    _, row = _plex_row(ready=False, message="Update the node")
    assert row["actions"] == {}
    assert "Set to Never is unavailable until this app can store voice activity." in row["reason"]


def test_no_libraries_offers_no_action():
    config = _cfg({"enabled": True, "library_ids": []})
    _, row = _plex_row(config=config)
    assert row["actions"] == {}
    assert "Choose at least one movie or TV library for voice activity to use Set to Never." in row["reason"]


def test_no_cpu_capacity_offers_no_action():
    _, row = _plex_row(capacity=0)
    assert row["actions"] == {}
    assert (
        "Add CPU workers for voice activity with hours outside the Pause schedule before using Set to Never."
        in (row["reason"])
    )
    assert row["help_url"] == "/settings#section-workers"


def test_unknown_or_missing_pref_adds_no_row():
    for mode in (None, "new-value", []):
        section, row = _plex_row(mode)
        assert row is None and section["ok"] is True
    section = _section(_cfg({"enabled": True}))
    assert all(c["id"] != "voice_plex_detection" for c in section["checks"])


def test_plex_row_is_not_badged_fix_in_this_app():
    section, row = _plex_row("asap")
    assert row.get("fix_where") is None
    assert {c["id"]: c.get("fix_where") for c in section["checks"] if c["id"] != "voice_plex_detection"}[
        "voice_libraries"
    ] == "app"
