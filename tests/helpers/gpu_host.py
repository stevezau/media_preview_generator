"""A guard that keeps GPU tests off this machine's own tools."""

import pytest

from media_preview_generator.gpu import (
    detect,
)
from media_preview_generator.subprocesses import bounded_process


@pytest.fixture(autouse=True)
def _no_host_commands(monkeypatch):
    """Fail a test that would run this machine's FFmpeg, nvidia-smi, vainfo or lspci.

    Most of the helpers catch every exception, so raising alone would pass unnoticed: the call is recorded and fails
    the test when it ends.
    """
    unmocked = []

    def refuse(cmd, *_args, **_kwargs):
        unmocked.append(cmd)
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(bounded_process, "run_bounded", refuse)
    monkeypatch.setattr(detect, "log_system_info", lambda: None)
    monkeypatch.setattr(detect, "format_driver_label", lambda render_device, driver: f"driver: {driver}")
    yield
    assert not unmocked, f"commands run on this machine: {unmocked}"
