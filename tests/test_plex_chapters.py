"""Chapter registration proves identity, source, complete images and transaction boundaries."""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PIL import Image

from media_preview_generator.markers.publishers import plex_chapters, plex_db
from media_preview_generator.markers.publishers.base import Capability, CapabilityReport, DatabaseBusyError
from media_preview_generator.markers.publishers.plex_chapters import (
    ChapterCode,
    ChapterError,
    LocalChapters,
    _remote,
    chapter_images_folder,
    chapter_url,
    is_our_chapter_url,
    target_from_json,
    target_to_json,
    verify_chapters,
)
from media_preview_generator.markers.publishers.plex_remote import AgentClient, error_from_json, error_to_json
from media_preview_generator.markers.settings import ServerMarkersSettings
from media_preview_generator.processing.chapters import _failure

VERSION = "1.43.4.10903-e5521bd8c"
MACHINE = "synthetic-server"
HASH = "a" * 40
SOURCE = "/media/synthetic.mkv"


@pytest.fixture
def backend(tmp_path, monkeypatch):
    """Actual SQLite and image files; only the external Plex lock holder is simulated."""
    folder = tmp_path / "Plex Media Server"
    db = Path(plex_db.plex_db_path(str(folder)))
    db.parent.mkdir(parents=True)
    (folder / "Preferences.xml").write_text(f'<Preferences ProcessedMachineIdentifier="{MACHINE}"/>')
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE tags(id INTEGER PRIMARY KEY,tag_type INTEGER);
            CREATE TABLE taggings(id INTEGER PRIMARY KEY,metadata_item_id INTEGER,tag_id INTEGER,
                "index" INTEGER,time_offset INTEGER,end_time_offset INTEGER,thumb_url TEXT,extra_data TEXT);
            CREATE TABLE media_items(id INTEGER PRIMARY KEY,metadata_item_id INTEGER,deleted_at INTEGER,proxy_type INTEGER,duration INTEGER);
            CREATE TABLE media_streams(id INTEGER PRIMARY KEY,media_part_id INTEGER,stream_type_id INTEGER);
            CREATE TABLE media_parts(id INTEGER PRIMARY KEY,media_item_id INTEGER,file TEXT,hash TEXT,size INTEGER,
                updated_at INTEGER,deleted_at INTEGER,extra_data TEXT);
            INSERT INTO tags VALUES(9,9);
            INSERT INTO tags VALUES(12,12);
            INSERT INTO media_items VALUES(10,1,NULL,NULL,NULL);
            INSERT INTO taggings VALUES(1,1,9,1,0,10000,'','chapter data');
            INSERT INTO taggings VALUES(2,1,9,2,10000,20000,'','chapter data');
            INSERT INTO taggings VALUES(3,1,12,0,500,5000,'','marker data');
        """)
        conn.execute(
            "INSERT INTO media_parts(id,media_item_id,file,hash,size,updated_at,deleted_at) VALUES(20,10,?,?,65536,100,NULL)",
            (SOURCE, HASH),
        )
        conn.commit()
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text("36 25 0:32 / / rw,relatime - ext4 /dev/sda1 rw\n")
    monkeypatch.setattr(plex_db, "shm_lock_held_elsewhere", lambda *_a, **_k: True)
    return LocalChapters(str(folder), mountinfo_path=str(mountinfo))


def read(backend):
    return backend.read(SOURCE, MACHINE, VERSION, deadline=time.monotonic() + 3)


def images(backend):
    folder = backend.folder / "Media" / "localhost" / HASH[0] / f"{HASH[1:]}.bundle" / "Contents" / "Chapters"
    folder.mkdir(parents=True, exist_ok=True)
    revisions = {}
    for index, color in [(1, "red"), (2, "blue")]:
        path = folder / f"chapter{index}.jpg"
        Image.new("RGB", (32, 18), color).save(path, "JPEG")
        revisions[index] = hashlib.sha256(path.read_bytes()).hexdigest()
    return folder, revisions


def rows(backend):
    with contextlib.closing(sqlite3.connect(plex_db.plex_db_path(str(backend.folder)), isolation_level=None)) as conn:
        return conn.execute("SELECT * FROM taggings ORDER BY id").fetchall()


def mutate(backend, sql, args=()):
    with contextlib.closing(sqlite3.connect(plex_db.plex_db_path(str(backend.folder)), isolation_level=None)) as conn:
        conn.execute(sql, args)


def test_a_part_is_analysed_only_with_a_duration_and_audio_or_video_streams(backend):
    assert read(backend).analysed is False
    mutate(backend, "UPDATE media_items SET duration=5000 WHERE id=10")
    assert read(backend).analysed is False
    mutate(backend, "INSERT INTO media_streams VALUES(1,20,3)")
    assert read(backend).analysed is False
    mutate(backend, "INSERT INTO media_streams VALUES(2,20,2)")
    assert read(backend).analysed is True


def test_register_changes_only_existing_chapter_thumb_urls_and_is_idempotent(backend):
    target = read(backend)
    before = rows(backend)
    _, revisions = images(backend)
    backend.register(target, revisions, VERSION, deadline=time.monotonic() + 3)
    after = rows(backend)
    for old, new in zip(before, after, strict=True):
        assert old[:6] == new[:6] and old[7:] == new[7:]
    assert after[0][6] == chapter_url(10, 1, revisions[1])
    assert after[1][6] == chapter_url(10, 2, revisions[2])
    assert before[2] == after[2]
    backend.register(read(backend), revisions, VERSION, deadline=time.monotonic() + 3)
    assert rows(backend) == after


def test_a_busy_lock_check_stays_a_busy_database(backend, monkeypatch):
    """A passing lock is worth another try; as an ordinary refusal it reads like a folder to fix."""
    busy = "Another task is still using this Plex database; trying again on the next job"

    def gave_up(*_a, **_kw):
        raise DatabaseBusyError(busy, state=Capability.UNREACHABLE)

    monkeypatch.setattr(plex_db, "shm_lock_held_elsewhere", gave_up)
    with pytest.raises(DatabaseBusyError) as caught:
        read(backend)
    assert (str(caught.value), caught.value.state) == (busy, Capability.UNREACHABLE)
    report = backend.capability(MACHINE, VERSION, deadline=time.monotonic() + 3)
    assert (report.state, report.message, report.details) == (Capability.UNREACHABLE, busy, {"db_busy": True})


@pytest.mark.parametrize(
    "change, reason",
    [
        (
            "UPDATE taggings SET end_time_offset=9999 WHERE id=2",
            "Invalid chapter timing for chapter 2: start 10000ms, end 9999ms",
        ),
        (
            "UPDATE taggings SET time_offset=11000, end_time_offset=12000 WHERE id=1",
            "chapter 1 starts at 11000ms but chapter 2 starts at 10000ms",
        ),
    ],
)
def test_invalid_chapter_metadata_explains_the_exact_timing_without_writes(backend, change, reason):
    mutate(backend, change)
    before = rows(backend)

    with pytest.raises(ChapterError) as caught:
        read(backend)

    assert caught.value.code == "unsupported"
    assert reason in str(caught.value)
    assert rows(backend) == before


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE taggings SET end_time_offset=0 WHERE id=1",
        "UPDATE taggings SET end_time_offset=10000 WHERE id=2",
        "UPDATE taggings SET end_time_offset=15000 WHERE id=1",
        "UPDATE taggings SET time_offset=0 WHERE id=2",
    ],
)
def test_rounded_or_overlapping_chapters_register_images_without_changing_timing(backend, change):
    mutate(backend, change)
    target = read(backend)
    before = rows(backend)
    _, revisions = images(backend)

    backend.register(target, revisions, VERSION, deadline=time.monotonic() + 3)

    after = rows(backend)
    for old, new in zip(before, after, strict=True):
        assert old[:6] == new[:6] and old[7:] == new[7:]
    assert after[0][6] == chapter_url(10, 1, revisions[1])
    assert after[1][6] == chapter_url(10, 2, revisions[2])


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE media_parts SET hash='bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'",
        "UPDATE media_parts SET size=65537",
        "UPDATE media_parts SET updated_at=101",
        "UPDATE taggings SET time_offset=1 WHERE id=1",
        "UPDATE taggings SET thumb_url='/other' WHERE id=1",
        "DELETE FROM taggings WHERE id=2",
    ],
)
def test_changed_snapshot_is_refused_without_any_writes(backend, change):
    target = read(backend)
    _, revisions = images(backend)
    mutate(backend, change)
    before = rows(backend)
    with pytest.raises(ChapterError, match="changed") as caught:
        backend.register(target, revisions, VERSION, deadline=time.monotonic() + 3)
    assert caught.value.code == "source_changed"
    assert rows(backend) == before


@pytest.mark.parametrize("bad_image", ["missing", "wrong_hash", "truncated", "tail_truncated", "png", "symlink"])
def test_every_image_must_be_valid_before_first_write(backend, tmp_path, bad_image):
    target = read(backend)
    folder, revisions = images(backend)
    path = folder / "chapter2.jpg"
    if bad_image == "missing":
        path.unlink()
    elif bad_image == "wrong_hash":
        revisions[2] = "0" * 64
    elif bad_image == "truncated":
        path.write_bytes(b"\xff\xd8broken")
        revisions[2] = hashlib.sha256(path.read_bytes()).hexdigest()
    elif bad_image == "tail_truncated":
        path.write_bytes(path.read_bytes()[:-20])
        revisions[2] = hashlib.sha256(path.read_bytes()).hexdigest()
    elif bad_image == "png":
        Image.new("RGB", (32, 18)).save(path, "PNG")
        revisions[2] = hashlib.sha256(path.read_bytes()).hexdigest()
    else:
        outside = tmp_path / "outside.jpg"
        path.rename(outside)
        path.symlink_to(outside)
    before = rows(backend)
    with pytest.raises(ChapterError):
        backend.register(target, revisions, VERSION, deadline=time.monotonic() + 3)
    assert rows(backend) == before


@pytest.mark.parametrize(
    "limit, size, message",
    [
        pytest.param("bytes", None, "is over the size limit", id="one-byte-over"),
        pytest.param("width", (8193, 1), "isn't a JPEG this app can read", id="too-wide"),
        pytest.param("height", (1, 8193), "isn't a JPEG this app can read", id="too-tall"),
        pytest.param("pixels", (4001, 4000), "isn't a JPEG this app can read", id="too-many-pixels"),
    ],
)
def test_an_oversized_image_is_never_registered(backend, monkeypatch, limit, size, message):
    target = read(backend)
    folder, revisions = images(backend)
    path = folder / "chapter2.jpg"
    if limit == "bytes":
        largest = max(len((folder / f"chapter{index}.jpg").read_bytes()) for index in revisions)
        monkeypatch.setattr(plex_chapters, "MAX_JPEG_BYTES", largest)
        data = path.read_bytes()
        path.write_bytes(data + b"\0" * (largest + 1 - len(data)))  # a JPEG decoder ignores trailing bytes
    else:
        Image.new("RGB", size).save(path, "JPEG")
    revisions[2] = hashlib.sha256(path.read_bytes()).hexdigest()
    before = rows(backend)

    with pytest.raises(ChapterError, match=message) as caught:
        backend.register(target, revisions, VERSION, deadline=time.monotonic() + 30)

    assert caught.value.code == ChapterCode.REGISTRATION
    assert rows(backend) == before


def test_plex_media_symlink_can_target_a_separate_mounted_disk(backend, tmp_path):
    target = read(backend)
    _, revisions = images(backend)
    relocated = tmp_path / "bulk-plex-media"
    (backend.folder / "Media").rename(relocated)
    (backend.folder / "Media").symlink_to(relocated, target_is_directory=True)

    assert backend.capability(MACHINE, VERSION, deadline=time.monotonic() + 3).ready
    backend.register(target, revisions, VERSION, deadline=time.monotonic() + 3)
    assert rows(backend)[0][6] == chapter_url(10, 1, revisions[1])


def test_nested_chapter_directory_cannot_escape_relocated_media_root(backend, tmp_path):
    target = read(backend)
    folder, revisions = images(backend)
    relocated = tmp_path / "bulk-plex-media"
    (backend.folder / "Media").rename(relocated)
    (backend.folder / "Media").symlink_to(relocated, target_is_directory=True)
    outside = tmp_path / "outside-chapters"
    folder.rename(outside)
    folder.symlink_to(outside, target_is_directory=True)
    before = rows(backend)

    with pytest.raises(ChapterError, match="leads outside Plex's Media folder"):
        backend.register(target, revisions, VERSION, deadline=time.monotonic() + 3)
    assert rows(backend) == before


class TestImageRefusalsNameTheCheck:
    """A refused chapter image says which check failed; one message for all four hid the cause (#451)."""

    def test_replaced_image_says_plex_replaced_it_or_the_folder_differs(self, backend):
        target = read(backend)
        folder, revisions = images(backend)
        Image.new("RGB", (32, 18), "green").save(folder / "chapter1.jpg", "JPEG")
        before = rows(backend)

        with pytest.raises(ChapterError, match="isn't the image the app wrote") as raised:
            backend.register(target, revisions, VERSION, deadline=time.monotonic() + 3)
        assert "Generate chapter thumbnails" in str(raised.value)
        assert rows(backend) == before

    def test_unreadable_image_says_permission_denied(self, backend, monkeypatch):
        target = read(backend)
        _folder, revisions = images(backend)
        real_open = Path.open

        def deny(self, *args, **kwargs):
            if self.name == "chapter1.jpg":
                raise PermissionError(13, "Permission denied")
            return real_open(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", deny)
        with pytest.raises(ChapterError, match="can't read chapter 1 image .*permission denied"):
            backend.register(target, revisions, VERSION, deadline=time.monotonic() + 3)

    def test_non_jpeg_with_matching_hash_says_not_a_jpeg(self, backend):
        target = read(backend)
        folder, revisions = images(backend)
        Image.new("RGB", (32, 18), "red").save(folder / "chapter1.jpg", "PNG")
        revisions[1] = hashlib.sha256((folder / "chapter1.jpg").read_bytes()).hexdigest()

        with pytest.raises(ChapterError, match="isn't a JPEG this app can read"):
            backend.register(target, revisions, VERSION, deadline=time.monotonic() + 3)


def test_readiness_explains_missing_media_symlink_mount(backend, tmp_path):
    (backend.folder / "Media").symlink_to(tmp_path / "unmounted-media", target_is_directory=True)
    report = backend.capability(MACHINE, VERSION, deadline=time.monotonic() + 3)
    assert report.state == Capability.MISCONFIGURED
    assert "Mount its target" in report.message


def pv_chapters(*starts, as_dict=False):
    """A part's extra_data as Plex writes it: pv:chapters is itself a JSON string."""
    chapter = [{"name": f"c{n}", "start": start, "end": start + 1.0} for n, start in enumerate(starts)]
    if not chapter:
        inner = {"Chapters": {}}
    else:
        inner = {"Chapters": {"Chapter": chapter[0] if as_dict else chapter}}
    return json.dumps({"pv:chapters": json.dumps(inner)})


OWN_CHAPTERS = pv_chapters(0.0, 10.004)


def add_second_version(backend, *, first=OWN_CHAPTERS, second=None):
    """Version 10 (the fixture's) gets ``first`` as its own chapters; version 11 gets ``second``."""
    mutate(backend, "UPDATE media_parts SET extra_data=? WHERE id=20", (first,))
    mutate(backend, "INSERT INTO media_items VALUES(11,1,NULL,NULL,NULL)")
    mutate(
        backend,
        "INSERT INTO media_parts(id,media_item_id,file,hash,size,updated_at,deleted_at,extra_data) "
        "VALUES(21,11,'/media/version2.mkv',?,65536,100,NULL,?)",
        ("b" * 40, second),
    )


def test_version_split_into_multiple_files_is_unsupported_source(backend):
    mutate(
        backend,
        "INSERT INTO media_parts(id,media_item_id,file,hash,size,updated_at,deleted_at) "
        "VALUES(21,10,'/media/part2.mkv','bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',65536,100,NULL)",
    )
    with pytest.raises(ChapterError, match="split into multiple files") as caught:
        read(backend)
    assert caught.value.code == "unsupported_source"


def test_a_file_in_two_items_needs_the_item_named_and_each_reads_its_own_chapters(backend):
    """One file in two Plex libraries, or a double episode: two items, each with its own chapter rows (#420)."""
    mutate(backend, "INSERT INTO media_items VALUES(11,7,NULL,NULL,NULL)")
    mutate(
        backend,
        "INSERT INTO media_parts(id,media_item_id,file,hash,size,updated_at,deleted_at) VALUES(21,11,?,?,65536,100,NULL)",
        (SOURCE, HASH),
    )
    mutate(backend, "INSERT INTO taggings VALUES(4,7,9,1,0,10000,'','chapter data')")

    with pytest.raises(ChapterError) as caught:
        read(backend)
    assert caught.value.code == "several_items"
    first = backend.read(SOURCE, MACHINE, VERSION, item_id_hint=1, deadline=time.monotonic() + 3)
    second = backend.read(SOURCE, MACHINE, VERSION, item_id_hint=7, deadline=time.monotonic() + 3)
    assert (first.rating_key, first.media_id, [c.row_id for c in first.chapters]) == (1, 10, [1, 2])
    assert (second.rating_key, second.media_id, [c.row_id for c in second.chapters]) == (7, 11, [4])


def test_multi_version_without_chapters_is_no_chapters(backend):
    add_second_version(backend)
    mutate(backend, "DELETE FROM taggings")
    with pytest.raises(ChapterError) as caught:
        read(backend)
    assert caught.value.code == "no_chapters"


def test_multi_version_thumbs_from_other_live_version_is_other_version(backend):
    add_second_version(backend)
    mutate(backend, "UPDATE taggings SET thumb_url='/library/media/11/chapterImages/1?mpgChapter=x' WHERE id=1")
    with pytest.raises(ChapterError) as caught:
        read(backend)
    assert caught.value.code == "other_version"


def test_multi_version_with_empty_thumbs_and_matching_own_chapters_claims(backend):
    add_second_version(backend)
    target = read(backend)
    assert target.media_id == 10
    assert len(target.chapters) == 2


def test_multi_version_single_chapter_dict_form_matches(backend):
    mutate(backend, "DELETE FROM taggings WHERE id=2")
    add_second_version(backend, first=pv_chapters(0.0, as_dict=True))
    assert read(backend).media_id == 10


@pytest.mark.parametrize(
    "own",
    [
        pv_chapters(),
        pv_chapters(0.0, 20.0),
        pv_chapters(0.0, 10.0, 20.0),
        None,
        "not json",
        json.dumps({"pv:chapters": "not json"}),
        json.dumps({"pv:chapters": json.dumps({"Chapters": {"Chapter": [{"name": "x"}]}})}),
    ],
)
def test_multi_version_not_matching_shared_rows_is_other_version(backend, own):
    add_second_version(backend, first=own)
    with pytest.raises(ChapterError) as caught:
        read(backend)
    assert caught.value.code == "other_version"


def test_multi_version_thumbs_at_this_version_proceed_even_if_own_chapters_differ(backend):
    add_second_version(backend, first=pv_chapters(0.0, 99.0))
    mutate(backend, "UPDATE taggings SET thumb_url='/library/media/10/chapterImages/1?mpgChapter=x' WHERE id=1")
    assert read(backend).media_id == 10


def test_multi_version_thumbs_from_deleted_version_claims_when_chapters_match(backend):
    add_second_version(backend)
    mutate(backend, "INSERT INTO media_items VALUES(12,1,100,NULL,NULL)")
    mutate(backend, "UPDATE taggings SET thumb_url='/library/media/12/chapterImages/1?mpgChapter=x' WHERE id=1")
    assert read(backend).media_id == 10


def test_register_refuses_when_another_version_claimed_the_rows_meanwhile(backend):
    add_second_version(backend)
    target = read(backend)
    _folder, revisions = images(backend)
    mutate(backend, "UPDATE taggings SET thumb_url='/library/media/11/chapterImages/1?mpgChapter=x' WHERE id=1")
    mutate(backend, "UPDATE taggings SET thumb_url='/library/media/11/chapterImages/2?mpgChapter=x' WHERE id=2")
    before = rows(backend)
    with pytest.raises(ChapterError) as caught:
        backend.register(target, revisions, VERSION, deadline=time.monotonic() + 3)
    assert caught.value.code == "other_version"
    assert rows(backend) == before


@pytest.mark.parametrize("code", ["unsupported_source", "other_version", "no_chapters", "several_items"])
def test_new_codes_survive_the_agent_error_codec(code):
    rebuilt = error_from_json(error_to_json(ChapterError("refused", code=code)))
    assert isinstance(rebuilt, ChapterError) and rebuilt.code == code
    assert _failure(rebuilt).status == {"no_chapters": "none"}.get(code, "skipped")


def test_chapterless_is_distinct_from_unindexed_and_requires_no_marker_tag(backend):
    mutate(backend, "DELETE FROM taggings")
    mutate(backend, "DELETE FROM tags")
    assert read(backend).chapters == ()
    assert backend.capability(MACHINE, VERSION, deadline=time.monotonic() + 3).ready
    with pytest.raises(ChapterError) as caught:
        backend.read("/media/missing.mkv", MACHINE, VERSION, deadline=time.monotonic() + 3)
    assert caught.value.code == "pending_index"


@pytest.mark.parametrize(
    "machine,version",
    [
        ("", VERSION),
        ("other", VERSION),
        (MACHINE, "1.43.3.123"),
        (MACHINE, "1.42.9.1"),
        (MACHINE, "1.43.5"),
        (MACHINE, "1.43.6"),
        (MACHINE, "1.43.4.invalid"),
        (MACHINE, ""),
    ],
)
def test_unknown_identity_or_version_refuses_capability(backend, machine, version):
    assert not backend.capability(machine, version, deadline=time.monotonic() + 3).ready


@pytest.mark.parametrize(
    "version",
    ["1.43.4.10903-e5521bd8c", "1.43.5.11029-6bf8af3f0", "1.43.6.11212-fa660d0cd", "1.43.7.1", "1.44.0.12", "2.0.0.1"],
)
def test_supported_versions_are_ready(backend, version):
    assert backend.capability(MACHINE, version, deadline=time.monotonic() + 3).ready


@pytest.mark.parametrize(
    "xml",
    [
        f'<Preferences ProcessedMachineIdentifier="{MACHINE}">',
        f'<!DOCTYPE Preferences><Preferences ProcessedMachineIdentifier="{MACHINE}"/>',
        f'<!DOCTYPE Preferences [<!ENTITY machine "{MACHINE}">]><Preferences ProcessedMachineIdentifier="&machine;"/>',
        '<!DOCTYPE Preferences SYSTEM "file:///not-a-preferences-file">'
        f'<Preferences ProcessedMachineIdentifier="{MACHINE}"/>',
    ],
)
def test_malformed_xml_and_entity_declarations_cannot_establish_identity(backend, xml):
    (backend.folder / "Preferences.xml").write_text(xml)
    report = backend.capability(MACHINE, VERSION, deadline=time.monotonic() + 3)
    assert report.state == Capability.MISCONFIGURED
    assert "Cannot prove" in report.message


def test_delete_journal_and_unknown_triggers_refuse_writes(backend):
    mutate(backend, "PRAGMA journal_mode=DELETE")
    assert backend.capability(MACHINE, VERSION, deadline=time.monotonic() + 3).state == Capability.NEEDS_LOCAL_DB
    mutate(backend, "PRAGMA journal_mode=WAL")
    mutate(backend, "CREATE TRIGGER unexpected AFTER UPDATE ON taggings BEGIN SELECT 1; END")
    assert backend.capability(MACHINE, VERSION, deadline=time.monotonic() + 3).state == Capability.UNSUPPORTED_SCHEMA


@pytest.mark.parametrize(
    "key,value", [("rating_key", True), ("bundle_hash", "../escape"), ("source_size", -1), ("machine_identifier", "")]
)
def test_snapshot_wire_rejects_unsafe_values(backend, key, value):
    raw = target_to_json(read(backend))
    raw[key] = value
    with pytest.raises(ValueError):
        target_from_json(raw)


@pytest.mark.parametrize("size", [0, 1, 123, 65535, 65536])
def test_bundle_hash_matches_plex_small_file_boundary(backend, size):
    raw = target_to_json(read(backend))
    raw.update(source_size=size, bundle_hash=(str(size) if size < 65536 else "") + "a" * 40)
    target = target_from_json(raw)
    assert target.source_size == size
    assert target.bundle_hash == raw["bundle_hash"]


@pytest.mark.parametrize(
    "size,bundle_hash",
    [
        (123, "124" + "a" * 40),
        (123, "0123" + "a" * 40),
        (123, "a" * 40),
        (65536, "65536" + "a" * 40),
        (123, "123../" + "a" * 40),
    ],
)
def test_wrong_size_prefix_or_path_in_bundle_hash_is_refused(backend, size, bundle_hash):
    raw = target_to_json(read(backend))
    raw.update(source_size=size, bundle_hash=bundle_hash)
    with pytest.raises(ValueError):
        target_from_json(raw)


def test_error_retry_classification_roundtrips():
    error = error_from_json(error_to_json(ChapterError("changed", code="source_changed")))
    assert isinstance(error, ChapterError) and error.code == "source_changed"


@pytest.mark.parametrize("capabilities,machine", [([], MACHINE), (["chapters_v1"], "other")])
def test_remote_refuses_old_or_wrong_helper_before_sending_operation(capabilities, machine):
    class Client(AgentClient):
        name, url, version = "Plex box", "http://plex-host.lan:9494", "1.0.4"

        def __init__(self):
            self.capabilities = capabilities

        def describe(self):
            return "Plex box"

        def ping(self, *, timeout):
            assert timeout == 5
            return {"machine_identifier": machine}

        def post(self, *args, **kwargs):
            pytest.fail("An incompatible helper must never receive the operation")

    with pytest.raises(ChapterError):
        _remote(Client(), "register", MACHINE, VERSION, target={})


def test_a_node_that_cant_say_which_plex_it_is_beside_answers_for_itself():
    """It can't read Plex's Preferences.xml (another user than Plex's): its own checks say what it can't read or write,
    and it refuses every operation itself until it can prove which Plex it is beside."""
    sent = []

    class Client(AgentClient):
        capabilities = ["chapters_v1"]

        def __init__(self):
            pass

        def ping(self, *, timeout):
            return {"machine_identifier": ""}

        def post(self, path, body, **kwargs):
            sent.append(path)
            return {"capability": "chapters_v1", "report": {"state": "misconfigured", "message": "can't write"}}

    assert _remote(Client(), "check", MACHINE, VERSION)["report"]["message"] == "can't write"
    assert sent == ["/v1/chapters/check"]


class TestTheWriterNamesWhatItCantWriteBeforeWhichPlex:
    """Plex's Preferences.xml is mode 0600: a writer running as another user can't read the identity either."""

    CANT_WRITE = CapabilityReport(
        Capability.MISCONFIGURED, "The Plex database node (user 1001) can't write com.plexapp.plugins.library.db."
    )

    @pytest.fixture
    def wrong_user(self, backend, monkeypatch):
        monkeypatch.setattr(backend.database, "file_checks", lambda *, deadline: self.CANT_WRITE)
        return backend

    def test_an_unreadable_identity_reports_the_write_problem(self, backend, monkeypatch):
        target = read(backend)
        _, revisions = images(backend)
        before = rows(backend)
        monkeypatch.setattr(backend.database, "file_checks", lambda *, deadline: self.CANT_WRITE)
        monkeypatch.setattr(plex_chapters, "plex_machine_identifier", lambda folder: "")

        report = backend.capability(MACHINE, VERSION, deadline=time.monotonic() + 3)

        assert (report.state, report.message) == (self.CANT_WRITE.state, self.CANT_WRITE.message)
        with pytest.raises(ChapterError, match="can't write"):
            backend.register(target, revisions, VERSION, deadline=time.monotonic() + 3)
        assert rows(backend) == before

    def test_another_plexs_identity_still_comes_first(self, wrong_user, monkeypatch):
        monkeypatch.setattr(plex_chapters, "plex_machine_identifier", lambda folder: "another-plex")
        report = wrong_user.capability(MACHINE, VERSION, deadline=time.monotonic() + 3)
        assert report.message == "Cannot prove this database belongs to the connected Plex server"

    def test_an_unreadable_identity_on_a_writable_database_is_still_refused(self, backend, monkeypatch):
        monkeypatch.setattr(plex_chapters, "plex_machine_identifier", lambda folder: "")
        report = backend.capability(MACHINE, VERSION, deadline=time.monotonic() + 3)
        assert report.message == "Cannot prove this database belongs to the connected Plex server"


@pytest.mark.parametrize(
    "agent_version,pms_version,refused",
    [
        ("1.1.1", "1.43.5.11029-6bf8af3f0", True),
        ("1.1.2", "1.43.5.11029-6bf8af3f0", False),
        ("1.1.1", VERSION, False),
        ("1.2.0", "1.43.6.11212-fa660d0cd", True),
        ("1.2.1", "1.43.6.11212-fa660d0cd", False),
        ("1.2.0", "1.44.0.12-abc", True),
        ("1.2.1", "1.44.0.12-abc", True),
        ("1.2.2", "1.44.0.12-abc", False),
    ],
)
def test_remote_names_the_node_update_a_newer_plex_needs(agent_version, pms_version, refused):
    sent = []

    class Client(AgentClient):
        capabilities = ["chapters_v1"]
        version = agent_version

        def __init__(self):
            pass

        def describe(self):
            return "Plex box"

        def ping(self, *, timeout):
            return {"machine_identifier": MACHINE}

        def post(self, path, body, timeout, **_kwargs):
            sent.append(body["pms_version"])
            return {"capability": "chapters_v1"}

    if refused:
        release = ".".join(pms_version.split(".")[:3])
        needed = {"1.43.5": "1.1.2", "1.43.6": "1.2.1"}.get(release, "1.2.2")
        with pytest.raises(ChapterError, match=f"for Plex {release} need version {needed} or newer") as caught:
            _remote(Client(), "check", MACHINE, pms_version)
        assert caught.value.state is Capability.PLUGIN_OUTDATED
        assert sent == []
    else:
        _remote(Client(), "check", MACHINE, pms_version)
        assert sent == [pms_version]


def test_second_update_failure_rolls_back_the_first(backend, monkeypatch):
    target = read(backend)
    _, revisions = images(backend)
    before = rows(backend)
    original = backend.database._connect

    class FailSecondUpdate:
        def __init__(self, connection):
            self.connection = connection
            self.updates = 0

        def __getattr__(self, name):
            return getattr(self.connection, name)

        def execute(self, sql, *args):
            if sql.startswith("UPDATE taggings"):
                self.updates += 1
                if self.updates == 2:
                    raise sqlite3.OperationalError("injected write failure")
            return self.connection.execute(sql, *args)

    monkeypatch.setattr(backend.database, "_connect", lambda **kwargs: FailSecondUpdate(original(**kwargs)))
    from media_preview_generator.markers.publishers.base import PublishError

    with pytest.raises(PublishError):
        backend.register(target, revisions, VERSION, deadline=time.monotonic() + 3)
    assert rows(backend) == before


def test_expired_deadline_during_updates_rolls_back(backend, monkeypatch):
    target = read(backend)
    _, revisions = images(backend)
    before = rows(backend)
    calls = []

    def expires(deadline):
        calls.append(deadline)
        if len(calls) == 4:  # two JPEG checks, then the first and second updates
            raise ChapterError("Timed out", code="registration")

    monkeypatch.setattr(backend, "_within_deadline", expires)
    with pytest.raises(ChapterError, match="Timed out"):
        backend.register(target, revisions, VERSION, deadline=time.monotonic() + 3)
    assert len(calls) == 4
    assert rows(backend) == before


def test_expired_image_validation_does_not_read_files(backend):
    with pytest.raises(ChapterError, match="Timed out"):
        backend._images(read(backend), {1: "a" * 64, 2: "b" * 64}, deadline=time.monotonic() - 1)


def test_images_are_decoded_before_plexs_write_lock_is_taken(backend, monkeypatch):
    target = read(backend)
    _, revisions = images(backend)
    order = []
    real_images, real_begin = backend._images, backend.database._begin_write
    monkeypatch.setattr(backend, "_images", lambda *a, **k: order.append("images") or real_images(*a, **k))
    monkeypatch.setattr(backend.database, "_begin_write", lambda *a, **k: order.append("begin") or real_begin(*a, **k))

    backend.register(target, revisions, VERSION, deadline=time.monotonic() + 3)

    assert order == ["images", "begin"]


def test_an_image_replaced_after_validation_is_refused_inside_the_transaction(backend, monkeypatch):
    target = read(backend)
    folder, revisions = images(backend)
    before = rows(backend)
    real_begin = backend.database._begin_write

    def replaced_after_validation(*args, **kwargs):
        (folder / "chapter1.jpg").write_bytes((folder / "chapter1.jpg").read_bytes() + b"\0")
        return real_begin(*args, **kwargs)

    monkeypatch.setattr(backend.database, "_begin_write", replaced_after_validation)

    with pytest.raises(ChapterError, match="Chapter 1 image"):
        backend.register(target, revisions, VERSION, deadline=time.monotonic() + 3)
    assert rows(backend) == before


def _role_client(backend, monkeypatch):
    """The Plex database role on a bare node app, serving ``backend``'s chapters."""
    from flask import Flask

    from media_preview_generator.nodes.server import plex_db as plex_db_role

    monkeypatch.setattr(plex_db_role, "LocalChapters", lambda *_a, **_kw: backend)
    app = Flask(__name__)
    plex_db_role.register_plex_db(app, plex_config_dir=str(backend.folder), key="synthetic-key")
    return app.test_client()


def test_agent_typed_requests_and_auth(backend, monkeypatch):
    client = _role_client(backend, monkeypatch)
    headers = {"Authorization": "Bearer synthetic-key", "X-Marker-Agent-Protocol": "1"}
    body = {"machine_identifier": MACHINE, "pms_version": VERSION, "deadline_s": 3, "source_path": SOURCE}
    assert client.post("/v1/chapters/read", json=body).status_code == 401
    response = client.post("/v1/chapters/read", json=body, headers=headers)
    assert response.status_code == 200
    assert "chapters_v1" in response.json["agent"]["capabilities"]
    snapshot = response.json["result"]["target"]
    _, revisions = images(backend)
    body.update(target=snapshot, revisions=[{"index": i, "sha256": sha} for i, sha in revisions.items()])
    assert client.post("/v1/chapters/register", json=body, headers=headers).status_code == 200
    assert client.post("/v1/chapters/register", json=body, headers=headers).status_code == 409
    body["revisions"][1]["index"] = body["revisions"][0]["index"]
    assert client.post("/v1/chapters/register", json=body, headers=headers).status_code == 400


def test_a_snapshot_from_an_app_without_the_analysed_field_registers_through_the_role(backend, monkeypatch):
    """5.1.0's snapshot has no ``analysed``: a node beside an analysed part must not read that as a changed source."""
    mutate(backend, "UPDATE media_items SET duration=5000 WHERE id=10")
    mutate(backend, "INSERT INTO media_streams VALUES(1,20,2)")
    target = read(backend)
    assert target.analysed is True
    client = _role_client(backend, monkeypatch)
    headers = {"Authorization": "Bearer synthetic-key", "X-Marker-Agent-Protocol": "1"}
    snapshot = target_to_json(target)
    del snapshot["analysed"]
    _, revisions = images(backend)
    before = rows(backend)

    response = client.post(
        "/v1/chapters/register",
        json={
            "machine_identifier": MACHINE,
            "pms_version": VERSION,
            "deadline_s": 3,
            "target": snapshot,
            "revisions": [{"index": i, "sha256": sha} for i, sha in revisions.items()],
        },
        headers=headers,
    )

    assert response.status_code == 200, response.json
    assert response.json["result"]["registered"] is True
    assert rows(backend) != before


def test_register_subset_updates_only_revised_chapters(backend):
    target = read(backend)
    _, revisions = images(backend)
    before = rows(backend)
    backend.register(target, {1: revisions[1]}, VERSION, deadline=time.monotonic() + 3)
    after = rows(backend)
    assert after[0][6] == chapter_url(10, 1, revisions[1])
    assert after[1:] == before[1:]


@pytest.mark.parametrize("revisions", [{}, {3: "a" * 64}, {1: "a" * 64, 7: "b" * 64}])
def test_register_rejects_empty_or_unknown_chapter_indexes(backend, revisions):
    target = read(backend)
    images(backend)
    before = rows(backend)
    with pytest.raises(ChapterError) as caught:
        backend.register(target, revisions, VERSION, deadline=time.monotonic() + 3)
    assert caught.value.code == "registration"
    assert rows(backend) == before


def _plex_answering(observed):
    from xml.etree import ElementTree

    plex = MagicMock()
    chapters = "".join(f'<Chapter index="{i}" thumb="{thumb}"/>' for i, thumb in observed.items())
    plex.query.side_effect = lambda path: (
        {"machineIdentifier": MACHINE} if path == "/identity" else ElementTree.fromstring(f"<R>{chapters}</R>")
    )
    return SimpleNamespace(_connect=lambda: plex)


def test_verify_checks_only_the_revised_chapters(backend):
    target = read(backend)
    _, revisions = images(backend)
    only_first = {1: revisions[1]}
    server = _plex_answering({1: chapter_url(10, 1, revisions[1]), 2: ""})
    verify_chapters(server, target, only_first)
    with pytest.raises(ChapterError):
        verify_chapters(_plex_answering({1: "", 2: chapter_url(10, 2, revisions[2])}), target, only_first)


def test_register_clears_only_our_own_stale_reference_for_chapters_without_an_image(backend):
    target_before = read(backend)
    _, revisions = images(backend)
    mutate(backend, "UPDATE taggings SET thumb_url='/library/media/10/chapterImages/2?mpgChapter=old' WHERE id=2")
    backend.register(read(backend), {1: revisions[1]}, VERSION, deadline=time.monotonic() + 3)
    assert rows(backend)[1][6] == ""
    assert target_before.chapters[1].thumb_url == ""

    for native in (
        "/library/metadata/1/thumb/5",
        "/library/media/10/chapterImages/2",
        "/library/media/99/chapterImages/2?mpgChapter=x",
    ):
        mutate(backend, "UPDATE taggings SET thumb_url=? WHERE id=2", (native,))
        backend.register(read(backend), {1: revisions[1]}, VERSION, deadline=time.monotonic() + 3)
        assert rows(backend)[1][6] == native


def test_agent_validates_a_subset_of_chapter_revisions(backend, monkeypatch):
    client = _role_client(backend, monkeypatch)
    headers = {"Authorization": "Bearer synthetic-key", "X-Marker-Agent-Protocol": "1"}
    body = {"machine_identifier": MACHINE, "pms_version": VERSION, "deadline_s": 3, "source_path": SOURCE}
    snapshot = client.post("/v1/chapters/read", json=body, headers=headers).json["result"]["target"]
    _, revisions = images(backend)
    body["target"] = snapshot

    def register(revision_list):
        body["revisions"] = revision_list
        return client.post("/v1/chapters/register", json=body, headers=headers).status_code

    first = {"index": 1, "sha256": revisions[1]}
    assert register([]) == 400
    assert register([first, {"index": 2, "sha256": revisions[2]}, {"index": 3, "sha256": revisions[2]}]) == 400
    assert register([{"index": True, "sha256": revisions[1]}]) == 400
    assert register([{"index": 7, "sha256": revisions[1]}]) == 409
    assert register([first]) == 200


def test_a_missing_image_names_where_plex_reads_it(backend):
    """Through a node the app writes the images and the node looks for them in Plex's own folder: the refusal says
    which file it looked for, and which folder has to be this Plex's."""
    target = read(backend)
    folder, revisions = images(backend)
    (folder / "chapter2.jpg").unlink()
    with pytest.raises(ChapterError) as ei:
        backend.register(target, revisions, VERSION, deadline=time.monotonic() + 3)
    assert str(ei.value) == (
        f"Chapter 2 image isn't at {folder / 'chapter2.jpg'}, where this Plex reads it. The Plex config folder "
        "chapter images are written to must be this Plex's own folder."
    )


class TestThroughANodeTheAppsFolderMustBeThisPlexs:
    """Through a Plex database node this app still writes the images, into its own Plex config folder."""

    @staticmethod
    def _folder(tmp_path, prefs_machine):
        folder = tmp_path / "app-side Plex"
        folder.mkdir()
        if prefs_machine is not None:
            (folder / "Preferences.xml").write_text(f'<Preferences ProcessedMachineIdentifier="{prefs_machine}"/>')
        return folder

    @staticmethod
    def _context(folder, monkeypatch):
        from media_preview_generator.markers.publishers import plex_chapters

        settings = ServerMarkersSettings(
            enabled=False,
            library_ids=None,
            db_write_confirmed_at=None,
            on_plex_redetect="restore",
            agent_enabled=True,
            agent_url="http://plex-host:9494",
            agent_token="k" * 32,
        )
        monkeypatch.setattr(plex_chapters, "load_server", lambda *_a: settings)
        monkeypatch.setattr(plex_chapters, "node_refusal", lambda *_a: None)
        server = MagicMock()
        server._connect.return_value.query.return_value = {"machineIdentifier": MACHINE, "version": VERSION}
        config = SimpleNamespace(markers={}, output={"plex_config_folder": str(folder)})
        return plex_chapters._context(server, config)

    def test_another_plexs_folder_is_refused_before_anything_is_generated(self, tmp_path, monkeypatch):
        folder = self._folder(tmp_path, "another-plex")
        with pytest.raises(ChapterError) as ei:
            self._context(folder, monkeypatch)
        assert ei.value.state is Capability.MISCONFIGURED
        assert str(ei.value).startswith(f"This server's Plex config folder ({folder}) belongs to a different Plex")
        # Every file would fail the same way: not one the job retries.
        assert _failure(ei.value).retryable is False

    @pytest.mark.parametrize("prefs_machine", [MACHINE, None], ids=["this-plex", "unknown"])
    def test_this_plexs_folder_or_one_that_cant_say_goes_to_the_node(self, tmp_path, monkeypatch, prefs_machine):
        from media_preview_generator.markers.publishers.plex_remote import AgentClient

        backend, machine, _version, _plex = self._context(self._folder(tmp_path, prefs_machine), monkeypatch)
        assert isinstance(backend, AgentClient) and machine == MACHINE


def test_node_logs_why_it_refused_a_registration(backend, monkeypatch, loguru_caplog):
    """The node's own log names a refused registration's reason, so a node log alone can answer a report (#451)."""
    client = _role_client(backend, monkeypatch)
    headers = {"Authorization": "Bearer synthetic-key", "X-Marker-Agent-Protocol": "1"}
    body = {"machine_identifier": MACHINE, "pms_version": VERSION, "deadline_s": 3, "source_path": SOURCE}
    snapshot = client.post("/v1/chapters/read", json=body, headers=headers).json["result"]["target"]
    folder, revisions = images(backend)
    Image.new("RGB", (32, 18), "green").save(folder / "chapter1.jpg", "JPEG")
    body.update(target=snapshot, revisions=[{"index": i, "sha256": sha} for i, sha in revisions.items()])

    with loguru_caplog.at_level("INFO"):
        assert client.post("/v1/chapters/register", json=body, headers=headers).status_code == 409
    assert any(
        r.levelname == "WARNING"
        and "Chapter thumbnails not registered" in r.getMessage()
        and "isn't the image the app wrote" in r.getMessage()
        for r in loguru_caplog.records
    )


@pytest.mark.parametrize("sent", [None, "", "a_code_from_a_newer_node"])
def test_a_code_this_app_doesnt_know_is_a_registration_failure(sent):
    raw = {"kind": "chapter", "message": "refused", "code": sent, "state": None}
    assert error_from_json(raw).code is ChapterCode.REGISTRATION


def test_a_mistyped_code_is_refused_when_raised():
    with pytest.raises(ValueError):
        ChapterError("refused", code="pending-index")


@pytest.mark.parametrize(
    "on_node,who,other", [(False, "this app", "node"), (True, "the Plex database node", "this app")]
)
class TestImageRefusalsNameWhoReadsThem:
    """Without a Plex database node, the refusals never mention one."""

    def _refusal(self, backend, on_node, monkeypatch, errno_error):
        backend._on_node = on_node
        target = read(backend)
        _folder, revisions = images(backend)

        def fail(path, *args, **kwargs):
            raise errno_error

        monkeypatch.setattr(Path, "open", fail)
        with pytest.raises(ChapterError) as caught:
            backend.register(target, revisions, VERSION, deadline=time.monotonic() + 3)
        return str(caught.value)

    @pytest.mark.parametrize("error", [PermissionError(13, "Permission denied"), OSError(5, "Input/output error")])
    def test_an_image_that_cant_be_read(self, backend, monkeypatch, on_node, who, other, error):
        message = self._refusal(backend, on_node, monkeypatch, error)
        assert message.lower().startswith(who.lower())
        assert other not in message.lower()

    def test_an_image_that_isnt_a_jpeg(self, backend, on_node, who, other):
        backend._on_node = on_node
        target = read(backend)
        folder, revisions = images(backend)
        Image.new("RGB", (32, 18), "red").save(folder / "chapter1.jpg", "PNG")
        revisions[1] = hashlib.sha256((folder / "chapter1.jpg").read_bytes()).hexdigest()
        with pytest.raises(ChapterError, match=f"isn't a JPEG {who} can read"):
            backend.register(target, revisions, VERSION, deadline=time.monotonic() + 3)


@pytest.mark.parametrize("bundle_hash", ["a" * 40, "123" + "b" * 40])
def test_chapter_images_folder_is_inside_plexs_media_folder(bundle_hash):
    folder = chapter_images_folder("/plex", bundle_hash)
    assert folder == Path("/plex/Media/localhost", bundle_hash[0], f"{bundle_hash[1:]}.bundle", "Contents/Chapters")


@pytest.mark.parametrize("bundle_hash", ["", "a" * 39, "../" + "a" * 40, "a" * 39 + "/", "1234567" + "a" * 40])
def test_chapter_images_folder_refuses_what_isnt_a_bundle_hash(bundle_hash):
    with pytest.raises(ValueError):
        chapter_images_folder("/plex", bundle_hash)


@pytest.mark.parametrize(
    "url,ours",
    [
        (chapter_url(10, 1, "abc"), True),
        (chapter_url(11, 1, "abc"), False),
        ("/library/media/10/chapterImages/1", False),
        ("", False),
    ],
)
def test_our_chapter_urls_are_told_apart(url, ours):
    assert is_our_chapter_url(url, 10) is ours


def _plex_server(query):
    plex = MagicMock()
    plex.query.side_effect = query
    server = MagicMock()
    server._connect.return_value = plex
    return server


class TestAFailedCheckSaysWhy:
    def test_a_plex_that_cant_be_asked_is_named_by_the_error_type(self):
        server = MagicMock()
        server._connect.side_effect = ConnectionError("http://plex:32400?X-Plex-Token=secret refused")

        with pytest.raises(ChapterError) as caught:
            plex_chapters._context(server, SimpleNamespace(id="p", name="Plex", markers={}, output={}))

        assert str(caught.value).endswith("(ConnectionError)")
        assert "secret" not in str(caught.value)
        assert caught.value.state is Capability.UNREACHABLE

    def test_verify_says_the_plex_server_changed(self, backend):
        server = _plex_server(lambda _path: {"machineIdentifier": "another-plex"})

        with pytest.raises(ChapterError, match="Connected Plex server changed") as caught:
            verify_chapters(server, read(backend), {1: "a" * 64})

        assert caught.value.code is ChapterCode.SOURCE_CHANGED

    def test_verify_says_the_read_back_failed(self, backend):
        def query(_path):
            raise TimeoutError("http://plex:32400?X-Plex-Token=secret timed out")

        with pytest.raises(ChapterError) as caught:
            verify_chapters(_plex_server(query), read(backend), {1: "a" * 64})

        assert str(caught.value) == "Couldn't read the chapters back from Plex (TimeoutError)"
        assert caught.value.code is ChapterCode.REGISTRATION


def test_a_local_check_failure_isnt_blamed_on_a_node(backend, monkeypatch):
    def broken(*_args, **_kwargs):
        raise KeyError("boom")

    monkeypatch.setattr(plex_chapters, "_context", lambda *_a, **_kw: (backend, MACHINE, VERSION, None))
    monkeypatch.setattr(backend, "capability", broken)

    # It reaches the caller's own handler, which words it without a node (servers/chapter_readiness.py).
    with pytest.raises(KeyError):
        plex_chapters.chapter_capability(MagicMock())


def test_the_version_chapter_thumbnails_ask_a_node_for_is_one_that_exists():
    from media_preview_generator.markers.publishers.plex_remote import agent_older_than
    from media_preview_generator.nodes.server import plex_db as plex_db_role

    assert not agent_older_than(plex_db_role.AGENT_VERSION, plex_chapters.CHAPTERS_AGENT_VERSION)
