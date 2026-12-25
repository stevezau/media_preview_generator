"""The per-file outcomes of a job, kept as JSON lines beside the job's log."""

import json
import os
from typing import Any

from loguru import logger

from ..utils import redact_secrets
from .job_base import JobManagerBase
from .job_models import log_clock
from .job_storage import chapter_artifact_statuses


class FileResultsMixin(JobManagerBase):
    """Record, read and delete the file results of a job."""

    def _file_results_path(self, job_id: str) -> str:
        """Return the JSONL file path for per-file results of a job."""
        return os.path.join(self._job_file_results_dir, f"{job_id}.jsonl")

    # Per-outcome soft cap on the JSONL file. A full-library scan can
    # iterate 100k+ items; persisting every one would bloat the config
    # volume and kill the GET /api/jobs/<id>/files endpoint's response
    # time. The cap is applied at append time per-outcome — once a
    # given outcome's bucket fills, further rows for THAT outcome are
    # dropped (a one-shot per-outcome truncation marker is written so
    # the UI can surface "+N more not shown" for that bucket
    # specifically). Other outcomes keep accepting rows.
    #
    # Per-outcome (not a single shared cap) so a 95k-row flood of
    # ``generated`` can't push out the user's 47 ``failed`` rows. With
    # outcome buckets of 5000 each, JSONL stays bounded; in
    # practice rare outcomes (failed, unresolved_vendor, etc.) sit at
    # double-digit row counts while only the noisy happy-path outcomes
    # (generated, skipped_bif_exists) ever hit cap.
    _FILE_RESULTS_PER_OUTCOME_CAP = 5000

    @staticmethod
    def _file_result_bucket(outcome: str, servers: list[dict] | None) -> str:
        """Keep incomplete chapter rows independently of routine scrubber successes."""
        if any(
            isinstance(server, dict)
            and server.get("status") in {"published_pending_chapters", "published_chapters_failed"}
            for server in servers or []
        ):
            return "chapter_incomplete"
        # A file whose scrubber already existed keeps a routine top-level outcome while its chapters failed or wait.
        statuses = chapter_artifact_statuses(servers)
        if statuses & {"failed", "waiting", "pending"}:
            return "chapter_incomplete"
        if "skipped" in statuses:
            return "chapter_skipped"
        return outcome

    def record_file_result(
        self,
        job_id: str,
        file_path: str,
        outcome: str,
        reason: str = "",
        worker: str = "",
        servers: list[dict] | None = None,
        server_messages: bool = False,
        uncapped: bool = False,
        replaces: str = "",
    ) -> None:
        """Append a per-file processing result to the job's JSONL file.

        Args:
            job_id: Job identifier.
            file_path: Absolute path of the media file processed.
            outcome: Outcome key string: a ProcessingResult value (e.g. "generated", "failed") or a job kind's
                outcome key (e.g. "markers_published").
            reason: Human-readable detail (skip/failure reason).
            worker: Worker display name (e.g. "GPU Worker 1 (NVIDIA RTX 4090)").
            servers: Per-publisher attribution list. Each entry is the
                flat dict shape Worker._capture_publishers builds. The Jobs
                UI uses this to show per-server pills on each file row
                so the user can see which servers received each preview
                (single-server installs always get one pill; multi-server
                fan-out gets one per target).
            server_messages: Keep each server's own message on its entry when the row's reason doesn't already say
                it (Intro & Credits: "Keeping Plex's credits"). Preview rows leave it out: their per-server
                "Published" never matches the "Published to N servers" reason and would grow every row.
            uncapped: Write the row even when its outcome's bucket is full. For a retry's rows on its chain head:
                they replace a file's earlier row, and a dropped one leaves the stale row as the file's latest
                result, which the retry scan then retries until the chain runs out.
            replaces: The path an earlier row of this same file was recorded under (a retry that found it on another
                disk): ``get_file_results`` drops that row.
        """
        path = self._file_results_path(job_id)
        bucket = self._file_result_bucket(outcome, servers)

        # Soft-cap check is O(1) via an in-memory per-job, per-outcome
        # counter, lazily seeded from disk on the first call. The naive
        # approach (re-scanning the JSONL each call) is O(n) per call
        # and turns a 100k-item scan past the cap into ~475M file reads.
        #
        # Per-outcome (not a single shared count) so a 95k flood of
        # ``generated`` rows can't crowd out the rare-but-interesting
        # ``failed`` / ``unresolved_vendor`` rows the user actually
        # filters to in the Files panel.
        # Incomplete chapters get their own bounded bucket even though
        # their successful scrubber makes the file's outcome ``generated``.
        with self._file_result_counts_lock:
            if job_id not in self._file_result_counts:
                seeded: dict[str, int] = {}
                if os.path.isfile(path):
                    try:
                        with open(path) as f:
                            for line in f:
                                line = line.strip()
                                if not line:
                                    continue
                                try:
                                    rec = json.loads(line)
                                except json.JSONDecodeError:
                                    continue
                                # Truncation markers don't count toward
                                # any outcome's cap: they are counted under
                                # their own ``truncated:<outcome>`` key,
                                # which says the marker is already written.
                                rec_outcome = rec.get("outcome", "")
                                if not rec_outcome:
                                    continue
                                rec_bucket = self._file_result_bucket(rec_outcome, rec.get("servers"))
                                seeded[rec_bucket] = seeded.get(rec_bucket, 0) + 1
                    except OSError as e:
                        logger.debug("Could not seed file-results counter for {}: {}", path, e)
                self._file_result_counts[job_id] = seeded

            counts = self._file_result_counts[job_id]
            current = counts.get(bucket, 0)
            if current >= self._FILE_RESULTS_PER_OUTCOME_CAP and not uncapped:
                # One-shot per-outcome truncation marker on the first
                # dropped record only; subsequent calls for the same
                # outcome are silent O(1) returns. Other outcomes keep
                # accepting rows independently. Its own key, not the row
                # count, says it is written: uncapped rows take the count
                # past the cap without dropping anything.
                marker_key = f"truncated:{bucket}"
                if not counts.get(marker_key):
                    marker = {
                        "file": "",
                        "outcome": marker_key,
                        "reason": (
                            f"Only the first {self._FILE_RESULTS_PER_OUTCOME_CAP} files with the outcome "
                            f"{bucket!r} are listed. All files were processed, and the job summary "
                            "counts are complete."
                        ),
                        "worker": "",
                        "ts": log_clock(),
                    }
                    try:
                        with open(path, "a") as f:
                            f.write(json.dumps(marker, separators=(",", ":")) + "\n")
                        counts[marker_key] = 1
                    except OSError as e:
                        self._warn_file_results_unwritable(job_id, file_path, path, e)
                return

        # when no explicit reason was supplied (the worker's
        # success/skip path), synthesise one from the publisher messages
        # so the UI doesn't show a column of "(no reason)" rows. Picks
        # the first non-empty message; on multi-server fan-out the
        # full per-server list is in the `servers` field below.
        derived_reason = reason
        if not derived_reason and servers:
            for s in servers:
                msg = (s or {}).get("message") or ""
                if msg:
                    derived_reason = msg
                    break
        # Served by the Files panel: a publisher's or worker's exception text can carry a server URL with its token.
        derived_reason = redact_secrets(derived_reason)

        record: dict[str, Any] = {
            "file": file_path,
            "outcome": outcome,
            "reason": derived_reason,
            "worker": worker,
            "ts": log_clock(),
        }
        if replaces:
            record["replaces"] = replaces
        # Slim per-server attribution — keep the JSONL compact (no
        # canonical_path duplication, no frame_source unless it differs
        # from the boring "extracted" default). One entry per
        # (server, adapter) the file fanned out to.
        bif_path = ""
        if servers:
            slim = []
            for s in servers:
                if not isinstance(s, dict):
                    continue
                entry = {
                    "id": s.get("server_id") or "",
                    "name": s.get("server_name") or "",
                    "type": (s.get("server_type") or "").lower(),
                    "status": s.get("status") or "",
                }
                fs = s.get("frame_source") or ""
                if fs and fs != "extracted":
                    entry["frame_source"] = fs
                if isinstance(s.get("artifacts"), dict) and s["artifacts"]:
                    entry["artifacts"] = s["artifacts"]
                # Why a row is waiting (e.g. the server hasn't indexed the file yet); preview rows carry none.
                if s.get("reason_code"):
                    entry["reason_code"] = s["reason_code"]
                # An Intro & Credits row published after its file was replaced (markers.outcomes.VERIFY_LATER): a job
                # revived after a restart reads it back to still queue that file's later check.
                if s.get("verify_later"):
                    entry["verify_later"] = True
                # One loudness stream may fail permanently while another still needs a later attempt.
                if s.get("retryable") is True:
                    entry["retryable"] = True
                message = redact_secrets(s.get("message") or "")
                if server_messages and message and message != derived_reason:
                    entry["message"] = message
                slim.append(entry)
                # First publisher with a .bif output wins. We surface this
                # at the top level (not on each server entry) because the
                # Files-panel inspector button is per-file, not per-server,
                # and the BIF viewer only needs one valid path. Plex bundle
                # outputs are always single-file `index-sd.bif`; Jellyfin
                # trickplay sheets aren't openable here, so we filter to
                # .bif explicitly.
                if not bif_path:
                    for op in s.get("output_paths") or []:
                        if isinstance(op, str) and op.endswith(".bif"):
                            bif_path = op
                            break
            if slim:
                record["servers"] = slim
        if bif_path:
            # Surfaced as a top-level field so the Files panel's inspector
            # link can open /inspector?bif=<path> for a row whose file isn't
            # a full path (a full path opens /inspector?path=<file>).
            record["bif_path"] = bif_path

        try:
            with open(path, "a") as f:
                f.write(json.dumps(record, separators=(",", ":")) + "\n")
            with self._file_result_counts_lock:
                # Counter dict is guaranteed to exist after the
                # cap-check block above seeded it under the same lock.
                counts = self._file_result_counts.setdefault(job_id, {})
                counts[bucket] = counts.get(bucket, 0) + 1
        except OSError as e:
            self._warn_file_results_unwritable(job_id, file_path, path, e)

    def _warn_file_results_unwritable(self, job_id: str, file_path: str, path: str, error: OSError) -> None:
        """Say that a job's Files panel is losing rows: a WARNING the first time for the job, DEBUG after that."""
        with self._file_result_counts_lock:
            first_of_the_job = job_id not in self._file_results_warned_jobs
            self._file_results_warned_jobs.add(job_id)
        if first_of_the_job:
            logger.warning(
                "Couldn't add {} to the Files panel of job {}: {}. The panel may miss other files of this job too. "
                "Check that the config folder is writable and has free space.",
                file_path,
                job_id,
                error,
            )
        logger.debug("Could not append {} to {}: {}", file_path, path, error)

    def get_file_results(self, job_id: str, dedup_by_path: bool = True) -> list[dict]:
        """Read per-file results for a job from its JSONL file.

        Args:
            job_id: Job identifier.
            dedup_by_path: When True (default), the JSONL is collapsed to one
                record per file path — the LAST row written wins, and a row also
                retires the earlier row of the path it ``replaces``. Retry
                attempts append a new row per re-attempted path, so without
                dedup the Files panel would show duplicate entries for the
                same file. Existing callers that need the raw append-only
                stream (e.g. audit-log style consumers) can opt out with
                ``dedup_by_path=False``.

        Returns:
            List of result dicts, each with keys: file, outcome, reason, worker, ts.
        """
        path = self._file_results_path(job_id)
        if not os.path.isfile(path):
            return []
        results: list[dict] = []
        try:
            with open(path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    results.append(record)
        except OSError as e:
            logger.debug("Could not read file results from {}: {}", path, e)

        if not dedup_by_path:
            return results

        # Collapse to last-write-wins per file path so retry-attempt rows
        # (appended on top of the initial dispatch's rows) supersede the
        # earlier state in the Files panel. Truncation markers (empty
        # ``file``) are preserved as-is.
        seen_by_path: dict[str, int] = {}
        for idx, record in enumerate(results):
            file_path = record.get("file") or ""
            if not file_path:
                continue
            seen_by_path.pop(record.get("replaces", ""), None)
            seen_by_path[file_path] = idx
        keep_indices = set(seen_by_path.values())
        deduped: list[dict] = []
        for idx, record in enumerate(results):
            file_path = record.get("file") or ""
            if not file_path or idx in keep_indices:
                deduped.append(record)
        return deduped

    def _delete_file_results(self, job_id: str) -> None:
        """Remove file results and durable loudness continuation. Caller must hold _lock."""
        from ..audio_jobs.ledger import delete_ledger

        try:
            delete_ledger(self.config_dir, job_id)
        except OSError as exc:
            logger.warning("Could not remove loudness continuation for {}: {}", job_id, exc)
        path = self._file_results_path(job_id)
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError as e:
            logger.debug("Could not remove file results {}: {}", path, e)
        # Drop the in-memory counter so a future job that reuses this id
        # (or a fresh fixture) doesn't inherit a stale "saturated" state.
        with self._file_result_counts_lock:
            self._file_result_counts.pop(job_id, None)
            self._file_results_warned_jobs.discard(job_id)
