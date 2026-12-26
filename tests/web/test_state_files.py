"""What each of the app's JSON files must hold, and which backup of one can be read."""

import json

import pytest

from media_preview_generator.web.state_files import newest_readable_backup, read_state_file

GOOD = {
    "settings.json": {"log_level": "INFO"},
    "schedules.json": {"schedules": {}},
    "webhook_history.json": [],
    "setup_state.json": {"step": 2, "data": {"name": "Home"}},
    "auth.json": {"token": "abc"},
}
BAD = [
    ("settings.json", []),
    ("schedules.json", []),
    ("schedules.json", {"schedules": []}),
    ("webhook_history.json", {}),
    ("setup_state.json", []),
    ("setup_state.json", {"step": "2"}),
    ("setup_state.json", {"step": True}),
    ("setup_state.json", {"step": 2, "data": None}),
    ("auth.json", {}),
    ("auth.json", {"token": ""}),
    ("auth.json", {"token": 5}),
]


@pytest.mark.parametrize("name", GOOD)
def test_a_file_of_the_right_shape_is_read(tmp_path, name):
    (tmp_path / name).write_text(json.dumps(GOOD[name]))

    assert read_state_file(name, tmp_path / name) == GOOD[name]


@pytest.mark.parametrize("name", ["schedules.json", "setup_state.json"])
def test_an_empty_object_is_a_file_with_nothing_in_it_yet(tmp_path, name):
    (tmp_path / name).write_text("{}")

    assert read_state_file(name, tmp_path / name) == {}


@pytest.mark.parametrize(("name", "contents"), BAD)
def test_valid_json_of_another_shape_is_refused(tmp_path, name, contents):
    (tmp_path / name).write_text(json.dumps(contents))

    with pytest.raises(ValueError, match=name):
        read_state_file(name, tmp_path / name)


class TestNewestReadableBackup:
    def _backup(self, tmp_path, suffix, contents="{}"):
        path = tmp_path / f"settings.json.{suffix}"
        path.write_text(contents)
        return str(path)

    def test_picks_the_newest_even_when_an_older_one_was_touched_later(self, tmp_path):
        newest = self._backup(tmp_path, "20261202-000000.bak")
        self._backup(tmp_path, "20261201-000000.bak")

        assert newest_readable_backup(tmp_path / "settings.json") == newest

    @pytest.mark.parametrize("damaged", ['{"cut short', "", "[]"])
    def test_skips_one_that_would_not_load(self, tmp_path, damaged):
        older = self._backup(tmp_path, "20261201-000000.bak")
        self._backup(tmp_path, "20261202-000000.bak", damaged)

        assert newest_readable_backup(tmp_path / "settings.json") == older

    def test_an_old_app_versions_single_backup_is_the_last_resort(self, tmp_path):
        legacy = self._backup(tmp_path, "bak")
        assert newest_readable_backup(tmp_path / "settings.json") == legacy

        stamped = self._backup(tmp_path, "20200101-000000.bak")
        assert newest_readable_backup(tmp_path / "settings.json") == stamped

    def test_none_without_a_backup_that_can_be_read(self, tmp_path):
        assert newest_readable_backup(tmp_path / "settings.json") is None

        self._backup(tmp_path, "bak", "not json")
        assert newest_readable_backup(tmp_path / "settings.json") is None
