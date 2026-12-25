"""The Plex database node on Windows, run on any platform: Windows itself (the registry, the drive type) is faked.

Plex on Windows keeps its preferences -- its machine identifier among them -- in the registry
(``HKCU\\Software\\Plex, Inc.\\Plex Media Server``), never in a Preferences.xml, and names its files ``D:\\Media\\...``.
The Windows entry point (``nodes/standalone/plex_db_node.py``) has no container ``/config``. ``windows-node.yml`` runs
this file on a real Windows machine too.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
import types
from pathlib import Path

import pytest

from media_preview_generator.loudness import plex_db as loudness_db
from media_preview_generator.loudness.guard import LoudnessPlexDb
from media_preview_generator.markers.publishers import plex_db
from media_preview_generator.markers.publishers.base import Capability
from media_preview_generator.markers.publishers.plex_chapters import ChapterError, LocalChapters
from media_preview_generator.nodes.server import plex_db as plex_db_role
from media_preview_generator.nodes.server import winplatform, wsgi
from media_preview_generator.servers.ownership import apply_inverse_path_mappings
from tests.loudness.plex_fixture import BEFORE, FIELDS, FIX, PLEX_ANALYSED, PLEX_ITEM_TRIGGERS
from tests.markers.plex_db_fixture import _mountinfo
from tests.nodes.plex_db_harness import AUTH, FlaskSession, _extra, _publisher_through, _remote, entry_point, node_app

pytestmark = pytest.mark.usefixtures("plex_holds_the_database")

REPO_ROOT = Path(__file__).resolve().parents[2]
MACHINE = "plex-a"
VERSION = "1.43.4.12345-abc123"
WINDOWS_FILE = r"D:\Media\TV\Show\S01E01.mkv"


class _Key:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def registry(monkeypatch, tmp_path) -> dict:
    """This process is the Windows node, beside a Plex that runs as this user with its data in %LOCALAPPDATA%.

    Returns:
        Plex's registry values, for a test to change.
    """
    values = {winplatform.PLEX_MACHINE_ID_VALUE: MACHINE}
    winreg = types.ModuleType("winreg")
    winreg.HKEY_CURRENT_USER = object()

    def open_key(_root, path):
        if path != winplatform.PLEX_REGISTRY_KEY:
            raise FileNotFoundError(path)
        return _Key()

    def query_value(_key, name):
        if name not in values:
            raise FileNotFoundError(name)
        return values[name], 1

    winreg.OpenKey, winreg.QueryValueEx = open_key, query_value
    monkeypatch.setitem(sys.modules, "winreg", winreg)
    monkeypatch.setattr(winplatform, "IS_WINDOWS", True)
    monkeypatch.setattr(plex_db, "_PLEX_PREFS_IN_REGISTRY", True)
    monkeypatch.setattr(plex_db_role, "_ON_WINDOWS", True)
    monkeypatch.setattr(winplatform, "is_local_drive", lambda _p: True)
    monkeypatch.setattr(winplatform, "filesystem_label", lambda _p: "ntfs")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData"))
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "node-config"))
    return values


@pytest.fixture
def folder(registry, tmp_path) -> Path:
    """Plex's Windows data folder: a 1.43 WAL database with one episode at a ``D:\\`` path, and no Preferences.xml."""
    folder = tmp_path / "AppData" / "Plex Media Server"
    path = Path(plex_db.plex_db_path(str(folder)))
    path.parent.mkdir(parents=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("BEGIN;\n" + (FIX / "plex_schema_1_43.sql").read_text() + PLEX_ITEM_TRIGGERS + "\nCOMMIT;")
    conn.execute("INSERT INTO tags (id, tag, tag_type) VALUES (563, '', 12)")
    conn.execute("CREATE TABLE IF NOT EXISTS library_sections (id INTEGER PRIMARY KEY, section_type INTEGER)")
    conn.execute("INSERT INTO metadata_items (id, metadata_type, title) VALUES (1, 4, 'Ep')")
    conn.execute("INSERT INTO media_items (id, metadata_item_id, duration) VALUES (1, 1, 424000)")
    conn.execute("INSERT INTO media_parts (id, media_item_id, file) VALUES (1, 1, ?)", (WINDOWS_FILE,))
    conn.execute(
        'INSERT INTO media_streams (id, stream_type_id, "index", codec, extra_data, media_part_id, media_item_id) '
        "VALUES (11, 2, 1, 'aac', ?, 1, 1)",
        (BEFORE,),
    )
    conn.commit()
    conn.close()
    (tmp_path / "node-config").mkdir()
    return folder


@pytest.fixture
def node(folder, tmp_path):
    return node_app(str(folder), mountinfo_path=_mountinfo(tmp_path)).test_client()


class TestTheNodeKnowsWhichPlexItIsBeside:
    def test_from_the_registry_on_every_answer_that_names_it(self, folder, node):
        assert not (folder / "Preferences.xml").exists()
        assert plex_db_role.plex_machine_identifier(str(folder)) == MACHINE
        assert node.application.extensions[plex_db_role.EXTENSION].info_block()["machine_identifier"] == MACHINE
        assert node.get("/v1/ping", headers=AUTH).get_json()["result"]["machine_identifier"] == MACHINE
        checked = node.post("/v1/checks/file", json={"deadline_s": 5}, headers=AUTH).get_json()["result"]
        assert checked["machine_identifier"] == MACHINE

    def test_a_folder_that_isnt_this_users_plex_is_not_given_its_identity(self, folder, tmp_path):
        other = tmp_path / "Other" / "Plex Media Server"
        other.mkdir(parents=True)
        assert plex_db_role.plex_machine_identifier(str(other)) == ""

    def test_plexs_moved_data_folder_is_still_its_own(self, folder, registry, tmp_path, monkeypatch):
        registry[winplatform.PLEX_REGISTRY_VALUE] = str(tmp_path / "AppData")
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "elsewhere"))
        assert plex_db_role.plex_machine_identifier(str(folder)) == MACHINE


