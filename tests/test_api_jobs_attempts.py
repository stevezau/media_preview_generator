"""Tests for the retry-chain Attempts API surface.

* ``GET /api/jobs`` hides retry children (``is_retry``) by default, so the dashboard shows one row per dispatch: the
  chain head. ``include_retry_attempts=1`` opts in.
* ``GET /api/jobs/<chain_id>/attempts`` lists the head and its children by ``retry_attempt``.

jobs.db can still hold children flagged ``is_retry_attempt`` + ``parent_chain_id``; both endpoints honour them.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

SHARED_FLASK_APP = "api_token"


@pytest.fixture()
def app(shared_flask_app):
    return shared_flask_app


@pytest.fixture()
def client(app):
    return app.test_client()


def _headers():
    return {"Authorization": "Bearer test-token-12345678"}


def _seed_chain_with_attempts(jm, *, canonical_path: str, basename: str, num_attempts: int):
    """Make a finished dispatch job the head of a retry chain and give it ``num_attempts`` finished retry children.

    Returns ``(chain_id, attempt_ids)``; the chain head keeps the dispatch job's id.
    """
    origin = jm.create_job(library_name=basename, config={})
    jm.complete_job(origin.id)
    chain_id = jm.upsert_retry_chain_job(
        canonical_path=canonical_path,
        basename=basename,
        attempt=num_attempts,
        max_attempts=5,
        next_run_at=None,
        wait_seconds=30,
        outcome="scheduled",
        originating_job_id=origin.id,
    ).id
    attempt_ids = []
    for i in range(1, num_attempts + 1):
        attempt = jm.create_job(library_name=basename, config=_retry_config(chain_id, i))
        attempt_ids.append(attempt.id)
        jm.complete_job(attempt.id)
    return chain_id, attempt_ids


def _retry_config(chain_id: str, attempt: int) -> dict:
    return {
        "is_retry": True,
        "parent_job_id": chain_id,
        "retry_attempt": attempt,
        "retry_max_attempts": 5,
        "max_retries": 5,
    }


def _seed_chain_with_pending_retry(jm, *, canonical_path: str, basename: str):
    """A chain whose first retry is still waiting to fire. Returns ``(chain_id, retry_job_id)``."""
    chain_id, _ = _seed_chain_with_attempts(jm, canonical_path=canonical_path, basename=basename, num_attempts=0)
    return chain_id, jm.create_job(library_name=basename, config=_retry_config(chain_id, 1)).id


def _set_config(jm, job_id: str, **updates) -> None:
    jm.update_job_config(job_id, {**jm.get_job(job_id).config, **updates})


class TestJobsListFilter:
    def test_jobs_list_hides_attempts_by_default(self, client):
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        chain_id, attempt_ids = _seed_chain_with_attempts(
            jm,
            canonical_path="/data/Foo.mkv",
            basename="Foo",
            num_attempts=3,
        )

        resp = client.get("/api/jobs?page=0", headers=_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        returned_ids = {j["id"] for j in data["jobs"]}
        assert returned_ids.isdisjoint(set(attempt_ids)), (
            f"Attempt rows must be hidden from /api/jobs by default; got {returned_ids & set(attempt_ids)}"
        )
        assert chain_id in returned_ids, "the chain head must stay visible in the default list"

    def test_jobs_list_includes_attempts_with_opt_in_flag(self, client):
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        _, attempt_ids = _seed_chain_with_attempts(
            jm,
            canonical_path="/data/Foo.mkv",
            basename="Foo",
            num_attempts=3,
        )

        resp = client.get("/api/jobs?page=0&include_retry_attempts=1", headers=_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        returned_ids = {j["id"] for j in data["jobs"]}
        for aid in attempt_ids:
            assert aid in returned_ids, (
                f"Attempt {aid} missing when include_retry_attempts=1 — opt-in must return them all"
            )

    def test_jobs_list_pagination_total_reflects_filter(self, client):
        """``total`` counts the filtered list, or the dashboard renders empty pages for hidden rows."""
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        _seed_chain_with_attempts(
            jm,
            canonical_path="/data/Foo.mkv",
            basename="Foo",
            num_attempts=5,
        )

        default_resp = client.get("/api/jobs?page=0", headers=_headers())
        opt_in_resp = client.get("/api/jobs?page=0&include_retry_attempts=1", headers=_headers())

        default_total = default_resp.get_json()["total"]
        opt_in_total = opt_in_resp.get_json()["total"]
        assert opt_in_total - default_total == 5, (
            f"Opt-in must add exactly 5 attempt rows; got delta = {opt_in_total - default_total}"
        )


class TestAttemptsEndpoint:
    def test_chapter_failure_retry_flags_match_attempt_badges_and_legacy_reconstruction(self, client):
        from media_preview_generator.jobs.orchestrator import fold_publisher_rows_into_aggregate
        from media_preview_generator.web.jobs import get_job_manager

        manager = get_job_manager()
        chain_id, child_ids = _seed_chain_with_attempts(
            manager, canonical_path="/movie.mkv", basename="Chapters", num_attempts=1
        )
        rows = [
            {
                "server_id": "plex",
                "server_name": "Plex",
                "server_type": "plex",
                "status": status,
                "artifacts": {"chapters": {"retryable": retryable}},
            }
            for status, retryable in [
                ("published_chapters_failed", True),
                ("published_chapters_failed", False),
                ("published_pending_chapters", False),
            ]
        ]
        aggregate = {}
        fold_publisher_rows_into_aggregate(aggregate, rows)
        manager.set_publishers(child_ids[0], list(aggregate.values()))
        for index, row in enumerate(rows):
            manager.record_file_result(chain_id, f"/movie-{index}.mkv", "skipped_bif_exists", servers=[row])

        response = client.get(f"/api/jobs/{chain_id}/attempts", headers=_headers())

        assert response.status_code == 200
        child = next(attempt for attempt in response.get_json()["attempts"] if attempt["id"] == child_ids[0])
        assert child["pending_servers"] == [
            {"server_id": "plex", "server_name": "Plex", "server_type": "plex", "count": 1}
        ]
        assert child["retry_reason"] == {"unresolved": 0, "stale_paths": 0, "pending_by_server": {"Plex": 1}}

    def test_returns_attempts_with_original_prepended(self, client):
        """The dispatch is attempt 0 (``is_originating``), followed by each retry in ascending order."""
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        chain_id, attempt_ids = _seed_chain_with_attempts(
            jm,
            canonical_path="/data/Foo.mkv",
            basename="Foo",
            num_attempts=4,
        )

        resp = client.get(f"/api/jobs/{chain_id}/attempts", headers=_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["chain_id"] == chain_id
        assert data["max_attempts"] == 5
        nums = [a["retry_attempt"] for a in data["attempts"]]
        assert nums == [0, 1, 2, 3, 4], f"Expected [0,1,2,3,4] (original + 4 retries); got {nums}"
        assert data["attempts"][0]["is_originating"] is True
        assert data["attempts"][0]["id"] == chain_id
        for a in data["attempts"][1:]:
            assert a["is_originating"] is False
            assert a["id"] in set(attempt_ids), f"Attempt {a['id']!r} not in seeded ids"
            assert a["status"] == "completed"
            assert a["completed_at"] is not None
            assert a["duration_sec"] is not None and a["duration_sec"] >= 0

    def test_returns_404_for_non_chain_job(self, client):
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        regular = jm.create_job(library_name="Not a chain", config={})

        resp = client.get(f"/api/jobs/{regular.id}/attempts", headers=_headers())
        assert resp.status_code == 404, f"Non-chain jobs must 404 on /attempts; got {resp.status_code}"

    def test_returns_404_for_unknown_id(self, client):
        resp = client.get("/api/jobs/00000000-0000-0000-0000-000000000000/attempts", headers=_headers())
        assert resp.status_code == 404

    def test_returns_only_original_for_chain_with_no_firings(self, client):
        """Before the first retry spawns, the dispatch itself is the only entry."""
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        chain_id, _ = _seed_chain_with_attempts(
            jm,
            canonical_path="/data/NoFiringsYet.mkv",
            basename="NoFiringsYet",
            num_attempts=0,
        )
        resp = client.get(f"/api/jobs/{chain_id}/attempts", headers=_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert len(data["attempts"]) == 1
        assert data["attempts"][0]["is_originating"] is True
        assert data["attempts"][0]["id"] == chain_id
        assert data["max_attempts"] == 5

    def test_requires_auth(self, client):
        resp = client.get("/api/jobs/00000000-0000-0000-0000-000000000000/attempts")
        assert resp.status_code == 401

    def test_attempts_endpoint_includes_pending_servers(self, client):
        """Each retry's ``pending_servers`` lists the servers still waiting on files when that run ended, from that
        run's own ``publishers``. The chain head's are refreshed when the chain ends, so its entry lists none.
        """
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        # Three retries: one server pending, two pending, none pending.
        chain_id, attempt_ids = _seed_chain_with_attempts(
            jm,
            canonical_path="/data/Foo.mkv",
            basename="Foo",
            num_attempts=3,
        )
        jm.set_publishers(
            attempt_ids[0],
            [
                {
                    "server_id": "jelly-1",
                    "server_name": "JellyTest",
                    "server_type": "jellyfin",
                    "counts": {"published_pending_registration": 4},
                },
                {
                    "server_id": "plex-1",
                    "server_name": "Plex",
                    "server_type": "plex",
                    "counts": {"published": 4},
                },
            ],
        )
        jm.set_publishers(
            attempt_ids[1],
            [
                {
                    "server_id": "jelly-1",
                    "server_name": "JellyTest",
                    "server_type": "jellyfin",
                    "counts": {"published_pending_registration": 4},
                },
                {
                    "server_id": "emby-1",
                    "server_name": "EmbyTest",
                    "server_type": "emby",
                    "counts": {"skipped_not_indexed": 1, "published": 3},
                },
                {
                    "server_id": "plex-1",
                    "server_name": "Plex",
                    "server_type": "plex",
                    "counts": {"published": 4},
                },
            ],
        )
        jm.set_publishers(
            attempt_ids[2],
            [
                {
                    "server_id": "jelly-1",
                    "server_name": "JellyTest",
                    "server_type": "jellyfin",
                    "counts": {"skipped_output_exists": 4},
                },
                {
                    "server_id": "plex-1",
                    "server_name": "Plex",
                    "server_type": "plex",
                    "counts": {"skipped_output_exists": 4},
                },
            ],
        )

        resp = client.get(f"/api/jobs/{chain_id}/attempts", headers=_headers())
        assert resp.status_code == 200
        attempts = resp.get_json()["attempts"]

        originating = next(a for a in attempts if a["is_originating"])
        assert originating["pending_servers"] == [], (
            f"Originating entry must have empty pending_servers regardless of "
            f"chain state; got {originating['pending_servers']!r}"
        )

        child1 = next(a for a in attempts if a["id"] == attempt_ids[0])
        assert len(child1["pending_servers"]) == 1, (
            f"Retry 1 must show Jellyfin as the lone blocker; got {child1['pending_servers']!r}"
        )
        assert child1["pending_servers"][0] == {
            "server_id": "jelly-1",
            "server_name": "JellyTest",
            "server_type": "jellyfin",
            "count": 4,
        }

        child2 = next(a for a in attempts if a["id"] == attempt_ids[1])
        child2_by_id = {p["server_id"]: p for p in child2["pending_servers"]}
        assert set(child2_by_id.keys()) == {"jelly-1", "emby-1"}, (
            f"Retry 2 must surface BOTH Jellyfin and Emby as pending; got {child2['pending_servers']!r}"
        )
        assert child2_by_id["jelly-1"]["count"] == 4, (
            f"Jellyfin pending count must reflect the per-server total (4 files in "
            f"published_pending_registration); got {child2_by_id['jelly-1']!r}"
        )
        assert child2_by_id["emby-1"]["count"] == 1, (
            f"Emby pending count must reflect only the pending statuses (1 skipped_not_indexed; "
            f"the 3 published files are not pending); got {child2_by_id['emby-1']!r}"
        )

        child3 = next(a for a in attempts if a["id"] == attempt_ids[2])
        assert child3["pending_servers"] == [], (
            f"Retry 3 cleared everything; must have empty pending_servers; got {child3['pending_servers']!r}"
        )

    def test_a_voice_retry_counts_the_files_still_waiting(self, client):
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        chain_id, _ = _seed_chain_with_attempts(jm, canonical_path="/data/v.mkv", basename="Voice", num_attempts=0)
        child = jm.create_job(library_name="Voice", kind="voice", config=_retry_config(chain_id, 1))
        counts = {"voice_waiting": 2, "voice_not_in_library": 1, "voice_written": 4}
        jm.set_publishers(
            child.id, [{"server_id": "plex-1", "server_name": "Plex", "server_type": "plex", "counts": counts}]
        )

        attempts = client.get(f"/api/jobs/{chain_id}/attempts", headers=_headers()).get_json()["attempts"]

        assert [entry["count"] for entry in attempts[1]["pending_servers"]] == [3]

    def test_the_first_run_ends_when_the_retry_was_spawned(self, client):
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        chain_id, _ = _seed_chain_with_attempts(jm, canonical_path="/data/d.mkv", basename="D", num_attempts=1)
        spawned = datetime.fromisoformat(jm.get_job(chain_id).created_at) + timedelta(seconds=42)
        _set_config(jm, chain_id, retry_started_at=spawned.isoformat())

        attempts = client.get(f"/api/jobs/{chain_id}/attempts", headers=_headers()).get_json()["attempts"]

        assert attempts[0]["duration_sec"] == 42

    def test_attempts_endpoint_surfaces_legacy_children(self, client):
        """Children stored with ``is_retry_attempt`` + ``parent_chain_id`` are still listed."""
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        original = jm.create_job(library_name="Legacy Foo", config={})
        jm.complete_job(original.id)
        jm.upsert_retry_chain_job(
            canonical_path="/legacy/foo.mkv",
            basename="Legacy Foo",
            attempt=2,
            max_attempts=5,
            next_run_at=None,
            wait_seconds=30,
            outcome="scheduled",
            originating_job_id=original.id,
        )
        legacy_child_ids = []
        for i in (1, 2):
            child = jm.create_job(
                library_name="Legacy Foo",
                config={
                    "is_retry_attempt": True,
                    "parent_chain_id": original.id,
                    "retry_attempt": i,
                    "retry_max_attempts": 5,
                },
            )
            jm.complete_job(child.id)
            legacy_child_ids.append(child.id)

        resp = client.get(f"/api/jobs/{original.id}/attempts", headers=_headers())
        assert resp.status_code == 200, resp.get_data(as_text=True)
        data = resp.get_json()
        returned_ids = [a["id"] for a in data["attempts"]]
        for cid in legacy_child_ids:
            assert cid in returned_ids, (
                f"Legacy child {cid} (is_retry_attempt + parent_chain_id) must surface in /attempts; "
                f"got ids={returned_ids}"
            )


class TestRetryNowEndpoint:
    """``POST /api/jobs/<id>/retry-now`` fires a chain's waiting retry at once (the "Retry now" button)."""

    def test_fires_pending_retry_for_chain_head(self, client):
        """The waiting child is told to fire: its back-off loop polls ``force_fire_now``."""
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        chain_id, retry_id = _seed_chain_with_pending_retry(
            jm, canonical_path="/data/Beast (2026)/Beast.mkv", basename="Beast (2026)"
        )

        resp = client.post(f"/api/jobs/{chain_id}/retry-now", headers=_headers())

        assert resp.status_code == 200, (
            f"Successful retry-now must return 200; got {resp.status_code} {resp.get_data(as_text=True)!r}"
        )
        body = resp.get_json()
        assert body["fired"] is True
        assert body["job_id"] == chain_id
        # The UI opens the firing's logs with this.
        assert body["retry_job_id"] == retry_id
        refreshed = jm.get_job(retry_id)
        assert (refreshed.config or {}).get("force_fire_now") is True, (
            f"force_fire_now must be set so the backoff loop bails; got config={refreshed.config!r}"
        )

    def test_stops_the_head_countdown_at_once(self, client):
        """The queue shows the chain head, so its countdown must clear on the click, not when the child's wait loop next
        polls."""
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        chain_id, _ = _seed_chain_with_pending_retry(
            jm, canonical_path="/data/Beast (2026)/Beast2.mkv", basename="Beast (2026)"
        )
        jm.update_progress(chain_id, retry_eta="2099-01-01T00:00:00+00:00", retry_wait_total=3600)

        resp = client.post(f"/api/jobs/{chain_id}/retry-now", headers=_headers())

        assert resp.status_code == 200
        head = jm.get_job(chain_id)
        assert head.progress.retry_eta is None
        assert head.progress.current_item == "Retrying now"

    def test_returns_400_for_non_chain_job(self, client):
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        job = jm.create_job(library_name="Regular Job", config={})
        try:
            resp = client.post(f"/api/jobs/{job.id}/retry-now", headers=_headers())
            assert resp.status_code == 400
            assert resp.get_json()["error"] == "Not a retry-chain job"
        finally:
            jm.delete_job(job.id)

    def test_returns_404_for_unknown_id(self, client):
        resp = client.post(
            "/api/jobs/00000000-0000-0000-0000-000000000000/retry-now",
            headers=_headers(),
        )
        assert resp.status_code == 404

    def test_force_fire_now_reader_helper(self, app):
        """The back-off loop's reader and the retry-now route must agree on the ``force_fire_now`` key."""
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.routes.job_runner import _is_force_fire_now_set

        with app.app_context():
            jm = get_job_manager()
            job = jm.create_job(library_name="Foo", config={})
            assert _is_force_fire_now_set(jm, job.id) is False, "Reader must return False when force_fire_now is absent"
            new_cfg = dict(job.config or {})
            new_cfg["force_fire_now"] = True
            jm.update_job_config(job.id, new_cfg)
            assert _is_force_fire_now_set(jm, job.id) is True, (
                "Reader must return True once force_fire_now is set in config"
            )
            assert _is_force_fire_now_set(jm, "nonexistent-uuid") is False, (
                "Reader must return False (not raise) when the Job has been deleted"
            )

    def test_returns_409_when_no_pending_retry(self, client):
        """With every retry finished there is nothing to fire."""
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        chain_id, _ = _seed_chain_with_attempts(
            jm,
            canonical_path="/data/done.mkv",
            basename="Done",
            num_attempts=1,
        )

        resp = client.post(f"/api/jobs/{chain_id}/retry-now", headers=_headers())

        assert resp.status_code == 409
        body = resp.get_json()
        assert body["error"] == "No pending retry to fire"
        assert "hint" in body

    def test_requires_auth(self, client):
        resp = client.post("/api/jobs/00000000-0000-0000-0000-000000000000/retry-now")
        assert resp.status_code == 401


