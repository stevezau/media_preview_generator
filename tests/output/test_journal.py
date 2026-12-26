"""Tests for the per-output journal (smart dedup)."""

from __future__ import annotations

import json
import os
from datetime import datetime

import pytest

from media_preview_generator.output.journal import (
    JOURNAL_SCHEMA_VERSION,
    clear_meta,
    describe_source_change,
    meta_path_for,
    outputs_fresh_for_source,
    outputs_have_content,
    write_meta,
)
from media_preview_generator.output.plex_hash import get_source_fingerprint
from tests.conftest import CTIME_ONLY_CHANGES, RECORDED_SOURCE_CHANGES, change_ctime_only, change_source


class TestMetaPath:
    def test_meta_path_appends_meta_suffix(self, tmp_path):
        bif = tmp_path / "movie-320-10.bif"
        assert meta_path_for(bif).name == "movie-320-10.bif.meta"

    def test_meta_path_handles_no_extension(self, tmp_path):
        f = tmp_path / "noext"
        assert meta_path_for(f).name == "noext.meta"


class TestWriteMeta:
    def test_writes_one_meta_per_output(self, tmp_path):
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"x" * 1234)
        out_a = tmp_path / "a.bif"
        out_b = tmp_path / "b.bif"
        out_a.write_bytes(b"a")
        out_b.write_bytes(b"b")

        write_meta([out_a, out_b], str(source), publisher="emby_sidecar")

        meta_a = json.loads(meta_path_for(out_a).read_text())
        meta_b = json.loads(meta_path_for(out_b).read_text())
        assert meta_a["source_size"] == 1234
        assert meta_a["source_path"] == str(source)
        assert meta_a["publisher"] == "emby_sidecar"
        assert meta_a["schema"] == JOURNAL_SCHEMA_VERSION
        assert meta_b["source_size"] == 1234
        assert meta_a["source_fingerprint"] == list(get_source_fingerprint(source))

    def test_silently_skips_when_source_missing(self, tmp_path):
        out = tmp_path / "a.bif"
        out.write_bytes(b"bif")
        write_meta([out], str(tmp_path / "ghost.mkv"))
        assert not meta_path_for(out).exists()

    def test_failure_to_write_one_meta_does_not_block_others(self, tmp_path):
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"data")
        good = tmp_path / "good.bif"
        good.write_bytes(b"bif")

        # Make a path whose parent doesn't exist so .meta write fails.
        bad = tmp_path / "subdir-not-created" / "bad.bif"

        write_meta([good, bad], str(source))

        assert meta_path_for(good).exists()
        assert not meta_path_for(bad).exists()


