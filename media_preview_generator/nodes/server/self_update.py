"""A Mac worker node updating itself to the app's version: it downloads that commit's installer and runs it.

The app only names a version and a commit. The node downloads from this project alone, and only a commit in the history
of its main or dev branch: GitHub serves the commits of anyone's fork under this repository's address too.

The installer stops this process, so how an update ended is read from the update folder afterwards.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any

import requests
from loguru import logger

from ...app_release import API_URL, REPOSITORY
from ...utils import atomic_json_save
from .. import protocol

RAW_URL = f"https://raw.githubusercontent.com/{REPOSITORY}"
BRANCHES = ("main", "dev")
INSTALLER = "install-worker.sh"
# The installer's folder. All its files are downloaded: a node can't know which ones a later version's installer needs.
# The folders in it aren't, so what the installer reads beside it stays directly in this one.
INSTALLER_FOLDER = "nodes/macos"
MAX_DOWNLOAD_BYTES = 2 * 1024 * 1024
TIMEOUT_S = (10.0, 30.0)
# How long the files running here are waited for.
WAIT_LIMIT_S = 30 * 60.0
POLL_S = 2.0
FAILURE_MAX = 500
_COMMIT = re.compile(r"[0-9a-f]{40}")
# check_version's pattern in install-worker.sh.
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(\.dev[0-9]+)?(\+[A-Za-z0-9.]+)?")
# A file name with no folder in it.
_FILE_NAME = re.compile(r"(?!\.{1,2}$)[A-Za-z0-9._-]+")
# All the installer inherits: nothing of the node's own settings, which hold its key and code.
_INHERITED = ("HOME", "USER", "LOGNAME", "TMPDIR", "LANG")
_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
_ICON_APP = "Applications/Media Preview Node.app"


class UpdateRunning(Exception):
    """An update is already running on this node."""


class _UpdateFailed(Exception):
    """Why the update can't go on, for the person who asked."""


