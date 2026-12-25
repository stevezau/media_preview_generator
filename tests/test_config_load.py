"""``load_config`` against a real settings file and Plex folder: what it reads, and what it says when it refuses."""

import os
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.config import ConfigValidationError, load_config, resolve_frame_interval
from media_preview_generator.web.settings_manager import get_settings_manager, reset_settings_manager

TOKEN = "s3cret-plex-token"
GB = 1024**3


def _disk_with_free(free_bytes: int) -> SimpleNamespace:
    return SimpleNamespace(f_frsize=4096, f_bavail=free_bytes // 4096)


@pytest.fixture(autouse=True)
def install(tmp_path, monkeypatch) -> SimpleNamespace:
    """A set-up install with one Plex server, a working FFmpeg and room in its temp folder."""
    config_dir, plex_folder, tmp_folder = (tmp_path / name for name in ("config", "plex", "frames"))
    (plex_folder / "Media" / "localhost" / "0").mkdir(parents=True)
    config_dir.mkdir()
    tmp_folder.mkdir()  # there already, so two loads can be compared (the first would record that it made it)
    monkeypatch.setenv("CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("PLEXAPI_TIMEOUT", "")  # load_config sets it: restored after the test
    reset_settings_manager()
    get_settings_manager().apply_changes(
        {
            "_env_migrated": True,
            "tmp_folder": str(tmp_folder),
            "cpu_threads": 1,
            "media_servers": [
                {
                    "id": "plex-1",
                    "type": "plex",
                    "name": "Plex",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"token": TOKEN},
                    "output": {"plex_config_folder": str(plex_folder)},
                }
            ],
        }
    )
    ffmpeg = MagicMock(return_value=SimpleNamespace(returncode=0, stdout="ffmpeg version 7.0\n", stderr=""))
    monkeypatch.setattr("media_preview_generator.config.subprocess.run", ffmpeg)
    monkeypatch.setattr("media_preview_generator.config.shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(os, "statvfs", lambda path: _disk_with_free(50 * GB), raising=False)
    yield SimpleNamespace(ffmpeg=ffmpeg, tmp_folder=tmp_folder)
    reset_settings_manager()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("REGENERATE_THUMBNAILS", "true"),
        ("SORT_BY", "oldest"),
        ("SORT_BY", "name"),
        ("SCAN_WORKERS", "7"),
        ("LOG_LEVEL", "nope"),
        ("LOG_LEVEL", "DEBUG"),
        ("THUMBNAIL_QUALITY", "9"),
        ("TONEMAP_ALGORITHM", "clip"),
        ("PLEX_TIMEOUT", "120"),
        ("PLEX_VERIFY_SSL", "false"),
        ("PLEX_VIDEOS_PATH_MAPPING", "/plex"),
        ("PLEX_LOCAL_VIDEOS_PATH_MAPPING", "/local"),
    ],
)
def test_a_variable_left_in_the_container_changes_no_job(monkeypatch, name, value):
    """Only the first start reads them. REGENERATE_THUMBNAILS remade every preview, SORT_BY=name failed every job."""
    without = load_config()

    monkeypatch.setenv(name, value)

    assert load_config() == without


def test_the_saved_settings_are_used():
    get_settings_manager().apply_changes(
        {
            "scan_workers": 12,
            "log_level": "debug",
            "thumbnail_quality": 6,
            "tonemap_algorithm": "Mobius",
            "sort_by": "Oldest",
            "regenerate_thumbnails": True,
        }
    )

    config = load_config()

    assert (config.scan_workers, config.log_level, config.thumbnail_quality) == (12, "DEBUG", 6)
    assert (config.tonemap_algorithm, config.sort_by, config.regenerate_thumbnails) == ("mobius", "oldest", True)


@pytest.mark.parametrize(
    ("setting", "value", "message"),
    [
        ("log_level", "loud", "The log level must be one of DEBUG, INFO, WARNING, ERROR, CRITICAL (it is LOUD)."),
        ("sort_by", "name", "The processing order must be one of default, newest, oldest, random (it is name)."),
    ],
)
def test_a_saved_value_that_isnt_a_choice_names_the_setting(setting, value, message):
    get_settings_manager().apply_changes({setting: value})

    with pytest.raises(ConfigValidationError) as refused:
        load_config()

    assert refused.value.errors == [message]


