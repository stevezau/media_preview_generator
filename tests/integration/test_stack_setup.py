"""Tests of what prepares the live test stack: its scripts, its compose file and this folder's own helpers.

They need no container, so they run with the tooling tests and not with the ``integration`` marker.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from tests.integration import setup_servers
from tests.integration.conftest import (
    LIVE_TEST_TIMEOUT,
    cleanup_outputs,
    pytest_collection_modifyitems,
    server_credentials,
)

pytestmark = pytest.mark.tooling

HERE = Path(__file__).resolve().parent


def _run_script(script: Path, *arguments: str, fake: tuple[str, str], **environment: str):
    """Run a copied script with one command replaced: ``fake`` is its name and the bash body that stands in for it.

    An exported bash function rather than a file on the PATH, because ``/dev/shm``, where ``tmp_path`` can be, may be
    mounted without execute permission.
    """
    name, body = fake
    env = {**os.environ, **environment, f"BASH_FUNC_{name}%%": f"() {{ {body}\n}}"}
    return subprocess.run(["bash", str(script), *arguments], env=env, capture_output=True, text=True, check=False)


def _credentials(name: str) -> setup_servers.ServerCredentials:
    return setup_servers.ServerCredentials(
        name=name,
        server_id=f"{name}-id",
        version="1.2.3",
        access_token=f"{name}-token",
        user_id="",
        base_url=f"http://127.0.0.1/{name}",
        library_remote_path="/media/Movies",
    )


class TestSetupExitCode:
    @pytest.fixture(autouse=True)
    def env_file(self, tmp_path, monkeypatch):
        path = tmp_path / "servers.env"
        monkeypatch.setattr(setup_servers, "SERVERS_ENV", path)
        monkeypatch.setattr(sys, "argv", ["setup_servers.py"])
        return path

    @staticmethod
    def _replace_setups(monkeypatch, *, broken: tuple[str, ...] = ()) -> list[str]:
        """Replace each server's setup with a stub; returns the names in the order they were asked."""
        asked: list[str] = []

        def setup_for(name):
            def setup():
                asked.append(name)
                if name in broken:
                    raise RuntimeError(f"{name} is down")
                return _credentials(name)

            return setup

        monkeypatch.setattr(setup_servers, "SETUPS", {name: setup_for(name) for name in setup_servers.SETUPS})
        return asked

    def test_every_server_configured_is_a_success(self, env_file, monkeypatch, capsys):
        self._replace_setups(monkeypatch)

        assert setup_servers.main() == 0

        written = env_file.read_text(encoding="utf-8")
        for name in ("emby", "jellyfin", "plex"):
            assert f"{name.upper()}_SERVER_ID={name}-id" in written
        assert "plex 1.2.3" in capsys.readouterr().out

    @pytest.mark.parametrize("broken", ["emby", "plex", "jellyfin"])
    def test_one_failed_server_fails_the_run_and_keeps_the_others(self, env_file, monkeypatch, capsys, broken):
        asked = self._replace_setups(monkeypatch, broken=(broken,))

        assert setup_servers.main() == 1

        assert sorted(asked) == ["emby", "jellyfin", "plex"]
        written = env_file.read_text(encoding="utf-8")
        for name in ("emby", "jellyfin", "plex"):
            assert (f"{name.upper()}_SERVER_ID={name}-id" in written) is (name != broken)
        assert f"{broken} is down" in capsys.readouterr().err

    def test_only_the_requested_server_counts(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["setup_servers.py", "--server", "emby"])
        asked = self._replace_setups(monkeypatch, broken=("plex", "jellyfin"))

        assert setup_servers.main() == 0

        assert asked == ["emby"]

    def test_nothing_is_written_when_every_server_failed(self, env_file, monkeypatch):
        self._replace_setups(monkeypatch, broken=("emby", "plex", "jellyfin"))

        assert setup_servers.main() == 1

        assert not env_file.exists()