class TestEveryWriteRouteChecksThePlex:
    def test_loudness_is_ready_for_its_own_plex_and_refused_for_another(self, folder, tmp_path):
        def db(machine: str) -> LoudnessPlexDb:
            return LoudnessPlexDb(
                str(folder), label="w", identity=lambda: (machine, VERSION), mountinfo_path=_mountinfo(tmp_path)
            )

        assert db(MACHINE).capability(deadline=time.monotonic() + 10).state is Capability.READY
        refused = db("plex-b").capability(deadline=time.monotonic() + 10)
        assert refused.state is Capability.MISCONFIGURED and "Cannot prove" in refused.message

    def test_chapters_prove_their_own_plex_and_refuse_another(self, folder, tmp_path):
        chapters = LocalChapters(str(folder), mountinfo_path=_mountinfo(tmp_path))
        assert chapters.capability(MACHINE, VERSION, deadline=time.monotonic() + 10).state is Capability.READY
        with pytest.raises(ChapterError, match="Cannot prove"):
            chapters._identity("plex-b", VERSION)

    def test_a_chapter_registration_for_another_plex_is_refused(self, node):
        chapter = {"index": 1, "start_ms": 0, "end_ms": 1000, "thumb_url": "", "row_id": 1, "tag_id": 1}
        target = {
            "rating_key": 1,
            "media_id": 1,
            "part_id": 1,
            "bundle_hash": "a" * 40,
            "source_path": WINDOWS_FILE,
            "source_size": 70_000,
            "source_updated_at": None,
            "chapters": [chapter],
            "machine_identifier": "plex-b",
        }
        body = {
            "machine_identifier": "plex-b",
            "pms_version": VERSION,
            "deadline_s": 5,
            "target": target,
            "revisions": [{"index": 1, "sha256": "b" * 64}],
        }

        refused = node.post("/v1/chapters/register", json=body, headers=AUTH)

        assert refused.status_code == 409
        assert "Cannot prove" in refused.get_json()["error"]["message"]

    def test_markers_for_another_plex_are_refused_by_the_app(self, node):
        publisher = _publisher_through(FlaskSession(node), identity="plex-b")
        report = publisher.capability()
        assert report.state is Capability.AGENT_UNAVAILABLE
        assert report.details["agent"]["wrong_plex"] is True
        assert _publisher_through(FlaskSession(node), identity=MACHINE).capability().state is Capability.READY

    def test_library_health_for_another_plex_is_refused(self, node):
        body = {"section_ids": [1], "deadline_s": 5}
        refused = node.post("/v1/library-health/rows", json={**body, "machine_identifier": "plex-b"}, headers=AUTH)
        assert refused.status_code == 409
        assert "different Plex" in refused.get_json()["error"]["message"]
        answered = node.post("/v1/library-health/rows", json={**body, "machine_identifier": MACHINE}, headers=AUTH)
        assert answered.status_code == 200