class TestOutputsFreshForSource:
    @pytest.mark.parametrize("require_fingerprint", [False, True])
    def test_file_moved_to_a_new_inode_stays_fresh(self, tmp_path, require_fingerprint):
        """Unraid's mover copies the file to another disk: same bytes and mtime, new inode (#414)."""
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"x" * 100)
        out = tmp_path / "out.bif"
        out.write_bytes(b"frames")
        write_meta([out], str(source))
        change_source(source, "inode")

        assert outputs_fresh_for_source([out], str(source), require_source_fingerprint=require_fingerprint)

    @pytest.mark.parametrize("require_fingerprint", [False, True])
    def test_remounted_source_with_a_new_device_and_inode_stays_fresh(self, tmp_path, require_fingerprint):
        """An rclone or shfs remount renumbers the device and every inode (#414)."""
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"x" * 100)
        dev, ino, size, mtime, ctime = get_source_fingerprint(source)
        out = tmp_path / "out.bif"
        out.write_bytes(b"frames")
        write_meta([out], str(source), source_fingerprint=(dev + 1, ino + 1, size, mtime, ctime))

        assert outputs_fresh_for_source([out], str(source), require_source_fingerprint=require_fingerprint)

    @pytest.mark.parametrize("metadata", ["absent", "legacy", "corrupt", "strong"])
    def test_cross_publisher_reuse_requires_strong_matching_metadata(self, tmp_path, metadata):
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"source")
        out = tmp_path / "out.bif"
        out.write_bytes(b"frames")
        if metadata in ("legacy", "strong"):
            write_meta([out], str(source))
        if metadata == "legacy":
            payload = json.loads(meta_path_for(out).read_text())
            del payload["source_fingerprint"]
            for source_record in payload["sources"]:
                del source_record["source_fingerprint"]
            meta_path_for(out).write_text(json.dumps(payload))
        if metadata == "corrupt":
            meta_path_for(out).write_text("not json")

        assert outputs_fresh_for_source([out], str(source)) is True
        assert outputs_fresh_for_source([out], str(source), require_source_fingerprint=True) is (metadata == "strong")

    def test_journal_uses_extraction_snapshot_when_source_changes_before_stamping(self, tmp_path):
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"old bytes")
        expected = get_source_fingerprint(source)
        out = tmp_path / "out.bif"
        out.write_bytes(b"frames from old source")
        source.write_bytes(b"new different bytes")

        write_meta([out], str(source), source_fingerprint=expected)

        payload = json.loads(meta_path_for(out).read_text())
        assert payload["source_fingerprint"] == list(expected)
        assert not outputs_fresh_for_source([out], str(source))

    @pytest.mark.parametrize(
        ("scenario", "fresh"),
        [
            ("meta-matches", True),
            ("source-replaced-in-place", False),  # Sonarr quality upgrade
            ("source-grew", False),
            ("no-meta-legacy-output", True),  # pre-journal outputs are not regenerated on upgrade
            ("corrupt-meta-is-legacy", True),
            ("output-missing", False),
            ("source-missing", False),
            ("no-outputs", False),
        ],
    )
    def test_freshness_by_state_of_source_output_and_meta(self, tmp_path, scenario, fresh):
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"x" * 100)
        out = tmp_path / "out.bif"
        out.write_bytes(b"bif")
        outputs = [out]
        source_arg = str(source)
        if scenario in ("meta-matches", "source-replaced-in-place", "source-grew"):
            write_meta([out], str(source))
        if scenario == "source-replaced-in-place":
            source.write_bytes(b"y" * 99999)
        if scenario == "source-grew":
            with source.open("ab") as f:
                f.write(b"y" * 50)
        if scenario == "corrupt-meta-is-legacy":
            meta_path_for(out).write_text("not json {")
        if scenario == "output-missing":
            out.unlink()
        if scenario == "source-missing":
            source_arg = str(tmp_path / "ghost.mkv")
        if scenario == "no-outputs":
            outputs = []

        assert outputs_fresh_for_source(outputs, source_arg) is fresh

    def test_accepting_a_preview_with_no_note_writes_none(self, tmp_path):
        # A note would say this app checked the preview against the video.
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"x" * 100)
        output = tmp_path / "movie-320-10.bif"
        output.write_bytes(b"bif")

        assert outputs_fresh_for_source([output], str(source)) is True

        assert not meta_path_for(output).exists()

    def test_one_match_is_enough_when_others_have_no_meta(self, tmp_path):
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"x" * 100)
        out_a = tmp_path / "a.bif"
        out_b = tmp_path / "b.bif"
        out_a.write_bytes(b"bif")
        out_b.write_bytes(b"bif")
        # Only out_a stamped.
        write_meta([out_a], str(source))
        assert outputs_fresh_for_source([out_a, out_b], str(source)) is True

    def test_not_fresh_when_every_meta_records_an_older_source(self, tmp_path):
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"x" * 100)
        out_a = tmp_path / "a.bif"
        out_b = tmp_path / "b.bif"
        out_a.write_bytes(b"bif")
        out_b.write_bytes(b"bif")
        write_meta([out_a, out_b], str(source))
        # Source replaced after stamping.
        source.write_bytes(b"y" * 200)
        assert outputs_fresh_for_source([out_a, out_b], str(source)) is False

    def test_match_beats_mismatch_for_same_source(self, tmp_path):
        """One matching note makes the outputs fresh, whatever another note records."""
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"x" * 100)
        out_a = tmp_path / "a.bif"
        out_b = tmp_path / "b.bif"
        out_a.write_bytes(b"bif")
        out_b.write_bytes(b"bif")
        # out_a: stamp matches the live source.
        write_meta([out_a], str(source))
        # out_b: hand-write a note of the current schema with a clearly wrong size and time.
        meta_path_for(out_b).write_text(
            json.dumps(
                {
                    "schema": JOURNAL_SCHEMA_VERSION,
                    "source_mtime": 1,
                    "source_size": 1,
                }
            )
        )

        # Match wins: True even though out_b records a stale fingerprint.
        assert outputs_fresh_for_source([out_a, out_b], str(source)) is True

    @pytest.mark.parametrize(
        ("schema", "fresh"), [(0, True), (JOURNAL_SCHEMA_VERSION, False)], ids=["other", "current"]
    )
    def test_a_note_of_another_schema_is_ignored(self, tmp_path, schema, fresh):
        """The note records another size and time: only a note of the current schema can make the output stale."""
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"x" * 100)
        out = tmp_path / "out.bif"
        out.write_bytes(b"bif")
        meta_path_for(out).write_text(json.dumps({"schema": schema, "source_mtime": 1, "source_size": 1}))

        assert outputs_fresh_for_source([out], str(source)) is fresh

    def test_meta_missing_size_field_treated_as_mismatch(self, tmp_path):
        """A note without ``source_size`` can't match the file, so it makes the output stale."""
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"x" * 100)
        out = tmp_path / "out.bif"
        out.write_bytes(b"bif")
        meta_path_for(out).write_text(
            json.dumps(
                {
                    "schema": JOURNAL_SCHEMA_VERSION,
                    "source_mtime": int(source.stat().st_mtime),
                }
            )
        )

        assert outputs_fresh_for_source([out], str(source)) is False


