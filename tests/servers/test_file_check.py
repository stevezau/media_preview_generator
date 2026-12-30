"""Setup's file check: is a server's file here, can previews be saved beside it, and which mapping is missing."""

import os
import threading
from pathlib import Path

import pytest

from media_preview_generator.path_mapping import path_to_canonical_local
from media_preview_generator.servers import file_check
from media_preview_generator.servers.base import Library, MediaItem, ServerConfig, ServerType


class FakeServer:
    """Lists ``{library id: [path as the server names it]}``, or raises what a library holds instead."""

    def __init__(self, listings):
        self.listings = listings
        self.read = 0

    def list_items(self, library_id, *, sort_by=None, cancel_check=None):
        listing = self.listings[library_id]
        if isinstance(listing, Exception):
            raise listing
        for path in listing:
            self.read += 1
            yield MediaItem(id=path, library_id=library_id, title=Path(path).stem, remote_path=path, media_type="movie")


@pytest.fixture
def container(tmp_path, monkeypatch):
    """A folder that stands for the container's root, and the way to mount a folder in it."""
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text("1 0 0:1 / / rw - overlay overlay rw\n")
    monkeypatch.setattr(file_check, "PROC_MOUNTINFO", str(mountinfo))

    class Container:
        root = tmp_path / "root"

        def mount(self, path, *files, fs="ext4"):
            folder = self.root / path.lstrip("/")
            folder.mkdir(parents=True, exist_ok=True)
            with mountinfo.open("a") as f:
                f.write(f"{100 + len(path)} 1 8:1 / {folder} rw - {fs} /dev/sda1 rw\n")
            for name in files:
                self.add(f"{path}/{name}")
            return str(folder)

        def add(self, path, size=10):
            file = self.root / path.lstrip("/")
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b"x" * size)
            return str(file)

    return Container()


def _config(*libraries, type=ServerType.JELLYFIN, output=None):
    return ServerConfig(
        id="s1",
        type=type,
        name="Home",
        enabled=True,
        url="http://server:8096",
        auth={},
        libraries=list(libraries),
        output=output or {},
    )


def _movies(folder="/data/movies", **extra):
    return Library(id="1", name="Movies", remote_paths=(folder,), kind="movies", **extra)


def _check(listing, *libraries, mappings=(), **config):
    libraries = libraries or (_movies(),)
    return file_check.check_files(FakeServer(listing), _config(*libraries, **config), list(mappings))


FILM = "Big Buck Bunny (2008)/Big Buck Bunny (2008).mkv"


def test_a_file_at_the_same_path_is_fine(container):
    local = container.add("/media/movies/" + FILM)

    result = _check({"1": [local]}, _movies(str(container.root / "media/movies")))

    assert result["files"] == [
        {
            "library_id": "1",
            "library": "Movies",
            "server_path": local,
            "local_path": local,
            "status": "ok",
            "reason": "",
            "title": "Big Buck Bunny (2008)",
            "size": 10,
        }
    ]
    assert result["suggested_mappings"] == []


