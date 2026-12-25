"""What Plex holds about one item: whether it shows previews, its parts' bundle hashes and its external ids."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from loguru import logger

from ..config.paths import expand_path_mapping_candidates
from ..markers.external_ids import ORDER_UNKNOWN
from ..rating_key import bare_rating_key
from ..utils import redact_secrets
from .base import (
    ItemLookupError,
    ServerNoAnswerError,
)
from .path_match import path_key

if TYPE_CHECKING:
    import xml.etree.ElementTree as ET

from .plex_library import PlexLibrary

# Plex sometimes answers Analyze without running it (seen while it was busy adding new items); one more
# request after a short pause usually works.
_ANALYZE_ATTEMPTS = 2
_ANALYZE_RETRY_DELAY_S = 2.0

# A bulk scan reads every part's bundle hash from Plex's database at once instead of asking /tree once per file: Plex
# answers those one at a time (70-150 ms each under a scan's load, against under a second for a whole library). The same
# read gives each part's preview flag to any job that skips an existing BIF. Read again once older than this, so a file
# Plex re-hashes during a long job is seen within that time.
_BUNDLE_PARTS_READ_TTL_S = 300.0
# Short: /tree answers while the database is busy (a marker write holding it), so nothing waits on it for long.
_BUNDLE_PARTS_READ_DEADLINE_S = 2.0

_SD_FLAG = '"mi:indexes":"sd"'
_SD_FLAG_URL_FORM = "mi%3Aindexes=sd"


def preview_flag_shown(extra_data: str) -> bool:
    """Whether Plex's own flag says the part has previews (``mi:indexes`` is ``sd``).

    Args:
        extra_data: A part's ``media_parts.extra_data`` value.

    Returns:
        True when the flag is set.
    """
    if _SD_FLAG in extra_data:
        return True
    try:
        data = json.loads(extra_data)
    except ValueError:
        return _SD_FLAG_URL_FORM in extra_data
    return isinstance(data, dict) and data.get("mi:indexes") == "sd"


# ``preview_flag_shown`` in SQL, so a read of every part fetches a 0/1 instead of each part's ``extra_data``.
# SQLite doesn't short-circuit AND, so json_extract sits behind a CASE: it raises on text that isn't JSON.
_SQL_PREVIEW_FLAG = (
    "CASE WHEN mp.extra_data IS NULL THEN 0"
    f" WHEN instr(mp.extra_data, '{_SD_FLAG}') > 0 THEN 1"
    " WHEN json_valid(mp.extra_data) THEN coalesce(json_extract(mp.extra_data, '$.\"mi:indexes\"') = 'sd', 0)"
    f" ELSE instr(mp.extra_data, '{_SD_FLAG_URL_FORM}') > 0 END"
)


class PlexItemData(PlexLibrary):
    """Reading, and refreshing, what Plex holds about an item."""

    def refresh_preview_metadata(self, canonical_path: str, item_id: str | None = None) -> bool:
        """Ask Plex to advertise a saved BIF, from the background notification queue.

        A BIF is readable immediately at the part endpoint, but an already
        indexed item's ``indexes`` flag can remain unset until Analyze runs.
        Paths without an item hint get a best-effort scan and lookup first;
        failure here never prevents local generation or publication.
        Every episode sharing the file is analyzed, and a request Plex skipped is sent once more.
        An item that already shows the previews is not analyzed again.
        Return True once Plex has run Analyze (it answers only after finishing, so chapter registration can
        follow); False when the item can't be resolved yet, so a later job asks again.
        """
        if not item_id:
            self.trigger_refresh(item_id=None, remote_path=canonical_path)
            item_id = self.resolve_remote_path_to_item_id(canonical_path)
        if not item_id:
            logger.info(
                "Previews saved for {}. {} has not indexed the file yet; a later Plex scan or Analyze will activate them.",
                canonical_path,
                self.name,
            )
            return False
        bare_id = bare_rating_key(item_id)
        if bare_id is None:
            raise ValueError("Plex preview notification requires a numeric item ID")
        plex = self.connect()
        targets = [bare_id]
        try:
            before = self._preview_flags_by_item(plex, bare_id, canonical_path)
            if before.get(bare_id):
                targets = []
            targets += [key for key, shown in before.items() if key != bare_id and not shown]
        except Exception as exc:
            logger.debug("Could not list the other episodes in {} for Plex Analyze: {}", canonical_path, exc)
        if not targets:
            return True
        for attempt in range(_ANALYZE_ATTEMPTS):
            if attempt:
                time.sleep(_ANALYZE_RETRY_DELAY_S)
            for key in targets:
                self.analyze_item(key)
            # Plex finishes Analyze before it answers, so the flag is set by now unless Plex skipped the request.
            try:
                after = self._preview_flags_by_item(plex, bare_id, canonical_path)
            except Exception as exc:
                logger.debug("Could not confirm Plex shows the previews for {}: {}", canonical_path, exc)
                return True
            targets = [key for key, shown in after.items() if not shown]
            if not targets:
                return True
        logger.warning(
            "{} isn't showing the previews for {} after {} re-read requests. "
            "Library Health lists it, and its Review & fix asks again.",
            self.name,
            canonical_path,
            _ANALYZE_ATTEMPTS,
        )
        return True

    def _file_flag_reader(self, canonical_path: str) -> Callable[[Any], bool | None]:
        """A reader of one Plex item's XML: whether its copy of this file's part carries the preview flag.

        The reader gives None when this file can't be told apart among the item's parts.
        """

        exact = {path_key(path) for path in expand_path_mapping_candidates(canonical_path, self.path_mappings)}
        tail = "/".join(canonical_path.replace("\\", "/").rstrip("/").split("/")[-2:])

        def flagged(video: Any) -> bool | None:
            parts = list(video.iter("Part"))
            files = [path_key(str(part.get("file") or "")) for part in parts]
            mine = [part for part, file in zip(parts, files, strict=True) if file in exact]
            if not mine:
                # Roots differ when no mapping is set up; folder + file name only counts when it picks one part,
                # so a second version of the same film (another root, same naming) is never mistaken for this one.
                mine = [part for part, file in zip(parts, files, strict=True) if file.endswith("/" + tail)]
                if len(mine) != 1:
                    return None
            return all(part.get("indexes") == "sd" for part in mine)

        return flagged

    def unshown_item(self, canonical_path: str, item_id: str | None) -> str | None:
        """The Plex item holding this file whose previews Plex doesn't advertise yet, to send Analyze to.

        A BIF written after Plex scanned an item is served, but Plex doesn't advertise it (no flag) until Analyze runs.
        Plex's database answers when this client can read it; otherwise the item's own API record does, after a
        lookup by path when no item id is known (webhook and path-only jobs).

        Args:
            canonical_path: The media file.
            item_id: Plex item id when known.

        Returns:
            The bare item id when its part for this file has no preview flag; None when Plex shows the previews or it
            can't be told.
        """

        bare_id = bare_rating_key(item_id)
        _parts, flags = self._database_read()
        if flags is not None:
            for candidate in expand_path_mapping_candidates(canonical_path, self.path_mappings):
                items = flags.get(path_key(candidate))
                if items is None:
                    continue
                if bare_id:
                    if bare_id in items:
                        return None if items[bare_id] else bare_id
                    continue
                # Analyze flags only the item it's sent to, so each item holding the file answers for itself.
                dark = sorted((item for item, shown in items.items() if not shown), key=int)
                return dark[0] if dark else None
        try:
            plex = self.connect()
            flagged = self._file_flag_reader(canonical_path)
            for item in [bare_id] if bare_id else [str(item) for item in self.items_holding_file(canonical_path)]:
                video = plex.query(f"/library/metadata/{item}").find("Video")
                if video is not None and flagged(video) is False:
                    return item
        except Exception as exc:
            logger.debug("Could not read Plex's preview flag for {}: {}", canonical_path, exc)
        return None

    def items_holding_file(self, canonical_path: str) -> list[int]:
        """Every Plex item holding this file: one per library it's in, and one per episode of a multi-episode file.

        Plex's database answers when this client can read it and already lists the file (in any library); otherwise
        a lookup by path in the preview libraries does, keeping only items whose part is this exact path.

        Args:
            canonical_path: The media file.

        Returns:
            The item ids in ascending order; empty when Plex can't be asked or hasn't indexed the file.
        """

        _parts, flags = self._database_read()
        if flags is not None:
            for candidate in expand_path_mapping_candidates(canonical_path, self.path_mappings):
                flagged = flags.get(path_key(candidate))
                if flagged:
                    return sorted(int(item) for item in flagged)
        for candidate in expand_path_mapping_candidates(canonical_path, self.path_mappings):
            exact = candidate.replace("\\", "/")
            try:
                found = {int(key) for key, file in self._items_at_path(candidate) if key.isdecimal() and file == exact}
            except ItemLookupError as exc:
                logger.debug("Couldn't ask {} which items hold {}: {}", self.name, candidate, redact_secrets(str(exc)))
                if isinstance(exc, ServerNoAnswerError):
                    break
                continue
            if found:
                return sorted(found)
        return []

    def _preview_flags_by_item(self, plex: Any, bare_id: str, canonical_path: str) -> dict[str, bool]:
        """Map each Plex item holding this file to whether its copy of the part carries the preview flag.

        Plex keeps a separate item, with its own copy of the part, for each episode of a multi-episode file and for
        each library the file is in, and Analyze on one item leaves the others unflagged, so their previews never
        show. The item is missing from the result when this file can't be told apart among its parts.
        """
        flagged = self._file_flag_reader(canonical_path)
        items: dict[str, bool] = {}
        video = plex.query(f"/library/metadata/{bare_id}").find("Video")
        if video is None or (own := flagged(video)) is None:
            return items
        items[bare_id] = own
        parent = str(video.get("parentRatingKey") or "") if video.get("type") == "episode" else ""
        if parent.isdecimal():
            for sibling in plex.query(f"/library/metadata/{parent}/children").iter("Video"):
                key = str(sibling.get("ratingKey") or "")
                shown = flagged(sibling)
                if key.isdecimal() and key != bare_id and shown is not None:
                    items[key] = shown
        for key in map(str, self.items_holding_file(canonical_path)):
            if key not in items and (other := plex.query(f"/library/metadata/{key}").find("Video")) is not None:
                if (shown := flagged(other)) is not None:
                    items[key] = shown
        return items

    def get_bundle_metadata(self, item_id: str, *, raise_errors: bool = False) -> list[tuple[str, str]]:
        """Return ``(bundle_hash, remote_path)`` for every MediaPart of an item (see :meth:`get_bundle_parts`)."""
        return [(h, f) for h, f, _size in self.get_bundle_parts(item_id, raise_errors=raise_errors)]

    def get_bundle_parts(
        self, item_id: str, *, quiet: bool = False, raise_errors: bool = False
    ) -> list[tuple[str, str, int]]:
        """Return ``(bundle_hash, remote_path, size)`` for every MediaPart of an item.

        Outside the abstract :class:`MediaServer` interface. The ``/tree`` endpoint
        returns XML; we surface the relevant attributes as plain tuples. Bulk scans
        use the hash only after the size matches the local file (see
        :meth:`PlexBundleAdapter.compute_output_paths`); webhook and path-only jobs hash the file.

        ``item_id`` may be either a bare ratingKey (``"557676"``) or a full
        Plex API path (``"/library/metadata/557676"``): using the path form as
        it is would ask for ``/library/metadata//library/metadata/557676/tree``,
        which is a 404.

        With ``quiet=True`` (the per-file fast path in bulk scans) the call is not
        retried and a failure logs at DEBUG: the caller falls back to hashing the
        file, so a Plex outage must not stall or flood the log for every item.
        The parts then come from one read of Plex's database for all items, made
        again after ``_BUNDLE_PARTS_READ_TTL_S`` (only on a local disk); /tree
        answers an item not in that read, and every item when it can't be made.

        Returns an empty list when the lookup fails or the item has no parts.
        Failures WARN, so a malformed URL shows up in the logs without debug level.

        Raises:
            ItemLookupError: With ``raise_errors``, when Plex couldn't be asked, so "no parts" stays apart from it.
        """
        from ..plex_client import retry_plex_call

        bare_id = bare_rating_key(item_id)
        if bare_id is None:
            logger.warning("Plex /tree needs a numeric item id, got {!r}; cannot compute bundle hash", item_id)
            return []
        if quiet:
            from_database = self._parts_from_database(bare_id)
            if from_database is not None:
                return from_database

        try:
            data = retry_plex_call(
                self.connect().query, f"/library/metadata/{bare_id}/tree", max_retries=0 if quiet else 3
            )
            if data is None:
                raise ValueError("Plex sent an empty answer")
        except Exception as exc:
            (logger.debug if quiet else logger.warning)(
                "Plex /tree query failed for item {!r} ({}: {}). Bundle metadata is unavailable.",
                bare_id,
                type(exc).__name__,
                exc,
            )
            if raise_errors:
                raise ItemLookupError(f"{type(exc).__name__}: {exc}") from exc
            return []

        results: list[tuple[str, str, int]] = []
        for part in data.findall(".//MediaPart"):
            bundle_hash = part.attrib.get("hash") or ""
            file_path = part.attrib.get("file") or ""
            if bundle_hash and file_path:
                size = part.attrib.get("size", "")
                results.append((bundle_hash, file_path, int(size) if size.isdigit() else -1))
        return results

    def _parts_from_database(self, bare_id: str) -> list[tuple[str, str, int]] | None:
        """An item's parts from this client's read of Plex's database, as /tree gives them (bulk scans only).

        Returns:
            Its parts with a hash; None when the item isn't in the read (added since) or the database can't be read,
            so the caller asks /tree.
        """
        parts, _flags = self._database_read()
        return None if parts is None else parts.get(bare_id)

    def _database_read(
        self,
    ) -> tuple[dict[str, list[tuple[str, str, int]]] | None, dict[str, dict[str, bool]] | None]:
        """This client's latest read of Plex's database, made again once ``_BUNDLE_PARTS_READ_TTL_S`` has passed.

        Returns:
            Parts per ratingKey and preview flags per file path, each None when the database can't be read.
        """
        with self._db_parts_lock:
            started = time.monotonic()
            due = not self._db_parts_reading and (
                self._db_parts_read_at is None or started - self._db_parts_read_at > _BUNDLE_PARTS_READ_TTL_S
            )
            self._db_parts_reading |= due
            parts, flags = self._db_parts, self._db_preview_flags
        if due:
            # Read outside the lock: the other workers keep the last read (or ask /tree) meanwhile, never waiting on it.
            parts = flags = None
            try:
                read = self._read_parts_from_database()
                parts, flags = read if read is not None else (None, None)
            finally:
                with self._db_parts_lock:
                    self._db_parts, self._db_preview_flags = parts, flags
                    self._db_parts_read_at, self._db_parts_reading = started, False
        return parts, flags

    def _read_parts_from_database(
        self,
    ) -> tuple[dict[str, list[tuple[str, str, int]]], dict[str, dict[str, bool]]] | None:
        """Every item's live parts with a hash, keyed by ratingKey, and Plex's preview flag per item and file path.

        Returns None without a Plex config folder, when the database isn't on a local disk or Plex doesn't hold it open
        through this same file (SQLite's shared index of a database in use can't be kept right across machines or two
        cached views of one file: even a reader could damage Plex's), or when it can't be read.
        """
        folder = str((self._server_config.output or {}).get("plex_config_folder") or "")
        if not folder:
            return None
        from ..filesystem import filesystem_type, is_local_filesystem
        from ..markers.publishers.base import PublishError
        from ..plex_db.database import LocalPlexDb
        from ..plex_db.locks import plex_db_path, shm_lock_held_elsewhere

        path = plex_db_path(folder)
        if not os.path.isfile(path) or not is_local_filesystem(filesystem_type(os.path.realpath(path))):
            return None
        started = time.monotonic()
        try:
            if not shm_lock_held_elsewhere(path, deadline=started + _BUNDLE_PARTS_READ_DEADLINE_S):
                return None
        except (PublishError, RuntimeError):
            return None
        database = LocalPlexDb(lambda: path, label=self.name)
        try:
            with database.database(read_only=True, deadline=started + _BUNDLE_PARTS_READ_DEADLINE_S) as conn:
                rows = conn.execute(
                    "SELECT mi.metadata_item_id, mp.hash, mp.file, mp.size, "
                    f"{_SQL_PREVIEW_FLAG} FROM media_parts mp "
                    "JOIN media_items mi ON mi.id = mp.media_item_id "
                    "WHERE mp.deleted_at IS NULL AND mi.deleted_at IS NULL"
                ).fetchall()
        except Exception as exc:
            logger.debug("[{}] Can't read part hashes from Plex's database ({}); asking Plex per file", self.name, exc)
            return None
        parts: dict[str, list[tuple[str, str, int]]] = {}
        flags: dict[str, dict[str, bool]] = {}
        for item, bundle_hash, file_path, size, flagged in rows:
            entry = parts.setdefault(str(item), [])
            if bundle_hash and file_path:
                entry.append((str(bundle_hash), str(file_path), size if isinstance(size, int) else -1))
            if file_path:
                items = flags.setdefault(path_key(str(file_path)), {})
                items[str(item)] = items.get(str(item), True) and bool(flagged)
        logger.debug("[{}] Read {} part hashes from Plex's database in {:.2f} s", self.name, len(rows),
                     time.monotonic() - started)  # fmt: skip
        return parts, flags

    def _section_show_ordering(self, section_id: str) -> str | None:
        """A library's default episode order (its ``showOrdering`` setting).

        Returns:
            The order; None when the library has no such setting; ``ORDER_UNKNOWN`` when Plex can't be read. Only a
            successful read is kept for this client, so a failed one is asked again.
        """
        from ..plex_client import retry_plex_call

        with self._show_ordering_lock:
            if section_id in self._show_ordering_defaults:
                return self._show_ordering_defaults[section_id]
        value: str | None = None
        try:
            root = retry_plex_call(self.connect().query, f"/library/sections/{section_id}/prefs")
        except Exception as exc:
            logger.debug("[{}] Can't read the library's episode order: {}", self.name, type(exc).__name__)
            return ORDER_UNKNOWN
        if root is None:
            return ORDER_UNKNOWN
        for setting in root.iter("Setting"):
            if setting.get("id") == "showOrdering":
                value = (setting.get("value") or setting.get("default") or "").strip() or None
                break
        with self._show_ordering_lock:
            self._show_ordering_defaults[section_id] = value
        return value

    def get_external_ids(self, item_id: str) -> dict[str, Any] | None:
        """Plex guids (``includeGuids=1``).

        An episode also reports its own TheTVDB id (``episode_tvdb``, from the episode's own guid) and the show's
        episode order (``episode_order``: the show's ``showOrdering``, else its library's default); a field Plex
        doesn't give is None.

        Episodes take tmdb/imdb/tvdb ONLY from the show's own guids (via ``grandparentRatingKey``);
        if that key is missing, or the show lookup fails or returns nothing, the ids stay ``None``
        (season/episode are still reported) — the episode's own guids are never used as a stand-in
        for the show's, since a wrong id would route another show's markers to this file. Movies
        never report a ``tvdb`` id (different id space to tmdb/imdb). Unrecognised item types
        report no ids at all. A movie also reports its ``title``, ``year`` and ``original_title``.
        """
        from ..plex_client import retry_plex_call

        bare_id = bare_rating_key(item_id)
        if bare_id is None:
            return None

        def _first_node(key: str) -> ET.Element | None:
            root = retry_plex_call(self.connect().query, f"/library/metadata/{key}?includeGuids=1")
            return next(iter(root), None) if root is not None else None

        try:
            node = _first_node(bare_id)
        except Exception as exc:
            logger.debug("Plex external-id lookup failed for {}: {}", bare_id, exc)
            return None
        if node is None:
            return None

        kind = node.get("type")
        kind_norm = kind if kind in ("movie", "episode") else "unknown"
        out: dict[str, Any] = {
            "kind": kind_norm,
            "tmdb": None,
            "imdb": None,
            "tvdb": None,
            "season": None,
            "episode": None,
        }
        if kind_norm == "unknown":
            return out

        allowed_schemes: tuple[str, ...]
        if kind_norm == "episode":
            out["season"] = (
                int(cast(str, node.get("parentIndex"))) if (node.get("parentIndex") or "").isdigit() else None
            )
            out["episode"] = int(cast(str, node.get("index"))) if (node.get("index") or "").isdigit() else None
            out["episode_tvdb"] = None
            for own in node.findall("Guid"):
                scheme, _, value = (own.get("id") or "").partition("://")
                if scheme == "tvdb" and value:
                    out["episode_tvdb"] = value
            out["episode_order"] = None

            # A show that can't be read leaves the order unknown, never the default.
            grandparent_key = node.get("grandparentRatingKey")
            if not grandparent_key:
                return out
            try:
                guid_node = _first_node(grandparent_key)
            except Exception as exc:
                logger.debug("Plex show-guid lookup failed for {}: {}", grandparent_key, exc)
                out["episode_order"] = ORDER_UNKNOWN
                return out
            if guid_node is None:
                out["episode_order"] = ORDER_UNKNOWN
                return out
            out["episode_order"] = (guid_node.get("showOrdering") or "").strip() or None
            if out["episode_order"] is None and node.get("librarySectionID"):
                out["episode_order"] = self._section_show_ordering(str(node.get("librarySectionID")))
            allowed_schemes = ("tmdb", "imdb", "tvdb")
        else:
            guid_node = node
            allowed_schemes = ("tmdb", "imdb")  # movies: tvdb is a different id space
            # A movie's own title, for the Intro & Credits job log (an episode is named by its path there).
            out["title"] = node.get("title") or None
            out["year"] = node.get("year") or None
            out["original_title"] = node.get("originalTitle") or None

        for guid in guid_node.findall("Guid"):
            scheme, _, value = (guid.get("id") or "").partition("://")
            if scheme in allowed_schemes and value:
                out[scheme] = value
        return out