class TestJellyfinPluginBuild:
    """A local run must test the plugin source in this checkout, not an older build of it."""

    @pytest.fixture
    def plugin_dir(self, tmp_path, monkeypatch):
        plugin = tmp_path / "jellyfin-plugin"
        dll = plugin / "bin" / "Release" / "net9.0" / "Plugin.dll"
        for folder in (plugin / "Api", plugin / "obj", dll.parent):
            folder.mkdir(parents=True)
        for source in (plugin / "Plugin.csproj", plugin / "Api" / "Controller.cs"):
            source.write_text("source", encoding="utf-8")
            os.utime(source, (1_000, 1_000))
        dll.write_bytes(b"built")
        os.utime(dll, (2_000, 2_000))
        monkeypatch.setattr(setup_servers, "_PLUGIN_DIR", plugin)
        monkeypatch.setattr(setup_servers, "_PLUGIN_DLL", dll)
        return plugin

    @pytest.fixture
    def build(self, monkeypatch):
        run = MagicMock()
        monkeypatch.setattr(subprocess, "run", run)
        return run

    def test_a_build_newer_than_its_source_is_reused(self, plugin_dir, build):
        # A build writes .cs files of its own under obj/, and the last of them can be newer than the DLL.
        generated = plugin_dir / "obj" / "Plugin.AssemblyInfo.cs"
        generated.write_text("generated", encoding="utf-8")
        os.utime(generated, (3_000, 3_000))

        setup_servers._ensure_plugin_dll()

        build.assert_not_called()

    @pytest.mark.parametrize("edited", ["Plugin.csproj", "Api/Controller.cs"])
    def test_a_later_source_edit_rebuilds(self, plugin_dir, build, edited):
        os.utime(plugin_dir / edited, (3_000, 3_000))

        setup_servers._ensure_plugin_dll()

        command = build.call_args.args[0]
        assert command[-4:] == ["dotnet", "build", "-c", "Release"]
        assert f"{plugin_dir}:/src" in command

    def test_a_build_that_leaves_no_dll_is_an_error(self, plugin_dir, build):
        setup_servers._PLUGIN_DLL.unlink()

        with pytest.raises(RuntimeError, match="did not produce"):
            setup_servers._ensure_plugin_dll()

        build.assert_called_once()


class TestJellyfinRestart:
    """Jellyfin loads a plugin only when it starts, so a changed build needs a restart and nothing else does."""

    @pytest.fixture
    def stack(self, tmp_path, monkeypatch):
        """A configured Jellyfin running the current build. ``commands`` holds each compose command with the
        installed DLL's content when it ran."""
        dll = tmp_path / "Plugin.dll"
        dll.write_bytes(b"build one")
        stack = SimpleNamespace(dll=dll, plugins=tmp_path / "plugins", loaded=True, commands=[])

        def run(command, **kwargs):
            installed = [path.read_bytes() for path in stack.plugins.glob(f"*/{dll.name}")]
            stack.commands.append((command[-2], installed))

        def get(url, **kwargs):
            body = [{"Name": "Movies"}] if url.endswith("/VirtualFolders") else {"Id": "jf-id", "Version": "10.11.0"}
            return MagicMock(status_code=200, json=lambda: body)

        monkeypatch.setattr(setup_servers, "_ensure_plugin_dll", lambda: dll)
        monkeypatch.setattr(setup_servers, "_JF_PLUGINS", stack.plugins)
        monkeypatch.setattr(setup_servers, "_plugin_version", lambda: "10.11.0.1")
        monkeypatch.setattr(setup_servers, "_jf_existing_token", lambda: "token")
        monkeypatch.setattr(setup_servers, "_jf_plugin_loaded", lambda base_url: stack.loaded)
        monkeypatch.setattr(setup_servers.requests, "get", get)
        monkeypatch.setattr(subprocess, "run", run)
        setup_servers._install_plugin(dll)
        return stack

    def test_a_build_already_installed_and_loaded_is_left_alone(self, stack):
        setup_servers.setup_jellyfin()

        assert stack.commands == []

    def test_a_new_build_of_the_same_version_is_installed_while_jellyfin_is_stopped(self, stack):
        stack.dll.write_bytes(b"build two")

        setup_servers.setup_jellyfin()

        assert stack.commands == [("stop", [b"build one"]), ("start", [b"build two"])]

    def test_a_new_version_replaces_the_old_one(self, stack, monkeypatch):
        monkeypatch.setattr(setup_servers, "_plugin_version", lambda: "10.11.0.2")

        setup_servers.setup_jellyfin()

        assert [folder.name for folder in stack.plugins.iterdir()] == ["Media Preview Bridge_10.11.0.2"]
        assert [command for command, _ in stack.commands] == ["stop", "start"]

    def test_an_installed_build_jellyfin_has_not_loaded_restarts_it(self, stack):
        stack.loaded = False

        setup_servers.setup_jellyfin()

        assert [command for command, _ in stack.commands] == ["stop", "start"]


