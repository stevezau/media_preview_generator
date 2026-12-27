"""Freed memory handed back to the system: where it runs, that it never raises, and who starts it."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock

import pytest

from media_preview_generator import memory_trim
from tests.helpers.waiting import wait_for


@pytest.fixture(autouse=True)
def _fresh_thread(monkeypatch):
    """Each test starts with no trim thread, and ends the one it made."""
    stop = threading.Event()
    monkeypatch.setattr(memory_trim, "_thread", None)
    monkeypatch.setattr(memory_trim, "_stop", stop)
    yield
    stop.set()


def _system(monkeypatch, platform_name: str, libc: str) -> MagicMock:
    """Pretend to run on ``platform_name`` with ``libc``; the C library returned records its calls."""
    library = MagicMock()
    library.malloc_trim.return_value = 1
    monkeypatch.setattr(memory_trim.sys, "platform", platform_name)
    monkeypatch.setattr(memory_trim.platform, "libc_ver", lambda: (libc, "2.39" if libc else ""))
    monkeypatch.setattr(memory_trim.ctypes, "CDLL", lambda *a, **kw: library)
    return library


def test_trims_on_glibc(monkeypatch, loguru_caplog):
    library = _system(monkeypatch, "linux", "glibc")

    with loguru_caplog.at_level("DEBUG"):
        assert memory_trim.trim_once() is True

    library.malloc_trim.assert_called_once_with(0)
    assert sum("Handed freed memory back" in record.getMessage() for record in loguru_caplog.records) == 1


@pytest.mark.parametrize("known", [True, False])
def test_the_debug_line_says_what_its_numbers_are_or_leaves_them_out(monkeypatch, loguru_caplog, known):
    _system(monkeypatch, "linux", "glibc")
    sizes = iter([900, 600] if known else [None, None])
    monkeypatch.setattr(memory_trim, "_used_mib", lambda: next(sizes))

    with loguru_caplog.at_level("DEBUG"):
        memory_trim.trim_once()

    [line] = [r.getMessage() for r in loguru_caplog.records if "Handed freed memory back" in r.getMessage()]
    numbers = ": 900 MiB resident plus swapped before, 600 after"
    assert line == "Handed freed memory back to the system" + (numbers if known else "")


@pytest.mark.parametrize(
    ("platform_name", "libc"), [("darwin", ""), ("win32", ""), ("linux", "")], ids=["macos", "windows", "musl"]
)
def test_noop_on_macos_windows_musl(monkeypatch, platform_name, libc):
    library = _system(monkeypatch, platform_name, libc)

    assert memory_trim.trim_once() is False
    assert memory_trim.start_memory_trim(0.01) is None
    library.malloc_trim.assert_not_called()


@pytest.mark.parametrize("fault", [OSError("no C library"), AttributeError("malloc_trim")], ids=["load", "symbol"])
def test_never_raises(monkeypatch, fault):
    _system(monkeypatch, "linux", "glibc")
    monkeypatch.setattr(memory_trim.ctypes, "CDLL", MagicMock(side_effect=fault))

    assert memory_trim.trim_once() is False


def test_trims_again_and_again_after_the_interval(monkeypatch):
    library = _system(monkeypatch, "linux", "glibc")

    thread = memory_trim.start_memory_trim(0.01)

    assert thread is not None and thread.daemon
    wait_for(lambda: library.malloc_trim.call_count >= 2)


def test_starts_once(monkeypatch):
    _system(monkeypatch, "linux", "glibc")

    first = memory_trim.start_memory_trim(60)

    assert memory_trim.start_memory_trim(60) is first
    assert first is not None and first.is_alive()


def test_the_app_starts_it(monkeypatch, tmp_path):
    from media_preview_generator.web import app as app_mod

    start = MagicMock()
    monkeypatch.setattr(app_mod, "start_memory_trim", start)

    app_mod.create_app(config_dir=str(tmp_path))

    start.assert_called_once_with()


def test_a_node_starts_it(monkeypatch):
    from media_preview_generator.nodes.server import wsgi

    start = MagicMock()
    monkeypatch.setattr(wsgi, "start_memory_trim", start)
    monkeypatch.setattr(wsgi, "_setup_logging", lambda: None)
    monkeypatch.setattr(wsgi, "env_from_files", lambda: None)
    monkeypatch.setattr(wsgi, "create_node_app", MagicMock())
    monkeypatch.setattr(wsgi, "create_node_server", MagicMock(side_effect=OSError("port taken")))
    monkeypatch.setenv("MODE", "node")

    assert wsgi.main(["--port", "8099"]) == 1

    start.assert_called_once_with()
