"""Plex bundle output derives destinations from current media, without an API.

The layout is ``{plex}/Media/localhost/{h0}/{h[1:]}.bundle/Contents/Indexes/index-sd.bif``. A drift in any part of it,
or in the hash of a small or a large file, makes Plex show no preview.
"""

from __future__ import annotations

import builtins
import errno
import os
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from loguru import logger

from media_preview_generator.bif_reader import read_bif_metadata
from media_preview_generator.output import BifBundle, PlexBundleAdapter
from media_preview_generator.output.plex_hash import (
    SourceFileChangedError,
    calculate_plex_hash,
    get_source_fingerprint,
)
from media_preview_generator.servers import PlexServer
from tests.conftest import CTIME_ONLY_CHANGES, SOURCE_CHANGES, change_ctime_only, change_source, plex_server_config


def _make_bundle(canonical_path: str, frame_dir: Path) -> BifBundle:
    return BifBundle(
        canonical_path=canonical_path,
        frame_dir=frame_dir,
    )


class TestPlexBundleAdapterPathLayout:
    def test_static_helper_produces_canonical_layout(self):
        """``bundle_bif_path`` is public so other code can compute paths without an adapter instance."""
        path = PlexBundleAdapter.bundle_bif_path(plex_config_folder="/config/plex", bundle_hash="abcdef0123456789")

        assert str(path) == "/config/plex/Media/localhost/a/bcdef0123456789.bundle/Contents/Indexes/index-sd.bif"

    @pytest.mark.parametrize(
        ("payload", "expected_suffix"),
        [
            (b"abc", "3/a9993e364706816aba3e25717850c26c9cd0d89d.bundle/Contents/Indexes/index-sd.bif"),
            (b"x" * 65536, "f/3e85d3b5d67e0aec9077bfb95e3d0379c338cdf.bundle/Contents/Indexes/index-sd.bif"),
        ],
        ids=["small-file-signature", "64-kib-hash"],
    )
    def test_local_source_defines_layout_without_server_metadata(self, tmp_path, payload, expected_suffix):
        media = tmp_path / "Test (2024).mkv"
        media.write_bytes(payload)
        adapter = PlexBundleAdapter(plex_config_folder="/config/plex", frame_interval=10)

        paths = adapter.compute_output_paths(_make_bundle(str(media), tmp_path), server=None, item_id=None)

        assert paths == [Path("/config/plex/Media/localhost") / expected_suffix]


class TestComputeOutputPaths:
    def test_no_server_metadata_required(self):
        adapter = PlexBundleAdapter(plex_config_folder="/cfg", frame_interval=10)
        assert adapter.needs_server_metadata() is False
        assert adapter.name == "plex_bundle"

    @pytest.mark.parametrize("item_id", [None, "42", "/library/metadata/42"])
    def test_resolves_without_server_or_item_id(self, tmp_path, item_id):
        media = tmp_path / "movie.mkv"
        media.write_bytes(b"current media" * 20000)
        adapter = PlexBundleAdapter(plex_config_folder="/cfg", frame_interval=10)
        bundle_hash = calculate_plex_hash(media)

        paths = adapter.compute_output_paths(_make_bundle(str(media), tmp_path), None, item_id)

        assert paths == [
            Path(f"/cfg/Media/localhost/{bundle_hash[0]}/{bundle_hash[1:]}.bundle/Contents/Indexes/index-sd.bif")
        ]

    @pytest.mark.parametrize("item_id", [None, "42", "/library/metadata/42"])
    def test_never_contacts_plex(self, tmp_path, mock_config, item_id):
        media = tmp_path / "movie.mkv"
        media.write_bytes(b"current media" * 20000)
        server = PlexServer(plex_server_config(mock_config))
        server._ensure_connected = MagicMock(side_effect=AssertionError("must not connect"))
        server.get_bundle_metadata = MagicMock(side_effect=AssertionError("must not request metadata"))
        adapter = PlexBundleAdapter(plex_config_folder="/cfg", frame_interval=10)

        paths = adapter.compute_output_paths(_make_bundle(str(media), tmp_path), server, item_id)

        assert len(paths) == 1
        server._ensure_connected.assert_not_called()
        server.get_bundle_metadata.assert_not_called()

    def test_same_basename_versions_use_their_own_bytes(self, tmp_path):
        paths = []
        adapter = PlexBundleAdapter(plex_config_folder="/cfg", frame_interval=10)
        for name, content in [("4k", b"4K video"), ("1080p", b"1080p video")]:
            media = tmp_path / name / "movie.mkv"
            media.parent.mkdir()
            media.write_bytes(content * 20000)
            output = adapter.compute_output_paths(_make_bundle(str(media), tmp_path), None, "42")
            assert output == [adapter.bundle_bif_path("/cfg", calculate_plex_hash(media))]
            paths.append(output[0])
        assert paths[0] != paths[1]

    def test_replaced_file_gets_new_bundle(self, tmp_path):
        media = tmp_path / "movie.mkv"
        media.write_bytes(b"old content" * 20000)
        adapter = PlexBundleAdapter(plex_config_folder="/cfg", frame_interval=10)
        bundle = _make_bundle(str(media), tmp_path)
        previous = adapter.compute_output_paths(bundle, None, None)
        replacement = tmp_path / "replacement.mkv"
        replacement.write_bytes(b"new content" * 20000)
        replacement.replace(media)

        current = adapter.compute_output_paths(bundle, None, None)

        assert current != previous
        assert current == [adapter.bundle_bif_path("/cfg", calculate_plex_hash(media))]

    def test_missing_source_raises(self, tmp_path):
        media = tmp_path / "missing.mkv"
        bundle = _make_bundle(str(media), tmp_path)
        adapter = PlexBundleAdapter(plex_config_folder="/cfg", frame_interval=10)
        with pytest.raises(FileNotFoundError):
            adapter.compute_output_paths(bundle, None, "42")


