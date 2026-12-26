"""Tests for the advice processing/generator.py gives when the GPU or the working folder fails."""

import errno
import tempfile

import pytest


class TestGeneratorAdvice:
    """A node logs these lines too, but has none of the app's screens."""

    def test_a_node_says_its_temp_folder_is_where_an_io_error_may_come_from(self, monkeypatch):
        from media_preview_generator.processing import ffmpeg_exits

        monkeypatch.setenv("MODE", "node")

        advice = ffmpeg_exits.gpu_fallback_advice(ffmpeg_exits.FALLBACK_IO_ERROR)

        assert "the node's temp folder isn't full" in advice and "Settings" not in advice

    def test_a_folder_its_user_may_not_write_names_whose_user_to_let_in(self, monkeypatch):
        from media_preview_generator.processing import ffmpeg_exits

        refused = ffmpeg_exits.WorkingFolderError(errno.EACCES, "Permission denied", "/scratch/task/frames")
        monkeypatch.setenv("MODE", "node")

        assert ffmpeg_exits.working_folder_failure(refused) == (
            "Couldn't write the thumbnails: the node's temp folder /scratch/task/frames can't be written to "
            "(Permission denied). Let the node's user write to it (in Docker, check PUID and PGID), or choose another "
            "folder (NODE_TEMP_DIR)."
        )
        monkeypatch.delenv("MODE")
        assert "Let the app's user write to it" in ffmpeg_exits.working_folder_failure(refused)

    @pytest.mark.parametrize("kind", ["codec", "hwaccel", "signal", "stopped_part_way"])
    def test_a_nodes_gpu_to_cpu_retry_advice_names_no_screen_of_the_apps_own_devices(self, monkeypatch, kind):
        # A node's GPUs and CPU are worker-group members in the app; the app's GPU tuning doesn't list them.
        from media_preview_generator.processing import ffmpeg_exits

        monkeypatch.setenv("MODE", "node")

        advice = ffmpeg_exits.gpu_fallback_advice(kind)

        assert "Processing options" not in advice and "Settings → CPU" not in advice, advice
        assert "the app's" in advice or "this node's" in advice, advice

    def test_the_apps_retry_advice_names_screens_it_has(self, monkeypatch):
        from media_preview_generator.processing import ffmpeg_exits

        monkeypatch.delenv("MODE", raising=False)

        assert "under Settings → Workers." in ffmpeg_exits.gpu_fallback_advice(ffmpeg_exits.FALLBACK_CODEC)
        assert "under Settings → Processing options → GPU device tuning." in ffmpeg_exits.gpu_fallback_advice(
            ffmpeg_exits.FALLBACK_HWACCEL
        )

    @pytest.mark.parametrize("code", [errno.ENOSPC, errno.EROFS, errno.EACCES])
    def test_the_apps_working_folder_failure_names_no_settings_screen(self, monkeypatch, code):
        """Nothing in the app's Settings sets its working folder, so the fix is a bigger or writable disk for it."""
        from media_preview_generator.processing import ffmpeg_exits

        monkeypatch.delenv("MODE", raising=False)

        message = ffmpeg_exits.working_folder_failure(ffmpeg_exits.WorkingFolderError(code, "x", "/tmp/job/frames"))

        assert "Settings" not in message, message
        assert message.endswith(", or mount a bigger, writable disk at the container's temp folder."), message

    def test_a_working_folder_elsewhere_gets_its_bigger_disk_where_it_is(self, monkeypatch):
        """TMP_FOLDER=/transcode puts the frames on /transcode: a disk at the container's temp folder changes
        nothing."""
        from media_preview_generator.processing import ffmpeg_exits

        monkeypatch.delenv("MODE", raising=False)
        monkeypatch.setattr(tempfile, "gettempdir", lambda: "/tmp")
        full = ffmpeg_exits.WorkingFolderError(
            errno.ENOSPC, "No space left on device", "/transcode/frame_cache/frames-0"
        )

        message = ffmpeg_exits.working_folder_failure(full, "/transcode")

        assert "container's temp folder" not in message, message
        assert message.endswith("Free up space there, or mount a bigger, writable disk at /transcode."), message