class TestAWindowsPlexsFilesAreFound:
    MAPPINGS = [{"plex_prefix": "D:\\Media", "local_prefix": "/data"}]

    def test_loudness_finds_and_writes_a_file_plex_names_with_backslashes(self, node, folder):
        db, _ = _remote(node)
        plex_paths = apply_inverse_path_mappings("/data/TV/Show/S01E01.mkv", self.MAPPINGS)
        streams, in_plex = loudness_db.read_streams(db, plex_paths, deadline=time.monotonic() + 10)
        assert in_plex and [s.id for s in streams] == [11]
        assert loudness_db.write_stream(db, 11, FIELDS, deadline=time.monotonic() + 10, expected=streams[0])
        assert _extra(folder, "media_streams", 11) == PLEX_ANALYSED


class TestLibraryHealthReadsOnlyALocalDrive:
    def test_a_network_drive_is_refused_like_on_every_other_route(self, folder, tmp_path, monkeypatch):
        monkeypatch.setattr(winplatform, "is_local_drive", lambda _p: False)
        monkeypatch.setattr(winplatform, "filesystem_label", lambda _p: "network drive")
        # Windows has no mountinfo: the drive type alone has to refuse it.
        node = node_app(str(folder), mountinfo_path=str(tmp_path / "no-proc" / "mountinfo")).test_client()
        response = node.post("/v1/library-health/rows", json={"section_ids": [1], "deadline_s": 5}, headers=AUTH)
        assert response.status_code == 409
        error = response.get_json()["error"]
        assert error["state"] == Capability.NEEDS_LOCAL_DB.value and "network share" in error["message"]

    def test_a_fixed_disk_is_read(self, folder, tmp_path):
        node = node_app(str(folder), mountinfo_path=str(tmp_path / "no-proc" / "mountinfo")).test_client()
        response = node.post("/v1/library-health/rows", json={"section_ids": [1], "deadline_s": 5}, headers=AUTH)
        assert response.status_code == 200


