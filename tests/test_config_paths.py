"""Path mappings and exclude rules: '/' as a prefix, and accented names in either Unicode form."""

import unicodedata

import pytest

from media_preview_generator.config.paths import is_path_excluded
from media_preview_generator.servers.path_mapping import (
    apply_inverse_path_mappings,
    apply_path_mappings,
    expand_path_mapping_candidates,
    path_to_canonical_local,
    swap_prefix,
)


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _nfd(text: str) -> str:
    return unicodedata.normalize("NFD", text)


# (server prefix, local prefix, the file as the server names it, the same file on this app's disk)
MAPPINGS = [
    pytest.param("/data", "/media", "/data/Movies/a.mkv", "/media/Movies/a.mkv", id="plain"),
    pytest.param("/data/", "/media/", "/data/Movies/a.mkv", "/media/Movies/a.mkv", id="trailing_slashes"),
    pytest.param("/", "/media", "/Movies/a.mkv", "/media/Movies/a.mkv", id="server_root"),
    pytest.param("/srv", "/", "/srv/Movies/a.mkv", "/Movies/a.mkv", id="local_root"),
    pytest.param("/", "/", "/Movies/a.mkv", "/Movies/a.mkv", id="both_roots"),
    pytest.param("D:\\Media", "/media", "D:\\Media\\TV\\a.mkv", "/media/TV/a.mkv", id="windows_server"),
    pytest.param("/data", "/media", _nfd("/data/Café/é.mkv"), _nfd("/media/Café/é.mkv"), id="decomposed_name"),
    pytest.param("/data", "/media", _nfc("/data/Café/é.mkv"), _nfc("/media/Café/é.mkv"), id="composed_name"),
    pytest.param(
        _nfc("/données"), "/media", _nfd("/données/Café.mkv"), _nfd("/media/Café.mkv"), id="prefix_in_the_other_form"
    ),
]


@pytest.mark.parametrize(("remote_prefix", "local_prefix", "server_path", "local_path"), MAPPINGS)
class TestEveryMapperAgrees:
    """Library Health, webhooks and ownership each go through their own helper; a file must map the same in all."""

    def test_server_path_maps_to_the_file_on_disk(self, remote_prefix, local_prefix, server_path, local_path):
        mappings = [{"remote_prefix": remote_prefix, "local_prefix": local_prefix}]

        assert path_to_canonical_local(server_path, mappings) == local_path
        assert local_path in expand_path_mapping_candidates(server_path, mappings)
        assert apply_path_mappings(server_path, mappings) == [local_path]

    def test_webhook_path_maps_to_the_file_on_disk(self, remote_prefix, local_prefix, server_path, local_path):
        mappings = [
            {"remote_prefix": "/other", "local_prefix": local_prefix, "webhook_prefixes": ["", remote_prefix]},
        ]

        assert path_to_canonical_local(server_path, mappings) == local_path
        assert local_path in expand_path_mapping_candidates(server_path, mappings)

    def test_local_path_maps_back_to_the_servers_name(self, remote_prefix, local_prefix, server_path, local_path):
        mappings = [{"remote_prefix": remote_prefix, "local_prefix": local_prefix}]
        server_path = unicodedata.normalize("NFD" if server_path == _nfd(server_path) else "NFC", server_path)

        # The prefix is written as the user typed it, so compare the names in one form and the remainder as it is.
        for candidates in (
            expand_path_mapping_candidates(local_path, mappings),
            apply_inverse_path_mappings(local_path, mappings),
        ):
            assert _nfc(server_path) in [_nfc(candidate) for candidate in candidates]


class TestSwapPrefix:
    def test_none_when_only_part_of_a_folder_name_matches(self):
        assert swap_prefix("/database/a.mkv", "/data", "/media") is None

    @pytest.mark.parametrize("path", ["/data", "/data/"])
    @pytest.mark.parametrize(("to_prefix", "expected"), [("/media", "/media"), ("/media/", "/media"), ("/", "/")])
    def test_the_prefix_itself_maps_to_the_other_prefix(self, path, to_prefix, expected):
        assert swap_prefix(path, "/data", to_prefix) == expected

    def test_an_empty_prefix_matches_nothing(self):
        assert swap_prefix("/data/a.mkv", "", "/media") is None


@pytest.mark.parametrize("row", [{"remote_prefix": "/data"}, {"remote_prefix": "/data", "local_prefix": ""}])
def test_a_row_without_a_local_folder_leaves_the_path_alone(row):
    assert path_to_canonical_local("/data/Movies/a.mkv", [row]) == "/data/Movies/a.mkv"


class TestExcludeRulesInEitherUnicodeForm:
    FOLDER = "/media/Vidéos privées"

    @pytest.mark.parametrize("path_form", [_nfc, _nfd], ids=["composed_path", "decomposed_path"])
    @pytest.mark.parametrize("rule_form", [_nfc, _nfd], ids=["composed_rule", "decomposed_rule"])
    @pytest.mark.parametrize("kind", ["path", "regex"])
    def test_a_rule_matches_the_folder_however_it_is_stored(self, kind, rule_form, path_form):
        value = self.FOLDER if kind == "path" else r"/Vidéos priv[é]es/.*\.mkv$"
        rules = [{"value": rule_form(value), "type": kind}]

        if kind == "path":
            assert is_path_excluded(path_form(self.FOLDER), rules) is True
        assert is_path_excluded(path_form(f"{self.FOLDER}/a.mkv"), rules) is True
        assert is_path_excluded(path_form("/media/Vidéos/a.mkv"), rules) is False


@pytest.mark.parametrize("value", ["/", "//", "/./"])
def test_a_path_rule_of_the_root_excludes_nothing(value):
    """It would turn the server off for every file; a server is turned off with its own switch."""
    assert is_path_excluded("/media/a.mkv", [{"value": value, "type": "path"}]) is False
    # The next rule still counts.
    rules = [{"value": value, "type": "path"}, {"value": "/media", "type": "path"}]
    assert is_path_excluded("/media/a.mkv", rules) is True
