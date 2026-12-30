"""Jellyfin's own trickplay making: its scheduled task and the library switches that start it."""

from __future__ import annotations

from typing import Any

from ..utils import redact_secrets
from ._readiness import unread_scheduled_task_section
from .jellyfin_connection import JellyfinConnection

SCAN_EXTRACTION_FLAG = "ExtractTrickplayImagesDuringLibraryScan"
# How Jellyfin finds previews without the Bridge plugin; every Setup Health text about it follows this. Seen on
# Jellyfin 10.11: a scan adopts them only for a new video and only with scan-time extraction on (TrickplayProvider),
# while the daily task runs for every video (TrickplayImagesTask). For a video replaced under the same name, the scan
# first deletes the previews beside it ("File changed, pruning extracted data"), then makes Jellyfin's own.
NO_PLUGIN_PICKUP = (
    "Without the plugin, a library scan picks up a new video's previews if scan-time extraction is on. "
    "All other previews wait for Jellyfin's daily Generate Trickplay Images task (3 AM by default), and never "
    "appear if that task has no schedule."
)


class JellyfinTrickplayTasks(JellyfinConnection):
    """Jellyfin's scheduled trickplay task and library extraction switches."""

    # ------------------------------------------------ Scheduled tasks
    # Jellyfin's ``RefreshTrickplayImages`` task runs daily by default and makes trickplay, with its own FFmpeg pass,
    # for every video that has none. With the Media Preview Bridge plugin this app registers each preview itself, so
    # the task only repeats work. Without the plugin it registers what a library scan leaves out (NO_PLUGIN_PICKUP),
    # so disabling it there breaks trickplay silently.
    _TRICKPLAY_TASK_KEY = "RefreshTrickplayImages"

    def get_scheduled_trickplay_state(self) -> dict[str, Any]:
        """Probe the server's scheduled-trickplay task.

        Returns a dict shape consumed by the readiness card:

          * ``found`` — True when the task exists on this server version.
          * ``task_id`` — opaque server-side id (needed to POST the
            triggers update). Empty when ``found=False``.
          * ``triggers_count`` — number of triggers currently attached.
            >0 means the task auto-runs; 0 means it only fires when a
            human clicks "Run" in the dashboard.
          * ``state`` — Idle / Running / Cancelled (server-reported).
          * ``description`` — server-emitted description so the readiness
            row can quote the server's own copy if needed.
          * ``error`` — short reason when the probe failed (transport
            error / 404 / parse error). Empty on success.

        Tolerant of every failure mode — the readiness card has to render
        even when this single probe fails.
        """

        def missing(error: str = "") -> dict[str, Any]:
            return {
                "found": False,
                "task_id": "",
                "triggers_count": 0,
                "state": "",
                "description": "",
                "error": error,
            }

        try:
            response = self._request("GET", "/ScheduledTasks", params={"IsHidden": "false"})
        except Exception as exc:
            return missing(redact_secrets(f"{type(exc).__name__}: {exc}")[:200])
        if response.status_code != 200:
            return missing(f"HTTP {response.status_code}")
        try:
            payload = response.json()
        except (ValueError, TypeError) as exc:
            return missing(redact_secrets(f"bad JSON: {exc}")[:200])
        if not isinstance(payload, list):
            return missing("unexpected /ScheduledTasks shape")
        for task in payload:
            if not isinstance(task, dict):
                continue
            if task.get("Key") != self._TRICKPLAY_TASK_KEY:
                continue
            triggers = task.get("Triggers") or []
            return {
                "found": True,
                "task_id": str(task.get("Id") or ""),
                "triggers_count": len(triggers) if isinstance(triggers, list) else 0,
                "state": str(task.get("State") or ""),
                "description": str(task.get("Description") or ""),
                "error": "",
            }
        # Task not present on this server (older Jellyfin version, or feature
        # disabled by build flag) — not an error, just nothing to flag.
        return missing()

    def set_scheduled_trickplay_triggers(self, *, enabled: bool) -> dict[str, Any]:
        """Toggle the scheduled-trickplay task.

        ``enabled=False`` clears all triggers (the task can still be
        manually invoked but won't auto-run). ``enabled=True`` restores
        the vendor default of one Daily trigger at 03:00 — matches the
        out-of-the-box behaviour so users who flip-flop don't end up
        with a permanently-armed-but-no-trigger task.

        Returns ``{"ok": bool, "error": str}``. Best-effort — the caller
        (the readiness route) surfaces failures via the standard UI.
        """
        state = self.get_scheduled_trickplay_state()
        if not state.get("found"):
            return {
                "ok": False,
                "error": state.get("error") or "scheduled trickplay task not present on this server",
            }
        task_id = state["task_id"]
        if not task_id:
            return {"ok": False, "error": "scheduled task id missing from probe"}
        # 03:00 in .NET DateTime ticks (one tick = 100 ns; 3 hours
        # = 3 × 3600 × 10^7 = 108_000_000_000). Matches the default
        # the server ships with, so a user who hits Disable then Enable
        # gets back to where they started.
        triggers = [] if not enabled else [{"Type": "DailyTrigger", "TimeOfDayTicks": 108_000_000_000}]
        try:
            response = self._request(
                "POST",
                f"/ScheduledTasks/{task_id}/Triggers",
                json_body=triggers,
            )
        except Exception as exc:
            return {"ok": False, "error": redact_secrets(f"{type(exc).__name__}: {exc}")[:200]}
        if response.status_code not in (200, 204):
            return {
                "ok": False,
                "error": f"HTTP {response.status_code}: {redact_secrets(response.text)[:200]}",
            }
        return {"ok": True, "error": ""}

    def _scheduled_trickplay_section(self, plugin_installed: bool) -> dict[str, Any] | None:
        """Build the ``scheduled_trickplay`` section for Jellyfin's daily trickplay task.

        Args:
            plugin_installed: Whether the Bridge plugin is installed.

        Returns:
            The section dict, or ``None`` when the task isn't present.
        """
        # --- Scheduled "Generate Trickplay Images" task --------------
        # Jellyfin's daily 3 AM task walks every video and makes the trickplay it lacks. With the Bridge plugin
        # that only repeats this app's work (amber: disable it). Without the plugin it registers the previews a
        # library scan leaves out (see NO_PLUGIN_PICKUP), so a task without triggers is red.
        sched_state = self.get_scheduled_trickplay_state()
        if sched_state.get("error"):
            return unread_scheduled_task_section(
                self.vendor_name, sched_state["error"], "recommended" if plugin_installed else "critical"
            )
        if not sched_state.get("found"):
            return None
        sched_check = self._scheduled_trickplay_check(sched_state, plugin_installed)
        return {
            "id": "scheduled_trickplay",
            "title": "Scheduled trickplay task",
            "ok": bool(sched_check.get("ok")),
            "severity": sched_check["severity"],
            "checks": [sched_check],
        }

    def _scheduled_trickplay_check(self, sched_state: dict[str, Any], plugin_installed: bool) -> dict[str, Any]:
        """Build the single check row for the daily trickplay task.

        Args:
            sched_state: Result of :meth:`get_scheduled_trickplay_state` (task found).
            plugin_installed: Whether the Bridge plugin is installed.

        Returns:
            The check dict.
        """
        triggers_count = int(sched_state.get("triggers_count") or 0)
        task_state = (sched_state.get("state") or "").lower()
        task_running_note = " (running now)" if task_state == "running" else ""
        plural = "" if triggers_count == 1 else "s"
        enabled_text = f"enabled ({triggers_count} active trigger{plural}){task_running_note}"
        shared = {
            "id": "scheduled_trickplay_task",
            "label": "Jellyfin's daily 'Generate Trickplay Images' task",
            "reason": None,
            "meta": sched_state,
        }

        sched_explanation_common = (
            "<p>Jellyfin's <code>Generate Trickplay Images</code> scheduled task runs daily at 3 AM by "
            "default. It makes previews for every video that has none, with its own FFmpeg pass.</p>"
            "<p>What this app needs from the task depends on the Media Preview Bridge plugin:</p>"
            "<ul>"
            "<li>With the plugin, this app registers each new preview in Jellyfin as soon as it is made. "
            "The daily task only repeats work and competes with library scans.</li>"
            f"<li>{NO_PLUGIN_PICKUP}</li>"
            "</ul>"
        )

        if plugin_installed:
            # The plugin handles registration, so the daily task is wasted CPU.
            if triggers_count > 0:
                sched_check = {
                    **shared,
                    "tooltip": (
                        "The Bridge plugin already registers trickplay instantly, so this daily task only "
                        "repeats the work. Recommend disabling it."
                    ),
                    "explanation": (
                        sched_explanation_common + "<p>The Bridge plugin is installed, so you can disable the "
                        "daily task. Previews are still registered right away, you free up CPU, and library "
                        "scans finish faster.</p>"
                        "<p>If you uninstall the plugin, enable the task again.</p>"
                    ),
                    "ok": False,
                    "severity": "recommended",
                    "current": enabled_text,
                    "recommended": "disabled (Bridge plugin handles registration)",
                    # Explicit hint for both the per-row "Apply
                    # recommended" button and the bulk fix-plan:
                    # use the ``disable`` action key. Required
                    # because ``recommended`` is a descriptive
                    # string (truthy) — the JS direction-picker's
                    # boolean fallback would otherwise pick
                    # ``enable`` and do the OPPOSITE of the
                    # recommendation.
                    "fix_action": "disable",
                    "actions": {
                        "disable": {
                            "action": "set_scheduled_trickplay",
                            "args": {"enabled": False},
                            "confirm": {
                                "kind": "button",
                                "phrase": "",
                                "body": (
                                    "Clears all triggers on Jellyfin's daily "
                                    "<code>Generate Trickplay Images</code> task, so it no longer runs at "
                                    "3 AM. You can still run it from Jellyfin's Dashboard, Scheduled Tasks. "
                                    "The Bridge plugin is installed, so Jellyfin already knows about every "
                                    "preview this app made."
                                ),
                            },
                        },
                        "enable": {
                            "action": "set_scheduled_trickplay",
                            "args": {"enabled": True},
                            "confirm": {
                                "kind": "button",
                                "phrase": "",
                                "body": (
                                    "Restores the daily 3 AM trigger on the "
                                    "<code>Generate Trickplay Images</code> task. Use it if you plan to "
                                    "uninstall the Bridge plugin, or to have Jellyfin check for missing "
                                    "previews every night."
                                ),
                            },
                        },
                    },
                }
            else:
                sched_check = {
                    **shared,
                    "tooltip": "Disabled: the Bridge plugin handles registration directly.",
                    "explanation": (
                        sched_explanation_common + "<p>The Bridge plugin registers previews and the daily task "
                        "is disabled. That is the recommended setup: no duplicate work.</p>"
                    ),
                    "ok": True,
                    "severity": "info",
                    "current": "disabled (no triggers)",
                    "recommended": "disabled (Bridge plugin handles registration)",
                    # ok=True row has no "fix" — the row is already
                    # in the recommended state. The enable action is
                    # an opt-out (override the recommendation), not
                    # the fix; no fix_action hint needed.
                    "actions": {
                        "enable": {
                            "action": "set_scheduled_trickplay",
                            "args": {"enabled": True},
                            "confirm": {
                                "kind": "button",
                                "phrase": "",
                                "body": (
                                    "Restores the daily 3 AM trigger. Use it if you plan to uninstall the "
                                    "Bridge plugin and need Jellyfin's task to register previews."
                                ),
                            },
                        },
                    },
                }
        else:
            # No plugin: the daily task registers what library scans leave out.
            if triggers_count > 0:
                sched_check = {
                    **shared,
                    "tooltip": "Keep enabled: without the Bridge plugin, a library scan doesn't pick up every preview",
                    "explanation": (
                        sched_explanation_common + "<p>The Bridge plugin is not installed. Keep this task "
                        "enabled.</p>"
                        "<p>Installing the Media Preview Bridge plugin (see the plugin row) registers previews "
                        "right away.</p>"
                    ),
                    "ok": True,
                    "severity": "info",
                    "current": enabled_text,
                    "recommended": "keep enabled (no Bridge plugin)",
                    "actions": {},
                }
            else:
                sched_check = {
                    **shared,
                    "tooltip": "Without the Bridge plugin and without this task, some previews never appear",
                    "explanation": (
                        sched_explanation_common + "<p>The Bridge plugin is not installed and the daily task has "
                        "no triggers.</p>"
                        "<p>Install the Bridge plugin (previews register right away), or enable this task.</p>"
                    ),
                    "ok": False,
                    "severity": "critical",
                    "current": "disabled (no triggers)",
                    "recommended": "enabled (no Bridge plugin)",
                    "fix_action": "enable",
                    "actions": {
                        "enable": {
                            "action": "set_scheduled_trickplay",
                            "args": {"enabled": True},
                            "confirm": {
                                "kind": "button",
                                "phrase": "",
                                "body": (
                                    "Restores the daily 3 AM trigger, which picks up every preview a "
                                    "library scan leaves out."
                                ),
                            },
                        },
                    },
                }
        return sched_check

    def _vendor_extraction_flags(self) -> tuple[tuple[str, bool], ...]:
        """The flags + recommended values defining the "extraction stopped" state.

        Used by :meth:`get_vendor_extraction_status` to count per-library
        state without forcing the apply path. ``EnableTrickplayImageExtraction``
        is intentionally NOT in this list: it MUST stay True regardless
        (Jellyfin deletes our published trickplay when it's False).

        ``SaveTrickplayWithMedia``'s recommended value depends on the
        server's off-media setting: ``True`` for media-adjacent (the app
        writes beside the media), ``False`` for off-media (the app writes
        into Jellyfin's data folder). It's computed per-call rather than
        held as a class constant precisely because of this dependency.
        """
        return (
            ("ExtractTrickplayImagesDuringLibraryScan", False),
            ("SaveTrickplayWithMedia", not self._off_media()),
        )

    def set_vendor_extraction(
        self,
        *,
        scan_extraction: bool,
        library_ids: list[str] | None = None,
    ) -> dict[str, str]:
        """Toggle Jellyfin's scan-time trickplay generation per library.

        Used by the "Vendor-side preview generation" panel on the Edit
        Server modal. When the user lets THIS app handle preview
        generation, Jellyfin's own scan-time extraction is wasted CPU.

        Jellyfin's trickplay is gated by several settings:

        1. ``EnableTrickplayImageExtraction`` — KEEP True. This is the
           detection / serving gate AND a destructive prune flag — when
           False, ``RefreshTrickplayDataAsync`` ``Directory.Delete``s our
           saved-with-media output on the next refresh.
        2. ``ExtractTrickplayImagesDuringLibraryScan`` — set to
           ``scan_extraction``. ``TrickplayProvider.FetchInternal``
           early-returns when this is False, skipping per-item scan
           extraction.
        3. ``SaveTrickplayWithMedia`` — when ``scan_extraction`` is False,
           set to match where the adapter writes: True beside the media,
           False off-media (Jellyfin's data folder).

        The daily "Generate Trickplay Images" task is left alone: without
        the Bridge plugin it is what imports the previews a scan skips.

        ``library_ids=None`` means every library that isn't turned off in this app.
        """

        def edit(_lib_id: str, options: dict, turned_off: bool) -> list[str]:
            if turned_off and library_ids is None:
                return []
            # Detection always on so our published trickplay is actually used.
            options["EnableTrickplayImageExtraction"] = True
            options["ExtractTrickplayImagesDuringLibraryScan"] = bool(scan_extraction)
            # When we own generation, point Jellyfin at the path our adapter
            # writes to: media-adjacent (SaveTrickplayWithMedia=True) by
            # default, or Jellyfin's data folder (False) in off-media mode.
            # When the user wants Jellyfin to own generation again, leave the
            # flag alone — they may have set it intentionally either way.
            if not scan_extraction:
                options["SaveTrickplayWithMedia"] = not self._off_media()
            return ["extraction"]

        return self._update_video_library_options(
            edit, library_ids=None if library_ids is None else set(library_ids), key_per_flag=False
        )
