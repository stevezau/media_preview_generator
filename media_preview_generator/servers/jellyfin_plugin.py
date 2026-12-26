"""The Media Preview Bridge plugin on Jellyfin: whether it is there, its markers, installing and removing it."""

from __future__ import annotations

import urllib.parse
from typing import Any

import requests
from loguru import logger

from ..utils import redact_secrets
from .base import NO_ANSWER_ERRORS
from .jellyfin_connection import JellyfinConnection


def plugin_error(response: requests.Response) -> str | None:
    """The error text the Bridge plugin put in an answer; None when the body isn't the plugin's.

    Its own 404 carries ``{"error": ...}``; a bare 404 means the route doesn't exist (no plugin, or an older one).
    """
    try:
        body = response.json()
    except ValueError:
        return None
    return str(body["error"]) if isinstance(body, dict) and "error" in body else None


def _record_step(result: dict[str, Any], step: str, ok: bool, detail: str = "") -> None:
    """Add one row to the step list the UI shows while a fix runs."""
    result["steps"].append({"step": step, "ok": ok, "detail": detail})


class JellyfinPlugin(JellyfinConnection):
    """Talking to the Media Preview Bridge plugin."""

    # ------------------------------------------------------------------
    # Media Preview Bridge plugin — install + status helpers
    # ------------------------------------------------------------------
    #
    # The plugin (plugins/jellyfin/) lets us register externally-published
    # trickplay with Jellyfin's TrickplayInfos store via a single internal
    # API call. With it installed we get instant scrubbing previews + zero
    # ffmpeg burn for items we cover. Without it, our trickplay still
    # works eventually via Jellyfin's daily 3 AM scheduled task — but
    # with the plugin the user-visible delay drops from 24h to 0s.

    PLUGIN_NAME = "Media Preview Bridge"

    # A valid GUID no library item has; the admin-only Markers route answers it with the plugin's own 404.
    _BRIDGE_ACCESS_PROBE_ID = "ffffffffffffffffffffffffffffffff"

    PLUGIN_GUID = "c2cb9bf9-7c5d-4f1a-9a07-2d6f5e5b0001"

    PLUGIN_REPO_URL = "https://mediapreviewgenerator.dev/jellyfin-plugin/manifest.json"

    # The docs site moved here from GitHub Pages' default address, which now 301s to
    # PLUGIN_REPO_URL. Jellyfin follows the redirect, so a repository registered under
    # the old address keeps working; treat it as ours rather than adding a duplicate.
    LEGACY_PLUGIN_REPO_URLS = ("https://stevezau.github.io/media_preview_generator/jellyfin-plugin/manifest.json",)

    @property
    def offmedia_trickplay_root(self) -> str | None:
        """Plugin-reported off-media trickplay root, as the plugin sent it.

        Read by :class:`JellyfinTrickplayAdapter` in off-media mode so the
        on-disk location tracks the running server even if a future Jellyfin
        version moves it. Off-media, reading it asks the plugin first, so a
        publish that already knows its item id uses the same folder as any
        other. ``None`` when the plugin gave no answer or named no folder —
        the adapter then uses its built-in ``data/trickplay`` default. It is
        another machine's text: :func:`normalize_trickplay_root` checks it
        before anything is written.
        """
        if self._off_media():
            self.plugin_installed()
        return self._offmedia_trickplay_root

    def plugin_installed(self) -> bool | None:
        """Whether the Media Preview Bridge plugin is installed; asks once and keeps a definite answer.

        Returns:
            True or False, or None when the server gave no answer to tell by.
        """
        if self._media_preview_bridge_installed is not None:
            return self._media_preview_bridge_installed
        probe = self.check_plugin_installed()
        return None if probe.get("unknown") else bool(probe.get("installed"))

    def looks_up_item_id(self, *, if_unanswered: bool = True) -> bool:
        """Unless the Media Preview Bridge plugin is known to be missing: without it the lookup is slow and registers
        nothing. By default no answer counts as installed, so a preview just written waits to be registered. With
        ``if_unanswered=False`` a server silent a moment ago counts as not to be asked.
        """
        installed = self.plugin_installed()
        if not if_unanswered and self._silent_lately() is not None:
            return False
        return if_unanswered if installed is None else installed

    def check_plugin_installed(self) -> dict[str, Any]:
        """Probe the plugin's anonymous Ping endpoint.

        Returns a dict with:

          * ``installed`` — bool, True when the plugin returns 200 OK.
          * ``version`` — plugin version string when installed, else empty.
          * ``error`` — short description of the failure mode for the UI
            (e.g. ``"timeout"``, ``"404"``, ``"connection refused"``).
          * ``unknown`` — only present, and True, when the server gave no answer to tell by: no HTTP answer, or a
            5xx, which Jellyfin sends on every route while it starts up.

        Tolerant to all transport failures — connection-test code paths
        call this and the user shouldn't see a stack trace just because
        the plugin isn't installed yet.
        """
        if silent := self._silent_lately():
            return self._unknown_plugin(silent)
        body, error = self._ping_bridge()
        if body is None:
            return self._remember_no_answer(error)
        installed = bool(body.get("ok"))
        self._media_preview_bridge_installed = installed
        if not error:
            # The off-media trickplay root the plugin reports (10.11.0.3+). Older plugins omit it → stays None and
            # the adapter uses its built-in default.
            # Kept as sent: the publisher checks it before writing, and refuses a folder outside the config folder
            # instead of writing somewhere Jellyfin never looks.
            self._offmedia_trickplay_root = str(body.get("trickplayRoot") or "").strip() or None
        return {"installed": installed, "version": str(body.get("version") or ""), "error": error}

    # Ids reach these routes from webhook hints and API callers: quoted, so "../" or "?" can't reach another route.
    @staticmethod
    def _bridge_markers_path(item_id: str) -> str:
        return f"/MediaPreviewBridge/Markers/{urllib.parse.quote(str(item_id), safe='')}"

    @staticmethod
    def _media_segments_path(item_id: str) -> str:
        return f"/MediaSegments/{urllib.parse.quote(str(item_id), safe='')}"

    def get_bridge_marker_state(self, item_id: str) -> dict[str, Any] | None:
        """What the Bridge plugin stores for an item, served or not.

        Args:
            item_id: Jellyfin item id.

        Returns:
            ``{"segments": [{"type", "startTicks", "endTicks"}], "fileSize": int | None, "stale": bool}``.
            ``stale`` means the stored size differs from the file on disk, so the plugin serves nothing. A plugin
            without a markers endpoint (or no plugin) gives an empty state, since it can't have stored anything.
            None when the answer is unknown (item not found, error, unreadable body).
        """
        empty: dict[str, Any] = {"segments": [], "fileSize": None, "stale": False}
        try:
            resp = self._request("GET", self._bridge_markers_path(item_id))
            if resp.status_code == 404:
                return empty if plugin_error(resp) is None else None
            if resp.status_code != 200:
                return None
            body = resp.json()
        except (requests.RequestException, ValueError) as exc:
            logger.debug("Bridge markers read failed on {} for {}: {}", self.name, item_id, type(exc).__name__)
            return None
        segments = body.get("segments") if isinstance(body, dict) else None
        if not isinstance(segments, list):
            return None
        file_size = body.get("fileSize")
        return {
            "segments": [s for s in segments if isinstance(s, dict)],
            "fileSize": file_size if isinstance(file_size, int) and not isinstance(file_size, bool) else None,
            "stale": body.get("stale") is True,
        }

    def get_bridge_markers(self, item_id: str) -> list[dict[str, Any]] | None:
        """Segments the Bridge plugin stores for an item (served or not); see :meth:`get_bridge_marker_state`.

        Args:
            item_id: Jellyfin item id.

        Returns:
            ``[{"type", "startTicks", "endTicks"}]``, or None when unknown.
        """
        state = self.get_bridge_marker_state(item_id)
        return None if state is None else state["segments"]

    def put_bridge_markers(
        self, item_id: str, segments: list[dict[str, Any]], file_size: int | None = None
    ) -> requests.Response:
        """Replace the Bridge plugin's markers for an item; it publishes them as media segments straight away.

        Args:
            item_id: Jellyfin item id.
            segments: ``[{"type", "startTicks", "endTicks"}]``.
            file_size: Bytes of the file the markers were detected on; the plugin stops serving them when the
                file on disk has a different size (replaced). Omitted from the body when None.

        Returns:
            The raw response (the caller maps status codes).

        Raises:
            requests.RequestException: Transport failure.
        """
        body: dict[str, Any] = {"segments": segments}
        if file_size is not None:
            body["fileSize"] = file_size
        return self._request("POST", self._bridge_markers_path(item_id), json_body=body)

    def delete_bridge_markers(self, item_id: str) -> requests.Response:
        """Remove the Bridge plugin's markers for an item (other providers' segments stay).

        Args:
            item_id: Jellyfin item id.

        Returns:
            The raw response (the caller maps status codes).

        Raises:
            requests.RequestException: Transport failure.
        """
        return self._request("DELETE", self._bridge_markers_path(item_id))

    def item_missing(self, item_id: str) -> bool | None:
        """Whether Jellyfin says it has no item with this id (see :meth:`EmbyApiClient.item_missing`).

        With an API key the lookup is ``/Items?Ids=``, and Jellyfin 12 leaves alternate versions out of every item
        query (another item owns them), so an empty answer is asked again by id: ``/MediaSegments/{id}`` finds any
        item and answers 404 only when there is none.

        Args:
            item_id: Jellyfin item id.

        Returns:
            True when Jellyfin answers that the item doesn't exist, False when it has it, None when it couldn't be
            asked (a timeout, an error answer).
        """
        missing = super().item_missing(item_id)
        if missing is not True or self._user_id():
            return missing
        try:
            resp = self._request("GET", self._media_segments_path(item_id))
        except requests.RequestException as exc:
            logger.debug("Jellyfin item lookup by id failed on {} for {}: {}", self.name, item_id, type(exc).__name__)
            return None
        if resp.status_code == 404:
            return True
        return False if resp.status_code == 200 else None

    def get_media_segments(self, item_id: str, *, raise_no_answer: bool = False) -> list[dict[str, Any]] | None:
        """Segments Jellyfin serves for an item, from every registered provider.

        Args:
            item_id: Jellyfin item id.
            raise_no_answer: Raise instead of returning None when Jellyfin gave no HTTP answer.

        Returns:
            Core ``/MediaSegments`` ``Items`` (``Type``, ``StartTicks``, ``EndTicks``, ...), or None on any error.

        Raises:
            requests.RequestException: With ``raise_no_answer``: one of ``NO_ANSWER_ERRORS``.
        """
        try:
            resp = self._request("GET", self._media_segments_path(item_id))
            if resp.status_code != 200:
                return None
            body = resp.json()
        except (requests.RequestException, ValueError) as exc:
            if raise_no_answer and isinstance(exc, NO_ANSWER_ERRORS):
                raise
            logger.debug("Media segments read failed on {} for {}: {}", self.name, item_id, type(exc).__name__)
            return None
        items = body.get("Items") if isinstance(body, dict) else None
        if not isinstance(items, list):
            return None
        return [i for i in items if isinstance(i, dict)]

    def install_plugin(self) -> dict[str, Any]:
        """One-click install: register repo, install package, restart Jellyfin.

        Steps, all best-effort with structured errors so the UI can
        surface progress:

        1. ``GET /Repositories`` — read existing repo list.
        2. ``POST /Repositories`` — append our plugin's manifest URL if
           it's not already there.
        3. ``POST /Packages/Installed/{name}?assemblyGuid=…&repositoryUrl=…``
           — queue the install (Jellyfin downloads the DLL on the next
           sweep, typically <30s).
        4. ``POST /System/Restart`` — Jellyfin loads new plugins on
           startup, so a restart is required for the install to take
           effect.

        Caller is responsible for polling :meth:`check_plugin_installed`
        after this returns to know when the restart finished + the
        plugin is live (Jellyfin restarts asynchronously; takes ~10–30s
        on a typical install).
        """
        result: dict[str, Any] = {"steps": [], "ok": False, "error": ""}

        # 1. Read existing repos.
        try:
            response = self._request("GET", "/Repositories")
            response.raise_for_status()
            repos = response.json() or []
        except Exception as exc:
            result["error"] = f"could not read repositories: {redact_secrets(str(exc))}"
            _record_step(result, "read_repositories", False, redact_secrets(str(exc)))
            return result
        if not isinstance(repos, list):
            result["error"] = f"unexpected /Repositories shape: {type(repos).__name__}"
            _record_step(result, "read_repositories", False, result["error"])
            return result
        _record_step(result, "read_repositories", True, f"{len(repos)} existing")

        # 2. Append our repo if missing, under the current address. The install below
        # must name the repository that's actually registered.
        # Prefer the current URL when a server somehow has both, so the result never depends on list order.
        registered = {r.get("Url") for r in repos if isinstance(r, dict)}
        registered_url = next(
            (url for url in (self.PLUGIN_REPO_URL, *self.LEGACY_PLUGIN_REPO_URLS) if url in registered),
            None,
        )
        if registered_url is None:
            registered_url = self.PLUGIN_REPO_URL
            new_repos = list(repos)
            new_repos.append(
                {
                    "Name": self.PLUGIN_NAME,
                    "Url": self.PLUGIN_REPO_URL,
                    "Enabled": True,
                }
            )
            try:
                self._request("POST", "/Repositories", json_body=new_repos).raise_for_status()
                _record_step(result, "add_repository", True, "appended")
            except Exception as exc:
                result["error"] = f"could not add repository: {redact_secrets(str(exc))}"
                _record_step(result, "add_repository", False, redact_secrets(str(exc)))
                return result
        else:
            _record_step(result, "add_repository", True, f"already present ({registered_url})")

        # 3. Trigger install. Jellyfin downloads asynchronously — POST
        # only queues the job. The package name in the URL must match
        # the manifest's ``name`` field exactly.
        try:
            self._request(
                "POST",
                f"/Packages/Installed/{urllib.parse.quote(self.PLUGIN_NAME)}",
                params={
                    "assemblyGuid": self.PLUGIN_GUID,
                    "repositoryUrl": registered_url,
                },
            ).raise_for_status()
            _record_step(result, "queue_install", True, "queued")
        except Exception as exc:
            result["error"] = f"could not queue install: {redact_secrets(str(exc))}"
            _record_step(result, "queue_install", False, redact_secrets(str(exc)))
            return result

        # 4. Restart so the new plugin loads. Jellyfin's restart endpoint
        # responds 204 immediately and starts the shutdown asynchronously.
        try:
            self._request("POST", "/System/Restart").raise_for_status()
            _record_step(result, "restart", True, "restart requested: wait ~30s then poll plugin status")
        except Exception as exc:
            # Restart is the only step that fails benignly — plugin is
            # downloaded, just won't load until next manual restart.
            _record_step(result, "restart", False, redact_secrets(str(exc)))
            result["error"] = f"plugin queued but restart failed: {redact_secrets(str(exc))}"
            result["ok"] = True  # install succeeded even if restart didn't
            # Cache is intentionally NOT flipped here — the plugin isn't
            # live until the restart completes. The caller polls
            # check_plugin_installed() post-restart which will refresh it.
            return result

        result["ok"] = True
        # Same reasoning: caller polls check_plugin_installed() after the
        # restart finishes. Leaving the cache at its prior value avoids a
        # window where the dispatcher thinks the plugin is live but the
        # server is mid-restart and returning 503.
        return result

    def uninstall_plugin(self) -> dict[str, Any]:
        """Reverse of :meth:`install_plugin`: delete the plugin, restart Jellyfin.

        Used by the "Uninstall plugin" row on the Previews readiness
        card. Published tiles stay on disk; later ones are picked up by a
        library scan or the daily task, so no data is lost.

        Steps, all best-effort with structured errors so the UI can
        surface progress:

        1. ``DELETE /Plugins/{PLUGIN_GUID}`` — remove the installed
           plugin by its assembly GUID. **404 is treated as success** —
           "already not installed" is the desired end state.
           (``/Packages/{guid}`` is the wrong endpoint — Jellyfin
           returns 405 Method Not Allowed; ``/Packages`` is the
           install-catalogue API.)
        2. ``POST /System/Restart`` — Jellyfin unloads plugins on
           startup, so a restart is required for the uninstall to take
           effect visibly.

        Repo URL is deliberately LEFT in place. Users may want to
        re-install later without re-adding the manifest, and leaving
        the repo entry does nothing harmful on its own (Jellyfin only
        downloads plugins when explicitly asked).

        Caller should poll :meth:`check_plugin_installed` after this
        returns to know when the restart finished (Jellyfin restarts
        asynchronously; takes ~10–30s on a typical install).
        """
        result: dict[str, Any] = {"steps": [], "ok": False, "error": ""}

        try:
            response = self._request("DELETE", f"/Plugins/{self.PLUGIN_GUID}")
        except Exception as exc:
            result["error"] = f"could not send uninstall request: {redact_secrets(str(exc))}"
            _record_step(result, "uninstall_package", False, redact_secrets(str(exc)))
            return result

        if response.status_code in (200, 204):
            _record_step(result, "uninstall_package", True, "removed")
        elif response.status_code == 404:
            # Already gone — this is the desired end state, treat as success.
            _record_step(result, "uninstall_package", True, "already not installed")
        else:
            detail = f"HTTP {response.status_code}"
            body = redact_secrets(response.text or "")[:200]
            if body:
                detail = f"{detail}: {body}"
            result["error"] = f"uninstall failed: {detail}"
            _record_step(result, "uninstall_package", False, detail)
            return result

        try:
            self._request("POST", "/System/Restart").raise_for_status()
            _record_step(result, "restart", True, "restart requested: wait ~30s then poll plugin status")
        except Exception as exc:
            # Restart is the only step that fails benignly — plugin is
            # removed, just won't unload until next manual restart.
            _record_step(result, "restart", False, redact_secrets(str(exc)))
            result["error"] = f"plugin removed but restart failed: {redact_secrets(str(exc))}"
            result["ok"] = True  # uninstall succeeded even if restart didn't
            return result

        result["ok"] = True
        # Caller polls check_plugin_installed() after the restart
        # finishes — same pattern as install_plugin.
        return result