class TestAttemptsRetryReason:
    """Each retry carries why it was spawned (``config["retry_reason"]``), so the modal can still say so after the
    chain succeeds and ``publishers`` no longer shows anything pending. The dispatch entry carries none.
    """

    def test_attempts_endpoint_includes_retry_reason(self, client):
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        chain_id, attempt_ids = _seed_chain_with_attempts(
            jm,
            canonical_path="/data/Foo.mkv",
            basename="Foo",
            num_attempts=3,
        )
        # Publisher-pending, unresolved + stale path, and a child stored without a reason.
        pending = {"unresolved": 0, "stale_paths": 0, "pending_by_server": {"Plex": 1, "JellyTest": 1}}
        unresolved = {"unresolved": 2, "stale_paths": 1, "pending_by_server": {}}
        _set_config(jm, attempt_ids[0], retry_reason=pending)
        _set_config(jm, attempt_ids[1], retry_reason=unresolved)

        resp = client.get(f"/api/jobs/{chain_id}/attempts", headers=_headers())
        assert resp.status_code == 200
        attempts = resp.get_json()["attempts"]

        originating = next(a for a in attempts if a["is_originating"])
        assert originating.get("retry_reason") is None, (
            f"Originating-dispatch entry must not carry retry_reason; got {originating.get('retry_reason')!r}"
        )

        by_id = {a["id"]: a for a in attempts}

        assert by_id[attempt_ids[0]]["retry_reason"] == {
            "unresolved": 0,
            "stale_paths": 0,
            "pending_by_server": {"Plex": 1, "JellyTest": 1},
        }, f"Child 1 retry_reason must echo config verbatim; got {by_id[attempt_ids[0]]['retry_reason']!r}"

        assert by_id[attempt_ids[1]]["retry_reason"] == {
            "unresolved": 2,
            "stale_paths": 1,
            "pending_by_server": {},
        }

        # None makes the page fall back to the child's publishers.
        assert by_id[attempt_ids[2]]["retry_reason"] is None, (
            f"Legacy child without retry_reason must surface as None, not raise; "
            f"got {by_id[attempt_ids[2]]['retry_reason']!r}"
        )

    def test_reconstructs_retry_reason_from_chain_jsonl_for_legacy_first_attempt(self, client):
        """A first retry stored without a reason gets one rebuilt from the chain head's file results: only the
        rows for its own files, with files missing on disk counted as stale paths.
        """
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        chain_id, attempt_ids = _seed_chain_with_attempts(
            jm,
            canonical_path="/data/Nemesis.mkv",
            basename="Nemesis (2026)",
            num_attempts=1,
        )
        _set_config(
            jm,
            attempt_ids[0],
            webhook_paths=[
                "/data/Nemesis/S01E01.mkv",
                "/data/Nemesis/S01E07.mkv",
                "/data/Nemesis/S01E08.mkv",
            ],
        )

        jm.record_file_result(chain_id, "/data/Nemesis/S01E08.mkv", "skipped_file_not_found")
        # Not one of the retry's files, so its pending server must not count.
        jm.record_file_result(
            chain_id,
            "/data/Nemesis/S02E01.mkv",
            "generated",
            servers=[{"server_id": "emby-1", "server_name": "Emby", "status": "skipped_not_in_library"}],
        )
        # ``record_file_result`` takes the full publisher keys and stores the slim ``{id,name,type,status}`` shape.
        jm.record_file_result(
            chain_id,
            "/data/Nemesis/S01E07.mkv",
            "generated",
            "",
            "[GPU 0]",
            servers=[
                {
                    "server_id": "plex-1",
                    "server_name": "Plex",
                    "server_type": "plex",
                    "status": "skipped_not_in_library",
                    "message": "indexing delayed",
                },
            ],
        )
        jm.record_file_result(
            chain_id,
            "/data/Nemesis/S01E01.mkv",
            "generated",
            "",
            "[GPU 0]",
            servers=[
                {
                    "server_id": "jelly-1",
                    "server_name": "JellyTest",
                    "server_type": "jellyfin",
                    "status": "published_pending_registration",
                    "message": "indexing delayed",
                },
            ],
        )

        resp = client.get(f"/api/jobs/{chain_id}/attempts", headers=_headers())
        assert resp.status_code == 200
        attempts = resp.get_json()["attempts"]
        first_child_resp = next(a for a in attempts if a["id"] == attempt_ids[0])
        reason = first_child_resp["retry_reason"]
        assert reason is not None, (
            f"Reconstruction must populate retry_reason for legacy retry-1 children when JSONL has pending rows; "
            f"got {first_child_resp!r}"
        )
        assert reason == {"unresolved": 0, "stale_paths": 1, "pending_by_server": {"Plex": 1, "JellyTest": 1}}

    def test_mixed_legacy_and_persisted_children_both_surface_in_response(self, client):
        """One child with a stored reason doesn't hide another's ``pending_servers``, which the page falls back to
        per child (``_renderRetryReasonSubtitle`` in ``job_modal.js``).
        """
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        chain_id, attempt_ids = _seed_chain_with_attempts(
            jm,
            canonical_path="/data/Foo.mkv",
            basename="Foo",
            num_attempts=2,
        )
        jm.set_publishers(
            attempt_ids[0],
            [
                {
                    "server_id": "emby-1",
                    "server_name": "EmbyTest",
                    "server_type": "emby",
                    "counts": {"published_pending_registration": 1},
                },
            ],
        )
        _set_config(
            jm,
            attempt_ids[1],
            retry_reason={"unresolved": 0, "stale_paths": 0, "pending_by_server": {"JellyTest": 1}},
        )

        resp = client.get(f"/api/jobs/{chain_id}/attempts", headers=_headers())
        assert resp.status_code == 200
        attempts = {a["id"]: a for a in resp.get_json()["attempts"]}

        # No stored reason and no file results to rebuild one from.
        legacy_resp = attempts[attempt_ids[0]]
        assert legacy_resp.get("retry_reason") is None
        assert legacy_resp["pending_servers"], (
            f"Legacy child must surface its publisher pending state via pending_servers so the "
            f"JS per-child fallback has something to consume; got {legacy_resp!r}"
        )

        new_resp = attempts[attempt_ids[1]]
        assert new_resp["retry_reason"] == {
            "unresolved": 0,
            "stale_paths": 0,
            "pending_by_server": {"JellyTest": 1},
        }

    def test_reconstruction_skipped_for_retry_attempt_above_one(self, client):
        """Only retry 1's reason is rebuilt: telling which later run a row belongs to would take its timestamps."""
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        chain_id, attempt_ids = _seed_chain_with_attempts(
            jm,
            canonical_path="/data/Foo.mkv",
            basename="Foo",
            num_attempts=2,
        )
        _set_config(jm, attempt_ids[1], webhook_paths=["/data/Foo.mkv"])
        # Would be rebuilt for retry 1.
        jm.record_file_result(
            chain_id,
            "/data/Foo.mkv",
            "generated",
            "",
            "[GPU 0]",
            servers=[
                {
                    "server_id": "jelly-1",
                    "server_name": "JellyTest",
                    "server_type": "jellyfin",
                    "status": "published_pending_registration",
                    "message": "indexing",
                },
            ],
        )

        resp = client.get(f"/api/jobs/{chain_id}/attempts", headers=_headers())
        attempts = resp.get_json()["attempts"]
        child2_resp = next(a for a in attempts if a["id"] == attempt_ids[1])
        assert child2_resp["retry_reason"] is None, (
            f"Reconstruction must SKIP retry_attempt>1; got {child2_resp['retry_reason']!r}"
        )


