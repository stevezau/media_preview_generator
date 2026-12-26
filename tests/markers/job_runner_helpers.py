"""Listings, rows and job setups shared by the Intro & Credits job runner tests."""

from tests.markers.fakes import (
    server_row,
)

PLEX_PASS_UNKNOWN_ROW = server_row(
    "markers_waiting", "Can't reach Plex to confirm Plex Pass", sid="plex-1", reason_code="plex_pass_unknown"
)


PLEX_DB_BUSY_ROW = server_row(
    "failed",
    "Plex's database was busy (held by another program) for 121 s; trying again on the next job",
    sid="plex-1",
    reason_code="plex_db_busy",
)

PLEX_DB_NODE_AWAY_ROW = server_row(
    "markers_waiting", "Plex box is paused on the Nodes page", sid="plex-1", reason_code="plex_db_node_away"
)
