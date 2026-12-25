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
    # With nothing to fix, and Plex's own setting not read, no row offers an action.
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