class TestRerunStartsFresh:
    """A Re-run keeps what the job was asked to do and nothing its last run left on it.

    The configs are what the runners store, spelled out here: read from ``RETRY_STATE_CONFIG_KEYS``, a key missing
    from that list would go unnoticed.
    """

    @pytest.mark.parametrize(
        ("kind", "asked", "left_by_the_run"),
        [
            pytest.param(
                "loudness",
                {"source": "manual", "file_paths": ["/data/tv/a.mkv"]},
                {"file_counts_from_retry": True, "is_retry_chain": True, "last_outcome": "exhausted"},
                id="loudness-job-that-showed-its-retrys-counts",
            ),
            pytest.param(
                "previews",
                {"webhook_paths": ["/data/tv/a.mkv", "/data/tv/b.mkv"], "regenerate_thumbnails": True},
                {"regenerated_paths": ["/data/tv/a.mkv"], "is_retry": True, "retry_attempt": 1},
                id="retry-of-a-regenerate-job",
            ),
            pytest.param(
                "previews",
                {"webhook_paths": ["/data/tv/a.mkv"], "source": "sonarr"},
                {
                    "webhook_debounce_pending": True,
                    "webhook_delay_mode": "vendor",
                    "webhook_fire_at": "2026-01-01T00:00:00+00:00",
                    "webhook_server_id": "plex-1",
                    "webhook_batch_opened_at": 1.0,
                    "webhook_batch_max_wait": 60.0,
                    "files_sealed": True,
                    "slot_wait_since": "2026-01-01T00:00:00+00:00",
                    "last_active_at": "2026-01-01T00:00:00+00:00",
                    "force_fire_now": True,
                    "chapter_warning_dismissed": "2026-01-01T00:00:00+00:00",
                },
                id="webhook-job",
            ),
        ],
    )
    def test_a_rerun_carries_the_request_only(self, client, monkeypatch, kind, asked, left_by_the_run):
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.routes import api_jobs

        monkeypatch.setattr(api_jobs, "_start_job_async", lambda *args, **kwargs: None)
        jm = get_job_manager()
        job = jm.create_job(library_name="Shows", kind=kind, config=dict(asked))
        jm.merge_job_config(job.id, left_by_the_run)
        jm.complete_job(job.id)

        resp = client.post(f"/api/jobs/{job.id}/reprocess", headers=_headers())

        assert resp.status_code == 201, resp.get_data(as_text=True)
        assert jm.get_job(resp.get_json()["id"]).config == asked
