"""When pytest's temp folders may live in ``/dev/shm`` (tests/helpers/ram_temp.py)."""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from tests.helpers import ram_temp

pytestmark = pytest.mark.tooling

GB = 1024**3


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A machine to ask about: a RAM folder with ``free_gb``, run by ``uid``, with or without logind and lingering."""
    pwd = pytest.importorskip("pwd")
    accounts = {0: "root", 999: "daemon", 1000: "dev"}
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name=accounts[uid]))

    def ask(*, free_gb: float = 8, uid: int = 1000, logind: bool = True, lingering: tuple[str, ...] = ()) -> bool:
        shm, seats, linger = tmp_path / "shm", tmp_path / "seats", tmp_path / "linger"
        for folder in (shm, linger, *([seats] if logind else [])):
            folder.mkdir()
        for user in lingering:
            (linger / user).touch()
        monkeypatch.setattr(ram_temp.shutil, "disk_usage", lambda path: SimpleNamespace(free=int(free_gb * GB)))
        monkeypatch.setattr(os, "getuid", lambda: uid)
        root = ram_temp.ram_temp_root(shm, seats, linger)
        assert root in (None, str(shm))
        return root is not None

    return ask


def test_a_login_user_keeps_the_default_folder_because_logind_empties_shm_at_logout(machine):
    assert machine() is False


@pytest.mark.parametrize(
    "safe",
    [{"logind": False}, {"lingering": ("dev",)}, {"uid": 0}, {"uid": 999}, {"uid": 4242}],
    ids=["no-logind", "user-lingers", "root", "last-system-uid", "uid-without-an-account"],
)
def test_ram_is_used_when_no_logout_can_empty_it(machine, safe):
    assert machine(**safe) is True


def test_another_users_lingering_doesnt_count(machine):
    assert machine(lingering=("someone-else",)) is False


@pytest.mark.parametrize(("free_gb", "used"), [(4, True), (3.9, False)])
def test_ram_needs_room_for_a_run(machine, free_gb, used):
    assert machine(free_gb=free_gb, logind=False) is used


def test_a_machine_without_shm_keeps_the_default_folder(tmp_path):
    assert ram_temp.ram_temp_root(tmp_path / "missing") is None