# Real source files model stacked parts and identical copies. Expected hashes are fixed vectors, independent of the
# adapter.
_STACKED_PARTS = [("episode-pt1.mp4", b"A" * 70000), ("episode-pt2.mp4", b"B" * 70000)]


class TestOutputPathPerPart:
    """Each part uses its own bytes; identical copies share one Plex bundle."""

    @pytest.mark.parametrize(
        ("parts", "selected", "expected_hash"),
        [
            pytest.param(_STACKED_PARTS, 0, "5fda157f4dfe306730d711ee01ae3279db0afe6c", id="stacked-pt1"),
            pytest.param(_STACKED_PARTS, 1, "19588016240093667feb2b337ccafe4ae081a35a", id="stacked-pt2"),
            pytest.param(
                [("original.mkv", b"C" * 70000), ("copy.mkv", b"C" * 70000)],
                1,
                "b49d6c4a7413613eccc8985005c46a7d421efdd6",
                id="copy-of-a-version",
            ),
        ],
    )
    def test_output_path_is_the_parts_own_bundle(self, tmp_path, mock_config, parts, selected, expected_hash):
        adapter = PlexBundleAdapter(plex_config_folder="/cfg", frame_interval=10)
        server = PlexServer(plex_server_config(mock_config))
        server._plex = MagicMock()
        server._plex.query.side_effect = AssertionError("must not call /tree")
        local_paths = []
        for filename, content in parts:
            local_path = tmp_path / filename
            local_path.write_bytes(content)
            local_paths.append(str(local_path))
        bundle = _make_bundle(local_paths[selected], tmp_path)
        expected = Path(
            f"/cfg/Media/localhost/{expected_hash[0]}/{expected_hash[1:]}.bundle/Contents/Indexes/index-sd.bif"
        )

        assert adapter.compute_output_paths(bundle, server, item_id="689756") == [expected]
        server._plex.query.assert_not_called()