class TestMissingServer:
    """A server that isn't there skips a local run, and fails one that was promised real servers."""

    ENV = {"PLEX_URL": "http://127.0.0.1", "PLEX_SERVER_ID": "id"}

    @pytest.mark.parametrize(
        ("required", "outcome"), [("", pytest.skip.Exception), ("1", pytest.fail.Exception)], ids=["local", "required"]
    )
    def test_a_missing_key_skips_or_fails(self, monkeypatch, required, outcome):
        monkeypatch.setenv("REQUIRE_LIVE_SERVERS", required)

        # Both are caught: a skip that got out would end this test as skipped, not failed.
        with pytest.raises((pytest.skip.Exception, pytest.fail.Exception), match="PLEX_ACCESS_TOKEN") as raised:
            server_credentials(self.ENV, "PLEX", "URL", "SERVER_ID", "ACCESS_TOKEN")

        assert raised.type is outcome

    def test_a_configured_server_returns_its_keys(self, monkeypatch):
        monkeypatch.setenv("REQUIRE_LIVE_SERVERS", "1")

        assert server_credentials(self.ENV, "PLEX", "URL", "SERVER_ID") == self.ENV


class TestLiveTestTimeout:
    def test_a_test_in_this_folder_gets_the_long_limit(self, request):
        assert request.node.get_closest_marker("timeout").args == (LIVE_TEST_TIMEOUT,)

    @pytest.mark.parametrize(
        ("path", "own_limit", "added"),
        [(HERE / "test_x.py", None, 1), (HERE / "test_x.py", MagicMock(), 0), (HERE.parent / "test_x.py", None, 0)],
        ids=["this folder", "sets its own", "another folder"],
    )
    def test_the_limit_is_added_only_where_it_belongs(self, path, own_limit, added):
        item = MagicMock(path=path)
        item.get_closest_marker.return_value = own_limit

        pytest_collection_modifyitems([item])

        assert item.add_marker.call_count == added


def test_cleanup_removes_previews_of_any_width_and_interval(tmp_path):
    video = tmp_path / "Movie.mkv"
    video.touch()
    for name in ("Movie-320-5.bif", "Movie-320-5.bif.meta", "Movie-320-10.bif.meta", "Movie-480-10.bif"):
        (tmp_path / name).touch()
    (tmp_path / "Movie.trickplay" / "320 - 10x10").mkdir(parents=True)

    cleanup_outputs(tmp_path)

    assert list(tmp_path.iterdir()) == [video]


@pytest.mark.parametrize("server", ["emby", "jellyfin", "plex"])
def test_server_images_are_pinned_to_an_exact_version(server):
    compose = yaml.safe_load((HERE / "docker-compose.test.yml").read_text(encoding="utf-8"))
    _, _, tag = compose["services"][server]["image"].rpartition(":")

    assert re.fullmatch(r"\d+\.\d+\.\d+(\.\d+)*(-[0-9a-f]+)?", tag), tag


class TestGenerateTestMedia:
    @pytest.fixture
    def script(self, tmp_path):
        return Path(shutil.copy(HERE / "generate_test_media.sh", tmp_path))

    @staticmethod
    def _generate(script: Path, *, ffmpeg_status: int):
        return _run_script(script, fake=("ffmpeg", f'printf film > "${{@: -1}}"; return {ffmpeg_status}'))

    @staticmethod
    def _files(script: Path) -> list[Path]:
        return [path for path in (script.parent / "media").rglob("*") if path.is_file()]

    def test_every_clip_is_generated_once(self, script):
        first = self._generate(script, ffmpeg_status=0)
        clips = self._files(script)
        second = self._generate(script, ffmpeg_status=1)

        assert first.returncode == 0, first.stderr
        assert len(clips) == 6
        assert {clip.suffix for clip in clips} == {".mkv"}
        assert second.returncode == 0, "a clip that exists was generated again"

    def test_a_run_cut_short_leaves_no_half_written_clip(self, script):
        result = self._generate(script, ffmpeg_status=1)

        assert result.returncode != 0
        assert self._files(script) == []