@pytest.mark.usefixtures("clean_node_env")  # main() assigns to os.environ
class TestTheWindowsEntryPoint:
    @pytest.fixture
    def started(self, tmp_path, monkeypatch):
        """Run the entry point's main() up to serving; returns what the node app saw when it was created."""
        import media_preview_generator.nodes.server.app as node_app_module

        monkeypatch.delenv("CONFIG_DIR", raising=False)  # clean_node_env sets one
        monkeypatch.setenv("NODE_KEY", "k" * 32)
        seen: dict = {}

        def create_node_app(**kwargs):
            seen["config_dir"] = kwargs["config_dir"]
            seen["undo_record"] = loudness_db.write_log_path()
            seen["undo_problem"] = plex_db_role.undo_record_problem()
            return object()

        class Server:
            def run(self):
                seen["served"] = True

        def create_server(app, **kwargs):
            seen["server_settings"] = kwargs
            return Server()

        import waitress

        monkeypatch.setattr(waitress, "create_server", create_server)
        monkeypatch.setattr(wsgi, "_SO_EXCLUSIVEADDRUSE", None)  # on Windows the node would bind the port itself
        monkeypatch.setattr(node_app_module, "create_node_app", create_node_app)
        monkeypatch.setattr(plex_db_role, "_ON_WINDOWS", True)
        entry = entry_point()
        monkeypatch.setattr(entry, "_log_to", lambda d: os.path.join(d, "node.log"))
        node_dir = tmp_path / "LocalAppData" / "MediaPreviewGenerator" / "node"
        plex_dir = tmp_path / "Plex Media Server"
        plex_dir.mkdir()
        assert entry.main(["--config-dir", str(node_dir), "--plex-config-dir", str(plex_dir)]) == 0
        return node_dir, seen

    def test_the_loudness_undo_record_lives_in_the_nodes_own_folder(self, started):
        node_dir, seen = started
        assert seen["config_dir"] == str(node_dir)
        assert os.path.dirname(seen["undo_record"]) == str(node_dir)
        assert seen["undo_problem"] == ""

    def test_it_serves_with_the_same_request_limits_as_the_docker_node(self, started):
        _node_dir, seen = started
        settings = seen["server_settings"]
        assert seen["served"] is True
        assert settings["channel_timeout"] == wsgi.CHANNEL_TIMEOUT_S
        assert settings["max_request_body_size"] == wsgi.MAX_REQUEST_BODY_BYTES
        assert settings["connection_limit"] in (wsgi.CONNECTION_LIMIT, wsgi.SELECT_CONNECTION_LIMIT)
        assert settings["asyncore_use_poll"] is wsgi.USE_POLL and settings["ident"] == "mpg-plex-db-node"
        assert settings["outbuf_overflow"] == wsgi.OUTBUF_OVERFLOW_BYTES > settings["outbuf_high_watermark"]

    @pytest.mark.parametrize(
        ("host", "shown"),
        [("::", "[::]:9494"), ("fd42::101", "[fd42::101]:9494"), ("0.0.0.0", "0.0.0.0:9494")],
        ids=["any-ipv6", "one-ipv6-address", "any-ipv4"],
    )
    @pytest.mark.parametrize("listens", [True, False], ids=["listening", "cant-listen"])
    def test_the_address_it_logs_brackets_an_ipv6_host(self, tmp_path, monkeypatch, host, shown, listens):
        # "http://:::9494" for --host :: is no address anyone can open or paste (the Docker node's already wasn't).
        import waitress
        from loguru import logger

        import media_preview_generator.nodes.server.app as node_app_module

        monkeypatch.delenv("CONFIG_DIR", raising=False)
        monkeypatch.setenv("NODE_KEY", "k" * 32)

        def create_server(app, **kwargs):
            if not listens:
                raise OSError("Address already in use")
            return types.SimpleNamespace(run=lambda: None)

        monkeypatch.setattr(waitress, "create_server", create_server)
        monkeypatch.setattr(wsgi, "_SO_EXCLUSIVEADDRUSE", None)  # on Windows the node would bind the port itself
        monkeypatch.setattr(node_app_module, "create_node_app", lambda **kwargs: object())
        monkeypatch.setattr(plex_db_role, "_ON_WINDOWS", True)

        entry = entry_point()
        monkeypatch.setattr(entry, "_log_to", lambda d: os.path.join(d, "node.log"))
        plex_dir = tmp_path / "Plex Media Server"
        plex_dir.mkdir()
        lines: list[str] = []
        sink = logger.add(lambda message: lines.append(message.record["message"]), level="INFO")
        try:
            argv = ["--config-dir", str(tmp_path / "node"), "--plex-config-dir", str(plex_dir), "--host", host]
            code = entry.main([*argv, "--port", "9494"])
        finally:
            logger.remove(sink)
        if listens:
            assert code == 0 and f"Listening on http://{shown} ({wsgi.DEFAULT_THREADS} threads)" in lines
        else:
            assert (
                code == 1
                and f"Couldn't listen on {shown}: Address already in use. Another copy of the node may already be running."
                in lines
            )

    def test_a_windows_node_without_its_own_folder_writes_no_loudness(self, monkeypatch):
        monkeypatch.setattr(plex_db_role, "_ON_WINDOWS", True)
        monkeypatch.delenv("CONFIG_DIR", raising=False)  # clean_node_env sets one
        assert "CONFIG_DIR" in plex_db_role.undo_record_problem()

    def test_log_sinks_never_print_a_tracebacks_variables(self, tmp_path, monkeypatch):
        entry = entry_point()
        sinks: list[dict] = []
        monkeypatch.setattr(entry.logger, "remove", lambda *_a: None)
        monkeypatch.setattr(entry.logger, "add", lambda _sink, **kwargs: sinks.append(kwargs))
        monkeypatch.setattr(entry.logging, "basicConfig", lambda **_kw: None)
        entry._log_to(str(tmp_path))
        assert sinks and all(sink.get("diagnose") is False for sink in sinks)

    @pytest.mark.parametrize("installed_with_a_key", [False, True], ids=["key-it-made", "key-in-node-json"])
    def test_node_log_never_holds_the_key_it_announces(self, tmp_path, monkeypatch, installed_with_a_key):
        import secrets

        from loguru import logger

        from media_preview_generator.nodes.server import identity, nodelog

        node_dir = tmp_path / "node"
        if installed_with_a_key:
            # A node.json someone (an older install.ps1) wrote with the key and announced still false.
            node_dir.mkdir()
            (node_dir / "node.json").write_text(
                json.dumps({"id": "a" * 32, "key": secrets.token_hex(24), "announced": False})
            )
        entry = entry_point()
        assert entry.CONSOLE_ONLY == nodelog.SECRET_EXTRA
        add, sinks = logger.add, []
        try:
            with monkeypatch.context() as patched:
                patched.setattr(entry.logging, "basicConfig", lambda **_kw: None)
                # _log_to drops every sink first: keep the process's own, and take away only the ones it adds.
                patched.setattr(entry.logger, "remove", lambda *_a: None)
                patched.setattr(entry.logger, "add", lambda sink, **kwargs: sinks.append(add(sink, **kwargs)))
                log_file = entry._log_to(str(node_dir))
                me = identity.load_identity(str(node_dir))
                logger.info("an ordinary line")
                logger.complete()
        finally:
            for sink in sinks:
                logger.remove(sink)
        text = Path(log_file).read_text(encoding="utf-8")
        assert "an ordinary line" in text
        assert me.key not in text

    def test_undo_loudness_runs_the_undo_on_the_nodes_record_and_plexs_database(self, tmp_path, monkeypatch):
        from media_preview_generator.loudness import undo

        node_dir, plex_dir = tmp_path / "node", tmp_path / "Plex Media Server"
        node_dir.mkdir()
        (node_dir / "loudness-writes.jsonl").write_text("")
        calls: list[list[str]] = []
        monkeypatch.setattr(undo, "main", lambda argv: calls.append(argv) or 0)
        monkeypatch.delenv("CONFIG_DIR", raising=False)
        entry = entry_point()
        argv = ["--config-dir", str(node_dir), "--plex-config-dir", str(plex_dir), "--undo-loudness", "--dry-run"]
        assert entry.main(argv) == 0
        assert calls == [
            [
                "--db",
                plex_db.plex_db_path(str(plex_dir)),
                "--log",
                str(node_dir / "loudness-writes.jsonl"),
                "--dry-run",
            ]
        ]

    @staticmethod
    def _undo_with_record(tmp_path, monkeypatch, databases: list[str], *extra: str) -> tuple[int, list[list[str]]]:
        from media_preview_generator.loudness import undo

        node_dir = tmp_path / "node"
        node_dir.mkdir()
        lines = [
            json.dumps({"format": 2, "kind": "intent", "database": {"path": db, "device": 1, "inode": 2}})
            for db in databases
        ]
        (node_dir / "loudness-writes.jsonl").write_text("\n".join([*lines, '{"cut short']) + "\n")
        calls: list[list[str]] = []
        monkeypatch.setattr(undo, "main", lambda argv: calls.append(argv) or 0)
        monkeypatch.delenv("CONFIG_DIR", raising=False)
        code = entry_point().main(["--config-dir", str(node_dir), "--undo-loudness", *extra])
        return code, calls

    def test_undo_loudness_finds_the_database_its_record_names(self, tmp_path, monkeypatch):
        """A node installed with -PlexConfigDir: the undo needs no folder, because every record names its database."""
        moved = r"D:\PlexData\Plex Media Server\Plug-in Support\Databases\com.plexapp.plugins.library.db"
        code, calls = self._undo_with_record(tmp_path, monkeypatch, [moved, moved])
        assert code == 0
        assert calls == [["--db", moved, "--log", str(tmp_path / "node" / "loudness-writes.jsonl")]]

    def test_an_explicit_plex_folder_still_wins(self, tmp_path, monkeypatch):
        plex_dir = tmp_path / "Plex Media Server"
        code, calls = self._undo_with_record(
            tmp_path, monkeypatch, ["/recorded.db"], "--plex-config-dir", str(plex_dir)
        )
        assert code == 0 and calls[0][:2] == ["--db", plex_db.plex_db_path(str(plex_dir))]

    def test_a_record_of_two_databases_asks_which_one(self, tmp_path, monkeypatch, capsys):
        code, calls = self._undo_with_record(tmp_path, monkeypatch, ["/a.db", "/b.db"])
        assert (code, calls) == (2, [])
        assert "--plex-config-dir" in capsys.readouterr().err

    def test_undo_loudness_without_a_record_says_so(self, tmp_path, capsys, monkeypatch):
        monkeypatch.delenv("CONFIG_DIR", raising=False)
        entry = entry_point()
        argv = ["--config-dir", str(tmp_path / "node"), "--plex-config-dir", str(tmp_path), "--undo-loudness"]
        assert entry.main(argv) == 1
        assert "No loudness undo record" in capsys.readouterr().err


