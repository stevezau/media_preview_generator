"""The colours of a Dolby Vision Profile 5 file, read from real files with the installed MediaInfo."""

import errno
import io
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from pymediainfo import MediaInfo

from media_preview_generator.processing import media_details
from media_preview_generator.processing.hdr_detection import track_dynamic_range
from media_preview_generator.processing.media_details import read_media_info

CLIPS = Path(__file__).parents[1] / "fixtures" / "media"


@pytest.mark.parametrize(
    ("clip", "transfer", "matrix", "primaries", "kind"),
    [
        ("dv_profile5_undeclared.mkv", None, None, None, "dv_profile5"),
        ("dv_profile5_declares_ipt.mkv", "PQ", "IPT-PQ-C2", "BT.2020", "dv_profile5"),
        ("dv_profile5_declares_pq.mkv", "PQ", "BT.2020 non-constant", "BT.2020", "hdr"),
    ],
)
def test_a_profile_5_file_keeps_the_colours_its_video_declares(clip, transfer, matrix, primaries, kind):
    """MediaInfo 26.12 answers PQ for all three; on the HDR10 path the first two come out green and purple."""
    (track,) = read_media_info(str(CLIPS / clip)).video_tracks

    assert track.hdr_format_profile == "dvhe.05"
    assert (track.transfer_characteristics, track.matrix_coefficients, track.color_primaries) == (
        transfer,
        matrix,
        primaries,
    )
    assert track_dynamic_range(track) == kind


def test_a_file_without_a_profile_5_record_keeps_what_mediainfo_says():
    (track,) = read_media_info(str(CLIPS / "hdr10_tiny.mkv")).video_tracks

    assert track.transfer_characteristics == "PQ"
    assert track.matrix_coefficients == "BT.2020 non-constant"
    assert track_dynamic_range(track) == "hdr"


def test_a_playlist_named_like_a_video_reaches_no_address(tmp_path):
    """Given a file's name, MediaInfo fetches what a playlist lists, so any file in a library could send requests."""
    asked = []

    class Listener(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            self.send_error(404)

        def log_message(self, *args):
            """Keep the test's output quiet."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Listener)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    movie = tmp_path / "Movie.mkv"
    movie.write_text(
        f"#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:10.0,\nhttp://127.0.0.1:{server.server_port}/reboot\n#EXT-X-ENDLIST\n"
    )
    try:
        MediaInfo.parse(str(movie))
        if not asked:
            pytest.skip("this MediaInfo can't fetch an address, so there is nothing to check")
        asked.clear()
        read_media_info(str(movie))
    finally:
        server.shutdown()
        server.server_close()

    assert asked == []


def test_mediainfo_is_given_an_open_file_and_never_a_name(monkeypatch):
    """The check above needs a MediaInfo that can fetch an address; this one holds for any."""
    given = []
    parse = MediaInfo.parse.__func__

    def noting(cls, filename, **options):
        given.append(filename)
        return parse(cls, filename, **options)

    monkeypatch.setattr(MediaInfo, "parse", classmethod(noting))

    read_media_info(str(CLIPS / "hdr10_tiny.mkv"))

    assert [hasattr(what, "read") for what in given] == [True]


def test_a_spot_that_cannot_be_read_costs_only_the_details_after_it(monkeypatch):
    """A bad sector: FFmpeg gets most of such a file, so its details mustn't fail it first."""

    class BadSector(io.FileIO):
        def read(self, size=-1):
            if self.tell() >= 4096:
                raise OSError(errno.EIO, "Input/output error")
            return super().read(size)

    monkeypatch.setattr(media_details, "_READ_SIZE", 4096)
    monkeypatch.setattr(media_details, "open", BadSector, raising=False)

    (track,) = read_media_info(str(CLIPS / "hdr10_tiny.mkv")).video_tracks

    assert track.transfer_characteristics == "PQ"


def test_a_file_that_is_gone_is_an_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        read_media_info(str(tmp_path / "gone.mkv"))