class TestFrameInterval:
    """FFmpeg extracts at load_config's interval and the preview is labelled with resolve_frame_interval's."""

    @pytest.mark.parametrize(
        ("saved", "expected"),
        [
            ({}, 10),
            ({"thumbnail_interval": 5}, 5),
            ({"thumbnail_interval": "5"}, 5),
            ({"plex_bif_frame_interval": 5}, 5),
            ({"thumbnail_interval": None, "plex_bif_frame_interval": 5}, 5),
            ({"thumbnail_interval": 3, "plex_bif_frame_interval": 7}, 3),
            ({"thumbnail_interval": "often"}, 10),
        ],
    )
    def test_extraction_and_label_agree(self, saved, expected):
        get_settings_manager().apply_changes(saved)

        assert load_config().plex_bif_frame_interval == expected
        assert resolve_frame_interval({}) == expected

    def test_extraction_and_label_agree_when_only_the_variable_is_set(self, monkeypatch):
        monkeypatch.setenv("PLEX_BIF_FRAME_INTERVAL", "5")

        assert resolve_frame_interval({}) == load_config().plex_bif_frame_interval

    def test_the_label_is_never_zero(self):
        """load_config refuses 0, but the Inspector and Library Health divide by the label without it."""
        get_settings_manager().apply_changes({"thumbnail_interval": 0})

        assert resolve_frame_interval({}) == 10

    def test_unreadable_settings_give_the_default_and_a_warning(self, monkeypatch, loguru_warnings):
        def unreadable():
            raise OSError("disk gone")

        monkeypatch.setattr("media_preview_generator.web.settings_manager.get_settings_manager", unreadable)

        assert resolve_frame_interval({}) == 10
        assert ["disk gone" in line for line in loguru_warnings] == [True]


@pytest.fixture
def loguru_warnings() -> list[str]:
    from loguru import logger

    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(message.record["message"]), level="WARNING")
    yield lines
    logger.remove(sink)


class TestRefusals:
    """What the user is told when FFmpeg or the temp folder can't be used."""

    @pytest.mark.parametrize(
        ("outcome", "message"),
        [
            (SimpleNamespace(returncode=1, stdout="", stderr="libx.so missing"), "failed a test run"),
            (subprocess.TimeoutExpired("ffmpeg", 30), "didn't answer within 30 seconds"),
            (PermissionError("not executable"), "could not be run: not executable"),
        ],
        ids=["exits_non_zero", "hangs", "cant_be_executed"],
    )
    def test_ffmpeg_that_doesnt_work(self, install, outcome, message):
        install.ffmpeg.side_effect = [outcome]

        with pytest.raises(ConfigValidationError) as refused:
            load_config()

        assert len(refused.value.errors) == 1
        assert message in refused.value.errors[0]
        assert install.ffmpeg.call_args.args[0][1:] == ["-version"]
        assert install.ffmpeg.call_args.kwargs["timeout"] == 30

    def test_temp_folder_that_cant_be_created(self, install):
        install.tmp_folder.rmdir()
        install.tmp_folder.write_text("a file where the folder's parent should be")
        folder = str(install.tmp_folder / "frames")
        get_settings_manager().apply_changes({"tmp_folder": folder})

        with pytest.raises(ConfigValidationError) as refused:
            load_config()

        assert len(refused.value.errors) == 1
        assert refused.value.errors[0].startswith(f"Couldn't create the temp folder ({folder}): ")

    def test_temp_folder_that_isnt_writable(self, install, monkeypatch):
        folder = str(install.tmp_folder)
        access = os.access
        # A patched answer, because root may write to a folder whatever its mode says.
        monkeypatch.setattr(os, "access", lambda path, mode: path != folder and access(path, mode))

        with pytest.raises(ConfigValidationError) as refused:
            load_config()

        assert refused.value.errors[0] == f"The temp folder ({folder}) is not writable."
        assert "PUID and PGID" in refused.value.errors[1]

    @pytest.mark.parametrize(("free", "refused"), [(GB // 2, True), (GB, False)])
    def test_temp_folder_without_room(self, install, monkeypatch, free, refused):
        monkeypatch.setattr(os, "statvfs", lambda path: _disk_with_free(free), raising=False)

        if not refused:
            assert load_config().tmp_folder == str(install.tmp_folder)
            return
        with pytest.raises(ConfigValidationError) as error:
            load_config()
        assert error.value.errors == ["The temp folder has less than 1 GB free (0.5 GB available)."]


def test_repr_of_a_config_hides_the_plex_token():
    config = load_config()

    assert config.plex_token == TOKEN
    assert TOKEN not in repr(config)
    assert "http://plex:32400" in repr(config)
