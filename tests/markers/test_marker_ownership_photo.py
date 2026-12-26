"""A photo library never gets Intro & Credits, through the two places that walk a server's libraries."""

import pytest

from media_preview_generator.markers import ownership
from media_preview_generator.servers.base import PHOTO_LIBRARY_KIND, Library, ServerType
from tests.markers.fakes import server_config

PATH = "/media/tv/Show/Season 01/S01E01.mkv"
LIBRARIES = [
    Library("1", "Movies", ("/media",), kind="movie"),
    Library("5", "Phone", ("/media",), kind=PHOTO_LIBRARY_KIND),
]


def _config(library_ids):
    cfg = server_config("plex-1", ServerType.PLEX, libraries=LIBRARIES)
    cfg.markers["library_ids"] = library_ids
    return cfg


@pytest.mark.parametrize(("library_ids", "expected"), [(None, ["1"]), (["1", "5"], ["1"]), (["5"], [])])
def test_a_file_in_a_photo_and_a_movie_library_counts_for_the_movie_one_only(library_ids, expected):
    matches = ownership.marker_matches(PATH, [_config(library_ids)])
    assert [m.library_id for m in matches.get("plex-1", [])] == expected


@pytest.mark.parametrize(("library_ids", "expected"), [(None, ["1"]), (["1", "5"], ["1"]), (["5"], [])])
def test_a_photo_library_is_not_one_of_the_marker_libraries(library_ids, expected):
    assert [lib.id for lib in ownership.marker_libraries(_config(library_ids))] == expected
