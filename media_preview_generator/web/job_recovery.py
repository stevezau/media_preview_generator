"""What happens to jobs a restart interrupted, and the retry chains among them."""

from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from loguru import logger

from ..job_kinds import (
    JOB_KIND_SENTENCE_NAMES,
    LEDGER_KINDS,
)
from ..utils import parse_utc
from . import job_models
from .job_control import JobControlMixin
from .job_gate import format_wait_message
from .job_models import (
    LAST_ACTIVE_AT,
    RETRY_WAIT_LEFT,
    SLOT_WAIT_HEARTBEAT_S,
    SLOT_WAIT_SINCE,
    Job,
    JobProgress,
    JobStatus,
    due_time,
    job_pause_reasons,
)
from .job_retention import JobRetentionMixin


def _past_heartbeat(config: dict | None, key: str) -> datetime | None:
    """A time the app saved while a job was alive, or None when it can't be read or is later than now.

    A later time means the clock was set back since, so it says nothing about how old the job is.
    """
    when = parse_utc((config or {}).get(key))
    return when if when is not None and when <= job_models.utc_now() else None


def _held_by_a_pause(job: Job) -> bool:
    """Whether a pause holds the job, or held it when the app stopped: its countdown is still where that left it."""
    return bool(job_pause_reasons(job)) or RETRY_WAIT_LEFT in (job.config or {})