class TestClearMeta:
    def test_removes_existing_metas(self, tmp_path):
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"x" * 100)
        out = tmp_path / "out.bif"
        out.write_bytes(b"bif")
        write_meta([out], str(source))
        assert meta_path_for(out).exists()

        clear_meta([out])
        assert not meta_path_for(out).exists()
        # Output itself untouched.
        assert out.exists()

    def test_silent_on_missing_metas(self, tmp_path):
        out = tmp_path / "ghost.bif"
        # Never created.
        clear_meta([out])
        assert not meta_path_for(out).exists()
        assert not out.exists()


def _copy_of(original, path, *, mtime: int):
    """Write a byte-identical copy of ``original`` at ``path`` with its own mtime."""
    path.write_bytes(original.read_bytes())
    os.utime(path, (mtime, mtime))
    return path


class TestOneSourcePerNote:
    """A note describes the one source that last published its output (Emby and Jellyfin outputs are per file)."""

    def test_a_later_publisher_replaces_the_note_so_the_earlier_source_is_not_fresh(self, tmp_path):
        original = tmp_path / "a.mkv"
        original.write_bytes(b"x" * 500)
        os.utime(original, (1_000_000, 1_000_000))
        copy = _copy_of(original, tmp_path / "b.mkv", mtime=2_000_000)
        bif = tmp_path / "index-sd.bif"
        bif.write_bytes(b"bif")

        write_meta([bif], str(original), publisher="emby_bif")
        write_meta([bif], str(copy), publisher="emby_bif")

        assert outputs_fresh_for_source([bif], str(copy)) is True
        assert outputs_fresh_for_source([bif], str(original)) is False
        sources = json.loads(meta_path_for(bif).read_text())["sources"]
        assert [(s["path"], s["mtime"], s["size"]) for s in sources] == [(str(copy), 2_000_000, 500)]

    def test_copy_not_yet_recorded_is_not_fresh_when_output_has_another_source(self, tmp_path):
        original = tmp_path / "a.mkv"
        original.write_bytes(b"x" * 500)
        os.utime(original, (1_000_000, 1_000_000))
        copy = _copy_of(original, tmp_path / "b.mkv", mtime=2_000_000)
        bif = tmp_path / "index-sd.bif"
        bif.write_bytes(b"bif")

        write_meta([bif], str(original))

        assert outputs_fresh_for_source([bif], str(copy)) is False

    def test_republish_replaces_its_own_entry_when_source_replaced(self, tmp_path):
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"x" * 500)
        os.utime(source, (1_000_000, 1_000_000))
        bif = tmp_path / "index-sd.bif"
        bif.write_bytes(b"bif")
        write_meta([bif], str(source))

        os.utime(source, (3_000_000, 3_000_000))  # same size, new file
        write_meta([bif], str(source))

        data = json.loads(meta_path_for(bif).read_text())
        assert [(s["path"], s["mtime"]) for s in data["sources"]] == [(str(source), 3_000_000)]
        assert (data["source_path"], data["source_mtime"], data["source_size"]) == (str(source), 3_000_000, 500)

    def test_meta_written_before_sources_existed_still_proves_freshness(self, tmp_path):
        """Upgrading must not force a regeneration storm: a single-source ``.meta`` from an old release still counts."""
        original = tmp_path / "a.mkv"
        original.write_bytes(b"x" * 500)
        os.utime(original, (1_000_000, 1_000_000))
        bif = tmp_path / "index-sd.bif"
        bif.write_bytes(b"bif")
        meta_path_for(bif).write_text(
            json.dumps(
                {
                    "schema": 1,
                    "source_path": str(original),
                    "source_mtime": 1_000_000,
                    "source_size": 500,
                    "publisher": "emby_bif",
                }
            )
        )
        assert outputs_fresh_for_source([bif], str(original)) is True
        os.utime(original, (2_000_000, 2_000_000))
        assert outputs_fresh_for_source([bif], str(original)) is False

    def test_leaves_no_temp_files_behind_when_written(self, tmp_path):
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"x")
        bif = tmp_path / "index-sd.bif"
        bif.write_bytes(b"bif")

        write_meta([bif], str(source))
        write_meta([bif], str(source))

        assert sorted(p.name for p in tmp_path.iterdir()) == ["index-sd.bif", "index-sd.bif.meta", "movie.mkv"]