class SelfUpdate:
    """This node's update: at most one at a time, its progress kept in ``folder``.

    Args:
        folder: Where the installer, its log and the update's record go.
        running: How many tasks run here now.
        version: This process's version.
        build: This process's commit.
        session: For tests: what asks GitHub.
        clock: For tests: monotonic seconds.
        api_url: For tests: GitHub's API for this repository.
        raw_url: For tests: where this repository's files are downloaded.
        poll_s: For tests: how often running tasks are counted while waiting.
    """

    def __init__(
        self,
        folder: str,
        running: Callable[[], int],
        version: str,
        build: str,
        *,
        session: requests.Session | None = None,
        clock: Callable[[], float] = time.monotonic,
        api_url: str = API_URL,
        raw_url: str = RAW_URL,
        poll_s: float = POLL_S,
    ) -> None:
        self._folder = folder
        self._running = running
        self._version = version
        self._build = build
        self._session = session or requests.Session()
        self._clock = clock
        self._api_url = api_url
        self._raw_url = raw_url
        self._poll_s = poll_s
        self._lock = threading.RLock()
        # The installer this process started; one started before a restart is known only by its pid.
        self._installer: Any = None
        # The stored record asked for the version running now.
        self._arrived = False
        self._record = self._load()
        self._settle_stored()

    def block(self) -> dict[str, str]:
        """``/v1/info``'s ``update``: ``{"state", "version", "message"}``."""
        with self._lock:
            if self._arrived:
                self._forget_once_installed()
                return dict.fromkeys(("state", "version", "message"), "")
            if self._record.get("state") == "installing" and not self._installer_alive():
                self._failed(self._installer_said())
            return {key: str(self._record.get(key) or "") for key in ("state", "version", "message")}

    def start(self, version: object, commit: object) -> None:
        """Update to ``version`` built from ``commit``, in the background.

        Raises:
            ValueError: ``version`` or ``commit`` isn't one.
            UpdateRunning: An update is already running.
        """
        if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
            raise ValueError("commit must be a full commit: 40 characters of 0-9 and a-f")
        if not isinstance(version, str) or not _VERSION.fullmatch(version):
            raise ValueError("version must be an app version, like 1.2.3")
        with self._lock:
            if self.block()["state"] in protocol.UPDATE_RUNNING:
                raise UpdateRunning("This node is already updating.")
            self._installer = None
            self._arrived = False
            self._record = {
                "version": version,
                "commit": commit,
                "state": "waiting",
                "message": "",
                "pid": None,
            }
            self._save()
        logger.info("Updating this node from {} to {} (commit {})", self._version, version, commit[:7])
        threading.Thread(target=self._run, args=(version, commit), name="node-update", daemon=True).start()

    def _path(self, name: str) -> str:
        return os.path.join(self._folder, name)

    def _load(self) -> dict[str, Any]:
        try:
            with open(self._path("update.json"), encoding="utf-8") as handle:
                record = json.load(handle)
        except (OSError, ValueError):
            return {}
        if not isinstance(record, dict) or record.get("state") not in protocol.UPDATE_RUNNING | {"failed"}:
            return {}
        return record if all(isinstance(record.get(key), str) for key in ("version", "commit")) else {}

    def _save(self) -> None:
        try:
            os.makedirs(self._folder, mode=0o700, exist_ok=True)
            os.chmod(self._folder, 0o700)
            atomic_json_save(self._path("update.json"), self._record, permissions=0o600)
        except OSError as exc:
            logger.warning("Couldn't record the update in {}: {}", self._folder, exc)

    def _settle_stored(self) -> None:
        """What became of the update a previous process was running."""
        if not self._record:
            return
        self._arrived = (self._record["version"], self._record["commit"]) == (self._version, self._build)
        if self._arrived:
            logger.info("Updated this node to {}", self._version)
        elif self._record["state"] in ("waiting", "downloading"):
            self._failed("The node restarted before the update finished. Try again.")
        self.block()

    def _forget_once_installed(self) -> None:
        """Remove the record once the installer can't put the old version back, which would need it.

        Only the record: bash reads a script as it goes, so the installer's folder stays.
        """
        # Alive first: an installer writes its failure before it ends.
        if not self._record or self._installer_alive() or os.path.exists(self._path("failure")):
            return
        self._record = {}
        try:
            os.remove(self._path("update.json"))
        except OSError as exc:
            logger.warning("Couldn't remove {}: {}", self._path("update.json"), exc)

    def _installer_alive(self) -> bool:
        if self._installer is not None:
            return self._installer.poll() is None
        pid = self._record.get("pid")
        if type(pid) is not int or pid <= 0:
            return False
        try:
            # -ww: macOS cuts the command at 79 characters without it. The name check: pids are used again.
            found = subprocess.run(
                ["/bin/ps", "-ww", "-o", "command=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return INSTALLER in found.stdout

    def _installer_said(self) -> str:
        """The installer's own reason, else where to read what happened."""
        try:
            with open(self._path("failure"), encoding="utf-8", errors="replace") as handle:
                said = handle.readline(FAILURE_MAX).strip()
        except OSError:
            said = ""
        return (
            protocol.relayed_text(said, FAILURE_MAX)
            or f"The installer stopped. Its log is {self._path('install.log')}."
        )

    def _set(self, **fields: Any) -> None:
        with self._lock:
            self._record = {**self._record, **fields}
            self._save()

    def _failed(self, message: str) -> None:
        logger.error("The update to {} failed: {}", self._record.get("version"), message)
        self._set(state="failed", message=message)

    def _run(self, version: str, commit: str) -> None:
        try:
            self._wait_for_tasks()
            self._set(state="downloading")
            self._check_commit(commit)
            self._download(commit)
            self._install(version, commit)
        except _UpdateFailed as exc:
            self._failed(str(exc))
        except Exception:
            logger.opt(exception=True).error("The update stopped on an unexpected error")
            self._failed("An unexpected error stopped the update. The node's log has the details.")

    def _wait_for_tasks(self) -> None:
        deadline = self._clock() + WAIT_LIMIT_S
        while self._running():
            if self._clock() >= deadline:
                raise _UpdateFailed(
                    f"Files were still running on this node after {WAIT_LIMIT_S / 60:g} minutes. "
                    "Try again when they finish."
                )
            time.sleep(self._poll_s)

    def _get(self, url: str) -> tuple[int, bytes]:
        """The status and body at ``url``. No redirect is followed: it could lead to another host."""
        try:
            with self._session.get(url, timeout=TIMEOUT_S, allow_redirects=False, stream=True) as response:
                body = bytearray()
                for piece in response.iter_content(64 * 1024):
                    body += piece
                    if len(body) > MAX_DOWNLOAD_BYTES:
                        raise _UpdateFailed("Couldn't download the installer: a file is too large.")
                return response.status_code, bytes(body)
        except requests.RequestException as exc:
            raise _UpdateFailed(
                "This node couldn't reach GitHub. Check its internet connection and try again."
            ) from exc

    def _check_commit(self, commit: str) -> None:
        """Go on only when GitHub says the commit is on main or dev; no answer is a no."""
        for branch in BRANCHES:
            # A later page: the first one lists every changed file, megabytes of them.
            status, body = self._get(f"{self._api_url}/compare/{commit}...{branch}?per_page=1&page=2")
            if status == 404:
                continue
            if status != 200:
                raise _UpdateFailed(
                    f"Couldn't check the new version with GitHub: it answered HTTP {status}. Try again later."
                )
            try:
                answer = json.loads(body)
                verdict = answer["status"]
            except (ValueError, KeyError, TypeError) as exc:
                raise _UpdateFailed("Couldn't check the new version with GitHub. Try again later.") from exc
            if verdict in ("ahead", "identical"):
                return
        raise _UpdateFailed(
            f"Commit {commit[:7]} isn't on this project's main or dev branch, so this node won't install it."
        )

    def _installer_files(self, commit: str) -> list[str]:
        """The names of the files in the installer's folder at ``commit``, without any that isn't a plain file name."""
        body = self._download_one(f"{self._api_url}/contents/{INSTALLER_FOLDER}?ref={commit}")
        try:
            names = [entry["name"] for entry in json.loads(body) if entry["type"] == "file"]
            names = [name for name in names if _FILE_NAME.fullmatch(name)]
        except (ValueError, KeyError, TypeError) as exc:
            raise _UpdateFailed(
                "Couldn't download the installer: GitHub didn't list its files. Try again later."
            ) from exc
        if INSTALLER not in names:
            raise _UpdateFailed("Couldn't download the installer: it isn't in that version. Try again later.")
        return names

    def _download_one(self, url: str) -> bytes:
        status, body = self._get(url)
        if status != 200:
            raise _UpdateFailed(f"Couldn't download the installer: GitHub answered HTTP {status}. Try again later.")
        return body

    def _download(self, commit: str) -> None:
        fetched = {
            name: self._download_one(f"{self._raw_url}/{commit}/{INSTALLER_FOLDER}/{name}")
            for name in self._installer_files(commit)
        }
        folder = self._path("installer")
        # Removed, never written over: an earlier installer may still be reading its own file.
        shutil.rmtree(folder, ignore_errors=True)
        os.makedirs(folder, mode=0o700)
        for name, content in fetched.items():
            with open(os.path.join(folder, name), "xb") as handle:
                handle.write(content)

    def _environment(self) -> dict[str, str]:
        env = {name: os.environ[name] for name in _INHERITED if name in os.environ}
        env.update({name: value for name, value in os.environ.items() if name.startswith("MPG_WORKER_TEST_")})
        return {**env, "PATH": _PATH, "MPG_FAILURE_FILE": self._path("failure")}

    def _install(self, version: str, commit: str) -> None:
        command = ["/bin/bash", os.path.join(self._path("installer"), INSTALLER), "--version", version]
        command += ["--commit", commit]
        if not os.path.isdir(os.path.join(os.path.expanduser("~"), _ICON_APP)):
            command.append("--no-icon")
        if os.path.exists(self._path("failure")):
            os.remove(self._path("failure"))
        with self._lock, open(self._path("install.log"), "wb") as log:
            # A session of its own: launchd kills the stopped node's process group, and the installer must outlive it.
            self._installer = subprocess.Popen(
                command,
                env=self._environment(),
                cwd=self._folder,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                close_fds=True,
                start_new_session=True,
            )
            self._set(state="installing", pid=self._installer.pid)