class TestSuggestedMapping:
    @pytest.mark.parametrize(
        ("server_folder", "mount", "inside", "remote", "local"),
        [
            # The same tree under another name: one mapping for every library in it.
            ("/data/movies", "/media", "movies/", "/data", "/media"),
            # The library folder itself is the mount.
            ("/data/movies", "/films", "", "/data/movies", "/films"),
            # Unraid: the server has the library folder, this app has the share above it.
            ("/movies", "/media", "Media/Movies/", "/movies", "/media/Media/Movies"),
            ("D:\\Movies", "/media", "Movies/", "D:", "/media"),
            ("\\\\nas\\share\\Movies", "/media", "Movies/", "//nas/share", "/media"),
        ],
    )
    def test_it_finds_the_folder_and_maps_to_it(self, container, server_folder, mount, inside, remote, local):
        container.mount(mount, inside + FILM)
        separator = "\\" if "\\" in server_folder else "/"
        server_path = server_folder + separator + FILM.replace("/", separator)

        result = _check({"1": [server_path]}, _movies(server_folder))

        assert result["files"][0]["status"] == "not_found"
        mapping = {"remote_prefix": remote, "local_prefix": str(container.root) + local}
        assert result["suggested_mappings"] == [mapping]
        assert path_to_canonical_local(server_path, [mapping]) == f"{container.root}{mount}/{inside}{FILM}"

        again = _check({"1": [server_path]}, _movies(server_folder), mappings=[mapping])
        assert again["files"][0]["status"] == "ok"
        assert again["suggested_mappings"] == []

    def test_one_server_folder_spread_over_two_disks_needs_both_mappings(self, container):
        """Two rows with one server folder: jobs try each, so a file on the second disk is found too."""
        disks = [
            container.mount("/disk1", "movies/" + FILM),
            container.mount("/disk2", "tv/Show/Season 01/Show S01E01.mkv"),
        ]
        tv = Library(id="2", name="TV", remote_paths=("/data/tv",), kind="tvshows")
        listing = {"1": ["/data/movies/" + FILM], "2": ["/data/tv/Show/Season 01/Show S01E01.mkv"]}
        mappings = [{"remote_prefix": "/data", "local_prefix": disk} for disk in disks]

        first = _check(listing, _movies(), tv, mappings=mappings[:1])
        assert [row["status"] for row in first["files"]] == ["ok", "not_found"]
        assert first["suggested_mappings"] == mappings[1:]

        both = _check(listing, _movies(), tv, mappings=mappings)
        assert [(row["status"], row["local_path"]) for row in both["files"]] == [
            ("ok", f"{disks[0]}/movies/{FILM}"),
            ("ok", f"{disks[1]}/tv/Show/Season 01/Show S01E01.mkv"),
        ]
        assert both["suggested_mappings"] == []

    def test_two_libraries_in_one_tree_need_one_mapping(self, container):
        container.mount("/media", "movies/" + FILM, "tv/Show/Season 01/Show S01E01.mkv")
        tv = Library(id="2", name="TV", remote_paths=("/data/tv",), kind="tvshows")

        result = _check(
            {"1": ["/data/movies/" + FILM], "2": ["/data/tv/Show/Season 01/Show S01E01.mkv"]}, _movies(), tv
        )

        assert [m["remote_prefix"] for m in result["suggested_mappings"]] == ["/data"]

    def test_a_file_of_the_same_name_in_another_folder_is_not_a_match(self, container):
        """Everything below the library folder has to match, or an episode's name would pair two shows."""
        container.mount("/media", "tv/Other Show/Season 01/S01E01.mkv")
        tv = Library(id="2", name="TV", remote_paths=("/data/tv",), kind="tvshows")

        result = _check({"2": ["/data/tv/Show/Season 01/S01E01.mkv"]}, tv)

        assert result["suggested_mappings"] == []

    def test_a_copy_of_the_library_is_offered_beside_it(self, container):
        """Previews saved beside a backup never show, and only the user knows which of the two the server plays."""
        backup = container.mount("/backup", "movies/" + FILM)
        media = container.mount("/media", "movies/" + FILM)

        result = _check({"1": ["/data/movies/" + FILM]})

        assert result["suggested_mappings"] == [
            {"remote_prefix": "/data", "local_prefix": backup},
            {"remote_prefix": "/data", "local_prefix": media},
        ]

    def test_one_folder_mounted_twice_is_no_copy(self, container):
        media = container.mount("/media", "movies/" + FILM)
        twin = container.mount("/twin")
        os.rmdir(twin)
        os.symlink(media, twin)

        result = _check({"1": ["/data/movies/" + FILM]})

        assert [m["local_prefix"] for m in result["suggested_mappings"]] == [media]

    def test_a_folder_outside_the_media_root_is_not_offered(self, container, monkeypatch):
        monkeypatch.setattr(file_check, "MEDIA_ROOT", str(container.root / "media"))
        container.mount("/other", "movies/" + FILM)
        media = container.mount("/media", "movies/" + FILM)

        suggested = _check({"1": ["/data/movies/" + FILM]})["suggested_mappings"]
        assert suggested == [{"remote_prefix": "/data", "local_prefix": media}]

    def test_nothing_mounted_suggests_nothing(self, container):
        result = _check({"1": ["/data/movies/" + FILM]})

        assert result["files"][0]["status"] == "not_found"
        assert result["suggested_mappings"] == []

    def test_the_containers_own_folders_are_not_searched(self, container):
        container.mount("/scratch", "movies/" + FILM, fs="tmpfs")

        assert _check({"1": ["/data/movies/" + FILM]})["suggested_mappings"] == []

    def test_a_folder_full_of_titles_is_not_opened_one_by_one(self, container, monkeypatch):
        monkeypatch.setattr(file_check, "_MAX_SUBFOLDERS", 3)
        mount = container.mount("/media", *[f"movies/Film {i}/Film {i}.mkv" for i in range(5)])

        assert file_check._folders_to_search() == [mount, f"{mount}/movies"]

    def test_a_nas_recycle_bin_is_not_searched(self, container):
        mount = container.mount("/media", "#recycle/movies/" + FILM)

        assert file_check._folders_to_search() == [mount]

    def test_a_mounted_file_is_no_folder(self, container):
        container.mount("/media", "movies/a.mkv")
        file = container.mount("/media/movies/a.mkv.d")
        os.rmdir(file)
        Path(file).write_text("nameserver 1.1.1.1")

        assert file_check._folders_to_search() == [str(container.root / "media"), str(container.root / "media/movies")]


