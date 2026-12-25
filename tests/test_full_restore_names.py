"""The restore handles every file a full backup can hold."""

from __future__ import annotations

from media_preview_generator.web.config_backup import FULL_BACKUP_JSON_FILES
from media_preview_generator.web.routes import api_settings


def test_every_file_of_a_full_backup_has_a_shape_check():
    assert set(FULL_BACKUP_JSON_FILES) <= set(api_settings._BACKUP_SHAPES)