class TestEmptyOutputIsNotFresh:
    """A 0-byte output holds no preview, so it is never fresh.

    A power loss shortly after a publish left 0-byte ``index-sd.bif`` files with 0-byte ``.meta`` next to them; an
    existence-only check called them fresh on every scan, so they were never rebuilt.
    """

    @pytest.mark.parametrize("meta", ["no_meta", "empty_meta", "matching_meta"])
    def test_not_fresh_when_output_is_zero_bytes(self, tmp_path, meta):
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"x" * 100)
        out = tmp_path / "index-sd.bif"
        out.write_bytes(b"real bif")
        if meta == "matching_meta":
            write_meta([out], str(source))
        elif meta == "empty_meta":
            meta_path_for(out).write_bytes(b"")
        out.write_bytes(b"")

        assert outputs_fresh_for_source([out], str(source)) is False

    def test_not_fresh_when_one_of_several_outputs_is_zero_bytes(self, tmp_path):
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"x" * 100)
        good_a = tmp_path / "a.bif"
        empty = tmp_path / "b.bif"
        good_c = tmp_path / "c.bif"
        for out in (good_a, empty, good_c):
            out.write_bytes(b"real bif")
        write_meta([good_a, empty, good_c], str(source))
        empty.write_bytes(b"")

        assert outputs_fresh_for_source([good_a, empty, good_c], str(source)) is False

    def test_fresh_when_output_is_a_bif_with_no_thumbnails(self, tmp_path):
        """A 72-byte BIF (header and an empty index) is small but complete: only 0 bytes counts as empty."""
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"x" * 100)
        out = tmp_path / "index-sd.bif"
        out.write_bytes(b"\x89BIF\r\n\x1a\n" + bytes(64))

        assert out.stat().st_size == 72
        assert outputs_fresh_for_source([out], str(source)) is True


class TestMetaForcedToDisk:
    """The ``.meta`` data is on disk before its name is: a power loss can't leave an empty sidecar in place."""

    def test_fsyncs_the_temp_file_before_renaming_it_into_place(self, tmp_path):
        from unittest.mock import patch

        from media_preview_generator.output import journal

        source = tmp_path / "movie.mkv"
        source.write_bytes(b"x" * 100)
        bif = tmp_path / "index-sd.bif"
        bif.write_bytes(b"bif")
        events = []
        real_fsync, real_replace = os.fsync, os.replace

        def fsync(fd):
            synced = os.fstat(fd)
            events.append(("fsync", synced.st_ino, synced.st_size))
            real_fsync(fd)

        def replace(src, dst):
            events.append(("replace", os.stat(src).st_ino, str(dst)))
            real_replace(src, dst)

        with patch.object(journal.os, "fsync", side_effect=fsync), patch.object(journal.os, "replace", replace):
            write_meta([bif], str(source))

        meta = meta_path_for(bif)
        written = meta.stat()
        assert events == [("fsync", written.st_ino, written.st_size), ("replace", written.st_ino, str(meta))]
        assert written.st_size > 0

    def test_meta_still_written_when_fsync_is_not_supported(self, tmp_path):
        from unittest.mock import patch

        from media_preview_generator.output import journal

        source = tmp_path / "movie.mkv"
        source.write_bytes(b"x" * 100)
        bif = tmp_path / "index-sd.bif"
        bif.write_bytes(b"bif")

        with patch.object(journal.os, "fsync", side_effect=OSError(22, "Invalid argument")) as fsync:
            write_meta([bif], str(source))

        fsync.assert_called_once()
        assert json.loads(meta_path_for(bif).read_text())["source_size"] == 100
        assert outputs_fresh_for_source([bif], str(source)) is True
        assert sorted(p.name for p in tmp_path.iterdir()) == ["index-sd.bif", "index-sd.bif.meta", "movie.mkv"]