@pytest.mark.parametrize("path", ["nodes/plex-db/Dockerfile", "wrapper.sh"])
def test_no_start_command_gives_the_node_its_own_thread_count(path):
    # wsgi.DEFAULT_THREADS is the one number. A start command with its own drifts from it: with 4 an app's workers
    # queued their requests, and the node's health check behind them.
    lines = (REPO_ROOT / path).read_text(encoding="utf-8").replace("\\\n", " ").splitlines()
    commands = [line for line in lines if "nodes.server.wsgi" in line and not line.lstrip().startswith("#")]

    assert commands and [line for line in commands if "--threads" in line] == []


COMMON = (REPO_ROOT / "nodes" / "windows" / "_common.ps1").read_text()


class TestTheInstaller:
    """install.ps1 can't run here; ``windows-node.yml`` runs it. These pin what it must never do again."""

    SCRIPT = (REPO_ROOT / "nodes" / "windows" / "install.ps1").read_text()

    def test_the_node_writes_and_reads_its_key_not_the_script(self):
        # Writing node.json itself, the script accepted keys every other install refuses.
        assert "ConvertTo-Json" not in self.SCRIPT and "WriteAllText" not in self.SCRIPT
        assert "--config-dir $NodeDir --print-key" in self.SCRIPT

    def test_it_installs_the_uninstaller_with_the_program(self):
        # The unzipped download may be long gone when the node is removed.
        assert "Copy-Item -Force $Uninstaller, $Common $InstallDir" in self.SCRIPT

    def test_the_key_is_kept_before_the_running_node_is_stopped(self):
        # A refused key must change nothing. And neither the logon entry nor the boot task passes this session's
        # NODE_KEY: a node started before node.json holds it would expect a key nobody was shown.
        kept = self.SCRIPT.index("--config-dir $NodeDir --store-key")
        assert kept < self.SCRIPT.index("Stop-Process -Force")
        assert kept < self.SCRIPT.index("Start-Process -FilePath $Exe")
        assert kept < self.SCRIPT.index("Start-ScheduledTask")

    def test_at_startup_registers_a_boot_task_for_this_user(self):
        task = self.SCRIPT.split("if ($AtStartup) {", 1)[1].split("} elseif ($HadTask) {", 1)[0]
        assert "-LogonType S4U" in task  # this user, no password stored
        assert "New-ScheduledTaskTrigger -AtStartup" in task

    def test_the_logon_entry_goes_only_once_the_task_is_registered(self):
        # Removed first, a declined administrator prompt would leave the node with nothing to start it. Kept beside the
        # task, it would start a second copy that can't take the port.
        assert "$BootTask = ($AtStartup -and -not $failure) -or $KeptTask" in self.SCRIPT
        took = self.SCRIPT.split("if ($BootTask) {", 1)[1].split("} else {", 1)[0]
        assert "Remove-ItemProperty -Path $RunKey -Name $RunValue" in took
        assert self.SCRIPT.count("Remove-ItemProperty -Path $RunKey") == 1

    def test_the_firewall_rule_also_clears_windows_own_block_rules(self):
        # Dismissing Windows' firewall question blocks the program, and a block beats the rule this adds.
        firewall = self.SCRIPT.split("if ($AddFirewallRule) {", 1)[1].split("\n}\n", 1)[0]
        assert "`$_.Action -eq 'Block'" in firewall and "Remove-NetFirewallRule" in firewall
        assert "`$_.Program -eq $(ConvertTo-Literal $Exe)" in firewall

    def test_a_boot_task_it_could_not_change_stays_the_only_starter(self):
        # Declined while updating: the old task is still registered, so the logon entry would start a second copy, and
        # the marker the uninstaller needs (the folder was replaced) has to be written again.
        kept = self.SCRIPT.split("if ($failure -and $HadTask) {", 1)[1].split("$BootTask =", 1)[0]
        assert "Start-ScheduledTask -TaskName $TaskName" in kept and "$KeptTask = $true" in kept
        marker = self.SCRIPT.split("if ($BootTask -or ($failure -and $HadTask)) {", 1)[1].split("}", 1)[0]
        assert "Set-Content -LiteralPath $TaskMarker" in marker