class TestStalledShare:
    """A network share that has stopped answering blocks whoever reads it, for as long as it is away."""

    @pytest.fixture
    def stalled(self, monkeypatch):
        """Makes every read of one folder hang until the test is over."""
        monkeypatch.setattr(file_check, "_DISK_BUDGET_S", 0.3)
        over = threading.Event()

        def stall(name, folder):
            real = getattr(file_check, name)

            def read(paths, *args):
                if folder in str(paths) and not over.wait(20):
                    raise AssertionError(f"the check waited for {folder}")
                return real(paths, *args)

            monkeypatch.setattr(file_check, name, read)

        yield stall
        over.set()

    def test_its_library_says_so_and_the_others_are_checked(self, container, stalled):
        here, away = container.add("/media/a.mkv"), container.add("/nas/b.mkv")
        stalled("first_file_within", str(container.root / "nas"))
        tv = Library(id="2", name="TV", remote_paths=(str(container.root / "nas"),), kind="tvshows")

        rows = _check({"1": [here], "2": [away]}, _movies(str(container.root / "media")), tv)["files"]

        assert [(row["library"], row["status"], row["local_path"]) for row in rows] == [
            ("Movies", "ok", here),
            ("TV", "unreadable", away),
        ]
        assert rows[1]["reason"] == (
            f"{away} didn't answer within 0.3 seconds. Check the disk or network share it is on."
        )

    def test_a_mapping_is_still_found_in_the_other_folders(self, container, stalled):
        stalled("_folders_by_depth", container.mount("/nas"))
        media = container.mount("/media", "movies/" + FILM)

        result = _check({"1": ["/data/movies/" + FILM]})

        assert result["suggested_mappings"] == [{"remote_prefix": "/data", "local_prefix": media}]


class TestSaving:
    @pytest.fixture
    def film(self, container):
        return container.add("/media/movies/" + FILM)

    def _status(self, film, **config):
        [row] = _check({"1": [film]}, _movies(str(Path(film).parents[1])), **config)["files"]
        return row

    @pytest.fixture
    def read_only(self, film, monkeypatch):
        real = os.access
        monkeypatch.setattr(os, "access", lambda path, mode: mode != os.W_OK and real(path, mode))

    @pytest.mark.parametrize("server_type", [ServerType.EMBY, ServerType.JELLYFIN])
    def test_a_folder_it_cant_write_to_is_said_when_previews_go_beside_the_video(self, film, read_only, server_type):
        row = self._status(film, type=server_type)

        assert row["status"] == "read_only"
        assert str(Path(film).parent) in row["reason"]
        assert "PUID" in row["reason"]

    @pytest.mark.parametrize(
        ("server_type", "output"),
        [(ServerType.PLEX, {}), (ServerType.JELLYFIN, {"save_with_media": False})],
    )
    def test_it_doesnt_matter_when_previews_go_to_the_servers_own_folder(self, film, read_only, server_type, output):
        assert self._status(film, type=server_type, output=output)["status"] == "ok"

    @pytest.mark.parametrize(
        ("server_type", "output", "beside"),
        [
            (ServerType.EMBY, {}, True),
            (ServerType.JELLYFIN, {}, True),
            (ServerType.JELLYFIN, {"save_with_media": False}, False),
            (ServerType.PLEX, {}, False),
        ],
    )
    def test_it_says_whether_previews_go_beside_the_video(self, film, server_type, output, beside):
        answer = _check({"1": [film]}, type=server_type, output=output)

        assert answer["saves_beside_the_video"] is beside

    def test_a_read_only_mount_is_named_as_the_reason(self, film, read_only, monkeypatch):
        monkeypatch.setattr(file_check, "mount_type_and_read_only", lambda path: ("ext4", True))

        assert ":ro" in self._status(film)["reason"]

    def test_a_file_it_cant_read_is_said(self, film, monkeypatch):
        monkeypatch.setattr(os, "access", lambda path, mode: False)

        row = self._status(film)

        assert row["status"] == "unreadable"
        assert "PUID" in row["reason"]

    def test_checking_writes_nothing(self, film):
        before = sorted(Path(film).parent.iterdir())

        self._status(film)

        assert sorted(Path(film).parent.iterdir()) == before