class TestPublish:
    def test_source_replacement_during_packing_preserves_old_preview(self, tmp_path, monkeypatch):
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"old media" * 20000)
        frames = tmp_path / "frames"
        frames.mkdir()
        frame = frames / "00000.jpg"
        frame.write_bytes(b"jpeg content")
        output = tmp_path / "index-sd.bif"
        output.write_bytes(b"previous complete preview")
        bundle = replace(
            _make_bundle(str(source), frames),
            source_fingerprint=get_source_fingerprint(source),
        )
        real_open = builtins.open

        def replacing_open(file, mode="r", *args, **kwargs):
            if Path(file) == frame and mode == "rb":
                source.write_bytes(b"replacement media" * 20000)
            return real_open(file, mode, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", replacing_open)
        adapter = PlexBundleAdapter(str(tmp_path), frame_interval=10)

        with pytest.raises(SourceFileChangedError, match="changed before publishing"):
            adapter.publish(bundle, [output])

        assert output.read_bytes() == b"previous complete preview"
        assert sorted(path.name for path in tmp_path.iterdir()) == ["frames", "index-sd.bif", "movie.mkv"]

    @pytest.mark.parametrize("how", CTIME_ONLY_CHANGES)
    def test_metadata_only_source_change_before_publishing_is_not_a_change(self, tmp_path, how):
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"media")
        bundle = replace(_make_bundle(str(source), tmp_path), source_fingerprint=get_source_fingerprint(source))

        change_ctime_only(source, how)

        PlexBundleAdapter._validate_source(bundle)

    @pytest.mark.parametrize("how", SOURCE_CHANGES)
    def test_real_source_change_before_publishing_is_rejected(self, tmp_path, how):
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"media")
        bundle = replace(_make_bundle(str(source), tmp_path), source_fingerprint=get_source_fingerprint(source))

        change_source(source, how)

        with pytest.raises(SourceFileChangedError, match="changed before publishing"):
            PlexBundleAdapter._validate_source(bundle)

    def test_creates_parent_dirs_and_writes_bif(self, tmp_path):
        # Arrange: a frame dir with three small JPGs.
        frame_dir = tmp_path / "frames"
        frame_dir.mkdir()
        for i in range(3):
            (frame_dir / f"{i:05d}.jpg").write_bytes(b"\xff\xd8\xff" + b"\x00" * 100)

        out_dir = tmp_path / "deeply" / "nested" / "Indexes"
        out_path = out_dir / "index-sd.bif"

        adapter = PlexBundleAdapter(plex_config_folder=str(tmp_path), frame_interval=5)
        bundle = BifBundle(
            canonical_path="/m/foo.mkv",
            frame_dir=frame_dir,
        )

        # Act
        adapter.publish(bundle, [out_path])

        # Assert: directory was created, and Plex spaces the thumbnails by the adapter's interval.
        metadata = read_bif_metadata(str(out_path))
        assert (metadata.header_interval_ms, metadata.frame_count) == (5000, 3)

    def test_empty_output_paths_raises(self, tmp_path):
        adapter = PlexBundleAdapter(plex_config_folder="/cfg", frame_interval=10)
        bundle = _make_bundle("/m/foo.mkv", tmp_path)
        with pytest.raises(ValueError):
            adapter.publish(bundle, [])


class TestPublishWriteDenied:
    """A Plex config folder the app can't write to names that mount; other failures don't blame it."""

    def _publish(self, tmp_path, monkeypatch, *, fail_at: str, err_no: int) -> list[str]:
        """Publish with ``fail_at`` (``mkdir``, ``write`` or ``read-frame``) raising ``err_no``; return the errors."""
        frames = tmp_path / "frames"
        frames.mkdir()
        (frames / "00000.jpg").write_bytes(b"\xff\xd8\xff")
        output = tmp_path / "plex" / "Indexes" / "index-sd.bif"
        adapter = PlexBundleAdapter(str(tmp_path / "plex"), frame_interval=10)
        bundle = _make_bundle("/m/foo.mkv", frames)

        def refuse(path):
            raise OSError(err_no, os.strerror(err_no), str(path))

        real_open, real_mkdir = builtins.open, Path.mkdir

        def fake_open(file, mode="r", *args, **kwargs):
            writing = Path(file).parent == output.parent and "x" in mode
            reading = Path(file).parent == frames and mode == "rb"
            if (fail_at == "write" and writing) or (fail_at == "read-frame" and reading):
                refuse(file)
            return real_open(file, mode, *args, **kwargs)

        def fake_mkdir(path, *args, **kwargs):
            if fail_at == "mkdir" and path == output.parent:
                refuse(path)
            return real_mkdir(path, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", fake_open)
        monkeypatch.setattr(Path, "mkdir", fake_mkdir)
        messages: list[str] = []
        sink_id = logger.add(lambda msg: messages.append(str(msg)), level="ERROR", format="{message}")
        try:
            with pytest.raises(OSError) as excinfo:
                adapter.publish(bundle, [output])
        finally:
            logger.remove(sink_id)
        assert excinfo.value.errno == err_no
        return messages

    @pytest.mark.parametrize("fail_at", ["mkdir", "write"])
    @pytest.mark.parametrize(
        ("err_no", "reason"),
        [(errno.EROFS, "the Plex config folder is mounted read-only"), (errno.EACCES, "permission denied")],
        ids=["read-only", "denied"],
    )
    def test_names_the_plex_config_mount(self, tmp_path, monkeypatch, fail_at, err_no, reason):
        messages = self._publish(tmp_path, monkeypatch, fail_at=fail_at, err_no=err_no)

        (advice,) = messages  # one line per cause: the packer under the publisher logs none of its own
        assert advice.startswith("Can't save the Plex preview")
        assert reason in advice
        assert "Plex config folder" in advice and "read-write" in advice

    @pytest.mark.parametrize(
        ("fail_at", "err_no"),
        [("write", errno.ENOSPC), ("read-frame", errno.EACCES)],
        ids=["disk-full", "unreadable-thumbnail"],
    )
    def test_no_mount_advice_for_another_problem(self, tmp_path, monkeypatch, fail_at, err_no):
        messages = self._publish(tmp_path, monkeypatch, fail_at=fail_at, err_no=err_no)

        assert not [m for m in messages if m.startswith("Can't save the Plex preview")], messages