class JobRecoveryMixin(JobControlMixin, JobRetentionMixin):
    """Revive, fail or settle interrupted jobs and retry chains."""

    def restore_capacity_waits(self) -> list[Job]:
        """Restore planned pending waits independently of crashed-work recovery.

        A committed resource park is an intentional queue state, not an
        interrupted run. Keep its checkpoint, counters, pause owners and
        dependent pending jobs unchanged, regardless of downtime or the
        user's preference for retrying interrupted work.
        """
        with self._lock:
            pending = {job.id: job for job in self._interrupted_jobs if job.status is JobStatus.PENDING}
            restored = {
                job.id: job
                for job in pending.values()
                if (job.config or {}).get("resource_wait") or (job.config or {}).get("parked_checkpoint")
            }
            followers: dict[str, list[Job]] = {}
            for job in pending.values():
                parent = (job.config or {}).get("follows_job_id")
                if isinstance(parent, str) and parent in pending:
                    followers.setdefault(parent, []).append(job)
            queue = deque(restored)
            while queue:
                for follower in followers.get(queue.popleft(), []):
                    if follower.id not in restored:
                        restored[follower.id] = follower
                        queue.append(follower.id)
            self._interrupted_jobs = [job for job in self._interrupted_jobs if job.id not in restored]
            self._restored_capacity_chain_ids.update(
                parent
                for job in restored.values()
                if (job.config or {}).get("is_retry")
                and isinstance(parent := (job.config or {}).get("parent_job_id"), str)
            )
        for job in restored.values():
            self.add_log(job.id, "INFO - Restored intentional capacity wait after restart; existing holds still apply")
        return list(restored.values())

    def consume_restored_capacity_chain_ids(self) -> frozenset[str]:
        """Take restored retry-chain identities, even if their attempts changed.

        Retry-head reconciliation follows watcher startup. Keep this transient
        evidence until it can distinguish an intentional capacity or pause wait
        from an abandoned chain, without relying on mutable attempts or history retention.
        """
        with self._lock:
            restored = frozenset(self._restored_capacity_chain_ids)
            self._restored_capacity_chain_ids.clear()
            return restored

    def requeue_interrupted_jobs(self, max_age_minutes: int = 720, *, processing_paused: bool = False) -> list[Job]:
        """Revive jobs that were interrupted by the last restart.

        Each interrupted job is restored to ``PENDING`` in place (same
        job ID, same ``created_at``) so it can be restarted.  No new
        jobs are created.  The library will be re-scanned on start and
        items that already have previews are skipped automatically.

        Args:
            max_age_minutes: Only revive jobs whose last activity
                (``started_at``, falling back to ``created_at``, or to
                the due time of a job queued to wait when that is later)
                is within this many minutes of the current time.  Older
                jobs are considered stale and left as-is.
                Range: 5 – 1440 (1 day). Global and per-job holds exempt
                valid timestamps from this age limit; pausing is intentional.
            processing_paused: Whether a saved global pause currently holds
                processing. This method is only used when crash recovery is enabled.

        Returns:
            List of revived ``Job`` objects ready to be started.

        """
        if not self._interrupted_jobs:
            return []

        max_age_minutes = max(5, min(1440, max_age_minutes))
        cutoff = self.age_reference_now() - timedelta(minutes=max_age_minutes)
        revived: list[Job] = []
        not_revived: list[Job] = []

        for job in self._interrupted_jobs:
            # Check age — skip stale jobs.  Use started_at (when
            # available) so long-running jobs aren't wrongly considered
            # "too old" based on their creation timestamp.
            ref_str = job.started_at or job.created_at
            ref_time = parse_utc(ref_str)
            if ref_time is None:
                # Can't parse date — skip to be safe
                not_revived.append(job)
                continue
            if not job.started_at:
                # A job that never started is only as old as the moment it could first run: its due time (a
                # TheIntroDB recheck waits for the next UTC day) or its preview job's end (a follow-up waits for
                # that first).
                ref_time = max(ref_time, due_time(job.config) or ref_time, self._followed_job_end(job) or ref_time)
            # A job waiting for a gate slot is as old as the last time it was seen waiting (the runners refresh it
            # while they wait), so a job queued behind a long scan is aged by the downtime only.
            for key in (SLOT_WAIT_SINCE, LAST_ACTIVE_AT):
                ref_time = max(ref_time, _past_heartbeat(job.config, key) or ref_time)
            held = processing_paused or _held_by_a_pause(job)
            if ref_time < cutoff and not held and not (job.config or {}).get("resource_wait"):
                logger.debug("Skipping revive of job {}: too old (ref={})", job.id[:8], ref_str)
                not_revived.append(job)
                continue

            self._revive_interrupted(job)
            revived.append(job)

        if revived:
            with self._lock:
                for job in revived:
                    self._persist_job(job)
                    # Capture held-chain intent before watchers can finish/replace a retry child.
                    cfg = job.config or {}
                    parent = cfg.get("parent_job_id")
                    held = processing_paused or _held_by_a_pause(job)
                    if held and cfg.get("is_retry") and isinstance(parent, str):
                        self._restored_capacity_chain_ids.add(parent)

        # Revived jobs leave the list; the ones left behind stay for fail_unrevived_interrupted_jobs.
        self._interrupted_jobs = not_revived
        return revived

    def stop_countdown(self, job_id: str) -> None:
        """Save what is left of a waiting job's countdown (``RETRY_WAIT_LEFT``). A runner that starts during a pause
        and returns calls it: that pause began while the app was stopped, or before the job's own wait did.

        Args:
            job_id: Any job; one that isn't waiting, or whose countdown is saved already, changes nothing.
        """
        job = self._jobs.get(job_id)
        config = (job.config or {}) if job is not None else {}
        due = due_time(config)
        if due is None or RETRY_WAIT_LEFT in config:
            return
        left = (due - job_models.utc_now()).total_seconds()
        if left > 0:
            self.merge_job_config(job_id, {RETRY_WAIT_LEFT: left})

    def _followed_job_end(self, job: Job) -> datetime | None:
        """When the preview job a follow-up belongs to (``follows_job_id``) finished, or None when it hasn't or is
        gone."""
        followed_id = (job.config or {}).get("follows_job_id")
        followed = self._jobs.get(followed_id) if isinstance(followed_id, str) else None
        return parse_utc(followed.completed_at) if followed is not None else None

    def _revive_interrupted(self, job: Job) -> None:
        """Restore one interrupted job to PENDING in place (same ID, same ``created_at``); the caller persists it."""
        with self._lock:
            job.status = JobStatus.PENDING
            job.error = None
            job.completed_at = None
            self._set_pause_reasons(job, job_pause_reasons(job))
            if job.kind in LEDGER_KINDS:
                # Keep committed counters visible while the runner validates the
                # saved files against current source bytes and native Plex data.
                job.progress.current_files = []
                job.progress.current_file = ""
                job.progress.speed = "0.0x"
                if job.progress.processed_items:
                    name = JOB_KIND_SENTENCE_NAMES[job.kind]
                    job.progress.current_item = f"Saved {name} progress; native validation pending"
            elif not (job.config or {}).get("parked_checkpoint"):
                job.progress = JobProgress()

        self.add_log(
            job.id,
            "INFO - Job revived after server restart; processing will resume.",
        )
        logger.info("Revived interrupted job {} ({})", job.id[:8], job.library_name)

    def note_slot_wait(self, job_id: str) -> None:
        """Record that a job is waiting for a gate slot now (``SLOT_WAIT_SINCE``), at most once a
        ``SLOT_WAIT_HEARTBEAT_S``. Both runners call it as they start waiting and on every wait tick.

        Args:
            job_id: The waiting job.
        """
        job = self._jobs.get(job_id)
        if job is None:
            return
        now = job_models.utc_now()
        last = parse_utc((job.config or {}).get(SLOT_WAIT_SINCE))
        if last is not None and 0 <= (now - last).total_seconds() < SLOT_WAIT_HEARTBEAT_S:
            return
        self.merge_job_config(job_id, {SLOT_WAIT_SINCE: now.isoformat()})

    def unrevived_interrupted_jobs(self) -> list[Job]:
        """The interrupted jobs no restart revived yet (:meth:`requeue_interrupted_jobs` leaves them behind)."""
        return list(self._interrupted_jobs)

    def requeue_interrupted_followers(self, kept_job_ids: set[str]) -> list[Job]:
        """Revive the interrupted jobs left behind by :meth:`requeue_interrupted_jobs` that follow a job the restart
        kept (``follows_job_id``: an Intro & Credits or loudness follow-up of that preview job), whatever their age.

        A follow-up is as old as its preview job (Intro & Credits waits for it; loudness doesn't): queued when it was
        first started, it can be older than the preview job's ``started_at`` (a long wait for a slot) or than a pause
        that holds the preview job across the restart. Failed as too old, its files would get previews and no markers.

        Args:
            kept_job_ids: The jobs the restart revived or holds PENDING.

        Returns:
            The revived followers, ready to be started.
        """
        followers = [
            job
            for job in self._interrupted_jobs
            if job.status in (JobStatus.PENDING, JobStatus.FAILED)
            and (job.config or {}).get("follows_job_id") in kept_job_ids
        ]
        if not followers:
            return []
        for job in followers:
            self._revive_interrupted(job)
        with self._lock:
            for job in followers:
                self._persist_job(job)
        self._interrupted_jobs = [job for job in self._interrupted_jobs if job not in followers]
        return followers

    def fail_unrevived_interrupted_jobs(self, kind: str) -> list[Job]:
        """Mark interrupted jobs of ``kind`` that no restart revived as failed.

        A PENDING job that no thread will ever run looks alive forever: an Intro & Credits schedule then never starts
        another job and webhook follow-ups count its files as already queued. Call after
        :meth:`requeue_interrupted_jobs` (or instead of it when auto-requeue is off).

        Args:
            kind: Job kind to settle (``intro_credits``).

        Returns:
            The jobs marked failed.
        """
        failed: list[Job] = []
        with self._lock:
            for job in self._interrupted_jobs:
                if job.kind != kind or job.status is not JobStatus.PENDING:
                    continue
                self._mark_failed(job, "Interrupted by a restart and not resumed")
                failed.append(job)
        for job in failed:
            self.add_log(job.id, f"WARNING - {job.error}")
            logger.info("Marked interrupted job {} ({}) failed: it was not resumed", job.id[:8], job.library_name)
        return failed

    def _mark_failed(self, job: Job, error: str) -> None:
        """Move an interrupted job to FAILED, save it and announce it. Caller must hold _lock."""
        job.status = JobStatus.FAILED
        job.error = error
        job.completed_at = datetime.now(UTC).isoformat()
        job.paused = False
        self._persist_job(job)
        self._emit_event("job_failed", job.to_dict())

    def settle_interrupted_retry_chains(self, max_age: timedelta) -> tuple[int, list[Job]]:
        """Fail the retry chains that nothing drives any more after a restart. Takes the chains once per boot.

        A chain's visible row stays pending while one of its retry jobs (``is_retry`` with this chain as
        ``parent_job_id``) waits or runs. A row with no such job would stay pending forever, and one whose retries
        began more than ``max_age`` ago is too old to resume, unless a capacity or pause wait restored on this boot
        still holds it.

        Call after the restart's requeue: a retry that was running when the app stopped is loaded as failed, and only
        the requeue makes it pending again.

        Args:
            max_age: How long ago a chain may have started and still be resumed. Time the app was stopped doesn't
                count.

        Returns:
            How many chains have a retry that will resume them, and the chains marked failed.
        """
        chains = self.consume_interrupted_retry_chains()
        restored_chain_ids = self.consume_restored_capacity_chain_ids()
        age_now = self.age_reference_now()
        resumed = 0
        failed: list[Job] = []
        for chain in chains:
            # Completing, cancelling and starting a retry share this lock, so the retries read here and the chain's new
            # state belong together.
            with self._lock:
                # A retry restored earlier in this boot may have finished the chain already.
                if chain.status not in (JobStatus.PENDING, JobStatus.RUNNING):
                    continue
                living = any(
                    (job.config or {}).get("is_retry")
                    and job.config.get("parent_job_id") == chain.id
                    and job.status in (JobStatus.PENDING, JobStatus.RUNNING)
                    for job in self.get_all_jobs()
                )
                started = parse_utc(chain.config.get("retry_started_at") or chain.created_at) or age_now
                # Matched on the chain, not on the retry that was restored: that one may have queued its successor.
                if age_now - started > max_age and not (living and chain.id in restored_chain_ids):
                    error = (
                        "Chain resume: skipped: chain has been pending for >24h. "
                        "Re-trigger the source webhook if you still want these files processed."
                    )
                elif living:
                    resumed += 1
                    continue
                else:
                    error = (
                        "Retry chain interrupted by restart: no pending child Job survived. "
                        "Re-trigger the source webhook (or use the Reprocess action) to "
                        "resume processing of the remaining files."
                    )
                self._mark_failed(chain, error)
            failed.append(chain)
        for chain in failed:
            self.add_log(chain.id, f"WARNING - {chain.error}")
        return resumed, failed

    def consume_interrupted_retry_chains(self) -> list[Job]:
        """Pop the chain Jobs that were PENDING or RUNNING at load time; a second call returns nothing.

        The boot-phase reconciler calls this once and, for each chain, checks whether a living retry child Job
        exists (the generic requeue path revives the child if so). Chains without a living child are marked FAILED
        so the user knows to re-trigger.
        """
        chains = list(self._interrupted_retry_chains)
        self._interrupted_retry_chains = []
        return chains

    def _find_live_retry(self, parent_id: str, attempt: int) -> Job | None:
        """The pending or running retry of ``parent_id`` for ``attempt``, if one exists."""
        with self._lock:
            for job in self._jobs.values():
                config = job.config or {}
                if (
                    job.status in (JobStatus.PENDING, JobStatus.RUNNING)
                    and config.get("is_retry")
                    and config.get("parent_job_id") == parent_id
                    and config.get("retry_attempt") == attempt
                ):
                    return job
        return None

    @contextmanager
    def retry_slot(self, parent_id: str, attempt: int) -> Iterator[Job | None]:
        """Hold the right to create the retry of ``parent_id`` for ``attempt``.

        Yields the live retry when one exists, otherwise ``None``; in that case create the retry inside the
        ``with`` block, and start it after the block (the job gate's lock must never be taken under the manager's).
        A second retry for the same parent and attempt would run the same files twice, so every
        retry creator wraps its check and its create in this, and two threads can't both pass the check.
        """
        with self._lock:
            yield self._find_live_retry(parent_id, attempt)

    def leave_for_revive(self, job_id: str) -> None:
        """Keep a job pending or running while the app stops, so the next start revives it.

        A runner calls this instead of finishing a job whose retry a stop cut short. It saves the job and logs why;
        a retry chain's head is left alone, and the revived job settles it.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status not in (JobStatus.PENDING, JobStatus.RUNNING):
                return
            self._persist_job(job)
        self.add_log(job_id, "INFO - The app is stopping. This job continues when the app starts again.")

    def upsert_retry_chain_job(
        self,
        *,
        basename: str = "",
        attempt: int,
        max_attempts: int,
        next_run_at: str | None = None,
        wait_seconds: int | None = None,
        outcome: str,  # "scheduled" | "queued_for_slot" | "running" | "completed" | "exhausted"
        server_id: str | None = None,
        server_name: str | None = None,
        server_type: str | None = None,
        reason: str | None = None,
        source: str | None = None,
        originating_job_id: str,
        publishers: list[dict] | None = None,
        wait_active: int | None = None,
        successes: int = 0,
    ) -> Job | None:
        """Mutate the originating dispatch Job to ADD or UPDATE retry-chain state.

        **The chain head IS the originating dispatch Job.** Its UUID is
        the chain identity. Retry firings are real child Jobs
        (``is_retry=True``, ``parent_job_id=<chain.id>``) spawned by
        ``preview_retry._spawn_retry_job``; they're hidden from the Jobs
        panel via the ``/api/jobs`` filter and surface in the parent's
        modal Attempts dropdown. The user sees ONE row per dispatch
        across the entire lifecycle (initial run + every retry), with
        the retry chip + countdown + status reflecting the whole
        journey.

        State machine driven by ``outcome``:
          * ``"scheduled"``       → status=PENDING, retry_eta + retry_wait_total set,
                                    completed_at cleared, error cleared
          * ``"queued_for_slot"`` → status=PENDING, current_item shows
                                    "Queued: waiting to start (X of 3 jobs starting up)";
                                    fired by JobGate's on_wait callback while a retry
                                    callback is blocked waiting for a start-up slot.
                                    Takes the ``wait_active`` kwarg.
          * ``"running"``         → status=RUNNING, retry_eta cleared (countdown stops)
          * ``"completed"``       → status=COMPLETED, completed_at set, ``error`` cleared (or set to
                                    ``reason``, a warning about files no retry covered; then
                                    status=FAILED when ``successes`` is 0)
          * ``"exhausted"``       → ``reason`` written to ``error``; status=FAILED when ``successes``
                                    is 0, else COMPLETED (a partial result, the amber badge)

        Args:
            basename: The chain's title (``retry_basename``) when the job has no ``library_name``.
            attempt: Current attempt number (1-indexed).
            max_attempts: Backoff schedule's max attempts.
            next_run_at: ISO timestamp when the next attempt fires.
            wait_seconds: Seconds until ``next_run_at`` (drives the bar).
            outcome: State transition (see state machine above).
            server_id / server_name / server_type: Late-arriving server
                attribution. Only applied if the originating Job didn't
                already have it set.
            reason: Exhaustion reason (written to ``error`` on outcome="exhausted"), or on
                outcome="completed" a warning to keep on the row (None for a clean finish).
            successes: On outcome="exhausted", and on outcome="completed" with a ``reason``, how many of
                the chain's files ended with their preview in place. Red "Failed" is only for a chain
                where nothing succeeded.
            source: Trigger pill ("sonarr"/"radarr"/"plex"/…); set if
                not already on the Job.
            originating_job_id: **Required.** UUID of the originating
                dispatch Job to mutate. If the Job doesn't exist (deleted,
                or removed by retention before the chain fired),
                this method is a no-op and returns ``None``.

        Returns:
            The mutated Job, or ``None`` if no originating Job exists.
        """
        now_iso = datetime.now(UTC).isoformat()

        with self._lock:
            job = self._jobs.get(originating_job_id)
            if job is None:
                # The job was deleted between the retry being spawned and this update.
                logger.debug(
                    "upsert_retry_chain_job: no Job {} to mutate (deleted)",
                    originating_job_id,
                )
                return None

            # CANCELLED is the user's explicit terminal state — never
            # let a late retry-child upsert flip it back to
            # RUNNING/COMPLETED/PENDING. Without this guard a TOCTOU
            # race between ``cancel_job`` and a retry child's terminal
            # state hook produces a "ghost resurrection": the cascade
            # marks the Job CANCELLED, then the mid-flight retry
            # child's post-process upsert silently overwrites it.
            if job.status == JobStatus.CANCELLED:
                self._persist_job(job)
                return job

            # Late-arriving server attribution wins over an empty one
            # (originating dispatch may have had no server pin set if
            # this was a multi-server fan-out).
            if not job.server_id and server_id:
                job.server_id = server_id
                job.server_name = server_name
                job.server_type = server_type
            if source and not job.config.get("source"):
                job.config["source"] = source

            # First mutation: mark the job as a chain (status badge, retry chip, Attempts list).
            if not job.config.get("is_retry_chain"):
                job.config["is_retry_chain"] = True
                job.config["retry_started_at"] = now_iso
                if not job.config.get("retry_basename"):
                    job.config["retry_basename"] = job.library_name or basename

            job.config["retry_attempt"] = int(attempt)
            job.config["retry_max_attempts"] = int(max_attempts)
            job.config["last_outcome"] = outcome
            job.config.pop("resource_wait", None)
            # Aliases the existing app.js retry badge reads (chip
            # renders on ``is_retry: true && max_retries > 0``).
            job.config["is_retry"] = True
            job.config["max_retries"] = int(max_attempts)

            # State transitions. ``completed_at`` is cleared on
            # re-armed PENDING (chain restart after an attempt) so the
            # Job doesn't look "completed in the past" while it's
            # actually counting down to the next firing.
            if outcome == "scheduled":
                job.status = JobStatus.PENDING
                job.progress.retry_eta = next_run_at
                job.progress.retry_wait_total = wait_seconds
                job.completed_at = None
                job.error = None
                # Clear the worker's last-firing status text so a stale
                # "Queued: waiting to start" or per-file progress
                # line from a prior firing doesn't linger on the row
                # while it's actually counting down to the next retry.
                # The Queue/countdown surface (retry_eta + retry_wait_total
                # above) owns the visual state for PENDING chain rows.
                job.progress.current_item = ""
            elif outcome == "queued_for_slot":
                # Retry callback fired (backoff is over) but waiting for a JobGate
                # slot. Renders through the same ``job_gate.format_wait_message``
                # the dispatch call sites use, so the dashboard never shows two
                # phrasings for one state.
                job.status = JobStatus.PENDING
                job.progress.retry_eta = None
                job.progress.retry_wait_total = None
                job.progress.current_item = format_wait_message(wait_active if wait_active is not None else 0)
                job.error = None
            elif outcome == "running":
                job.status = JobStatus.RUNNING
                job.started_at = job.started_at or now_iso
                job.progress.retry_eta = None
                job.progress.retry_wait_total = None
                # Defensive: if a callback lands directly on
                # outcome="running" as the FIRST chain mutation on an
                # already-COMPLETED originating Job (no prior "scheduled"
                # leg cleared it), ``completed_at`` would still be set
                # — leaving a Job in status=RUNNING with a non-null
                # completed_at, which downstream readers
                # (sort/filter/duration) don't expect. Clear it.
                job.completed_at = None
                job.error = None
            elif outcome == "completed":
                # A leftover warning with no success in the chain is a total failure, as an exhausted chain's is.
                job.status = JobStatus.FAILED if reason and successes == 0 else JobStatus.COMPLETED
                job.completed_at = now_iso
                # A pause (a stop time's included) ends with the chain, as complete_job ends it.
                self.clear_pause_flag(job.id)
                job.progress.retry_eta = None
                job.progress.retry_wait_total = None
                job.error = reason
                # Refresh the chain's publishers snapshot from the
                # successful firing's result so the modal's per-server
                # tiles don't keep rendering the originating dispatch's
                # stale ``published_pending_registration`` after the
                # chain has actually completed. The originating dispatch's
                # snapshot is captured the instant the publishers return —
                # at that moment Jellyfin/Emby may not have indexed the
                # file yet, so the snapshot records pending_registration.
                # By the time a retry attempt actually registers the
                # trickplay (item id resolved, Bridge plugin call wrote
                # the DB row), the chain has moved on. Without this
                # refresh the user sees a green-completed status next to
                # a publisher tile that still claims auto-retry.
                # See ``test_completed_outcome_refreshes_publishers_from_attempt``
                # for the pinned contract.
                if publishers is not None:
                    job.publishers = list(publishers)
            elif outcome == "exhausted":
                job.status = JobStatus.COMPLETED if successes > 0 else JobStatus.FAILED
                job.completed_at = now_iso
                self.clear_pause_flag(job.id)
                job.progress.retry_eta = None
                job.progress.retry_wait_total = None
                job.error = reason or f"Retry chain exhausted after {attempt} attempts"
                # Stale per-firing status doesn't belong on a terminal row.
                job.progress.current_item = ""
                # Same publishers refresh as the completed path — between
                # attempts a publisher may have transitioned (e.g. Plex
                # ``skipped_not_indexed`` → ``skipped_output_exists``).
                # The last firing's snapshot is the most accurate
                # diagnostic of where each server ended up.
                if publishers is not None:
                    job.publishers = list(publishers)

            self._persist_job(job)
            self._emit_event("job_updated", job.to_dict())
        return job