class TestWhichFiles:
    def test_the_smallest_of_the_first_three_is_the_one_to_try(self, container):
        paths = [
            container.add(f"/media/{name}.mkv", size) for name, size in [("a", 30), ("b", 20), ("c", 40), ("d", 1)]
        ]
        server = FakeServer({"1": paths})

        result = file_check.check_files(server, _config(_movies(str(container.root / "media"))), [])

        assert result["files"][0]["title"] == "b"
        assert server.read == 3

    def test_one_that_was_deleted_since_the_last_scan_doesnt_fail_the_library(self, container):
        there = container.add("/media/b.mkv")
        gone = str(container.root / "media/a.mkv")

        result = _check({"1": [gone, there]}, _movies(str(container.root / "media")))

        assert [(row["status"], row["local_path"]) for row in result["files"]] == [("ok", there)]

    def test_every_folder_of_a_library_is_checked(self, container):
        here = container.add("/media/a.mkv")
        library = Library(id="1", name="Movies", remote_paths=(str(container.root / "media"), "/uhd"), kind="movies")

        result = _check({"1": [here] * 5 + ["/uhd/b.mkv"]}, library)

        assert [row["status"] for row in result["files"]] == ["ok", "not_found"]

    @pytest.mark.parametrize(
        ("second", "found"),
        [
            pytest.param("/media/old", [], id="here"),
            pytest.param("/uhd", [("not_found", "/uhd", "/uhd")], id="not-here"),
        ],
    )
    def test_a_folder_with_none_of_the_first_files_is_looked_for_itself(self, container, second, found):
        """A big library lists its first folder's films first, so the second one's are never seen here."""
        here = container.add("/media/new/a.mkv")
        container.add("/media/old/z.mkv")
        folder = str(container.root) + second if found == [] else second
        library = Library(
            id="1", name="Movies", remote_paths=(str(container.root / "media/new"), folder), kind="movies"
        )

        result = _check({"1": [here] * 300}, library)

        rows = [(row["status"], row["server_path"], row["local_path"]) for row in result["files"]]
        assert rows == [("ok", here, here), *found]
        assert result["suggested_mappings"] == []

    @pytest.mark.parametrize(
        ("server_type", "statuses"), [(ServerType.EMBY, ["ok", "read_only"]), (ServerType.PLEX, ["ok"])]
    )
    def test_such_a_folder_on_a_read_only_mount_is_said_when_previews_go_beside_the_video(
        self, container, monkeypatch, server_type, statuses
    ):
        here, old = container.add("/media/a.mkv"), container.mount("/old")
        monkeypatch.setattr(file_check, "mount_type_and_read_only", lambda path: ("ext4", path == old))
        library = Library(id="1", name="Movies", remote_paths=(str(container.root / "media"), old), kind="movies")

        result = _check({"1": [here]}, library, type=server_type)

        assert [row["status"] for row in result["files"]] == statuses

    def test_folders_say_nothing_when_the_server_names_its_files_another_way(self, container):
        here = container.add("/media/a.mkv")

        result = _check({"1": [here]}, _movies("//nas/films"))

        assert [row["status"] for row in result["files"]] == ["ok"]

    def test_a_library_that_is_off_is_not_asked_about(self, container):
        server = FakeServer({"1": ["/data/movies/a.mkv"]})

        result = file_check.check_files(server, _config(_movies(enabled=False)), [])

        assert result["files"] == []
        assert server.read == 0

    def test_an_empty_library_and_one_that_cant_be_listed_are_said(self, container):
        tv = Library(id="2", name="TV", remote_paths=("/data/tv",), kind="tvshows")

        result = _check({"1": [], "2": RuntimeError("HTTP 500")}, _movies(), tv)

        assert [(row["library"], row["status"]) for row in result["files"]] == [("Movies", "empty"), ("TV", "unlisted")]
        assert "HTTP 500" in result["files"][1]["reason"]

    def test_the_rows_keep_the_order_of_the_libraries(self, container):
        here = container.add("/media/a.mkv")
        tv = Library(id="2", name="TV", remote_paths=(str(container.root / "media"),), kind="tvshows")

        result = _check({"1": [], "2": [here]}, _movies(), tv)

        assert [(row["library"], row["status"]) for row in result["files"]] == [("Movies", "empty"), ("TV", "ok")]
