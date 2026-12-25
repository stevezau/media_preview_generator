"""Rules every Setup Health envelope shares."""

from __future__ import annotations

from typing import Any


def has_no_critical_failure(sections: list[dict[str, Any]]) -> bool:
    """The envelope's ``overall_ok``: no check in any section is both critical and failing.

    It gates the "action needed" banner, so a recommended row that fails leaves it True.

    Args:
        sections: The envelope's sections, each with its ``checks``.
    """
    return not any(
        check.get("severity") == "critical" and check.get("ok") is False
        for section in sections
        for check in section.get("checks") or []
    )


def unread_scheduled_task_section(vendor: str, reason: str, severity: str) -> dict[str, Any]:
    """The ``scheduled_trickplay`` section when the server's task list couldn't be read.

    Args:
        vendor: The server's product name.
        reason: Why the read failed.
        severity: How serious the worst state the row could be hiding is.
    """
    check = {
        "id": "scheduled_trickplay_read",
        "label": f"{vendor}'s daily 'Generate Trickplay Images' task",
        "docs_anchor": "scheduled-trickplay",
        "tooltip": f"This app couldn't read {vendor}'s scheduled tasks",
        "explanation": (
            f"<p>This app reads {vendor}'s scheduled tasks to check that the daily trickplay task is set right. "
            f"{vendor} shows them only to an administrator. Check the reason above, then click Check again.</p>"
        ),
        "ok": False,
        "severity": severity,
        "current": "unknown",
        "recommended": None,
        "actions": {},
        "reason": f"Couldn't read scheduled tasks: {reason}",
        "meta": {},
    }
    return {
        "id": "scheduled_trickplay",
        "title": "Scheduled trickplay task",
        "docs_anchor": "scheduled-trickplay",
        "ok": False,
        "severity": severity,
        "checks": [check],
    }