class TestTheUninstaller:
    """uninstall.ps1 can't run here; ``windows-node.yml`` runs it. The loudness undo record is the only way to put
    Plex's audio tracks back, so removing the node's data must not take it unless asked to by name."""

    SCRIPT = (REPO_ROOT / "nodes" / "windows" / "uninstall.ps1").read_text()

    def test_it_names_the_record_the_node_writes(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        assert f'$UndoRecord = "{os.path.basename(loudness_db.write_log_path())}"' in self.SCRIPT

    def test_remove_data_keeps_the_undo_record_unless_it_is_asked_for(self):
        assert "if ($_.Name -eq $UndoRecord) { $RemoveUndoRecord } else { $RemoveData }" in self.SCRIPT

    def test_it_steps_out_of_the_program_folder_before_deleting_it(self):
        # Run from its installed copy, it deletes the folder it runs from; Windows can't delete a working folder.
        left = self.SCRIPT.index("Set-Location $env:USERPROFILE")
        assert left < self.SCRIPT.index("Remove-Item -Recurse -Force $InstallDir")
        assert "[Environment]::CurrentDirectory = $env:USERPROFILE" in self.SCRIPT

    def test_it_removes_the_boot_task_install_marked(self):
        # One name, from _common.ps1: the installer writes the file the uninstaller looks for.
        installer = (REPO_ROOT / "nodes" / "windows" / "install.ps1").read_text()
        assert "Set-Content -LiteralPath $TaskMarker" in installer
        assert self.SCRIPT.index("Test-Path $TaskMarker") < self.SCRIPT.index("Remove-Item -Recurse -Force $InstallDir")
        assert "Unregister-ScheduledTask" in self.SCRIPT

    def test_it_says_where_the_kept_record_is(self):
        assert '" Its loudness undo record stays: $record"' in self.SCRIPT

    def test_a_normal_window_still_finds_the_firewall_rule(self):
        # Get-NetFirewallRule is "Access is denied" without elevation, so the rule was left behind.
        assert "if (Get-NetFirewallRule" not in self.SCRIPT
        assert "if (Test-FirewallRule) {" in self.SCRIPT and "HNetCfg.FwPolicy2" in COMMON


def test_the_wait_is_for_the_task_not_for_a_process_it_cannot_see():
    # A normal window can't read the path of the task's elevated node, so a wait on it ended at once and the copy
    # hit files the node still held.
    wait = COMMON[COMMON.index("function Wait-TaskStopped") :]
    wait = wait[: wait.index("\n}\n")]
    assert 'if (-not $task -or $task.State -ne "Running") { return }' in wait


@pytest.mark.parametrize("name", ["install.ps1", "uninstall.ps1"])
def test_it_waits_for_the_task_before_it_stops_the_processes(name):
    script = (REPO_ROOT / "nodes" / "windows" / name).read_text()
    stop = script.index("Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue")
    assert script.index("Wait-TaskStopped", stop) < script.index("Get-OwnNode | Stop-Process", stop)


@pytest.mark.parametrize("name", ["install.ps1", "uninstall.ps1"])
def test_it_loads_the_shared_helpers_before_it_uses_them(name):
    script = (REPO_ROOT / "nodes" / "windows" / name).read_text()
    loaded = script.index("\n. $Common\n")
    assert "Couldn't find _common.ps1 next to this script" in script[:loaded]
    shared = re.findall(r"^(?:function )?(\$?[A-Za-z][\w-]*)(?: =|\(| \{)", COMMON, re.M)
    assert "Wait-TaskStopped" in shared and "$TaskName" in shared
    # One definition: a second copy is what let the two scripts drift apart.
    assert [n for n in shared if re.search(rf"^(function {re.escape(n)}\b|{re.escape(n)} =)", script, re.M)] == []


@pytest.mark.parametrize("name", ["install.ps1", "uninstall.ps1", "_common.ps1"])
def test_it_never_reads_a_property_of_a_task_that_may_not_exist(name):
    # Strict mode stops the script there when there's no task: every plain logon install failed to uninstall.
    script = (REPO_ROOT / "nodes" / "windows" / name).read_text()
    assert "-ErrorAction SilentlyContinue).State" not in script


def test_off_windows_the_preferences_file_beside_the_database_names_plex(tmp_path, monkeypatch):
    folder = tmp_path / "Plex Media Server"
    folder.mkdir()
    (folder / "Preferences.xml").write_text(f'<Preferences ProcessedMachineIdentifier="{MACHINE}"/>')
    monkeypatch.setattr(plex_db, "_PLEX_PREFS_IN_REGISTRY", False)
    assert plex_db_role.plex_machine_identifier(str(folder)) == MACHINE
    (folder / "Preferences.xml").write_text(json.dumps({"not": "xml"}))
    assert plex_db_role.plex_machine_identifier(str(folder)) == ""