class TestOutputsHaveContent:
    def test_true_only_when_every_output_has_data(self, tmp_path):
        good = tmp_path / "good.bif"
        good.write_bytes(b"bif")
        empty = tmp_path / "empty.bif"
        empty.write_bytes(b"")

        assert outputs_have_content([good]) is True
        assert outputs_have_content([good, empty]) is False
        assert outputs_have_content([good, tmp_path / "missing.bif"]) is False
        assert outputs_have_content([]) is False


class TestMetadataOnlySourceChange:
    """A hard link, chmod, move or *arr re-import changes the source's identity but not its content (#414)."""

    @pytest.fixture
    def published(self, tmp_path):
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"video")
        output = tmp_path / "index-sd.bif"
        output.write_bytes(b"frames")
        write_meta([output], str(source), publisher="emby_bif")
        return source, output

    @pytest.mark.parametrize("how", CTIME_ONLY_CHANGES)
    def test_output_stays_fresh(self, published, how):
        source, output = published

        change_ctime_only(source, how)

        assert outputs_fresh_for_source([output], str(source), require_source_fingerprint=True) is True

    @pytest.mark.parametrize("how", RECORDED_SOURCE_CHANGES)
    def test_a_real_change_still_makes_the_output_stale(self, published, how):
        source, output = published

        change_source(source, how)

        assert outputs_fresh_for_source([output], str(source), require_source_fingerprint=True) is False


class TestDescribeSourceChange:
    """Issue #458: the job log names what changed, so a preview remade every night can be explained."""

    @staticmethod
    def _published(tmp_path):
        src = tmp_path / "movie.mkv"
        src.write_bytes(b"x" * 1000)
        os.utime(src, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
        out = tmp_path / "movie-320-10.bif"
        out.write_bytes(b"bif")
        write_meta([out], str(src))
        return src, out

    @staticmethod
    def _local(seconds: int) -> str:
        return datetime.fromtimestamp(seconds).strftime("%Y-%m-%d %H:%M:%S")

    def test_names_old_and_new_size_and_modified_time(self, tmp_path):
        src, out = self._published(tmp_path)
        src.write_bytes(b"x" * 1200)
        os.utime(src, ns=(1_700_000_090_000_000_000, 1_700_000_090_000_000_000))

        assert describe_source_change([out], str(src)) == (
            f"size 1,000 → 1,200 bytes, modified {self._local(1_700_000_000)} → {self._local(1_700_000_090)}"
        )

    def test_names_a_sub_second_move_that_whole_seconds_would_hide(self, tmp_path):
        src, out = self._published(tmp_path)
        os.utime(src, ns=(1_700_000_000_250_000_000, 1_700_000_000_250_000_000))

        assert describe_source_change([out], str(src)) == "modified time moved by 0.250 seconds"

    def test_reads_an_older_note_in_whole_seconds(self, tmp_path):
        src, out = self._published(tmp_path)
        meta_path_for(out).write_text(
            json.dumps({"schema": JOURNAL_SCHEMA_VERSION, "source_mtime": 1_699_999_000, "source_size": 1000})
        )

        assert describe_source_change([out], str(src)) == (
            f"modified {self._local(1_699_999_000)} → {self._local(1_700_000_000)}"
        )

    @pytest.mark.parametrize("meta", [None, "not json"])
    def test_returns_none_without_a_readable_note(self, tmp_path, meta):
        src, out = self._published(tmp_path)
        if meta is None:
            meta_path_for(out).unlink()
        else:
            meta_path_for(out).write_text(meta)

        assert describe_source_change([out], str(src)) is None

    def test_returns_none_when_nothing_differs(self, tmp_path):
        src, out = self._published(tmp_path)

        assert describe_source_change([out], str(src)) is None
