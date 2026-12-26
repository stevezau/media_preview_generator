"""TheIntroDB shares, the use-ours choice, online source usage and series lookups."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from typing import Any

from ..marker_types import MarkerType, MediaIds, Source
from .store_base import StoreBase, read_memoised
from .store_rows import SHARE_ALREADY_THERE, SHARE_EPISODE_MISMATCH, SHARE_SENT, SHARE_WAITING, ShareRow


class ShareMixin(StoreBase):
    """Shares and online sources."""

    @read_memoised
    def is_use_ours(self, file_id: int) -> bool:
        """Whether the file is set to send this app's markers to every server, whatever its setting says."""
        with self._reading() as conn:
            return conn.execute("SELECT 1 FROM file_use_ours WHERE file_id=?", (file_id,)).fetchone() is not None

    def set_use_ours(self, file_id: int, on: bool) -> None:
        """Set or clear a file's "use this app's markers" choice.

        Not cleared when the file is replaced (``upsert_file``): it is a choice about the path, as a lock is.
        """
        with self._tx() as conn:
            if on:
                conn.execute(
                    "INSERT OR IGNORE INTO file_use_ours (file_id, set_at) VALUES (?,?)", (file_id, self._now())
                )
            else:
                conn.execute("DELETE FROM file_use_ours WHERE file_id=?", (file_id,))

    @staticmethod
    def _share_row(r: sqlite3.Row) -> ShareRow:
        return ShareRow(
            file_id=r["file_id"],
            type=MarkerType(r["type"]),
            status=r["status"],
            detail=r["detail"],
            kind=r["kind"],
            tmdb=r["tmdb"],
            imdb=r["imdb"],
            tvdb=r["tvdb"],
            season=r["season"],
            episode=r["episode"],
            log_title=r["log_title"],
            start_ms=r["start_ms"],
            end_ms=r["end_ms"],
            duration_ms=r["duration_ms"],
            locked=bool(r["locked"]),
            ready_at=r["ready_at"],
            checked_at=r["checked_at"],
            updated_at=r["updated_at"],
            # ``in`` on a sqlite3.Row looks through its values, so the column names are asked for.
            canonical_path=r["canonical_path"] if "canonical_path" in r.keys() else "",
            episode_tvdb=r["episode_tvdb"],
            mapping=r["mapping"],
            tidb_tvdb=r["tidb_tvdb"],
            tidb_season=r["tidb_season"],
            tidb_episode=r["tidb_episode"],
        )

    def queue_share(
        self,
        file_id: int,
        mtype: MarkerType,
        *,
        ids: MediaIds,
        episode_tvdb: str | None,
        mapping: str | None,
        log_title: str,
        start_ms: int,
        end_ms: int | None,
        duration_ms: int | None,
        locked: bool,
        ready_at: str,
    ) -> None:
        """Queue a span to share, or refresh the queued one.

        No row: a waiting row is added. A sent row never changes. Changed times or a changed identity (ids, episode
        id or order) start over (waiting, a new ``ready_at``, the last answer cleared). Otherwise only ``locked``
        updates, and a waiting row keeps the earlier ``ready_at``, so locking a span makes it ready now.

        Args:
            file_id: The file.
            mtype: The span's type.
            ids: External ids to send it with.
            episode_tvdb: The server's TheTVDB id for the episode, None for a film.
            mapping: The episode order to send, None for the default.
            log_title: How the job log names the file.
            start_ms: Start of the span.
            end_ms: End of the span, None when it runs to the end of the file.
            duration_ms: The file's length.
            locked: Whether the user set the span.
            ready_at: ISO time from which it may be sent.
        """
        now = self._now()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT status, start_ms, end_ms, ready_at, kind, tmdb, imdb, tvdb, season, episode, episode_tvdb, "
                "mapping FROM theintrodb_shares WHERE file_id=? AND type=?",
                (file_id, mtype.value),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO theintrodb_shares (file_id, type, status, kind, tmdb, imdb, tvdb, season, episode, "
                    "episode_tvdb, mapping, log_title, start_ms, end_ms, duration_ms, locked, ready_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        file_id,
                        mtype.value,
                        SHARE_WAITING,
                        ids.kind,
                        ids.tmdb,
                        ids.imdb,
                        ids.tvdb,
                        ids.season,
                        ids.episode,
                        episode_tvdb,
                        mapping,
                        log_title,
                        start_ms,
                        end_ms,
                        duration_ms,
                        int(locked),
                        ready_at,
                        now,
                    ),
                )
                return
            if row["status"] == SHARE_SENT:
                return
            same_times = (row["start_ms"], row["end_ms"]) == (start_ms, end_ms)
            same_identity = (
                (row["kind"], row["tmdb"], row["imdb"], row["tvdb"], row["season"], row["episode"])
                == (ids.kind, ids.tmdb, ids.imdb, ids.tvdb, ids.season, ids.episode)
                and row["episode_tvdb"] == episode_tvdb
                and row["mapping"] == mapping
            )
            if not (same_times and same_identity):
                conn.execute(
                    "UPDATE theintrodb_shares SET status=?, detail='', checked_at=NULL, kind=?, tmdb=?, imdb=?, "
                    "tvdb=?, season=?, episode=?, episode_tvdb=?, mapping=?, log_title=?, "
                    "start_ms=?, end_ms=?, duration_ms=?, locked=?, ready_at=?, updated_at=? "
                    "WHERE file_id=? AND type=?",
                    (
                        SHARE_WAITING,
                        ids.kind,
                        ids.tmdb,
                        ids.imdb,
                        ids.tvdb,
                        ids.season,
                        ids.episode,
                        episode_tvdb,
                        mapping,
                        log_title,
                        start_ms,
                        end_ms,
                        duration_ms,
                        int(locked),
                        ready_at,
                        now,
                        file_id,
                        mtype.value,
                    ),
                )
                return
            keep_ready_at = min(row["ready_at"], ready_at) if row["status"] == SHARE_WAITING else row["ready_at"]
            conn.execute(
                "UPDATE theintrodb_shares SET locked=?, ready_at=?, updated_at=? WHERE file_id=? AND type=?",
                (int(locked), keep_ready_at, now, file_id, mtype.value),
            )

    def share_rows(self, file_id: int) -> dict[MarkerType, ShareRow]:
        """A file's share rows by type."""
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT s.*, f.canonical_path FROM theintrodb_shares s JOIN files f ON f.id=s.file_id "
                "WHERE s.file_id=?",
                (file_id,),
            ).fetchall()
        shares = [self._share_row(r) for r in rows]
        return {share.type: share for share in shares}

    def share_identity(self, file_id: int) -> tuple[MediaIds, str | None, str | None] | None:
        """The ids, episode id and order a file's unsent share rows were queued with.

        None when it has no such row, or an episode row that holds no episode id (queued before it was kept).
        """
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT * FROM theintrodb_shares WHERE file_id=? AND status!=? ORDER BY type", (file_id, SHARE_SENT)
            ).fetchall()
        share = next((s for s in map(self._share_row, rows) if s.identity_complete), None)
        if share is None:
            return None
        return share.ids, share.episode_tvdb, share.mapping

    def sent_share_spans(
        self,
        *,
        tvdb: str | None = None,
        season: int | None = None,
        episode: int | None = None,
        tmdb: str | None = None,
        imdb: str | None = None,
        episode_tvdb: str | None = None,
    ) -> list[tuple[MarkerType, int, int | None]]:
        """The spans this app sent for one title, as ``(type, start, end)``.

        An episode asked by its TheTVDB id (``episode_tvdb``, digits only) is matched on that id. Otherwise it is
        matched on the series id and numbers TheIntroDB stored the span under (all three needed). A
        film is matched on the tmdb id, else the imdb id, the span was sent with. Nothing matches on missing values.
        """
        where: str
        args: tuple[Any, ...]
        if episode_tvdb is not None:
            if not episode_tvdb.isascii() or not episode_tvdb.isdigit():
                return []
            where, args = "kind='episode' AND episode_tvdb=?", (episode_tvdb,)
        elif tmdb or imdb:
            column, value = ("tmdb", tmdb) if tmdb else ("imdb", imdb)
            where, args = f"kind='movie' AND {column}=?", (value,)
        elif tvdb and season is not None and episode is not None:
            where, args = "tidb_tvdb=? AND tidb_season=? AND tidb_episode=?", (tvdb, season, episode)
        else:
            return []
        with self._reading() as conn:
            rows = conn.execute(
                f"SELECT type, start_ms, end_ms FROM theintrodb_shares WHERE status=? AND {where}",
                (SHARE_SENT, *args),
            ).fetchall()
        return [(MarkerType(r["type"]), r["start_ms"], r["end_ms"]) for r in rows]

    def ready_shares(
        self, *, now: datetime, recheck_before: datetime, limit: int, file_id: int | None = None
    ) -> list[ShareRow]:
        """Spans due to be sent or asked about again, locked first, then oldest ready time.

        Args:
            now: Waiting spans whose ready time has passed are due.
            recheck_before: "Already there" and "title doesn't match" spans last checked at or before this are due,
                unless postponed past ``now``.
            limit: Most rows to return.
            file_id: Only this file's spans.

        Returns:
            The spans; files marked missing are left out.
        """
        sql = (
            "SELECT s.*, f.canonical_path FROM theintrodb_shares s JOIN files f ON f.id=s.file_id "
            "WHERE f.missing_since IS NULL AND ((s.status=? AND s.ready_at<=?) "
            "OR (s.status IN (?,?) AND s.checked_at<=? AND s.ready_at<=?))"
        )
        args: list[object] = [
            SHARE_WAITING,
            now.isoformat(),
            SHARE_ALREADY_THERE,
            SHARE_EPISODE_MISMATCH,
            recheck_before.isoformat(),
            now.isoformat(),
        ]
        if file_id is not None:
            sql += " AND s.file_id=?"
            args.append(file_id)
        sql += " ORDER BY s.locked DESC, s.ready_at, s.file_id, s.type LIMIT ?"
        args.append(limit)
        with self._reading() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [self._share_row(r) for r in rows]

    @staticmethod
    def _clear_unsent_shares(conn: sqlite3.Connection, file_id: int) -> None:
        """Forget a file's queued and answered spans; what was sent stays so it is never sent twice."""
        conn.execute("DELETE FROM theintrodb_shares WHERE file_id=? AND status!=?", (file_id, SHARE_SENT))
        conn.execute(
            "UPDATE theintrodb_shares SET log_title='' WHERE file_id=? AND status=?",
            (file_id, SHARE_SENT),
        )

    def record_share_result(
        self,
        file_id: int,
        mtype: MarkerType,
        status: str,
        detail: str = "",
        *,
        row: ShareRow | None = None,
        tidb: tuple[str | None, int | None, int | None] | None = None,
    ) -> bool:
        """Record what became of a span (sent, already there, ...) and when it was checked.

        Args:
            file_id: The file.
            mtype: The span's type.
            status: The status to record.
            detail: Why, for a refusal.
            row: The row that was sent. When given, only a row that still holds those times is updated: one queued
                again with new times meanwhile stays as it is. A sent row whose (file, type) row is gone (forgotten
                while it was being sent) is stored again, so the span is never sent twice.
            tidb: The series id, season and episode TheIntroDB stored a sent span under.

        Returns:
            Whether a row was updated.
        """
        now = self._now()
        sets = ["status=?", "detail=?", "checked_at=?", "updated_at=?"]
        values: list[Any] = [status, detail, now, now]
        if tidb is not None:
            sets = ["tidb_tvdb=?", "tidb_season=?", "tidb_episode=?", *sets]
            values = [*tidb, *values]
        where = "file_id=? AND type=?"
        args: list[Any] = [*values, file_id, mtype.value]
        if row is not None:
            where += " AND start_ms IS ? AND end_ms IS ?"
            args += [row.start_ms, row.end_ms]
        sql = f"UPDATE theintrodb_shares SET {', '.join(sets)} WHERE {where}"
        with self._tx() as conn:
            cur = conn.execute(sql, args)
            if cur.rowcount == 0 and row is not None and status == SHARE_SENT:
                gone = conn.execute(
                    "SELECT 1 FROM theintrodb_shares WHERE file_id=? AND type=?", (file_id, mtype.value)
                ).fetchone()
                if gone is None:
                    conn.execute(
                        "INSERT INTO theintrodb_shares (file_id, type, status, detail, kind, tmdb, imdb, tvdb, season, "
                        "episode, episode_tvdb, mapping, tidb_tvdb, tidb_season, tidb_episode, log_title, start_ms, "
                        "end_ms, duration_ms, locked, ready_at, checked_at, updated_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            file_id,
                            mtype.value,
                            SHARE_SENT,
                            detail,
                            row.kind,
                            row.tmdb,
                            row.imdb,
                            row.tvdb,
                            row.season,
                            row.episode,
                            row.episode_tvdb,
                            row.mapping,
                            *(tidb or (None, None, None)),
                            row.log_title,
                            row.start_ms,
                            row.end_ms,
                            row.duration_ms,
                            int(row.locked),
                            row.ready_at,
                            now,
                            now,
                        ),
                    )
                    return True
        return cur.rowcount > 0

    def postpone_share(self, row: ShareRow, ready_at: str) -> None:
        """Keep a span not due before ``ready_at`` (after a failure that isn't its own).

        A waiting span stays waiting; an "already there" or "title doesn't match" span stays as it is and its
        re-check is held back, so neither blocks the spans behind it.
        """
        with self._tx() as conn:
            conn.execute(
                "UPDATE theintrodb_shares SET ready_at=?, updated_at=? "
                "WHERE file_id=? AND type=? AND status IN (?,?,?) AND start_ms IS ? AND end_ms IS ?",
                (
                    ready_at,
                    self._now(),
                    row.file_id,
                    row.type.value,
                    SHARE_WAITING,
                    SHARE_ALREADY_THERE,
                    SHARE_EPISODE_MISMATCH,
                    row.start_ms,
                    row.end_ms,
                ),
            )

    def drop_share(self, file_id: int, mtype: MarkerType) -> None:
        """Forget a span that is no longer to be shared."""
        with self._tx() as conn:
            conn.execute("DELETE FROM theintrodb_shares WHERE file_id=? AND type=?", (file_id, mtype.value))

    def share_counts(self, day: str) -> dict[str, int]:
        """Counts for Settings: spans sent on a UTC day (YYYY-MM-DD), waiting, and already on TheIntroDB."""
        with self._reading() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(status=? AND substr(checked_at,1,10)=?),0) AS sent_today, "
                "COALESCE(SUM(status=?),0) AS waiting, COALESCE(SUM(status=?),0) AS already_there "
                "FROM theintrodb_shares",
                (SHARE_SENT, day, SHARE_WAITING, SHARE_ALREADY_THERE),
            ).fetchone()
        return {"sent_today": row["sent_today"], "waiting": row["waiting"], "already_there": row["already_there"]}

    def record_source_usage(
        self, source_id: str, *, day: str, used: int | None, limit: int | None, remaining: int | None
    ) -> None:
        """Persist today's usage for a rate-limited source (shown in Settings)."""
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO source_usage (source, day, used, limit_, remaining, updated_at) "
                "VALUES (?,?,?,?,?,?)",
                (source_id, day, used, limit, remaining, self._now()),
            )

    def source_usage(self, source_id: str, day: str) -> dict | None:
        """Usage for a source on a UTC day (YYYY-MM-DD)."""
        with self._reading() as conn:
            r = conn.execute("SELECT * FROM source_usage WHERE source=? AND day=?", (source_id, day)).fetchone()
        return {"used": r["used"], "limit": r["limit_"], "remaining": r["remaining"]} if r else None

    @staticmethod
    def _series_has_answers(conn: sqlite3.Connection, source: Source, show_folder: str) -> bool:
        """Whether any file under the show's folder has a stored answer from ``source`` with a marker in it (answers
        stored before ``series_lookups`` existed, or by a sibling folder's lookups, count too)."""
        folder = show_folder.rstrip("/")
        if not folder:
            return False
        # Every path under "<folder>/" sorts between "<folder>/" and "<folder>0" ("0" follows "/"): a range the
        # canonical_path index answers, unlike a LIKE prefix.
        row = conn.execute(
            "SELECT 1 FROM files f JOIN evidence e ON e.file_id = f.id "
            "WHERE f.canonical_path >= ? AND f.canonical_path < ? AND e.source = ? AND e.origin = '' "
            "AND e.type IS NOT NULL LIMIT 1",
            (f"{folder}/", f"{folder}0", source.value),
        ).fetchone()
        return row is not None

    def record_series_lookup(
        self,
        source: Source,
        series_key: str,
        episode: str,
        *,
        found: bool,
        misses: int,
        pause: timedelta,
        show_folder: str = "",
    ) -> datetime | None:
        """Remember an online source's answer for one episode of a series, and pause the series when it has none.

        The episode's older answer is replaced. An answer with something in it ends any pause. A "no entry" starts a
        pause once ``misses`` episodes answered "no entry" since the last pause ended (or ever, before the first),
        while no episode of the series has an answer: none recorded here, and none stored for any file under
        ``show_folder``. A "no entry" during a pause (a forced run's) doesn't extend it.

        Args:
            source: The online source.
            series_key: The series id the lookup was sent with, e.g. ``tmdb:12345``.
            episode: The episode, e.g. ``S01E02``.
            found: Whether the source had anything for it.
            misses: Episodes with "no entry" that start a pause.
            pause: How long a pause lasts.
            show_folder: The show's folder ("" skips the check of its files' stored answers).

        Returns:
            The end of the pause this answer started, else None.
        """
        now = self._clock()
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO series_lookups (source, series_key, episode, found, answered_at) "
                "VALUES (?,?,?,?,?)",
                (source.value, series_key, episode, int(found), now.isoformat()),
            )
            if found:
                conn.execute("DELETE FROM series_pauses WHERE source=? AND series_key=?", (source.value, series_key))
                return None
            paused = conn.execute(
                "SELECT paused_at FROM series_pauses WHERE source=? AND series_key=?", (source.value, series_key)
            ).fetchone()
            counted_from = ""
            if paused is not None:
                last_end = datetime.fromisoformat(paused["paused_at"]) + pause
                if last_end > now:
                    return None
                counted_from = last_end.isoformat()
            r = conn.execute(
                "SELECT MAX(found) AS any_found, SUM(found = 0 AND answered_at >= ?) AS missed "
                "FROM series_lookups WHERE source=? AND series_key=?",
                (counted_from, source.value, series_key),
            ).fetchone()
            if r["any_found"] or (r["missed"] or 0) < misses or self._series_has_answers(conn, source, show_folder):
                return None
            conn.execute(
                "INSERT OR REPLACE INTO series_pauses (source, series_key, paused_at) VALUES (?,?,?)",
                (source.value, series_key, now.isoformat()),
            )
        return now + pause

    def series_lookups_paused_until(
        self, source: Source, series_key: str, *, pause: timedelta, show_folder: str = ""
    ) -> datetime | None:
        """Until when a source isn't asked about a series it has no entries for (``record_series_lookup``).

        A pause lasts ``pause`` from when it started, and ends early once any file under ``show_folder`` has a stored
        answer from the source with a marker in it.

        Args:
            source: The online source.
            series_key: The series id the lookups were sent with.
            pause: How long a pause lasts.
            show_folder: The show's folder ("" skips the check of its files' stored answers).

        Returns:
            The end of the pause, or None when the series may be asked now.
        """
        with self._reading(snapshot=True) as conn:
            paused = conn.execute(
                "SELECT paused_at FROM series_pauses WHERE source=? AND series_key=?", (source.value, series_key)
            ).fetchone()
            if paused is None:
                return None
            until = datetime.fromisoformat(paused["paused_at"]) + pause
            if until <= self._clock() or self._series_has_answers(conn, source, show_folder):
                return None
        return until
