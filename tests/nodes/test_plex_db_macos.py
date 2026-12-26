"""The Plex database node on macOS, run on any platform: macOS itself (statfs, the BSD lock layout, Plex's plist) is
faked here, and ``macos-node.yml`` runs this file on a real Mac, where the ``darwin_only`` tests use the real thing.

Plex for macOS keeps its preferences, its machine identifier among them, in
``~/Library/Preferences/com.plexapp.plexmediaserver.plist``, never in a Preferences.xml, and its data in
``~/Library/Application Support/Plex Media Server``.
"""

from __future__ import annotations

import ctypes
import fcntl
import os
import plistlib
import runpy
import sqlite3
import struct
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from media_preview_generator import filesystem
from media_preview_generator.nodes import protocol
from media_preview_generator.nodes.server import identity
from media_preview_generator.nodes.server import plex_db as plex_db_role
from media_preview_generator.plex_db import database as database_mod
from media_preview_generator.plex_db import locks, macplatform
from media_preview_generator.plex_db.errors import Capability
from tests.nodes.macos_sh import needs_bash, run_bash
from tests.nodes.plex_db_harness import entry_point

REPO_ROOT = Path(__file__).resolve().parents[2]
MACHINE = "mac-machine-id-0123"
ON_MACOS = sys.platform == "darwin"
darwin_only = pytest.mark.skipif(not ON_MACOS, reason="needs macOS itself")


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    """A macOS home folder with Plex's default data folder in it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "Library" / "Preferences").mkdir(parents=True)
    (tmp_path / "Library" / "Application Support" / "Plex Media Server").mkdir(parents=True)
    return tmp_path


def _write_prefs(home: Path, prefs: dict, *, fmt: plistlib.PlistFormat = plistlib.FMT_BINARY) -> None:
    with open(home / "Library" / "Preferences" / "com.plexapp.plexmediaserver.plist", "wb") as fh:
        plistlib.dump(prefs, fh, fmt=fmt)


def _statfs_answer(fs_type: bytes, mount_point: bytes) -> filesystem._StatFs:
    answer = filesystem._StatFs()
    answer.f_fstypename = fs_type
    answer.f_mntonname = mount_point
    return answer


class TestMacFilesystems:
    def test_the_struct_is_the_size_of_macos_statfs(self):
        # <sys/mount.h>, 64-bit inode layout: a wrong field size would read every name from the wrong offset.
        assert ctypes.sizeof(filesystem._StatFs) == 2168

    @pytest.mark.parametrize(
        ("fs_type", "local", "network"),
        [
            (b"apfs", True, False),
            (b"hfs", True, False),
            (b"smbfs", False, True),
            (b"nfs", False, True),
            (b"afpfs", False, True),
            (b"webdav", False, True),
            (b"exfat", False, False),
        ],
    )
    def test_statfs_names_decide_local_and_network(self, monkeypatch, fs_type, local, network):
        monkeypatch.setattr(filesystem, "_DARWIN", True)
        monkeypatch.setattr(filesystem, "_statfs", lambda _path: _statfs_answer(fs_type, b"/Volumes/Plex"))
        found = filesystem.filesystem_type("/Volumes/Plex/Library/db")
        assert found == fs_type.decode()
        assert filesystem.is_local_filesystem(found) is local
        assert filesystem.is_network_filesystem(found) is network

    def test_mount_of_is_statfs_mount_point_and_mount_root_is_unknown(self, monkeypatch):
        monkeypatch.setattr(filesystem, "_DARWIN", True)
        monkeypatch.setattr(filesystem, "_statfs", lambda _path: _statfs_answer(b"apfs", b"/System/Volumes/Data"))
        assert filesystem.mount_of("/Users/me/x") == ("/System/Volumes/Data", "apfs")
        assert filesystem.mount_root("/Users/me/x") is None

    def test_a_tests_own_mount_table_still_wins_on_macos(self, monkeypatch, tmp_path):
        # The publisher and role tests simulate network shares with a mount table; they run on a Mac too.
        monkeypatch.setattr(filesystem, "_DARWIN", True)
        monkeypatch.setattr(filesystem, "_statfs", lambda _path: _statfs_answer(b"apfs", b"/"))
        table = tmp_path / "mountinfo"
        table.write_text("22 1 259:2 / / rw - ext4 /dev/sda rw\n101 22 0:51 / /config rw - nfs4 nas:/c rw\n")
        assert filesystem.filesystem_type("/config/db", mountinfo_path=str(table)) == "nfs4"

    def test_a_failed_statfs_is_unknown_and_never_local(self, monkeypatch):
        monkeypatch.setattr(filesystem, "_DARWIN", True)
        monkeypatch.setattr(filesystem, "_statfs", lambda _path: None)
        assert filesystem.filesystem_type("/gone") is None
        assert filesystem.is_local_filesystem(filesystem.filesystem_type("/gone")) is False

    def test_the_undo_record_in_the_nodes_own_folder_on_a_mac_disk_is_kept(self, monkeypatch, tmp_path):
        monkeypatch.setattr(filesystem, "_DARWIN", True)
        monkeypatch.setattr(filesystem, "_statfs", lambda _path: _statfs_answer(b"apfs", b"/System/Volumes/Data"))
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "node"))
        (tmp_path / "node").mkdir()
        assert plex_db_role.undo_record_problem() == ""

    @darwin_only
    def test_real_statfs_reads_a_macs_own_disk(self, tmp_path):
        assert filesystem.filesystem_type(str(tmp_path)) == "apfs"
        assert filesystem.is_local_filesystem(filesystem.filesystem_type(os.path.expanduser("~")))
        assert filesystem.mount_of("/") == ("/", "apfs")


class TestTheLockProbeLayout:
    @pytest.mark.parametrize("layout", ["hhqqi", "qqihh"])
    def test_a_request_reads_back_as_the_lock_type_it_asked_about(self, monkeypatch, layout):
        monkeypatch.setattr(locks, "_FLOCK_FORMAT", layout)
        request = locks._flock_request(fcntl.F_WRLCK, 128, 1)
        assert locks._flock_type(request) == fcntl.F_WRLCK

    def test_macos_puts_start_length_and_pid_first(self, monkeypatch):
        monkeypatch.setattr(locks, "_FLOCK_FORMAT", "qqihh")
        start, length, pid, lock_type, whence = struct.unpack("qqihh", locks._flock_request(fcntl.F_WRLCK, 128, 1))
        assert (start, length, pid, lock_type, whence) == (128, 1, 0, fcntl.F_WRLCK, os.SEEK_SET)

    def test_linux_puts_type_and_whence_first(self, monkeypatch):
        monkeypatch.setattr(locks, "_FLOCK_FORMAT", "hhqqi")
        lock_type, whence, start, length, pid = struct.unpack("hhqqi", locks._flock_request(fcntl.F_WRLCK, 128, 1))
        assert (lock_type, whence, start, length, pid) == (fcntl.F_WRLCK, os.SEEK_SET, 128, 1, 0)

    def test_the_node_server_uses_select_on_macos_and_poll_elsewhere(self):
        from media_preview_generator.nodes.server import wsgi

        assert wsgi.USE_POLL is (not ON_MACOS)

    def test_this_platform_uses_its_own_layout(self):
        assert locks._FLOCK_FORMAT == ("qqihh" if ON_MACOS else "hhqqi")

    def test_the_probe_sees_another_process_holding_the_database(self, tmp_path):
        db = tmp_path / "com.plexapp.plugins.library.db"
        conn = sqlite3.connect(db, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE t(x)")
        conn.close()
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sqlite3, sys\n"
                "c = sqlite3.connect(sys.argv[1]); c.execute('SELECT * FROM t').fetchall()\n"
                "print('ready', flush=True); sys.stdin.read()\n",
                str(db),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        try:
            assert holder.stdout.readline().strip() == b"ready"
            assert locks._shm_dms_locked_elsewhere(str(db)) is True
        finally:
            holder.stdin.close()
            holder.wait(timeout=10)
        assert locks._shm_dms_locked_elsewhere(str(db)) is False


class TestPlexsPreferences:
    def test_the_default_folder_is_in_application_support(self, home):
        assert macplatform.default_plex_config_dir() == str(
            home / "Library" / "Application Support" / "Plex Media Server"
        )

    def test_a_data_folder_moved_behind_a_symlink_is_this_plex(self, home, tmp_path):
        # Plex for macOS has no setting for another folder: a moved one is a symlink from the default place.
        _write_prefs(home, {"ProcessedMachineIdentifier": MACHINE, "LocalAppDataPath": str(tmp_path / "ignored")})
        moved = tmp_path / "Volumes" / "Data" / "Plex Media Server"
        moved.mkdir(parents=True)
        os.rmdir(macplatform.default_plex_config_dir())
        os.symlink(moved, macplatform.default_plex_config_dir())
        assert macplatform.default_plex_config_dir() == str(
            home / "Library" / "Application Support" / "Plex Media Server"
        )
        assert macplatform.plex_machine_identifier(str(moved)) == MACHINE

    @pytest.mark.parametrize("fmt", [plistlib.FMT_BINARY, plistlib.FMT_XML])
    def test_the_machine_identifier_comes_from_the_plist(self, home, fmt):
        _write_prefs(home, {"ProcessedMachineIdentifier": MACHINE, "FriendlyName": "mac"}, fmt=fmt)
        folder = macplatform.default_plex_config_dir()
        assert macplatform.plex_machine_identifier(folder) == MACHINE

    def test_the_same_folder_spelled_another_way_is_this_plex(self, home):
        _write_prefs(home, {"ProcessedMachineIdentifier": MACHINE})
        spelled = home / "Library" / "Application Support" / "." / "Plex Media Server"
        assert macplatform.plex_machine_identifier(str(spelled)) == MACHINE

    def test_another_folder_is_some_other_plex(self, home, tmp_path):
        _write_prefs(home, {"ProcessedMachineIdentifier": MACHINE})
        other = tmp_path / "elsewhere" / "Plex Media Server"
        other.mkdir(parents=True)
        assert macplatform.plex_machine_identifier(str(other)) == ""

    @pytest.mark.parametrize(
        "contents",
        [
            None,
            b"not a plist",
            plistlib.dumps(["a", "list"]),
            # A damaged XML list raises ExpatError or LookupError, not plistlib's own exception.
            pytest.param(plistlib.dumps({"ProcessedMachineIdentifier": "x"})[:-20], id="cut_short_xml"),
            pytest.param(b'<?xml version="1.0" encoding="nope"?><plist><dict/></plist>', id="unknown_encoding"),
        ],
    )
    def test_a_missing_or_broken_plist_is_unknown(self, home, contents):
        if contents is not None:
            (home / "Library" / "Preferences" / "com.plexapp.plexmediaserver.plist").write_bytes(contents)
        assert macplatform.plex_machine_identifier(macplatform.default_plex_config_dir()) == ""

    def test_the_publisher_asks_the_plist_on_macos(self, home, monkeypatch):
        _write_prefs(home, {"ProcessedMachineIdentifier": MACHINE})
        monkeypatch.setattr(locks, "_PLEX_PREFS_IN_REGISTRY", False)
        monkeypatch.setattr(locks, "_PLEX_PREFS_IN_PLIST", True)
        assert plex_db_role.plex_machine_identifier(macplatform.default_plex_config_dir()) == MACHINE

    def test_off_macos_the_plist_is_never_read(self, home, monkeypatch):
        _write_prefs(home, {"ProcessedMachineIdentifier": MACHINE})
        monkeypatch.setattr(locks, "_PLEX_PREFS_IN_REGISTRY", False)
        monkeypatch.setattr(locks, "_PLEX_PREFS_IN_PLIST", False)
        assert plex_db_role.plex_machine_identifier(macplatform.default_plex_config_dir()) == ""


class TestALinuxPlexSharedIntoTheMac:
    """Plex in Docker on a Mac: its folder is shared into macOS, but its SQLite locks live in the Linux VM."""

    @pytest.fixture
    def folder(self, tmp_path, monkeypatch) -> Path:
        from tests.markers.plex_db_fixture import _make_db

        monkeypatch.setattr(locks, "_PLEX_PREFS_IN_PLIST", True)
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        return folder

    def _checks(self, tmp_path, folder):
        from tests.markers.plex_db_fixture import _mountinfo

        database = database_mod.LocalPlexDb(
            lambda: locks.plex_db_path(str(folder)), mountinfo_path=_mountinfo(tmp_path)
        )
        return database.file_checks(deadline=time.monotonic() + 5)

    def test_a_folder_with_a_preferences_xml_is_refused(self, tmp_path, folder):
        (folder / "Preferences.xml").write_text('<Preferences ProcessedMachineIdentifier="linux"/>')
        report = self._checks(tmp_path, folder)
        assert report.state is Capability.MISCONFIGURED
        assert report.details["linux_plex_prefs"] == str(folder / "Preferences.xml")
        assert "Plex for macOS never writes" in report.message

    def test_a_macos_plex_folder_goes_on_to_the_lock_check(self, tmp_path, folder):
        report = self._checks(tmp_path, folder)
        assert "linux_plex_prefs" not in report.details
        assert report.details["lock_holder"] is False

    def test_off_macos_a_preferences_xml_is_plexs_own(self, tmp_path, folder, monkeypatch):
        monkeypatch.setattr(locks, "_PLEX_PREFS_IN_PLIST", False)
        (folder / "Preferences.xml").write_text('<Preferences ProcessedMachineIdentifier="linux"/>')
        assert "linux_plex_prefs" not in self._checks(tmp_path, folder).details


@pytest.mark.usefixtures("clean_node_env")
class TestTheInstallersKey:
    def test_a_stored_key_replaces_the_key_and_keeps_the_id(self, tmp_path):
        first = identity.stored_key(str(tmp_path))
        node_id = identity.load_identity(str(tmp_path)).id
        identity.store_key(str(tmp_path), "k" * 32)
        loaded = identity.load_identity(str(tmp_path))
        assert loaded.key == "k" * 32 != first
        assert loaded.id == node_id
        assert identity.stored_key(str(tmp_path)) == "k" * 32

    def test_a_printed_key_is_never_announced_again(self, tmp_path):
        identity.stored_key(str(tmp_path))
        stored = (tmp_path / identity.IDENTITY_FILE).read_text()
        assert '"announced": true' in stored

    @pytest.mark.parametrize("bad", ["short", "has a space " * 3, "x" * 201])
    def test_a_bad_key_is_refused(self, tmp_path, bad):
        with pytest.raises(SystemExit):
            identity.store_key(str(tmp_path), bad)

    def test_the_node_user_is_the_macos_user(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "darwin")
        assert identity.node_user() == "the macOS user running the node"


class TestTheMacEntryPoint:
    def test_the_self_test_loads_the_database_role(self):
        """Both package builds run it, so a module missing from a package fails there. create_node_app imports the
        role only when it mounts it, so importing the node's app alone would not load it, or voice activity with it."""
        # The platform checks need Windows or a Mac, so they are stood in for: the imports are what's under test.
        script = (
            "import importlib.util, sys, types\n"
            "spec = importlib.util.spec_from_file_location('plex_db_node', sys.argv[1])\n"
            "entry = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(entry)\n"
            "entry.IS_MACOS = False\n"
            "entry._platform = lambda: types.SimpleNamespace(is_local_drive=lambda path: True)\n"
            "assert entry.self_test() == 0\n"
            "print('media_preview_generator.voice.plex_db' in sys.modules)\n"
        )
        entry = REPO_ROOT / "nodes" / "standalone" / "plex_db_node.py"
        result = subprocess.run(
            [sys.executable, "-c", script, str(entry)], capture_output=True, text=True, cwd=REPO_ROOT, check=False
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines()[-1] == "True"

    def test_it_listens_on_the_port_every_node_uses(self, monkeypatch):
        """The entry point spells the port out, so the two must be changed together."""
        monkeypatch.delenv("NODE_PORT", raising=False)
        assert entry_point()._parse([]).port == protocol.DEFAULT_PORT

    def test_the_nodes_folder_is_in_application_support(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HOME", str(tmp_path))
        entry = entry_point()
        monkeypatch.setattr(entry, "IS_MACOS", True)
        expected = tmp_path / "Library" / "Application Support" / "MediaPreviewGenerator" / "node"
        assert entry.node_config_dir() == str(expected)

    def test_plexs_folder_comes_from_macplatform(self, monkeypatch, home):
        entry = entry_point()
        monkeypatch.setattr(entry, "IS_MACOS", True)
        args = entry._parse(["--config-dir", str(home / "node")])
        args.plex_config_dir = None
        assert entry._plex_folder(args) == macplatform.default_plex_config_dir()

    def test_store_then_print_key(self, monkeypatch, tmp_path, capsys):
        monkeypatch.delenv("CONFIG_DIR", raising=False)
        monkeypatch.setenv("NODE_KEY", "m" * 32)
        entry = entry_point()
        assert entry.main(["--config-dir", str(tmp_path), "--store-key"]) == 0
        monkeypatch.delenv("NODE_KEY")
        assert entry.main(["--config-dir", str(tmp_path), "--print-key"]) == 0
        assert capsys.readouterr().out.strip() == "m" * 32

    def test_store_key_without_a_key_says_so(self, monkeypatch, tmp_path, capsys):
        monkeypatch.delenv("CONFIG_DIR", raising=False)
        monkeypatch.delenv("NODE_KEY", raising=False)
        entry = entry_point()
        assert entry.main(["--config-dir", str(tmp_path), "--store-key"]) == 1
        assert "NODE_KEY isn't set" in capsys.readouterr().err
        assert not (tmp_path / identity.IDENTITY_FILE).exists()

    @pytest.mark.parametrize(
        ("soft", "hard", "raised_to"),
        [(256, "unlimited", 2048), (256, 10240, 2048), (256, 1024, 1024), (4096, 10240, None)],
    )
    def test_the_open_file_limit_is_raised_within_the_hard_limit(self, monkeypatch, soft, hard, raised_to):
        import resource

        # launchd's default: soft 256, no hard limit.
        hard = resource.RLIM_INFINITY if hard == "unlimited" else hard
        calls = []
        monkeypatch.setattr(resource, "getrlimit", lambda _which: (soft, hard))
        monkeypatch.setattr(resource, "setrlimit", lambda _which, limits: calls.append(limits))
        entry_point()._raise_open_file_limit()
        assert calls == ([] if raised_to is None else [(raised_to, hard)])


@pytest.mark.parametrize(("system", "module"), [("windows", "winplatform"), ("macos", "macplatform")])
def test_a_package_spec_bundles_the_shared_lists_and_its_own_platform_module(system, module, monkeypatch):
    """Both packages hold the same program: what one leaves out or pulls in, the other does too."""
    analyses: list[dict] = []

    def analysis(scripts, **kwargs):
        analyses.append({**kwargs, "scripts": scripts})
        return types.SimpleNamespace(pure=[], scripts=[], binaries=[], datas=[])

    def built(*_args, **_kwargs):
        return None

    monkeypatch.setattr(sys, "path", list(sys.path))  # the spec adds nodes/standalone
    # The Windows spec asks PyInstaller for the tray's licence files; only a build machine has it.
    hooks = types.SimpleNamespace(copy_metadata=lambda _name: [])
    monkeypatch.setitem(sys.modules, "PyInstaller.utils.hooks", hooks)
    spec = REPO_ROOT / "nodes" / system / "plex-db-node.spec"
    runpy.run_path(
        str(spec),
        init_globals={"SPECPATH": str(spec.parent), "Analysis": analysis, "PYZ": built, "EXE": built, "COLLECT": built},
    )
    bundle = runpy.run_path(str(REPO_ROOT / "nodes" / "standalone" / "bundle.py"))

    # The node's own program is the first; Windows has a second for its tray.
    analysed = analyses[0]
    assert analysed["excludes"] == bundle["EXCLUDES"]
    assert analysed["hiddenimports"] == [*bundle["HIDDEN"], f"media_preview_generator.plex_db.{module}"]
    assert [os.path.realpath(path) for path in analysed["scripts"]] == [
        str(REPO_ROOT / "nodes" / "standalone" / "plex_db_node.py")
    ]


class TestTheInstaller:
    """install.sh runs in ``macos-node.yml``. These pin what it must keep doing."""

    SCRIPT = (REPO_ROOT / "nodes" / "macos" / "install.sh").read_text()
    UNINSTALL = (REPO_ROOT / "nodes" / "macos" / "uninstall.sh").read_text()

    def test_it_clears_the_download_quarantine(self):
        assert 'xattr -dr com.apple.quarantine "$install_dir"' in self.SCRIPT

    def test_it_never_runs_as_root(self):
        # The check lives in _common.sh's require_mac, which install.sh sources and calls before it changes anything.
        common = (REPO_ROOT / "nodes" / "macos" / "_common.sh").read_text()
        require_mac = common.split("require_mac() {", 1)[1].split("\n}", 1)[0]
        assert '[[ "$(id -u)" != "0" ]] || fail' in require_mac
        assert 'source "$here/_common.sh"' in self.SCRIPT
        assert self.SCRIPT.index("require_mac ") < self.SCRIPT.index("bootout_agent ")

    def test_it_keeps_the_key_in_node_json_not_in_the_agent(self):
        # The agent plist is readable by every user of the Mac; node.json is 0600.
        assert "--store-key" in self.SCRIPT

    def test_a_busy_port_after_the_stop_starts_the_old_node_again(self):
        stop = self.SCRIPT.index('bootout_agent "$label"')
        busy = self.SCRIPT.index('if port_busy "$port"', stop)
        restart = self.SCRIPT.index("start_the_old_node_again", busy)
        assert restart < self.SCRIPT.index("fail_port_busy", restart) < self.SCRIPT.index("rm -rf", restart)

    @needs_bash
    def test_a_refused_node_key_starts_the_old_node_again(self, tmp_path):
        agents = tmp_path / "Library" / "LaunchAgents"
        agents.mkdir(parents=True)
        (agents / "dev.mediapreviewgenerator.plexdbnode.plist").write_text("the installed node")
        source = tmp_path / "PlexDbNode"
        (source / "_internal").mkdir(parents=True)
        calls = tmp_path / "launchctl.log"
        fakes = {
            "uname": 'if [ "$1" = -m ]; then echo arm64; else echo Darwin; fi',
            "id": "echo 501",
            "launchctl": f'echo "$1" >>"{calls}"; [ "$1" != print ]',
            "plutil": "echo 1",
            "xattr": "true",
        }
        (tmp_path / "bin").mkdir()
        for name, body in fakes.items():
            fake = tmp_path / "bin" / name
            fake.write_text(f"#!/bin/sh\n{body}\n")
            fake.chmod(0o755)
        program = source / "PlexDbNode"
        program.write_text("#!/bin/sh\necho 'NODE_KEY is too short' >&2\nexit 1\n")
        program.chmod(0o755)
        env = {**os.environ, "HOME": str(tmp_path), "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}"}
        env["NODE_KEY"] = "short"

        # Port 1: nothing listens there, and the faked plutil says it is the installed node's.
        result = run_bash(f'"$BASH" ./install.sh --port 1 --source "{source}"', env=env)

        assert result.returncode != 0
        assert "Couldn't keep NODE_KEY" in result.stderr
        assert calls.read_text().split() == ["bootout", "print", "bootstrap"]

    def test_the_installer_ships_common_sh_with_the_uninstaller(self):
        assert "for extra in uninstall.sh _common.sh README.md" in self.SCRIPT

    def test_the_uninstaller_stops_the_node_with_the_shared_helper(self):
        assert 'source "$here/_common.sh"' in self.UNINSTALL
        assert 'bootout_agent "$label"' in self.UNINSTALL

    @pytest.mark.parametrize(
        ("flags", "left"),
        [
            ([], ["logs", "loudness-writes.jsonl", "node.json"]),
            (["--remove-data"], ["loudness-writes.jsonl"]),
            (["--remove-undo-record"], ["logs", "node.json"]),
            (["--remove-data", "--remove-undo-record"], []),
        ],
        ids=["program-only", "data", "undo-record", "both"],
    )
    @needs_bash
    def test_the_uninstaller_keeps_the_undo_record_unless_asked(self, tmp_path, flags, left):
        support = tmp_path / "Library" / "Application Support" / "MediaPreviewGenerator"
        (support / "PlexDbNode").mkdir(parents=True)
        node_dir = support / "node"
        (node_dir / "logs").mkdir(parents=True)
        for name in ("loudness-writes.jsonl", "node.json"):
            (node_dir / name).write_text("x")
        # launchd answers "no such job" once the node is booted out.
        launchctl = tmp_path / "bin" / "launchctl"
        launchctl.parent.mkdir()
        launchctl.write_text('#!/bin/sh\n[ "$1" != print ]\n')
        launchctl.chmod(0o755)
        # The script runs only on an Apple silicon Mac, as a user that isn't root.
        fakes = {"uname": 'if [ "$1" = -m ]; then echo arm64; else echo Darwin; fi', "id": "echo 501"}
        for name, body in fakes.items():
            fake = launchctl.parent / name
            fake.write_text(f"#!/bin/sh\n{body}\n")
            fake.chmod(0o755)
        env = {**os.environ, "HOME": str(tmp_path), "PATH": f"{launchctl.parent}{os.pathsep}{os.environ['PATH']}"}

        result = run_bash(f'"$BASH" ./uninstall.sh {" ".join(flags)}', env=env)

        assert result.returncode == 0, result.stderr
        assert not (support / "PlexDbNode").exists()
        assert sorted(path.name for path in node_dir.glob("*")) == left
