"""Facts about Plex's tables that more than one writer reads: stream and item types, which parts and triggers count."""

from __future__ import annotations

import re

from ..plex_versions import not_optimized_copy_sql

AUDIO = 2

# A trigger that could fire on the item write: any UPDATE trigger except ``UPDATE OF <columns without extra_data>``
# (Plex 1.43's title search triggers are ``UPDATE OF title, title_sort, original_title``).
UPDATE_OF = re.compile(r"\bUPDATE\b(?:\s+OF\s+(.+?))?\s+ON\b", re.IGNORECASE | re.DOTALL)

# Plex's optimized copies are never analysed.
NOT_OPTIMIZED_COPY = not_optimized_copy_sql()

# Plex's metadata_type values.
PLEX_TYPE_MOVIE = 1
PLEX_TYPE_EPISODE = 4
PLEX_TYPE_TRACK = 10
PLEX_TYPE_EXTRA = 12  # a trailer, featurette or other extra

# Plex's metadata types that get loudness analysis and voice activity: movies and episodes.
ANALYSED_TYPES = frozenset({PLEX_TYPE_MOVIE, PLEX_TYPE_EPISODE})
