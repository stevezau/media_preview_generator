"""What the Inspector calls a file it was opened on by path alone: never the name of the library folder."""

from __future__ import annotations

import unicodedata

import pytest

from media_preview_generator.inspector.statuses import file_title


@pytest.mark.parametrize(
    ("path", "title"),
    [
        pytest.param("/media/Movies/Heat (1995).mkv", "Heat (1995)", id="flat-library"),
        pytest.param("/media/Movies/Heat.1995.1080p.mkv", "Heat.1995.1080p", id="flat-library-release-name"),
        pytest.param("/media/Movies/A/Avatar (2009) [1080p].mkv", "Avatar (2009)", id="alphabet-folder"),
        pytest.param("/media/Photos/2023/IMG_1.mp4", "IMG_1", id="photo-clip"),
        pytest.param("/media/TV/Show (2020)/Season 1/Behind the Scenes.mkv", "Behind the Scenes", id="season-folder"),
        pytest.param("/media/TV/Show/Specials/Reunion.mkv", "Reunion", id="specials-folder"),
        pytest.param("/media/---/Clip.mkv", "Clip", id="folder-without-words"),
        pytest.param("/media/Movies/Heat (1995)/Heat.1995.1080p.mkv", "Heat (1995)", id="folder-with-year"),
        pytest.param("/media/Movies/The Matrix (1999) {tmdb-603}/movie.mkv", "The Matrix (1999)", id="unnamed-file"),
        pytest.param("/media/Movies/Spider-Man/spider.man.2002.mkv", "Spider-Man", id="file-starts-with-folder"),
        pytest.param("/media/TV/Show/Season 02/Show - S02E13.mkv", "Show · S02E13", id="episode"),
        pytest.param("/Show - S02E13.mkv", "S02E13", id="episode-without-a-folder"),
    ],
)
def test_the_folder_names_the_file_only_when_it_is_the_films_own(path, title):
    assert file_title(path) == title


def test_folder_and_file_may_store_accents_differently():
    folder = unicodedata.normalize("NFC", "Amélie")
    path = f"/media/Movies/{folder}/{unicodedata.normalize('NFD', 'Amélie')}.2001.mkv"

    assert file_title(path) == folder
