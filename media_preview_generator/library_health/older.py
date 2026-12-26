"""What the page shows about results an older version made, filled in as each request is answered."""

from __future__ import annotations

from ..results_versions import actions, report
from .models import Feature


def show_older_results(servers: list[dict]) -> None:
    """Hide the older counts while no redo is on offer, and say which libraries a redo is reading now.

    The page polls this every 2 s during a check: settings and the job list only.

    Args:
        servers: The servers as the page gets them (``ServerResult.to_dict``); their cells are changed in place.
    """
    offered = report.redo_since("intro_credits") is not None
    redos = actions.live_older_redos()
    for server in servers:
        for library in server["libraries"]:
            running = actions.redo_covering(redos, server["server_id"], library["library_id"]) is not None
            for feature in (Feature.INTRO, Feature.CREDITS):
                cell = library["cells"].get(feature.value)
                if cell is None:
                    continue
                if not offered:
                    cell["older"] = 0
                cell["redo_running"] = running