class TestRecordCassettes:
    """``record-cassettes.sh`` may drop only what the run it starts can record again."""

    CASSETTES = HERE.parent / "servers" / "cassettes"
    OWN_SERVER_CLASSES = ("TestJellyfinItemMissingContract", "TestJellyfinTrickplayRegistrationContract")
    ENV = {
        "PLEX_URL": "http://127.0.0.1:32402",
        "PLEX_ACCESS_TOKEN": "plex-token",
        "EMBY_URL": "http://127.0.0.1:8096",
        "EMBY_ACCESS_TOKEN": "emby-token",
        "EMBY_USER_ID": "emby-user",
        "JELLYFIN_URL": "http://127.0.0.1:8097",
        "JELLYFIN_ACCESS_TOKEN": "jellyfin-token",
    }

    @pytest.fixture
    def repo(self, tmp_path):
        """A checkout with the script and an empty file for each committed cassette. ``runs.log`` gets one line per
        started test run: the Plex values it sees, then its arguments."""
        integration = tmp_path / "tests" / "integration"
        integration.mkdir(parents=True)
        shutil.copy(HERE / "record-cassettes.sh", integration)
        for cassette in self.CASSETTES.glob("*/*.yaml"):
            copy = tmp_path / "tests" / "servers" / "cassettes" / cassette.relative_to(self.CASSETTES)
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.touch()
        return tmp_path

    def _record(self, repo: Path, *arguments: str, **changed: str):
        integration = repo / "tests" / "integration"
        lines = [f"{key}={value}" for key, value in {**self.ENV, **changed}.items()]
        (integration / "servers.env").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return _run_script(
            integration / "record-cassettes.sh",
            *arguments,
            fake=("fake_python", 'echo "${VCR_PLEX_URL} ${VCR_PLEX_TOKEN} $*" >> "${RUNS_LOG}"'),
            PYTHON="fake_python",
            RUNS_LOG=str(repo / "runs.log"),
        )

    @staticmethod
    def _cassettes(repo: Path) -> set[Path]:
        root = repo / "tests" / "servers" / "cassettes"
        return {path.relative_to(root) for path in root.glob("*/*.yaml")}

    def test_clean_drops_only_what_it_records_again(self, repo):
        before = self._cassettes(repo)

        result = self._record(repo, "--clean")

        assert result.returncode == 0, result.stderr
        kept = self._cassettes(repo)
        assert {str(cassette.parent) for cassette in before - kept} == {
            "test_plex_vcr",
            "test_emby_vcr",
            "test_jellyfin_vcr",
        }
        recording = (repo / "runs.log").read_text(encoding="utf-8").splitlines()[0].split()
        for cassette in before:
            module, test_class = f"tests/servers/{cassette.parent}.py", cassette.name.split(".")[0]
            recorded = module in recording and f"{module}::{test_class}" not in recording
            assert (cassette not in kept) is recorded, cassette

    @pytest.mark.parametrize("own_server_class", OWN_SERVER_CLASSES)
    def test_clean_keeps_the_jellyfin_cassettes_this_stack_cannot_answer(self, repo, own_server_class):
        self._record(repo, "--clean")

        assert [path for path in self._cassettes(repo) if path.name.startswith(own_server_class)]

    def test_plex_values_use_names_the_suite_does_not_clear(self, repo):
        from media_preview_generator.upgrade import _ENV_MIGRATION_MAP

        result = self._record(repo)

        assert result.returncode == 0, result.stderr
        recording, token_check = (repo / "runs.log").read_text(encoding="utf-8").splitlines()
        assert recording.startswith("http://127.0.0.1:32402 plex-token -m pytest ")
        assert not {"VCR_PLEX_URL", "VCR_PLEX_TOKEN"} & {name for name, *_ in _ENV_MIGRATION_MAP}
        assert token_check.endswith("tests/test_cassettes_are_clean.py")

    def test_a_server_that_was_not_set_up_stops_it_before_anything_is_dropped(self, repo):
        before = self._cassettes(repo)

        result = self._record(repo, "--clean", PLEX_ACCESS_TOKEN="")

        assert result.returncode == 1
        assert "PLEX_ACCESS_TOKEN" in result.stderr
        assert self._cassettes(repo) == before
